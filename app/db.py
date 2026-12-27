"""SQLite access: schema, migrations of the CLI-era database, connection helper.

Track file paths are stored relative to ``MUSIC_DIR`` (POSIX separators) so
the same database works inside the container (``/music``) and outside it.
"""

import logging
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import config

log = logging.getLogger("spotify2repo")

# Base table exactly as the CLI created it; newer columns are added by ALTER so
# fresh and legacy databases go through the same migration path.
_BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    spotify_id TEXT PRIMARY KEY,
    isrc TEXT,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL,
    track_number INTEGER,
    spotify_url TEXT,
    youtube_url TEXT,
    file_path TEXT NOT NULL,
    source TEXT,
    added_at TEXT,
    downloaded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    spotify_id TEXT NOT NULL,
    name TEXT NOT NULL,
    image_url TEXT,
    subscribed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_synced_at TEXT,
    last_status TEXT,
    UNIQUE (kind, spotify_id)
);
CREATE TABLE IF NOT EXISTS source_tracks (
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    track_id TEXT NOT NULL,
    added_at TEXT,
    PRIMARY KEY (source_id, track_id)
);
CREATE TABLE IF NOT EXISTS overrides (
    spotify_id TEXT PRIMARY KEY,
    youtube_url TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    spotify_id TEXT,
    category TEXT NOT NULL,
    artist TEXT,
    title TEXT,
    spotify_url TEXT,
    detail TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    params TEXT,
    status TEXT NOT NULL,
    progress INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    summary TEXT,
    log TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS cd_imports (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    label TEXT,
    analysis TEXT,
    job_id INTEGER
);
-- Latest result of the library check per track, see app.library_check.
CREATE TABLE IF NOT EXISTS match_checks (
    track_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    reason TEXT,
    old_url TEXT,
    old_info TEXT,
    new_url TEXT,
    new_info TEXT,
    confidence REAL,
    via TEXT,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS match_rejections (
    track_id TEXT NOT NULL,
    youtube_url TEXT NOT NULL,
    info TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (track_id, youtube_url)
);
"""

_EXTRA_TRACK_COLUMNS = {
    "resolved_via": "TEXT",
    "album_artist": "TEXT",
    "disc_number": "INTEGER",
    "album_spotify_id": "TEXT",
    "release_date": "TEXT",
    "duration_s": "INTEGER",
    "cover_url": "TEXT",
    # Where the audio came from: 'youtube' (matched download) or 'cd' (imported rip).
    "origin": "TEXT NOT NULL DEFAULT 'youtube'",
    "match_confidence": "REAL",
    # NULL, 'suggested' (gone from Spotify, offered for deletion) or 'kept'.
    "removal_state": "TEXT",
    "removal_note": "TEXT",
    # NULL = unknown/not a liked song, 0 = star pending, 1 = starred on Navidrome.
    "navidrome_starred": "INTEGER",
    "updated_at": "TEXT",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def session():
    """Yield a connection that commits on success and always closes."""
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init():
    config.ensure_dirs()
    _adopt_legacy_db()
    with session() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(_BASE_SCHEMA)
        existing = {row[1] for row in conn.execute("PRAGMA table_info(tracks)")}
        for col, ddl in _EXTRA_TRACK_COLUMNS.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE tracks ADD COLUMN {col} {ddl}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_isrc ON tracks(isrc)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_album ON tracks(artist, album)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_file_path ON tracks(file_path)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_source_tracks_track ON source_tracks(track_id)")
        _migrate_paths(conn)
        _import_legacy_overrides(conn)


def _adopt_legacy_db():
    legacy = config.MUSIC_DIR / "library.db"
    if not config.DB_PATH.exists() and legacy.is_file():
        shutil.copy2(legacy, config.DB_PATH)
        log.info(f"Adopted legacy database {legacy} -> {config.DB_PATH}")


def _to_relative(stored: str) -> str:
    pure = PureWindowsPath(stored) if ("\\" in stored and "/" not in stored) else PurePosixPath(stored)
    try:
        return Path(stored).relative_to(config.MUSIC_DIR).as_posix()
    except ValueError:
        pass
    candidate = PurePosixPath(*pure.parts)
    if not pure.is_absolute() and (config.MUSIC_DIR / candidate).exists():
        return candidate.as_posix()
    # The CLI always wrote <OUTPUT_DIR>/<album artist>/<album>/<file>, so the
    # last three components are the library-relative path whatever OUTPUT_DIR was.
    return PurePosixPath(*pure.parts[-3:]).as_posix()


def _migrate_paths(conn: sqlite3.Connection):
    if conn.execute("SELECT 1 FROM settings WHERE key = '_paths_relative'").fetchone():
        return
    rows = conn.execute("SELECT spotify_id, file_path FROM tracks").fetchall()
    missing = 0
    for row in rows:
        rel = _to_relative(row["file_path"])
        if rel != row["file_path"]:
            conn.execute("UPDATE tracks SET file_path = ? WHERE spotify_id = ?", (rel, row["spotify_id"]))
        if not (config.MUSIC_DIR / rel).exists():
            missing += 1
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('_paths_relative', '1')")
    if rows:
        log.info(f"Converted {len(rows)} track paths to library-relative form ({missing} files not found).")


def _import_legacy_overrides(conn: sqlite3.Connection):
    from .spotify_client import parse_link

    path = config.MUSIC_DIR / "overrides.txt"
    if not path.is_file():
        return
    count = 0
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        parts = raw_line.split("#", 1)[0].split()
        if len(parts) < 2:
            continue
        link = parse_link(parts[0])
        if not link or link[0] != "track":
            continue
        conn.execute(
            "INSERT OR IGNORE INTO overrides (spotify_id, youtube_url, created_at) VALUES (?, ?, ?)",
            (link[1], parts[1], now_iso()),
        )
        count += 1
    if count:
        log.info(f"Imported {count} entries from {path} into the overrides table.")
