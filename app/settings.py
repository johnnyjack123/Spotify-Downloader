"""User-editable settings persisted in the ``settings`` table as JSON values.

Keys starting with an underscore are internal state (auth hash, timestamps)
and never shown on the settings page.
"""

import json

from . import config, db

DEFAULTS: dict = {
    "sync_interval_minutes": 180,
    "output_format": "mp3",
    "cd_format": "opus",
    "cd_opus_bitrate": 192,
    "fetch_lyrics": True,
    "fetch_genres": True,
    "auto_star_liked": True,
    "navidrome_rescan": True,
    "match_warn_threshold": 0.6,
}

CHOICES = {
    "output_format": ("mp3", "opus"),
    "cd_format": ("opus", "mp3", "flac"),
}

RANGES = {
    "sync_interval_minutes": (0, 7 * 24 * 60),
    "cd_opus_bitrate": (96, 256),
    "match_warn_threshold": (0.0, 1.0),
}


def _default(key: str):
    if key == "output_format" and config.LEGACY_OUTPUT_FORMAT in CHOICES["output_format"]:
        return config.LEGACY_OUTPUT_FORMAT
    return DEFAULTS[key]


def get(key: str):
    with db.session() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is not None:
        return json.loads(row["value"])
    if key in DEFAULTS:
        return _default(key)
    return None


def all_settings() -> dict:
    with db.session() as conn:
        rows = conn.execute("SELECT key, value FROM settings WHERE key IN (%s)"
                            % ",".join("?" * len(DEFAULTS)), list(DEFAULTS)).fetchall()
    stored = {r["key"]: json.loads(r["value"]) for r in rows}
    return {k: stored.get(k, _default(k)) for k in DEFAULTS}


def _coerce(key: str, raw):
    default = DEFAULTS[key]
    if isinstance(default, bool):
        return raw in (True, "1", "true", "on", "yes")
    if isinstance(default, int):
        value = int(float(raw))
    elif isinstance(default, float):
        value = float(raw)
    else:
        value = str(raw).strip().lower()
        if key in CHOICES and value not in CHOICES[key]:
            raise ValueError(f"Invalid value for {key}: {value!r}")
        return value
    lo, hi = RANGES.get(key, (None, None))
    if lo is not None and not (lo <= value <= hi):
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return value


def update(values: dict):
    """Validate and store user settings. Missing booleans count as False (HTML checkboxes)."""
    coerced = {}
    for key, default in DEFAULTS.items():
        if key in values:
            coerced[key] = _coerce(key, values[key])
        elif isinstance(default, bool):
            coerced[key] = False
    with db.session() as conn:
        for key, value in coerced.items():
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, json.dumps(value)))


def get_internal(key: str, default=None):
    value = get(key)
    return default if value is None else value


def set_internal(key: str, value):
    with db.session() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, json.dumps(value)))
