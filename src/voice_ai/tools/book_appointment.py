"""Booking tools for a single clinic. Each voice interaction owns its offers."""

import asyncio
import logging
from datetime import datetime
from uuid import UUID, uuid4

import psycopg

from ..database.appointments import CLINIC_TZ, BookingError, Slot, lookup_slot, reserve
from .patient import normalize_name, normalize_phone

logger = logging.getLogger(__name__)


def _start(date: str, time: str) -> datetime:
    try:
        start = datetime.strptime(f"{date} {time}", "%Y-%m-%d %H:%M")
    except ValueError:
        raise BookingError("invalid_date_or_time") from None
    return start.replace(tzinfo=CLINIC_TZ)


async def book_appointment(
    date: str, time: str, patient_name: str, service_type: str, phone: str = "",
    *, offered: Slot | None = None, request_id: UUID | None = None,
) -> dict:
    """Book a confirmed request, using clinic-local YYYY-MM-DD and HH:MM."""
    try:
        name = normalize_name(patient_name)
        if not isinstance(service_type, str) or not service_type.strip():
            return {"booked": False, "error": "unknown_service"}
        return await asyncio.to_thread(
            reserve, _start(date, time), service_type.strip(), name,
            normalize_phone(phone), request_id or uuid4(), offered,
        )
    except BookingError as exc:
        return {"booked": False, "error": str(exc)}
    except psycopg.errors.ExclusionViolation as exc:
        conflict = exc.diag.constraint_name == "appointments_patient_no_overlap"
        return {"booked": False, "error": "patient_conflict" if conflict else "slot_unavailable"}
    except (psycopg.Error, KeyError) as exc:
        logger.error("Booking failed (%s)", type(exc).__name__)
        return {"booked": False, "error": "booking_unverified"}


class AppointmentTools:
    """Keep the proposed dentist, duration and retry ID on the server across reconnects."""

    def __init__(self):
        self.offers: dict[str, tuple[Slot, UUID]] = {}

    async def check_availability(self, date: str, time: str, service_type: str,
                                 dentist_name: str | None = None) -> dict:
        try:
            slot = await asyncio.to_thread(
                lookup_slot, _start(
                    date, time), service_type.strip(), dentist_name,
            )
        except BookingError as exc:
            return {"available": False, "error": str(exc)}
        except (psycopg.Error, KeyError) as exc:
            logger.error("Availability lookup failed (%s)", type(exc).__name__)
            return {"available": False, "error": "schedule_unavailable"}

        option_id = f"slot_{len(self.offers) + 1}"
        self.offers[option_id] = (slot, uuid4())
        return {"available": True, "option_id": option_id, **slot.details()}

    async def book(self, option_id: str, patient_name: str, phone: str, confirmed: bool = False):
        if confirmed is not True:
            return {"booked": False, "error": "confirmation_required"}
        if option_id not in self.offers:
            return {"booked": False, "error": "check_availability_first"}
        slot, request_id = self.offers[option_id]
        return await book_appointment(
            slot.start.date().isoformat(), slot.start.strftime("%H:%M"), patient_name,
            slot.service, phone, offered=slot, request_id=request_id,
        )
