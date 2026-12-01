"""Phone numbers and SMS text: pure helpers, no database."""
from __future__ import annotations

import re

# The GSM 03.38 basic set, and the extension characters that take two places.
_GSM7 = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM7_EXT = set("^{}\\[~]|€\f")


class BadNumber(ValueError):
    pass


def normalize(raw: str, default_cc: str = "") -> str:
    """A number as the phone dials it: "+" and 7-15 digits.

    "+60 12-345 6789", "0060123456789", "60123456789" (with cc 60) and "012-345 6789"
    (with cc 60) all give "+60123456789".
    """
    s = (raw or "").strip()
    if not s:
        raise BadNumber("empty number")
    if re.search(r"[^\d+\-().\s]", s):
        raise BadNumber("a phone number has only digits, spaces, dashes, brackets and a leading +")
    plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)
    if not plus:
        if digits.startswith("00"):
            digits = digits[2:]
        elif digits.startswith("0"):
            if not default_cc:
                raise BadNumber("give the number with its country code, e.g. +60123456789")
            digits = default_cc + digits[1:]
        elif default_cc and not digits.startswith(default_cc):
            raise BadNumber("give the number with its country code, e.g. +60123456789")
    if not 7 <= len(digits) <= 15 or digits.startswith("0"):
        raise BadNumber("not a valid phone number")
    return "+" + digits


def mask(phone: str) -> str:
    """+60123456789 -> +6012****789, as the gateway app's log shows it."""
    p = (phone or "").strip()
    digits = re.sub(r"\D", "", p)
    if len(digits) <= 5:
        return p
    head = "+" + digits[:4] if p.startswith("+") else digits[:3]
    hidden = len(digits) - len(head.lstrip("+")) - 3
    return head + "*" * max(hidden, 0) + digits[-3:]


def is_gsm7(text: str) -> bool:
    return all(c in _GSM7 or c in _GSM7_EXT for c in text)


def segments(text: str) -> int:
    """How many SMS the text takes: 160/153 GSM-7 characters, or 70/67 for anything else."""
    if is_gsm7(text):
        n = sum(2 if c in _GSM7_EXT else 1 for c in text)
        return 1 if n <= 160 else -(-n // 153)
    n = sum(2 if ord(c) > 0xFFFF else 1 for c in text)  # UTF-16 code units
    return 1 if n <= 70 else -(-n // 67)
