"""Synchronous scheduling operations. Run each transaction in one worker thread."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from functools import cache
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import yaml

from .connection import get_connection

CLINIC_TZ = ZoneInfo("Asia/Kolkata")
KNOWLEDGE_PATH = Path(__file__).parents[1] / "knowledge" / "clinic.yaml"


class BookingError(Exception):
    """A caller-correctable error code, safe to return to the voice agent."""


@dataclass(frozen=True)
class Slot:
    dentist_id: int
    dentist: str
    service_id: int
    service: str
    start: datetime
    end: datetime

    def details(self):
        return {
            "dentist": self.dentist,
            "service_type": self.service,
            "date": self.start.date().isoformat(),
            "time": self.start.strftime("%H:%M"),
            "end_time": self.end.strftime("%H:%M"),
        }


@cache
def _clinic_config():
    return yaml.safe_load(KNOWLEDGE_PATH.read_text(encoding="utf-8"))


def _find_slot(conn, start, service_type, dentist_name=None, offered=None):
    if start <= datetime.now(CLINIC_TZ):
        raise BookingError("past_time")

    service = conn.execute(
        """SELECT id, name, duration_minutes FROM services
           WHERE active AND lower(name) = lower(%s) FOR SHARE""",
        (service_type,),
    ).fetchone()
    if not service:
        raise BookingError("unknown_service")
    service_id, service_name, minutes = service
    end = start + timedelta(minutes=minutes)
    weekday = "sunday" if start.isoweekday() == 7 else "monday_to_saturday"
    hours = _clinic_config()["working_hours"][weekday]
    if (hours == "closed" or start.date() != end.date()
            or start.time() < time.fromisoformat(hours["open"])
            or end.time() > time.fromisoformat(hours["close"])):
        raise BookingError("outside_clinic_hours")

    dentist = conn.execute(
        """
        SELECT d.id, d.full_name
        FROM dentists d
        JOIN dentist_services ds ON ds.dentist_id = d.id
        JOIN dentist_hours h ON h.dentist_id = d.id
        WHERE d.active AND ds.service_id = %(service)s
          AND (%(id)s::bigint IS NULL OR d.id = %(id)s)
          AND (%(name)s::text IS NULL OR lower(d.full_name) = lower(%(name)s))
          AND h.iso_weekday = %(weekday)s
          AND h.starts_at <= %(opening)s AND h.ends_at >= %(closing)s
          AND NOT EXISTS (
              SELECT FROM schedule_blocks b
              WHERE (b.dentist_id IS NULL OR b.dentist_id = d.id)
                AND b.starts_at < %(end)s AND b.ends_at > %(start)s
          )
          AND NOT EXISTS (
              SELECT FROM appointments a
              WHERE a.dentist_id = d.id AND a.status = 'confirmed'
                AND a.starts_at < %(end)s AND a.ends_at > %(start)s
          )
        ORDER BY d.id LIMIT 1
        """,
        {"service": service_id, "id": offered.dentist_id if offered else None,
         "name": dentist_name, "weekday": start.isoweekday(),
         "opening": start.time(), "closing": end.time(), "start": start, "end": end},
    ).fetchone()
    if not dentist:
        raise BookingError("slot_unavailable")
    slot = Slot(*dentist, service_id, service_name, start, end)
    if offered and offered != slot:
        raise BookingError("slot_changed")
    return slot


def lookup_slot(start: datetime, service_type: str, dentist_name: str | None = None) -> Slot:
    with get_connection() as conn:
        return _find_slot(conn, start, service_type, dentist_name)


def reserve(start: datetime, service_type: str, patient_name: str, phone: str,
            request_id: UUID, offered: Slot | None) -> dict:
    with get_connection() as conn:
        # Serialize lookup/create for family members sharing a phone number.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (phone,))
        previous = conn.execute(
            """SELECT a.booking_ref, a.status, lower(p.full_name) = lower(%s)
                      AND p.phone_e164 = %s AND a.starts_at = %s AND lower(s.name) = lower(%s),
                      d.id, d.full_name, s.id, s.name, a.ends_at
               FROM appointments a JOIN patients p ON p.id = a.patient_id
               JOIN services s ON s.id = a.service_id JOIN dentists d ON d.id = a.dentist_id
               WHERE a.request_id = %s""",
            (patient_name, phone, start, service_type, request_id),
        ).fetchone()
        if previous:
            reference, status, matches, dentist_id, dentist, service_id, service, end = previous
            booked = Slot(dentist_id, dentist, service_id,
                          service, start, end.astimezone(CLINIC_TZ))
            if not matches or status != "confirmed" or (offered and booked != offered):
                raise BookingError("request_conflict")
            return {"booked": True, "booking_ref": reference, **booked.details()}

        if not offered:
            offered = _find_slot(conn, start, service_type)
        # Recheck under the dentist lock. Schedule edits should take this lock too.
        conn.execute(
            "SELECT id FROM dentists WHERE id = %s FOR UPDATE", (offered.dentist_id,))
        slot = _find_slot(conn, start, service_type, offered=offered)
        patients = conn.execute(
            """SELECT id FROM patients WHERE phone_e164 = %s
               AND lower(full_name) = lower(%s) LIMIT 2""",
            (phone, patient_name),
        ).fetchall()
        if len(patients) > 1:
            raise BookingError("patient_needs_staff_review")
        if patients:
            patient_id = patients[0][0]
        else:
            patient_id, = conn.execute(
                "INSERT INTO patients (full_name, phone_e164) VALUES (%s, %s) RETURNING id",
                (patient_name, phone),
            ).fetchone()

        reference = "APT-" + uuid4().hex[:10].upper()
        conn.execute(
            """INSERT INTO appointments
               (booking_ref, request_id, patient_id, dentist_id, service_id, starts_at, ends_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (reference, request_id, patient_id, slot.dentist_id, slot.service_id,
             slot.start, slot.end),
        )
    return {"booked": True, "booking_ref": reference, **slot.details()}


def cancel(booking_ref: str, patient_name: str, phone: str) -> dict:
    """Lock the matching visit so simultaneous cancellations are safe to retry."""
    notice = timedelta(hours=_clinic_config()["policies"]["cancellation_notice_hours"])
    with get_connection() as conn:
        visit = conn.execute(
            """SELECT a.id, a.status, a.starts_at
               FROM appointments a JOIN patients p ON p.id = a.patient_id
               WHERE a.booking_ref = %s AND lower(p.full_name) = lower(%s)
                 AND p.phone_e164 = %s
               FOR UPDATE OF a""",
            (booking_ref, patient_name, phone),
        ).fetchone()
        if not visit:
            raise BookingError("appointment_not_found")
        appointment_id, status, start = visit
        if status == "cancelled":
            return {"cancelled": True, "booking_ref": booking_ref}
        now = datetime.now(CLINIC_TZ)
        if status != "confirmed" or start <= now:
            raise BookingError("appointment_not_cancellable")
        if start - now < notice:
            raise BookingError("late_cancellation_needs_staff")
        conn.execute(
            "UPDATE appointments SET status = 'cancelled' WHERE id = %s",
            (appointment_id,),
        )
    return {"cancelled": True, "booking_ref": booking_ref}
