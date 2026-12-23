"""Address checks that need no outside data. Serviceability comes only from the TMS pincode API; the city/pincode table
is a hint used to ask the customer to double-check, never to reject."""
from __future__ import annotations

import re

from .nlu import CITY_PIN_PREFIXES, pincode_city_mismatch

_GENERIC = (r"(?:temple|mandir|masjid|mosque|church|school|college|market|bazaar|bazar|hospital|bank|atm|shop|store|park|"
            r"bus ?stop|bus ?stand|station|petrol ?pump|water ?tank|मंदिर|मस्जिद|स्कूल|बाज़ार|बाजार|अस्पताल|दुकान|பள்ளி|கோவில்|கடை|சந்தை)")
VAGUE_LANDMARK = re.compile(rf"^\s*(?:(?:near(?:by)?|opposite|opp\.?|behind|next to|beside|the|a|one)\s+)*{_GENERIC}"
                            r"(?:\s+(?:ke paas|ke pass|के पास|அருகில்))?\s*[.!]?\s*$", re.I)


def normalize(value: str) -> str:
    """Whitespace and stray punctuation only: the customer's words are never rewritten."""
    value = re.sub(r"\s+", " ", value or "")
    value = re.sub(r"\s*,(?:\s*,)*\s*", ", ", value)
    return value.strip(" ,;.।")


def vague_landmark(landmark: str | None) -> bool:
    """A generic place with nothing to tell it apart ("near the temple")."""
    return bool(landmark) and bool(VAGUE_LANDMARK.match(landmark))


def incomplete_line(line1: str) -> bool:
    """A bare number ("4B", "12") is a house number without a street or building."""
    return not re.search(r"[^\W\d_]{3,}", line1 or "")


def city_conflict(city_on_file: str | None, address_text: str, pincode: str) -> str | None:
    """A city the pincode does not usually belong to: one named in the new address, else the one on file."""
    for name in CITY_PIN_PREFIXES:
        if re.search(rf"\b{re.escape(name)}\b", address_text or "", re.I):
            return name.title() if pincode_city_mismatch(name, pincode) else None
    return city_on_file if pincode_city_mismatch(city_on_file, pincode) else None
