"""Venue address resolution: known aliases, then OpenStreetMap Nominatim.

LLMs invent street addresses, so we do not ask one to "google" a location.
Known parks are mapped first; everything else is looked up via Nominatim
(the same geocoding stack behind many map apps). Unique results are cached.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Dict, List, Optional, Tuple

import httpx

from config import DATA_DIR, VERSION
from database import get_setting

logger = logging.getLogger(__name__)

_CACHE_PATH = DATA_DIR / "venue_cache.json"
_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
_USER_AGENT = f"xCalBridge/{VERSION} (calendar schedule importer)"

# (compiled later) more-specific aliases first
_VENUE_ALIASES: List[Tuple[str, str, str]] = [
    # name, regex, street address
    (
        "High Pointe Church",
        r"high\s*pointe\s*church",
        "3464 N Central Expy, McKinney, TX 75071",
    ),
    (
        "Al Ruschhaupt Phase Two",
        r"ruschhaupt.*phase\s*(?:2|two|ii)\b",
        "2701 N Brook Dr, McKinney, TX 75070",
    ),
    (
        "Al Ruschhaupt Phase One",
        r"ruschhaupt.*phase\s*(?:1|one|i)\b",
        "1986 Park View Ave, McKinney, TX 75072",
    ),
    (
        "Al Ruschhaupt Phase One",
        r"\bal\s*ruschhaupt\b",
        "1986 Park View Ave, McKinney, TX 75072",
    ),
]

_COMPILED_ALIASES = [
    (name, re.compile(pat, re.IGNORECASE), addr)
    for name, pat, addr in _VENUE_ALIASES
]

# Already a street address — don't geocode
_LOOKS_LIKE_ADDRESS = re.compile(
    r"\b\d{1,6}\s+\S+.+\b(?:ave|avenue|st|street|rd|road|dr|drive|blvd|"
    r"boulevard|ln|lane|ct|court|way|pkwy|parkway|cir|circle|trl|trail|"
    r"hwy|highway|pl|place)\b",
    re.IGNORECASE,
)


def _load_cache() -> Dict[str, str]:
    if not _CACHE_PATH.exists():
        return {}
    try:
        return json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(cache: Dict[str, str]) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _CACHE_PATH.write_text(json.dumps(cache, indent=2), encoding="utf-8")
    except Exception:
        logger.debug("Could not write venue cache", exc_info=True)


def match_known_venue(location: str) -> Optional[str]:
    """Return a hardcoded street address if the location matches a known park."""
    if not location:
        return None
    for _name, pattern, address in _COMPILED_ALIASES:
        if pattern.search(location):
            return address
    return None


def _format_nominatim_address(hit: dict) -> str:
    """Build a short street address from Nominatim address details."""
    addr = hit.get("address") or {}
    line_parts = [
        " ".join(p for p in [addr.get("house_number"), addr.get("road")] if p),
        addr.get("city") or addr.get("town") or addr.get("village") or addr.get("hamlet"),
        addr.get("state"),
        addr.get("postcode"),
    ]
    formatted = ", ".join(p for p in line_parts if p)
    if formatted and addr.get("road"):
        return formatted
    display = (hit.get("display_name") or "").strip()
    return display


class LookupUnavailable(Exception):
    """OpenStreetMap did not answer, so asking about the next place is pointless."""


def _nominatim_search(query: str) -> Optional[str]:
    try:
        with httpx.Client(timeout=12.0, headers={"User-Agent": _USER_AGENT}) as client:
            resp = client.get(
                _NOMINATIM_URL,
                params={
                    "q": query,
                    "format": "json",
                    "limit": 1,
                    "addressdetails": 1,
                },
            )
            if resp.status_code in (403, 429) or resp.status_code >= 500:
                raise LookupUnavailable(f"it answered with error {resp.status_code}")
            resp.raise_for_status()
            hits = resp.json()
    except httpx.TransportError as exc:
        raise LookupUnavailable(str(exc)) from exc
    except LookupUnavailable:
        raise
    except Exception as exc:
        logger.info("Address lookup failed for %r: %s", query, exc)
        return None

    if not hits:
        return None
    return _format_nominatim_address(hits[0]) or None


def _clean_query(location: str) -> str:
    """Strip field codes and field sizes so geocoding sees the park name."""
    s = location
    s = re.sub(r"\b(?:field|fld)\s*#?\s*[A-Z]?\d+[A-Z]?\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\b\d+\s*[x×]\s*\d+\b", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*[-–—|,]+\s*", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def resolve_location(
    location: str, cache: Optional[Dict[str, str]] = None, online: bool = True
) -> str:
    """Return a street address when possible, otherwise the original location."""
    raw = (location or "").strip()
    if not raw:
        return raw

    known = match_known_venue(raw)
    if known:
        return known

    if _LOOKS_LIKE_ADDRESS.search(raw):
        return raw

    store = cache if cache is not None else _load_cache()
    key = raw.lower()
    if key in store:
        return store[key]

    query = _clean_query(raw)
    if query and online and get_setting("address_lookup") != "0":
        found = _nominatim_search(query)
        if found:
            store[key] = found
            if cache is None:
                _save_cache(store)
            return found

    return raw


def resolve_locations(locations: List[str]) -> Dict[str, str]:
    """Resolve a batch of location strings, sharing one cache write."""
    cache = _load_cache()
    resolved: Dict[str, str] = {}
    before = dict(cache)
    online = True
    for loc in locations:
        try:
            resolved[loc] = resolve_location(loc, cache=cache, online=online)
        except LookupUnavailable as exc:
            logger.warning("OpenStreetMap address lookup is unavailable: %s", exc)
            online = False
            resolved[loc] = loc
    if cache != before:
        _save_cache(cache)
    return resolved
