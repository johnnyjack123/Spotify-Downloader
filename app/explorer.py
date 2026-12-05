"""Read-only view of the music folder for the explorer page, enriched with each file's origin."""

import os
import threading
import time
from collections import Counter
from pathlib import Path

from . import config, db, library, tagging

_CACHE_TTL_S = 30
_cache: dict = {"at": 0.0, "tree": [], "stats": {}}
_cache_lock = threading.Lock()


def invalidate():
    _cache["at"] = 0.0


def _visible_dirs(path: Path) -> list[os.DirEntry]:
    try:
        entries = [e for e in os.scandir(path) if e.is_dir() and not e.name.startswith(".")]
    except OSError:
        return []
    return sorted(entries, key=lambda e: e.name.lower())


def _build_tree() -> list[dict]:
    return [{"name": artist.name, "rel": artist.name,
             "albums": [{"name": album.name, "rel": f"{artist.name}/{album.name}"} for album in _visible_dirs(Path(artist.path))]}
            for artist in _visible_dirs(config.MUSIC_DIR)]


def _build_stats() -> dict[str, Counter]:
    stats: dict[str, Counter] = {"": Counter()}
    with db.session() as conn:
        for row in conn.execute("SELECT file_path, origin FROM tracks"):
            parts = row["file_path"].split("/")
            stats[""][row["origin"]] += 1
            for depth in range(1, len(parts)):
                stats.setdefault("/".join(parts[:depth]), Counter())[row["origin"]] += 1
    return stats


def _annotate_tree(tree: list[dict], stats: dict[str, Counter]):
    """Attach CD/total track counts so the tree can mark albums that come from CD."""
    for artist in tree:
        for album in artist["albums"]:
            counts = stats.get(album["rel"], Counter())
            album["cd"], album["total"] = counts.get("cd", 0), sum(counts.values())


def _cached() -> tuple[list[dict], dict[str, Counter]]:
    with _cache_lock:
        if time.monotonic() - _cache["at"] > _CACHE_TTL_S:
            _cache["tree"], _cache["stats"] = _build_tree(), _build_stats()
            _annotate_tree(_cache["tree"], _cache["stats"])
            _cache["at"] = time.monotonic()
        return _cache["tree"], _cache["stats"]


def tree() -> list[dict]:
    return _cached()[0]


def summary_stats() -> Counter:
    return _cached()[1].get("", Counter())


def listing(rel_dir: str) -> dict:
    """Contents of one library folder.

    Raises:
        ValueError: If the path escapes the library or is not a directory.
    """
    directory = library.safe_abs(rel_dir)
    if not directory.is_dir():
        raise ValueError("Not a directory")
    rel_dir = "" if directory == config.MUSIC_DIR else library.to_rel(directory)
    _, stats = _cached()

    prefix = f"{rel_dir}/" if rel_dir else ""
    with db.session() as conn:
        rows = conn.execute("SELECT * FROM tracks WHERE substr(file_path, 1, ?) = ?", (len(prefix), prefix)).fetchall()
    by_name = {r["file_path"][len(prefix):]: r for r in rows if "/" not in r["file_path"][len(prefix):]}

    dirs, files = [], []
    for entry in sorted(os.scandir(directory), key=lambda e: e.name.lower()):
        if entry.name.startswith("."):
            continue
        rel = f"{prefix}{entry.name}"
        if entry.is_dir():
            dirs.append({"name": entry.name, "rel": rel, "stats": dict(stats.get(rel, {})),
                         "has_cover": library.find_cover(Path(entry.path)) is not None})
            continue
        suffix = Path(entry.name).suffix.lower()
        if suffix not in tagging.AUDIO_EXTS:
            continue
        row = by_name.get(entry.name)
        if row is not None:
            origin = row["origin"]
        else:
            # Not in the database (added by hand or by another tool): fall back to our own tag, if any.
            origin = tagging.read_library_tags(Path(entry.path)).get("origin") or "unknown"
        files.append({
            "name": entry.name, "rel": rel, "ext": suffix.lstrip("."), "size": entry.stat().st_size,
            "origin": origin, "in_db": row is not None,
            "title": row["title"] if row else Path(entry.name).stem,
            "artist": row["artist"] if row else "",
            "track_number": row["track_number"] if row else None,
            "disc_number": row["disc_number"] if row else None,
            "confidence": row["match_confidence"] if row else None,
            "youtube_url": row["youtube_url"] if row else None,
            "spotify_url": row["spotify_url"] if row else None,
            "removal_state": row["removal_state"] if row else None,
            "has_lrc": Path(entry.path).with_suffix(".lrc").exists(),
        })

    album_ids = Counter(r["album_spotify_id"] for r in by_name.values() if r["album_spotify_id"])
    crumbs, acc = [], []
    for part in rel_dir.split("/") if rel_dir else []:
        acc.append(part)
        crumbs.append({"name": part, "rel": "/".join(acc)})
    return {
        "rel": rel_dir, "crumbs": crumbs, "dirs": dirs, "files": files,
        "stats": dict(stats.get(rel_dir, {})) if rel_dir else dict(stats.get("", {})),
        "has_cover": library.find_cover(directory) is not None and bool(rel_dir),
        "album_spotify_id": album_ids.most_common(1)[0][0] if album_ids else None,
    }
