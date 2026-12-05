"""Small external services: LRCLIB lyrics, MusicBrainz genres/releases, Cover Art Archive, Navidrome."""

import hashlib
import logging
import os
import threading
import time

import requests

from . import config

log = logging.getLogger("spotify2repo")

LRCLIB_ENDPOINT = "https://lrclib.net/api/get"
MUSICBRAINZ_BASE = "https://musicbrainz.org/ws/2"
COVERART_BASE = "https://coverartarchive.org"
# MusicBrainz requires a descriptive User-Agent and allows ~1 request/second.
MUSICBRAINZ_USER_AGENT = "SpotifyToNavidromePipeline/2.0 ( personal homelab server, no public contact )"
MUSICBRAINZ_MIN_INTERVAL = 1.1

SUBSONIC_CLIENT = "spotify-downloader"
SUBSONIC_VERSION = "1.16.1"

_mb_lock = threading.Lock()
_mb_last_call = 0.0


def fetch_lyrics(title: str, artist: str, album: str, duration_s: int | None) -> tuple[str | None, str | None]:
    """Return ``(synced_lrc, plain_text)`` from LRCLIB; either may be None."""
    params = {"track_name": title, "artist_name": artist.split(",")[0].strip(), "album_name": album}
    if duration_s:
        params["duration"] = duration_s
    try:
        r = requests.get(LRCLIB_ENDPOINT, params=params, timeout=10)
        if r.status_code == 404:
            return None, None
        r.raise_for_status()
        data = r.json()
        return data.get("syncedLyrics") or None, data.get("plainLyrics") or None
    except (requests.RequestException, ValueError):
        return None, None


def _mb_get(path: str, params: dict) -> dict | None:
    global _mb_last_call
    with _mb_lock:
        wait = MUSICBRAINZ_MIN_INTERVAL - (time.monotonic() - _mb_last_call)
        if wait > 0:
            time.sleep(wait)
        _mb_last_call = time.monotonic()
    try:
        r = requests.get(f"{MUSICBRAINZ_BASE}/{path}", params={**params, "fmt": "json"},
                         headers={"User-Agent": MUSICBRAINZ_USER_AGENT}, timeout=15)
        return r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None


def fetch_genres(isrc: str | None) -> list[str]:
    """Up to three genres for a recording, via ISRC -> MusicBrainz recording -> genres/tags."""
    if not isrc:
        return []
    data = _mb_get(f"isrc/{isrc}", {"inc": "releases"})
    recordings = (data or {}).get("recordings") or []
    if not recordings:
        return []
    rec = _mb_get(f"recording/{recordings[0]['id']}", {"inc": "genres+tags"}) or {}
    genres = [g["name"] for g in rec.get("genres", [])]
    tags = [t["name"] for t in sorted(rec.get("tags", []), key=lambda t: -(t.get("count") or 0))]
    combined: list[str] = []
    for name in genres + tags:
        if name and name not in combined:
            combined.append(name)
    return combined[:3]


def fetch_release_barcode(mb_release_id: str) -> str | None:
    data = _mb_get(f"release/{mb_release_id}", {})
    return (data or {}).get("barcode") or None


def fetch_coverart(mb_release_id: str) -> bytes | None:
    for suffix in ("front-1200", "front"):
        try:
            r = requests.get(f"{COVERART_BASE}/release/{mb_release_id}/{suffix}", timeout=20,
                             headers={"User-Agent": MUSICBRAINZ_USER_AGENT})
            if r.status_code == 200 and r.content:
                return r.content
        except requests.RequestException:
            pass
    return None


def download_bytes(url: str | None) -> bytes | None:
    if not url:
        return None
    try:
        r = requests.get(url, timeout=20)
        r.raise_for_status()
        return r.content
    except requests.RequestException:
        return None


# --- Navidrome (Subsonic API) -------------------------------------------------

def _nd_params(**extra) -> dict:
    salt = hashlib.md5(os.urandom(8)).hexdigest()
    token = hashlib.md5((config.NAVIDROME_PASS + salt).encode()).hexdigest()
    return {"u": config.NAVIDROME_USER, "t": token, "s": salt, "v": SUBSONIC_VERSION,
            "c": SUBSONIC_CLIENT, "f": "json", **extra}


def _nd_call(endpoint: str, **params) -> dict | None:
    if not config.navidrome_configured():
        return None
    try:
        r = requests.get(f"{config.NAVIDROME_URL}/rest/{endpoint}", params=_nd_params(**params), timeout=20)
        r.raise_for_status()
        body = r.json().get("subsonic-response", {})
        if body.get("status") != "ok":
            log.warning(f"Navidrome {endpoint} error: {body.get('error')}")
            return None
        return body
    except (requests.RequestException, ValueError) as e:
        log.warning(f"Navidrome {endpoint} failed: {e}")
        return None


def navidrome_ping() -> bool:
    return _nd_call("ping") is not None


def navidrome_find_song(title: str, artist: str, album: str | None = None) -> str | None:
    body = _nd_call("search3", query=title, songCount=50, albumCount=0, artistCount=0)
    songs = ((body or {}).get("searchResult3") or {}).get("song") or []
    exact = [s for s in songs if s.get("title") == title and s.get("artist") == artist]
    if album:
        same_album = [s for s in exact if s.get("album") == album]
        if same_album:
            return same_album[0]["id"]
    if exact:
        return exact[0]["id"]
    title_matches = [s for s in songs if s.get("title") == title]
    return title_matches[0]["id"] if len(title_matches) == 1 else None


def navidrome_star(song_id: str) -> bool:
    return _nd_call("star", id=song_id) is not None


def navidrome_starred_songs() -> list[dict]:
    body = _nd_call("getStarred2")
    return ((body or {}).get("starred2") or {}).get("song") or []


def navidrome_start_scan() -> bool:
    return _nd_call("startScan") is not None


def navidrome_scan_and_wait(timeout_s: int = 600) -> bool:
    """Trigger a library scan and block until Navidrome reports it finished."""
    if not navidrome_start_scan():
        return False
    deadline = time.monotonic() + timeout_s
    time.sleep(2)
    while time.monotonic() < deadline:
        status = (_nd_call("getScanStatus") or {}).get("scanStatus") or {}
        if not status.get("scanning"):
            return True
        time.sleep(3)
    log.warning("Navidrome scan did not finish within the timeout.")
    return False
