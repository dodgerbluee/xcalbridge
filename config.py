"""Application configuration and path constants."""

import ipaddress
import os
from pathlib import Path
from typing import List, Union


def _int_env(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = low - 1
    if not low <= value <= high:
        raise SystemExit(f"{name} must be a whole number from {low} to {high}, not {raw!r}.")
    return value


def _networks_env(name: str) -> List[Union[ipaddress.IPv4Network, ipaddress.IPv6Network]]:
    networks = []
    for part in os.getenv(name, "").replace(",", " ").split():
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            raise SystemExit(f"{name} must list addresses such as 172.18.0.2 or 172.18.0.0/16, not {part!r}.") from None
    return networks


# Base data directory — /data in Docker, ./data locally
DATA_DIR = Path(os.getenv("DATA_DIR") or "data")

DB_PATH = DATA_DIR / "db.sqlite"
FEEDS_DIR = DATA_DIR / "feeds"
UPLOADS_DIR = DATA_DIR / "uploads"

# First-run defaults. After that, both are changed in Settings.
DEFAULT_TIMEZONE = os.getenv("TIMEZONE") or "America/Chicago"
SYNC_INTERVAL_HOURS = _int_env("SYNC_INTERVAL_HOURS", 3, 1, 8760)

# Used by `python main.py`. The container always listens on 0.0.0.0:8080.
HOST = os.getenv("HOST") or "0.0.0.0"
PORT = _int_env("PORT", 8080, 1, 65535)

# Reverse proxies whose X-Forwarded-For header is believed. Nobody's, unless it is set.
TRUSTED_PROXIES = _networks_env("TRUSTED_PROXIES")

# Release number, set by the image build
VERSION = os.getenv("APP_VERSION") or "dev"
SOURCE_URL = "https://github.com/dodgerbluee/xcalbridge"

# Limits on files people upload or link to
MAX_UPLOAD_SIZE = 50 * 1024 * 1024
MAX_UNPACKED_SIZE = 200 * 1024 * 1024
MAX_ROWS = 10_000
MAX_COLUMNS = 500
MAX_PDF_PAGES = 50
MAX_PDF_PICTURES = 200  # different ones
# A letter page at 600 dots per inch in grey. In colour, pypdf stops at 75 MB of 4 bytes each,
# which is 18 million pixels, or about 440 dots per inch.
MAX_IMAGE_PIXELS = 35_000_000
MAX_READ_SECONDS = 150  # for one whole file


def ensure_dirs() -> None:
    """Create required data directories if they don't exist."""
    FEEDS_DIR.mkdir(parents=True, exist_ok=True)
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
