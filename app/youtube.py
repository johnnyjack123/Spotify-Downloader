"""YouTube Music matching (ytmusicapi) and audio download (yt-dlp).

Odesli/song.link's public API was retired on 2026-08-01, so tracks are looked
up on YouTube Music directly: by ISRC first (identifies the exact recording),
then by text and album with strict checks, see ``matching``.
"""

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

import yt_dlp
from ytmusicapi import YTMusic

from . import config, library, matching

log = logging.getLogger("spotify2repo")

SEARCH_LIMIT = 8
# A text match at least this good makes the additional album lookup unnecessary.
GOOD_SCORE = 0.85
_ytmusic: YTMusic | None = None


@dataclass(frozen=True)
class Match:
    url: str
    confidence: float
    via: str


def _client() -> YTMusic:
    global _ytmusic
    if _ytmusic is None:
        _ytmusic = YTMusic()
    return _ytmusic


def _search(query: str, search_filter: str) -> list[dict]:
    try:
        return _client().search(query, filter=search_filter, limit=SEARCH_LIMIT) or []
    except Exception as e:
        log.warning(f"YouTube Music search ({search_filter}) failed for '{query}': {e}")
        return []


def _studio_audio(results: list[dict]) -> list[dict]:
    """Keep label-delivered audio; music videos have intros, cuts and sound effects."""
    return [r for r in results if r.get("videoId") and r.get("videoType") in (None, "MUSIC_VIDEO_TYPE_ATV")]


def _find_by_isrc(track: dict) -> dict | None:
    if not track.get("isrc"):
        return None
    # Unquoted, about one in ten searches randomly omits the track (measured 2026-12); quoted ones did not.
    for query in (f'"{track["isrc"]}"', track["isrc"]):
        hits = [r for r in _studio_audio(_search(query, "songs")) if matching.is_isrc_hit(r, track)]
        if hits:
            # The same recording can be listed on several releases; all of them are correct.
            return max(hits, key=lambda r: matching.score(r, track))
    return None


def _album_tracks(track: dict) -> list[dict]:
    if not track.get("album"):
        return []
    artist = track.get("album_artist") or track["artist"]
    wanted = matching.normalize(track["album"])
    tracks = []
    for hit in _search(f"{artist} {track['album']}", "albums")[:2]:
        if not hit.get("browseId") or matching.similarity(matching.normalize(hit.get("title") or ""), wanted) < 0.6:
            continue
        try:
            album = _client().get_album(hit["browseId"])
        except Exception as e:
            log.warning(f"YouTube Music album lookup failed for '{track['album']}': {e}")
            continue
        tracks += [{**t, "album": album.get("title"), "artists": t.get("artists") or album.get("artists")}
                   for t in album.get("tracks") or []]
    return tracks


def _best(results: list[dict], track: dict) -> tuple[dict | None, float]:
    scored = [(r, matching.score(r, track)) for r in results]
    best, value = max(scored, key=lambda c: c[1], default=(None, 0.0))
    return (best, value) if value > 0 else (None, 0.0)


def find(track: dict) -> Match | None:
    """Find the recording of a track on YouTube Music.

    Returns:
        The match, or ``None`` if there are only other songs or other versions
        (live, remix, cover, ...). ``via`` is 'isrc', 'search', 'album' or 'video'.
    """
    def match(result: dict, confidence: float, via: str) -> Match:
        return Match(f"https://music.youtube.com/watch?v={result['videoId']}", confidence, via)

    hit = _find_by_isrc(track)
    if hit:
        return match(hit, 1.0, "isrc")

    query = f"{track['artist']} {track['title']}"
    best, value = _best(_studio_audio(_search(query, "songs")), track)
    via = "search"
    if value < GOOD_SCORE:
        from_album, album_value = _best(_studio_audio(_album_tracks(track)), track)
        if album_value > value:
            best, value, via = from_album, album_value, "album"
    if best:
        return match(best, value, via)

    # Uploads by anyone: better than nothing, but always reported as uncertain.
    best, value = _best([r for r in _search(query, "videos") if r.get("videoId")], track)
    return match(best, min(value, matching.UNCERTAIN_CAP), "video") if best else None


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
