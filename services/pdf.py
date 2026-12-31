"""PDF schedule extraction.

Tries selectable text and tables first (generic sports PDFs). Image-only
exports such as i9 Sports (EvoPdf) fall back to Tesseract OCR, then a
row parser that understands Date / Game Time / Field / Opponent / Home-Away.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pandas as pd

from config import MAX_IMAGE_PIXELS, MAX_PDF_PAGES, MAX_PDF_PICTURES, MAX_READ_SECONDS
from services.errors import UserError
from services.reader import TOO_SLOW

_PAGE_TOO_LARGE = "A page in this PDF is too large to read. Scan it at 300 dots per inch."
_OCR_PIXELS = 16_000_000

logger = logging.getLogger(__name__)

_DATE_LINE = re.compile(
    r"^(?P<date>\d{1,2}/\d{1,2}/\d{2,4})(?:\s+(?P<rest>.*))?$"
)
_TIME = re.compile(r"\b\d{1,2}:\d{2}\s*[AP]M\b", re.IGNORECASE)
_FIELD = re.compile(r"\bField\s*#?\s*(\d+[A-Z]?)\b", re.IGNORECASE)
_HOME_AWAY = re.compile(r"\b(Home|Away)\b", re.IGNORECASE)
_TEAM_CODE = re.compile(r"\b([A-Z]{2})\s+S(\d{2,3})\b")
_JERSEY = re.compile(
    r"\b(Blue|Red|White|Black|Green|Yellow|Orange|Gray|Grey|Navy|Gold|Purple)\b",
    re.IGNORECASE,
)
_NO_GAME = re.compile(r"\bno\s*game\b", re.IGNORECASE)
_TBD = re.compile(r"^tbd$", re.IGNORECASE)
_MY_TEAM = re.compile(r"\bTeam:\s*([A-Z]{2}\s+S\d{2,3})\b", re.IGNORECASE)
_SKIP_LOCATION = re.compile(
    r"^(NA|TBD|N/A|None|-)$",
    re.IGNORECASE,
)
_VENUE_HINT = re.compile(
    r"\b((?:[A-Z][A-Za-z']+\s+){0,2}(?:Church|Park|School|Complex|Center|"
    r"Stadium|Gym|Fieldhouse|Academy|YMCA))\b"
)


def _normalize_ocr(text: str) -> str:
    """Fix common OCR mistakes in sports schedule PDFs."""
    text = text.replace("\u2019", "'")
    text = re.sub(r"\bSO\s*\$", "SO S", text)
    text = re.sub(r"\bT[ae]D\b", "TBD", text, flags=re.IGNORECASE)
    text = re.sub(r"\bTED\b", "TBD", text)
    text = re.sub(r"Hisht\s*Painte", "High Pointe", text, flags=re.IGNORECASE)
    text = re.sub(r"High\s*Painte", "High Pointe", text, flags=re.IGNORECASE)
    text = re.sub(r"(\d{1,2}:\d{2})\s*(AM|PM)", r"\1 \2", text, flags=re.IGNORECASE)
    text = re.sub(r"(\d{1,2}:\d{2})(AM|PM)", r"\1 \2", text, flags=re.IGNORECASE)
    return text


def _check_pixels(width: int, height: int) -> None:
    if width * height > MAX_IMAGE_PIXELS:
        raise UserError(_PAGE_TOO_LARGE)


def _ocr_image(image: Any, deadline: float) -> str:
    try:
        import pytesseract
        from PIL import Image, ImageEnhance, ImageOps
    except ImportError as exc:
        raise RuntimeError(
            "This PDF has no selectable text. Install pytesseract and Pillow "
            "to read scanned/image PDFs."
        ) from exc

    if not isinstance(image, Image.Image):
        image = Image.open(io.BytesIO(image))
    pixels = image.width * image.height
    _check_pixels(image.width, image.height)
    # Small scans read better at twice the size. Large ones only use more memory, so they shrink.
    scale = min(2, (_OCR_PIXELS / pixels) ** .5)
    gray = ImageOps.grayscale(image)
    image.close()
    gray = gray.resize((max(1, int(gray.width * scale)), max(1, int(gray.height * scale))), Image.Resampling.LANCZOS)
    gray = ImageEnhance.Contrast(gray).enhance(2.0)
    left = deadline - time.monotonic()
    if left <= 0:
        raise UserError(TOO_SLOW)
    try:
        return pytesseract.image_to_string(gray, config="--psm 6", timeout=left)
    except pytesseract.TesseractNotFoundError as exc:
        raise RuntimeError(
            "This PDF has no selectable text. Install Tesseract OCR "
            "(tesseract-ocr) to read scanned/image PDFs."
        ) from exc
    except pytesseract.TesseractError:
        raise
    except RuntimeError as exc:
        raise UserError(TOO_SLOW) from exc


def _extract_native(data: bytes) -> Tuple[str, List[List[List[Optional[str]]]]]:
    """Return (text, tables) from selectable PDF content."""
    import pdfplumber

    texts: List[str] = []
    tables: List[List[List[Optional[str]]]] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        if len(pdf.pages) > MAX_PDF_PAGES:
            raise UserError(f"This PDF has too many pages. The limit is {MAX_PDF_PAGES}.")
        for page in pdf.pages:
            extracted = page.extract_text() or ""
            if extracted.strip():
                texts.append(extracted)
            for table in page.extract_tables() or []:
                if table:
                    tables.append(table)
    return "\n".join(texts), tables


def _pictures(data: bytes) -> Iterator[bytes]:
    """Each picture once, however often the pages show it."""
    from PIL import Image
    from pypdf import PdfReader
    from pypdf.generic import StreamObject

    # The file may lie about the size. Pillow refuses twice this many before it unpacks a picture.
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS // 2

    seen = set()
    for page in PdfReader(io.BytesIO(data)).pages:
        for image in page.images:
            stored = image.indirect_reference.get_object() if image.indirect_reference else None
            width = height = 0
            if isinstance(stored, StreamObject):  # before anything is unpacked
                width, height = int(stored.get("/Width", 0)), int(stored.get("/Height", 0))
                _check_pixels(width, height)
            packed = stored._data if isinstance(stored, StreamObject) else image.data or b""
            picture = (width, height, hashlib.sha256(packed).digest())
            if picture in seen:
                continue
            seen.add(picture)
            if len(seen) > MAX_PDF_PICTURES:
                raise UserError(f"This PDF has too many pictures. The limit is {MAX_PDF_PICTURES}.")
            yield image.data or b""


def _extract_ocr(data: bytes, deadline: float) -> str:
    from PIL import Image
    from pypdf.errors import LimitReachedError

    try:
        return "\n".join(_ocr_image(picture, deadline) for picture in _pictures(data))
    except (LimitReachedError, Image.DecompressionBombError):
        raise UserError(_PAGE_TOO_LARGE) from None


def extract_pdf_text(data: bytes) -> Tuple[str, List[List[List[Optional[str]]]]]:
    """Get text and tables from a PDF, OCRing when the file is image-only."""
    # A little before the whole process is stopped, so that Tesseract is stopped in an orderly way
    deadline = time.monotonic() + MAX_READ_SECONDS - 10
    text, tables = _extract_native(data)
    if len(text.strip()) >= 40 or tables:
        return text, tables
    logger.info("PDF has little selectable text — falling back to OCR")
    ocr = _extract_ocr(data, deadline)
    return ocr, tables


def _looks_like_header(cells: List[str]) -> bool:
    joined = " ".join(cells).lower()
    return bool(re.search(r"\bdate\b", joined) and (
        re.search(r"\btime\b", joined)
        or re.search(r"\bgame\b", joined)
        or re.search(r"\bopponent\b", joined)
        or re.search(r"\blocation\b", joined)
        or re.search(r"\bfield\b", joined)
    ))


def _table_to_dataframe(table: List[List[Optional[str]]]) -> Optional[pd.DataFrame]:
    if not table or len(table) < 2:
        return None
    header_idx = 0
    for i, row in enumerate(table[:4]):
        cells = [str(c).strip() if c else "" for c in row]
        if _looks_like_header(cells):
            header_idx = i
            break
    headers = [
        str(c).strip() if c else f"col_{i}"
        for i, c in enumerate(table[header_idx])
    ]
    # Deduplicate empty/duplicate headers
    seen: Dict[str, int] = {}
    clean_headers = []
    for h in headers:
        key = h or "col"
        n = seen.get(key, 0)
        seen[key] = n + 1
        clean_headers.append(key if n == 0 else f"{key}_{n}")
    rows = []
    for raw in table[header_idx + 1:]:
        cells = [(c or "").strip() if c is not None else "" for c in raw]
        if not any(cells):
            continue
        if len(cells) < len(clean_headers):
            cells += [""] * (len(clean_headers) - len(cells))
        rows.append(cells[: len(clean_headers)])
    if not rows:
        return None
    return pd.DataFrame(rows, columns=clean_headers)


def _rename_schedule_columns(df: pd.DataFrame) -> pd.DataFrame:
    mapping = {}
    for col in df.columns:
        key = re.sub(r"[\s/_]+", " ", str(col).strip().lower())
        key = key.replace("gametime", "game time").replace("gameinfo", "game info")
        if key in ("game time", "start time", "kickoff"):
            mapping[col] = "Time"
        elif key in ("driving directions", "location", "venue", "site"):
            mapping[col] = "Location"
        elif key in ("game info", "notes", "info"):
            mapping[col] = "Game Info"
        elif key in ("home/away", "home away"):
            mapping[col] = "Home/Away"
        elif key in ("jersey color", "jersey"):
            mapping[col] = "Jersey"
        elif key in ("arrive/practice", "arrive", "practice"):
            mapping[col] = "Arrive"
        elif key == "opponent":
            mapping[col] = "Opponent"
        elif key == "field":
            mapping[col] = "Field"
        elif key == "date":
            mapping[col] = "Date"
    if mapping:
        df = df.rename(columns=mapping)
    return df


def _combine_location_field(df: pd.DataFrame) -> pd.DataFrame:
    if "Location" not in df.columns:
        df["Location"] = ""
    if "Field" in df.columns:
        combined = []
        for _, row in df.iterrows():
            loc = str(row.get("Location") or "").strip()
            field = str(row.get("Field") or "").strip()
            if field and not _SKIP_LOCATION.match(field) and not _TBD.match(field):
                if not re.search(r"\bfield\b", field, re.IGNORECASE):
                    field = f"Field {field}"
                loc = f"{loc} {field}".strip()
            combined.append(loc)
        df["Location"] = combined
    return df


def _apply_home_away_teams(df: pd.DataFrame, my_team: Optional[str]) -> pd.DataFrame:
    if "Opponent" not in df.columns:
        return df
    if my_team and "Home/Away" in df.columns:
        homes, aways = [], []
        for _, row in df.iterrows():
            opponent = str(row.get("Opponent") or "").strip() or "TBD"
            if _TBD.match(opponent):
                opponent = "TBD"
            side = str(row.get("Home/Away") or "").strip().lower()
            if side == "away":
                homes.append(opponent)
                aways.append(my_team)
            else:
                homes.append(my_team)
                aways.append(opponent)
        df["Home Team"] = homes
        df["Away Team"] = aways
        return df

    events = []
    for _, row in df.iterrows():
        opponent = str(row.get("Opponent") or "").strip() or "TBD"
        side = str(row.get("Home/Away") or "").strip().lower()
        if side == "away":
            events.append(f"@ {opponent}")
        elif side == "home":
            events.append(f"vs {opponent}")
        else:
            events.append(opponent if opponent != "TBD" else "Game")
    df["Event"] = events
    return df


def _build_descriptions(df: pd.DataFrame) -> pd.DataFrame:
    parts_cols = [c for c in ("Arrive", "Jersey", "Game Info") if c in df.columns]
    if not parts_cols:
        return df
    descriptions = []
    for _, row in df.iterrows():
        bits = []
        arrive = str(row.get("Arrive") or "").strip()
        if arrive and not _TBD.match(arrive) and not _SKIP_LOCATION.match(arrive):
            bits.append(f"Arrive {arrive}")
        jersey = str(row.get("Jersey") or "").strip()
        if jersey and not _TBD.match(jersey):
            bits.append(f"Wear {jersey}")
        info = str(row.get("Game Info") or "").strip()
        if info and not _TBD.match(info) and not _SKIP_LOCATION.match(info):
            bits.append(info)
        descriptions.append(". ".join(bits) if bits else "")
    df["Description"] = descriptions
    return df


def parse_schedule_text(text: str) -> pd.DataFrame:
    """Turn OCR/plain schedule text into a DataFrame the Excel pipeline understands."""
    text = _normalize_ocr(text)
    my_team = None
    m_team = _MY_TEAM.search(text)
    if m_team:
        my_team = re.sub(r"\s+", " ", m_team.group(1)).upper()
        my_team = re.sub(r"([A-Z]{2})\s*S", r"\1 S", my_team)

    rows: List[Dict[str, str]] = []
    for raw_line in text.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line or line.lower().startswith("note:"):
            continue
        if re.search(r"weather hotline|program location|^team:", line, re.IGNORECASE):
            continue

        match = _DATE_LINE.match(line)
        if not match:
            if re.search(r"\bdate\b.*\b(field|opponent|time)\b", line, re.IGNORECASE):
                continue
            # Wrapped cell (e.g. "Photo Day") — attach to previous game
            if rows and line and not line.startswith("|"):
                prev = rows[-1].get("Game Info", "")
                rows[-1]["Game Info"] = f"{prev} {line}".strip()
            continue

        rest = (match.group("rest") or "").strip()
        if _NO_GAME.search(rest) or _NO_GAME.search(line):
            continue

        parsed = _parse_game_rest(rest, my_team)
        parsed["Date"] = match.group("date")
        rows.append(parsed)

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    df = _combine_location_field(df)
    df = _apply_home_away_teams(df, my_team)
    df = _build_descriptions(df)
    keep = [c for c in (
        "Date", "Time", "Location", "Description", "Home Team", "Away Team",
        "Opponent", "Home/Away", "Field", "Game Info", "Event",
    ) if c in df.columns]
    return df[keep]


def _parse_game_rest(rest: str, my_team: Optional[str]) -> Dict[str, str]:
    times = _TIME.findall(rest)
    working = rest
    for t in times:
        working = working.replace(t, " ", 1)

    field = ""
    fm = _FIELD.search(working)
    if fm:
        field = fm.group(1)
        working = working[: fm.start()] + " " + working[fm.end():]

    side = ""
    hm = None
    for hm in _HOME_AWAY.finditer(working):
        side = hm.group(1).title()
    if hm:
        working = working[: hm.start()] + " " + working[hm.end():]

    jersey = ""
    jm = _JERSEY.search(working)
    if jm:
        jersey = jm.group(1).title()
        working = working[: jm.start()] + " " + working[jm.end():]

    opponent = ""
    teams = list(_TEAM_CODE.finditer(working))
    if teams:
        tm = teams[-1]
        opponent = f"{tm.group(1)} S{tm.group(2)}"
        working = working[: tm.start()] + " " + working[tm.end():]
        if my_team is None:
            # Prefer a header Team: match; otherwise leave opponent as-is
            pass

    venue = ""
    venues = list(_VENUE_HINT.finditer(working))
    if venues:
        vm = max(venues, key=lambda m: len(m.group(1)))
        venue = vm.group(1).strip()
        working = working[: vm.start()] + " " + working[vm.end():]

    leftover = []
    arrive = times[0] if len(times) >= 2 else ""
    game_time = times[1] if len(times) >= 2 else (times[0] if times else "")
    if game_time and _TBD.match(game_time.replace(" ", "")):
        game_time = ""

    for tok in working.split():
        if _SKIP_LOCATION.match(tok) or _TBD.match(tok):
            continue
        leftover.append(tok)
    game_info = " ".join(leftover)

    return {
        "Time": game_time,
        "Arrive": arrive,
        "Location": venue,
        "Field": field,
        "Opponent": opponent,
        "Home/Away": side,
        "Jersey": jersey,
        "Game Info": game_info,
    }


def pdf_to_dataframe(data: bytes) -> pd.DataFrame:
    """Parse a sports schedule PDF into a DataFrame."""
    text, tables = extract_pdf_text(data)
    best: Optional[pd.DataFrame] = None

    for table in tables:
        df = _table_to_dataframe(table)
        if df is None or df.empty:
            continue
        df = _rename_schedule_columns(df)
        if "Date" in df.columns:
            df = df[~df.apply(
                lambda r: r.astype(str).str.contains(r"no\s*game", case=False, regex=True).any(),
                axis=1,
            )]
            df = _combine_location_field(df)
            my_team = None
            m_team = _MY_TEAM.search(text)
            if m_team:
                my_team = re.sub(r"\s+", " ", m_team.group(1)).upper()
            df = _apply_home_away_teams(df, my_team)
            df = _build_descriptions(df)
            if len(df) > (0 if best is None else len(best)):
                best = df

    text_df = parse_schedule_text(text) if text.strip() else pd.DataFrame()
    if best is None or (not text_df.empty and len(text_df) >= len(best)):
        # Prefer the text parser when it finds at least as many dated rows —
        # OCR tables are rarely available, and i9 lives in the text path.
        if not text_df.empty:
            best = text_df

    if best is None or best.empty:
        raise UserError(
            "Could not find a schedule in this PDF. "
            "Look for a Date column and game times."
        )
    return best.reset_index(drop=True)
