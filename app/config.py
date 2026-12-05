"""Environment-derived configuration: filesystem locations and credentials.

Everything a user may want to change at runtime lives in the settings table
(see ``app.settings``); only paths and secrets come from the environment.
"""

import os
import shutil
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


# OUTPUT_DIR is the name the original CLI used; still honoured so an existing
# .env keeps working when running outside Docker.
MUSIC_DIR = Path(_env("MUSIC_DIR") or _env("OUTPUT_DIR") or "./music_library").resolve()
DATA_DIR = Path(_env("DATA_DIR") or "./data").resolve()

DB_PATH = DATA_DIR / "library.db"
IMPORT_DIR = DATA_DIR / "imports"
TMP_DIR = DATA_DIR / "tmp"
CACHE_DIR = DATA_DIR / "cache"
SPOTIFY_TOKEN_CACHE = DATA_DIR / ".spotify_cache"
SESSION_SECRET_FILE = DATA_DIR / "session_secret"

SPOTIFY_CLIENT_ID = _env("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = _env("SPOTIFY_CLIENT_SECRET")
SPOTIFY_REDIRECT_URI = _env("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8080/callback")

NAVIDROME_URL = _env("NAVIDROME_URL").rstrip("/")
NAVIDROME_USER = _env("NAVIDROME_USER")
NAVIDROME_PASS = _env("NAVIDROME_PASS")

# Only used to seed the "output_format" setting on first start.
LEGACY_OUTPUT_FORMAT = _env("OUTPUT_FORMAT").lower()


def navidrome_configured() -> bool:
    return bool(NAVIDROME_URL and NAVIDROME_USER and NAVIDROME_PASS)


def ensure_dirs():
    """Create working directories and adopt files left behind by the old CLI."""
    for d in (MUSIC_DIR, DATA_DIR, IMPORT_DIR, TMP_DIR, CACHE_DIR):
        d.mkdir(parents=True, exist_ok=True)

    # The CLI kept its OAuth token next to main.py; reusing it avoids a new login.
    legacy_token = Path(".spotify_cache")
    if not SPOTIFY_TOKEN_CACHE.exists() and legacy_token.is_file():
        shutil.copy2(legacy_token, SPOTIFY_TOKEN_CACHE)
