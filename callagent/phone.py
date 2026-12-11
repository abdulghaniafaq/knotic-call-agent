"""Phone number cleanup. Indian numbers become +91XXXXXXXXXX."""
from __future__ import annotations

import re

_EXT = re.compile(r"\s*(?:ext\.?|extn\.?|x|#)\s*\d+\s*$", re.IGNORECASE)
_SPLIT = re.compile(r"[,;/|]| or ", re.IGNORECASE)


class PhoneError(ValueError):
    pass


def _normalise_one(raw: str, allowed_cc: list[str]) -> str:
    s = _EXT.sub("", raw.strip())
    if not s:
        raise PhoneError("empty")
    if re.search(r"[A-Za-z]", s):
        raise PhoneError("contains letters")
    plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)
    if not digits:
        raise PhoneError("no digits")

    if digits.startswith("00"):
        digits, plus = digits[2:], True

    # Indian formats
    national = None
    if plus and digits.startswith("91"):
        national = digits[2:]
    elif not plus and len(digits) == 12 and digits.startswith("91"):
        national = digits[2:]
    elif not plus and len(digits) == 11 and digits.startswith("0"):
        national = digits[1:]
    elif not plus and len(digits) == 10:
        national = digits
    if national is not None:
        if national.startswith("0") and len(national) == 11:
            national = national[1:]          # +91 0xxxxxxxxxx
        if len(national) != 10:
            raise PhoneError("Indian numbers need 10 digits after +91")
        if national[0] in "01":
            raise PhoneError("not a dialable Indian number (toll-free or service number)")
        if "91" not in allowed_cc:
            raise PhoneError("country +91 not allowed")
        return "+91" + national

    if not plus:
        raise PhoneError("unrecognised format; add the country code with +")
    # Other countries: E.164 basic check, then allowed list
    if not 8 <= len(digits) <= 15:
        raise PhoneError("wrong length for an international number")
    if not any(digits.startswith(cc) for cc in allowed_cc):
        raise PhoneError(f"country code not allowed (allowed: {', '.join('+' + c for c in allowed_cc)})")
    return "+" + digits


def normalise(raw: str | None, allowed_cc: list[str] | None = None) -> str:
    """Return the first valid number in the field, or raise PhoneError with the first reason."""
    allowed_cc = allowed_cc or ["91"]
    if raw is None or not str(raw).strip():
        raise PhoneError("empty")
    parts = [p for p in _SPLIT.split(str(raw)) if p.strip()]
    first_error = None
    for part in parts:
        try:
            return _normalise_one(part, allowed_cc)
        except PhoneError as e:
            first_error = first_error or e
    raise first_error or PhoneError("empty")
