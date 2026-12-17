import re


def normalize_phone(raw: str | None) -> str:
    """
    Normalize a phone number before lookup or uniqueness checks.
    Strips formatting characters and normalizes leading Indian country code (+91 / 0)
    for 10-digit mobile numbers while keeping other international numbers consistent.
    """
    if not raw:
        return ""
    stripped = str(raw).strip()
    digits = re.sub(r"\D", "", stripped)
    if not digits:
        return stripped
    if len(digits) == 12 and digits.startswith("91"):
        return digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        return digits[1:]
    return digits
