"""Cancel a visit by booking reference after explicit caller confirmation."""

import asyncio
import logging
import re

import psycopg

from ..database.appointments import BookingError, cancel
from .patient import normalize_name, normalize_phone

logger = logging.getLogger(__name__)


async def cancel_appointment(
    booking_ref: str, patient_name: str, phone: str, confirmed: bool = False,
) -> dict:
    if confirmed is not True:
        return {"cancelled": False, "error": "confirmation_required"}

    # Accept spaces and an omitted hyphen when the reference is read aloud.
    ref = "".join(booking_ref.split()).upper(
    ) if isinstance(booking_ref, str) else ""
    match = re.fullmatch(r"APT-?([0-9A-F]{10})", ref)
    if not match:
        return {"cancelled": False, "error": "invalid_booking_ref"}
    try:
        return await asyncio.to_thread(
            cancel, "APT-" +
            match[1], normalize_name(patient_name), normalize_phone(phone),
        )
    except BookingError as exc:
        return {"cancelled": False, "error": str(exc)}
    except (psycopg.Error, KeyError) as exc:
        logger.error("Cancellation failed (%s)", type(exc).__name__)
        return {"cancelled": False, "error": "cancellation_unverified"}
