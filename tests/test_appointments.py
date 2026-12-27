import asyncio
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import psycopg

from voice_ai.database.appointments import CLINIC_TZ, KNOWLEDGE_PATH
from voice_ai.tools.book_appointment import AppointmentTools, book_appointment
from voice_ai.tools.cancel_appointment import cancel_appointment


class BookingInputs(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_requires_confirmation_and_valid_details(self):
        ref = "APT-012345ABCD"
        with patch("voice_ai.database.appointments.get_connection") as connect:
            for args, error in (
                ((ref, "Test", "9000000001"), "confirmation_required"),
                ((ref, "Test", "9000000001", "true"), "confirmation_required"),
                (("APT-123", "Test", "9000000001", True), "invalid_booking_ref"),
                ((ref, " ", "9000000001", True), "missing_patient_name"),
                ((ref, "Test", "123", True), "invalid_phone"),
            ):
                with self.subTest(error=error):
                    result = await cancel_appointment(*args)
                    self.assertEqual(result, {"cancelled": False, "error": error})
            connect.assert_not_called()

    async def test_cancellation_database_error_does_not_claim_success(self):
        with (
            patch("voice_ai.database.appointments.get_connection",
                  side_effect=psycopg.OperationalError("private details")),
            self.assertLogs("voice_ai.tools.cancel_appointment") as logs,
        ):
            result = await cancel_appointment("APT-012345ABCD", "Test", "9000000001", True)
        self.assertEqual(result, {"cancelled": False, "error": "cancellation_unverified"})
        self.assertNotIn("private details", str(logs.output))

    async def test_invalid_requests_never_open_a_connection(self):
        with patch("voice_ai.database.appointments.get_connection") as connect:
            for date, phone, error in (
                ("2030-02-30", "9000000001", "invalid_date_or_time"),
                ("2030-01-01", "123", "invalid_phone"),
            ):
                result = await book_appointment(date, "10:00", "Test", "Root Canal", phone)
                self.assertEqual(result, {"booked": False, "error": error})
            result = await AppointmentTools().book("slot_1", "Test", "9000000001", True)
            self.assertEqual(result["error"], "check_availability_first")
            connect.assert_not_called()


@unittest.skipUnless(os.getenv("VOICE_AI_TEST_DSN"), "Set VOICE_AI_TEST_DSN for PostgreSQL tests")
class BookingDatabase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Each test gets a new schema in a dedicated PostgreSQL test database.
        schema = "test_" + uuid4().hex
        dsn = os.environ["VOICE_AI_TEST_DSN"]
        self.db = self.enterContext(psycopg.connect(dsn, autocommit=True))
        self.db.execute(f"CREATE SCHEMA {schema}")
        self.addCleanup(self.db.execute, f"DROP SCHEMA {schema} CASCADE")
        options = f"-c search_path={schema},public"
        self.db.execute(f"SET search_path TO {schema}, public")
        folder = KNOWLEDGE_PATH.parents[1] / "database"
        for file in ("appointment-schema.sql", "appointment-seed.sql"):
            self.db.execute((folder / file).read_text(encoding="utf-8"))
        self.enterContext(patch(
            "voice_ai.database.appointments.get_connection",
            side_effect=lambda: psycopg.connect(dsn, options=options),
        ))
        today = datetime.now(CLINIC_TZ).date()
        self.monday = today + timedelta(days=8 - today.isoweekday())
        self.tools = AppointmentTools()

    async def test_cancellation_matches_patient_and_releases_slot_once(self):
        day = (self.monday + timedelta(days=7)).isoformat()
        args = (day, "11:00", "Test One", "Root Canal", "9000000001")
        ref = (await book_appointment(*args))["booking_ref"]
        for name, phone in (("Test Two", "9000000001"), ("Test One", "9000000002")):
            result = await cancel_appointment(ref, name, phone, True)
            self.assertEqual(result, {"cancelled": False, "error": "appointment_not_found"})
        self.assertEqual((await book_appointment(*args))["error"], "slot_unavailable")

        async def retry():
            return await cancel_appointment(
                ref.lower().replace("-", " "), " test  ONE ", "+91 90000 00001", True,
            )

        expected = {"cancelled": True, "booking_ref": ref}
        self.assertEqual(await asyncio.gather(retry(), retry()), [expected, expected])
        self.assertTrue((await book_appointment(*args))["booked"])
        self.assertEqual(await retry(), expected)
        rows = self.db.execute("SELECT status FROM appointments ORDER BY id").fetchall()
        self.assertEqual(rows, [("cancelled",), ("confirmed",)])

    async def test_cancellation_status_and_notice_cutoff(self):
        day = self.monday + timedelta(days=7)
        start = datetime.combine(day, datetime.min.time(), CLINIC_TZ) + timedelta(hours=11)
        visit = await book_appointment(day.isoformat(), "11:00", "Test", "Root Canal", "9000000001")
        args = (visit["booking_ref"], "Test", "9000000001", True)
        with patch("voice_ai.database.appointments.datetime") as clock:
            for status, hours, error in (
                ("no_show", 48, "appointment_not_cancellable"),
                ("completed", 48, "appointment_not_cancellable"),
                ("confirmed", -1, "appointment_not_cancellable"),
                ("confirmed", 23, "late_cancellation_needs_staff"),
            ):
                self.db.execute("UPDATE appointments SET status = %s", (status,))
                clock.now.return_value = start - timedelta(hours=hours)
                self.assertEqual(await cancel_appointment(*args), {"cancelled": False, "error": error})
                self.assertEqual(self.db.execute("SELECT status FROM appointments").fetchone(), (status,))
            clock.now.return_value = start - timedelta(hours=24)
            self.assertTrue((await cancel_appointment(*args))["cancelled"])

    async def test_shift_blocks_duration_and_clinic_hours(self):
        for days, start, service, error in (
            (-14, "10:00", "Root Canal", "past_time"),
            (0, "09:30", "Root Canal", "slot_unavailable"),  # leave starts at 10
            (0, "14:30", "Root Canal", "slot_unavailable"),  # shift ends at 15
            (2, "14:00", "Teeth Cleaning", "slot_unavailable"),  # clinic meeting
            (1, "19:00", "Dental Implants", "outside_clinic_hours"),
            (6, "11:00", "Teeth Cleaning", "outside_clinic_hours"),
            (1, "10:00", "Unknown", "unknown_service"),
        ):
            with self.subTest(start=start, service=service):
                day = (self.monday + timedelta(days=days)).isoformat()
                result = await self.tools.check_availability(day, start, service)
                self.assertEqual(result, {"available": False, "error": error})

    async def test_confirm_retry_shared_phone_and_back_to_back(self):
        day = self.monday.isoformat()
        offer = await self.tools.check_availability(day, "11:00", "root canal")
        self.assertEqual(offer["end_time"], "12:00")
        self.assertEqual(offer["dentist"], "Dr. Aisha Khan")
        args = (offer["option_id"], "Test One", "90000 00001")
        self.assertFalse((await self.tools.book(*args))["booked"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM patients").fetchone(), (0,))
        first = await self.tools.book(*args, confirmed=True)
        self.assertTrue(first["booked"])
        self.assertEqual(first, await self.tools.book(*args, confirmed=True))
        for start, name in (("12:00", "test one"), ("13:00", "Test Two")):
            result = await book_appointment(day, start, name, "Root Canal", "+919000000001")
            self.assertTrue(result["booked"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM patients").fetchone(), (2,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM appointments").fetchone(), (3,))

    async def test_offer_is_rechecked_and_never_silently_switches_dentists(self):
        offer = await self.tools.check_availability(self.monday.isoformat(), "14:00", "Teeth Cleaning")
        self.db.execute("UPDATE dentists SET active = false WHERE full_name = %s", (offer["dentist"],))
        result = await self.tools.book(offer["option_id"], "Test", "9000000001", True)
        self.assertEqual(result["error"], "slot_unavailable")
        self.assertEqual(self.db.execute("SELECT count(*) FROM patients").fetchone(), (0,))

    async def test_direct_booking_retries_must_match(self):
        request_id = uuid4()
        args = (self.monday.isoformat(), "18:30", "Test", "Dental Implants")
        result = await book_appointment(*args, "9000000001", request_id=request_id)
        self.assertEqual(result["end_time"], "20:00")
        self.assertEqual(result, await book_appointment(*args, "9000000001", request_id=request_id))
        conflict = await book_appointment(*args, "9000000002", request_id=request_id)
        self.assertEqual(conflict, {"booked": False, "error": "request_conflict"})
        self.assertEqual(self.db.execute("SELECT count(*) FROM appointments").fetchone(), (1,))

    async def test_concurrent_callers_and_patient_overlap(self):
        day = self.monday.isoformat()
        offers = [await self.tools.check_availability(day, "14:00", "Root Canal") for _ in range(2)]
        results = await asyncio.gather(*(
            self.tools.book(offer["option_id"], "Test", f"900000000{i}", True)
            for i, offer in enumerate(offers)
        ))
        self.assertEqual(sum(r["booked"] for r in results), 1)
        winner = next(i for i, r in enumerate(results) if r["booked"])
        self.assertEqual(results[1 - winner]["error"], "slot_unavailable")
        overlap = await book_appointment(day, "14:30", "Test", "Dental Implants", f"900000000{winner}")
        self.assertEqual(overlap["error"], "patient_conflict")
        self.assertEqual(self.db.execute("SELECT count(*) FROM patients").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM appointments").fetchone(), (1,))
