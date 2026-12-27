"""Shared patient input validation for appointment tools."""

import re

from ..database.appointments import BookingError


def normalize_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise BookingError("missing_patient_name")
    return " ".join(name.split())


def normalize_phone(phone: str) -> str:
    number = re.sub(r"[\s().-]", "", phone) if isinstance(phone, str) else ""
    if re.fullmatch(r"[0-9]{10}", number):
        number = "+91" + number
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", number) or (
        number.startswith("+91") and len(number) != 13
    ):
        raise BookingError("invalid_phone")
    return number
