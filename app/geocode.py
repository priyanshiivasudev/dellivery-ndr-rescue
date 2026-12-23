"""Optional outside check that a new address and its pincode agree. It can only cause a "please double-check" line:
it never rejects an address, never decides serviceability (that is the TMS), and says nothing when the lookup fails.

GEOCODER=off (default)
GEOCODER=indiapost   sends ONLY the pincode to api.postalpincode.in and compares its district/state with the city
GEOCODER=nominatim   sends the customer's ADDRESS to OpenStreetMap's public geocoder: personal data leaves the service.
                     Its usage policy allows one request a second and no heavy use.
"""

from __future__ import annotations

import logging
import threading
import time

import httpx

from .config import Settings

log = logging.getLogger("geocode")
AGENT = {"User-Agent": "ndr-rescue-address-check"}
ALIASES = [{"bengaluru", "bangalore"}, {"mumbai", "bombay"}, {"delhi", "new delhi"}, {"kolkata", "calcutta"}, {"chennai", "madras"}, {"gurugram", "gurgaon"}]


class Geocoder:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None, sleep=time.sleep):
        self.mode = settings.geocoder
        self.http = httpx.Client(transport=transport, timeout=3, headers=AGENT)
        self._cache: dict[str, list] = {}
        self._lock, self._last, self._sleep = threading.Lock(), 0.0, sleep

    def doubt(self, city: str | None, line1: str, landmark: str | None, pincode: str) -> str | None:
        """The city to ask the customer about, or None (agrees, unknown, or switched off)."""
        if self.mode == "off" or not city:
            return None
        try:
            if self.mode == "indiapost":
                return self._by_pincode(city, pincode)
            return self._by_address(city, line1, landmark, pincode)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
            log.warning("geocoder unavailable: %s", type(e).__name__)  # the exception text could quote the address
            return None

    def _by_pincode(self, city: str, pincode: str) -> str | None:
        if pincode not in self._cache:
            r = self.http.get(f"https://api.postalpincode.in/pincode/{pincode}")
            r.raise_for_status()
            found = r.json()[0]
            self._cache[pincode] = found.get("PostOffice") or [] if found.get("Status") == "Success" else []
        offices = self._cache[pincode]
        if not offices:
            return None
        places = " | ".join(str(o.get(k) or "") for o in offices for k in ("Name", "Block", "District", "Division", "Region", "State")).lower()
        name = city.strip().lower()
        names = next((group for group in ALIASES if name in group), {name})
        return None if any(n in places for n in names) else city

    def _by_address(self, city: str, line1: str, landmark: str | None, pincode: str) -> str | None:
        with self._lock:
            wait = 1.0 - (time.monotonic() - self._last)
            if wait > 0:
                self._sleep(wait)
            self._last = time.monotonic()
        query = ", ".join(p for p in (line1, landmark, city, pincode, "India") if p)
        r = self.http.get("https://nominatim.openstreetmap.org/search", params={"q": query, "format": "jsonv2", "addressdetails": 1, "limit": 1, "countrycodes": "in"})
        r.raise_for_status()
        rows = r.json()
        found = rows[0]["address"].get("postcode") if rows else None
        return city if found and found.replace(" ", "")[:3] != pincode[:3] else None
