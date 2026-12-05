"""YouTube Music matching (ytmusicapi) and audio download (yt-dlp).

Odesli/song.link's public API was retired on 2026-08-01, so matching searches
YouTube Music's curated "songs" catalog and scores candidates by title/artist
similarity plus duration against the real Spotify runtime.
"""

import logging
import shutil
from difflib import SequenceMatcher
from pathlib import Path

import yt_dlp
from ytmusicapi import YTMusic

from . import config, library

log = logging.getLogger("spotify2repo")

SEARCH_LIMIT = 8
_ytmusic: YTMusic | None = None


def _client() -> YTMusic:
    global _ytmusic
    if _ytmusic is None:
        _ytmusic = YTMusic()
    return _ytmusic


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, (a or "").lower().strip(), (b or "").lower().strip()).ratio()


def _score(result: dict, track: dict) -> float:
    title_sim = similarity(result.get("title", ""), track["title"])
    artist_names = ", ".join(a.get("name", "") for a in (result.get("artists") or []))
    primary_artist = track["artist"].split(",")[0].strip()
    artist_sim = similarity(artist_names, primary_artist) if artist_names else 0.0
    target, actual = track.get("duration_s"), result.get("duration_seconds")
    duration_score = max(0.0, 1 - abs(actual - target) / max(target, 1)) if target and actual else 0.5
    return 0.4 * title_sim + 0.3 * artist_sim + 0.3 * duration_score


def search(track: dict) -> tuple[str | None, float]:
    """Best YouTube Music URL for a track and its confidence score (0..1)."""
    query = f"{track['artist']} {track['title']}"
    results = []
    for search_filter in ("songs", "videos"):
        try:
            results = _client().search(query, filter=search_filter, limit=SEARCH_LIMIT) or []
        except Exception as e:
            log.warning(f"YouTube Music search ({search_filter}) failed for '{query}': {e}")
        if results:
            break
    candidates = [(r, _score(r, track)) for r in results if r.get("videoId")]
    if not candidates:
        return None, 0.0
    best, score = max(candidates, key=lambda c: c[1])
    return f"https://music.youtube.com/watch?v={best['videoId']}", score


def download(url: str, dest: Path, fmt: str) -> bool:
    """Download and convert to ``fmt``, then place the result at ``dest`` atomically."""
    stem = library.tmp_path("")
    opts = {
        "format": "bestaudio/best",
        "outtmpl": f"{stem}.%(ext)s",
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": fmt,
                            "preferredquality": "192" if fmt == "mp3" else "128"}],
        "cachedir": str(config.CACHE_DIR / "yt-dlp"),
        "quiet": True, "no_warnings": True, "noprogress": True,
    }
    produced = Path(f"{stem}.{fmt}")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        if not produced.exists():
            return False
        library.place_file(produced, dest)
        return True
    except Exception as e:
        log.error(f"yt-dlp download failed for {url}: {e}")
        return False
    finally:
        for leftover in stem.parent.glob(f"{stem.name}.*"):
            try:
                leftover.unlink()
            except OSError:
                shutil.rmtree(leftover, ignore_errors=True)
