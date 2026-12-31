"""Venue address resolution: known places, then OpenStreetMap Nominatim.

LLMs invent street addresses, so we do not ask one to "google" a location.
Places that an admin entered come first; everything else is looked up via Nominatim
(the same geocoding stack behind many map apps). Unique results are cached.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from typing import Dict, List, Optional

import httpx

from config import DATA_DIR, VERSION
from database import get_setting, list_sources, update_settings
from services.errors import UserError
from services.logs import shown

logger = logging.getLogger(__name__)

_CACHE_PATH = DATA_DIR / "venue_cache.json"
_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
_USER_AGENT = f"xCalBridge/{VERSION} (calendar schedule importer)"

_MAX_PLACES = 200
_NUMBERS = {"one": "1", "two": "2", "three": "3", "i": "1", "ii": "2", "iii": "3"}
# Letters that text recognition mixes up in scanned schedules count as the same
_MIXED_UP = str.maketrans("as", "og")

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


# ---------------------------------------------------------------------------
# Places whose address an admin entered
# ---------------------------------------------------------------------------

def known_places() -> Dict[str, str]:
    """Name to street address."""
    return json.loads(get_setting("known_places") or "{}")


def save_places(text: str) -> int:
    """Take one "name = address" per line. Returns how many there are."""
    places: Dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        name, _, address = (" ".join(part.split()) for part in line.partition("="))
        if not _words(name) or not address or len(line) > 500:
            raise UserError(f"Line {number} must be a name, an equals sign and an address.", "places")
        places[name] = address
    if len(places) > _MAX_PLACES:
        raise UserError(f"Enter at most {_MAX_PLACES} places.", "places")
    update_settings({"known_places": json.dumps(places)})
    return len(places)


def _words(text: str) -> List[str]:
    """For comparing names: "Phase II" and "phase-2" are the same."""
    found = re.findall(r"[^\W\d_]+|\d+", text.casefold())
    return [_NUMBERS.get(word, word).translate(_MIXED_UP) for word in found]


def _same_word(one: str, other: str) -> bool:
    """A scan may also add or lose one letter of a longer word."""
    short, long = sorted((one, other), key=len)
    return one == other or (short.isalpha() and len(short) >= 4 and len(long) == len(short) + 1
                            and any(long[:i] + long[i + 1:] == short for i in range(len(long))))


def _joined(words: List[str]) -> str:
    return "".join(word if word.isalpha() else f"#{word}#" for word in words)


def _mentions(location: List[str], name: List[str]) -> bool:
    size = len(name)
    for start in range(len(location)):
        part = location[start:start + size]
        if len(part) == size and all(map(_same_word, part, name)):
            return True
        # Spaces may be missing or extra
        if any(_joined(location[start:start + n]) == _joined(name) for n in (size - 1, size + 1) if n):
            return True
    return False


def match_known_venue(location: str, places: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The address an admin entered for this place. The longest name wins, as it says the most."""
    places = known_places() if places is None else places
    words = _words(location or "")
    found = [name for name in places if _mentions(words, _words(name))]
    return places[max(found, key=len)] if found else None


def learn_places() -> None:
    """Once, on an upgrade: keep the addresses that an earlier version knew by itself.

    It put the address in the event and the name of the place on the last line of the description.
    An address from OpenStreetMap is in the cache, so it is not lost and does not belong here.
    """
    from services.enrich import events_from_json

    if get_setting("known_places") is not None:
        return
    cache = _load_cache()
    seen: Dict[str, Counter[str]] = {}
    for source in list_sources():
        try:
            events = [] if source.events_edited else events_from_json(source.events_json or "[]")
        except ValueError:
            continue
        for event in events:
            raw = (event.description or "").strip().split("\n")[-1].strip()
            address = event.location or ""
            name = _place_name(raw)
            if (re.match(r"\d+\s+\S", address) and re.search(r"[^\W\d_]", name) and len(name) <= 80
                    and raw.lower() not in cache and raw != address):
                seen.setdefault(name, Counter())[address] += 1
    places = {name: addresses.most_common(1)[0][0] for name, addresses in list(seen.items())[:_MAX_PLACES]}
    update_settings({"known_places": json.dumps(places)})
    if places:
        logger.info("Kept the addresses of %d known places. They are in Settings, under Calendars.", len(places))


def _place_name(location: str) -> str:
    """Without the number and size of the field."""
    from services.enrich import FIELD_PART

    parts = [part for part in re.split(r"\s*[-–—|/,]\s*", location) if not FIELD_PART.match(part)]
    return _clean_query(" ".join(parts)).replace("=", " ")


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
        logger.info("Address lookup failed for %r: %s", query, exc, extra=shown("An address lookup failed"))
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
    location: str, cache: Optional[Dict[str, str]] = None, online: bool = True,
    places: Optional[Dict[str, str]] = None,
) -> str:
    """Return a street address when possible, otherwise the original location."""
    raw = (location or "").strip()
    if not raw:
        return raw

    known = match_known_venue(raw, places)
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
    cache, places = _load_cache(), known_places()
    resolved: Dict[str, str] = {}
    before = dict(cache)
    online = True
    for loc in locations:
        try:
            resolved[loc] = resolve_location(loc, cache=cache, online=online, places=places)
        except LookupUnavailable as exc:
            logger.warning("OpenStreetMap address lookup is unavailable: %s", exc)
            online = False
            resolved[loc] = loc
    if cache != before:
        _save_cache(cache)
    return resolved
