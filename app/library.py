"""Library layout and file operations: path scheme, safe placement, cleanup, transcoding."""

import logging
import os
import re
import shutil
import subprocess
import uuid
from datetime import datetime
from pathlib import Path

from . import config

log = logging.getLogger("spotify2repo")

COVER_NAMES = ("cover.jpg", "cover.png", "folder.jpg", "folder.png", "front.jpg", "front.png")
_SIDECAR_EXTS = {".lrc"}


def sanitize(name: str) -> str:
    # Must stay identical to the CLI version, otherwise every existing file
    # would be "reorganized" into a slightly different folder on the next sync.
    name = re.sub(r'[\\/:*?"<>|]', "_", name or "").strip()
    return name or "Unknown"


def album_dir_rel(album_artist: str, album: str) -> str:
    return f"{sanitize(album_artist)}/{sanitize(album)}"


def track_rel_path(track: dict, ext: str) -> str:
    base = (f"{track['track_number']:02d} - {sanitize(track['title'])}"
            if track.get("track_number") else sanitize(track["title"]))
    return f"{album_dir_rel(track.get('album_artist') or track['artist'], track['album'])}/{base}.{ext.lstrip('.')}"


def abs_path(rel: str) -> Path:
    return config.MUSIC_DIR / rel


def safe_abs(rel: str) -> Path:
    """Resolve a user-supplied library-relative path, refusing anything outside MUSIC_DIR.

    Raises:
        ValueError: On traversal attempts such as ``../``.
    """
    candidate = (config.MUSIC_DIR / (rel or "").lstrip("/\\")).resolve()
    if candidate != config.MUSIC_DIR and config.MUSIC_DIR not in candidate.parents:
        raise ValueError("Path outside the music library")
    return candidate


def to_rel(path: Path) -> str:
    return path.resolve().relative_to(config.MUSIC_DIR).as_posix()


def tmp_path(suffix: str) -> Path:
    config.TMP_DIR.mkdir(parents=True, exist_ok=True)
    return config.TMP_DIR / f"{uuid.uuid4().hex}{suffix}"


def place_file(src: Path, dest: Path):
    """Move a finished file into the library without exposing a half-written file.

    The copy lands under a hidden ``.part`` name first (Navidrome ignores it),
    then an atomic rename on the destination filesystem publishes it.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.with_name(f".{dest.name}.part")
    shutil.move(str(src), str(staging))
    os.replace(staging, dest)


def remove_with_sidecars(path: Path, replaced_by: Path | None = None):
    """Delete an audio file and its lyrics, unless the lyrics now belong to ``replaced_by``."""
    shared = replaced_by is not None and replaced_by.with_suffix("") == path.with_suffix("")
    for p in (path, *(() if shared else (path.with_suffix(ext) for ext in _SIDECAR_EXTS))):
        try:
            p.unlink(missing_ok=True)
        except OSError as e:
            log.warning(f"Could not delete {p}: {e}")


def prune_dirs(album_dir: Path):
    """Remove an album folder once no audio is left in it, then its artist folder if empty."""
    from .tagging import AUDIO_EXTS

    for directory in (album_dir, album_dir.parent):
        if directory == config.MUSIC_DIR or not directory.is_dir():
            return
        entries = list(directory.iterdir())
        if any(e.is_dir() or e.suffix.lower() in AUDIO_EXTS for e in entries):
            return
        for e in entries:
            try:
                e.unlink()
            except OSError:
                return
        try:
            directory.rmdir()
        except OSError:
            return


def find_cover(directory: Path) -> Path | None:
    for name in COVER_NAMES:
        p = directory / name
        if p.is_file():
            return p
    return None


def ensure_cover_file(album_dir: Path, cover: bytes | None, replace: bool = False):
    if not cover:
        return
    existing = find_cover(album_dir)
    if existing and not replace:
        return
    from .tagging import image_mime

    target = album_dir / ("cover.png" if image_mime(cover) == "image/png" else "cover.jpg")
    album_dir.mkdir(parents=True, exist_ok=True)
    target.write_bytes(cover)


def set_mtime_from_iso(path: Path, iso: str | None):
    if not iso:
        return
    try:
        ts = datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return
    os.utime(path, (ts, ts))


def transcode(src: Path, dest: Path, fmt: str, opus_bitrate: int = 192):
    """Encode ``src`` into ``fmt`` at ``dest``, dropping all source metadata (we re-tag afterwards).

    Raises:
        RuntimeError: If ffmpeg fails.
    """
    codec = {
        "opus": ["-c:a", "libopus", "-b:a", f"{opus_bitrate}k", "-vbr", "on", "-f", "opus"],
        # LAME V0 is the usual "transparent" VBR preset for MP3.
        "mp3": ["-c:a", "libmp3lame", "-q:a", "0", "-f", "mp3"],
        "flac": ["-c:a", "flac", "-compression_level", "8", "-f", "flac"],
    }[fmt]
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(src),
           "-map", "0:a:0", "-map_metadata", "-1", *codec, str(dest)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed for {src.name}: {proc.stderr.strip()[-500:]}")
