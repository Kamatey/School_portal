import re

from app.core.config import get_settings
from app.core.errors import ValidationFailed

_NON_DIGITS = re.compile(r"[^\d+]")


def normalize_phone(raw: str) -> str:
    country = get_settings().default_country_code
    value = _NON_DIGITS.sub("", raw.strip())
    if value.startswith("+"):
        digits = value[1:]
    elif value.startswith("00"):
        digits = value[2:]
    elif value.startswith("0"):
        digits = country + value[1:]
    elif value.startswith(country):
        digits = value
    else:
        digits = country + value
    if not digits.isdigit() or not 10 <= len(digits) <= 15:
        raise ValidationFailed("Phone number is not valid")
    if digits.startswith(country) and country == "233" and len(digits) != 12:
        raise ValidationFailed("Ghana phone numbers must have 9 digits after 233")
    return "+" + digits


def looks_like_phone(raw: str) -> bool:
    return "@" not in raw and any(ch.isdigit() for ch in raw)
