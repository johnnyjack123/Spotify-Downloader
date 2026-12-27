"""CD import: identify uploaded rips on Spotify, let the user confirm the mapping, then replace library tracks.

Identification order: barcode (UPC) -> ISRCs -> artist/album text search.
Spotify metadata and cover always win over the ripper's tags so imported
files line up with the rest of the library; the ripper's tags (and its
embedded cover / Cover Art Archive) are only used for albums Spotify lacks.
"""

import hashlib
import json
import logging
import re
import shutil
import uuid
from collections import Counter
from pathlib import Path

from . import config, db, library, services, settings, spotify_client, tagging
from .jobs import JobCancelled, Reporter
from .matching import similarity
from .pipeline import resolve_issues, upsert_track

log = logging.getLogger("spotify2repo")

_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_TITLE_NOISE_RE = re.compile(
    r"\s*[\(\[][^)\]]*\b(remaster(ed)?|version|edit|mono|stereo|deluxe|bonus|mix|feat\.?|ft\.?)\b[^)\]]*[\)\]]", re.I)
_TITLE_DASH_SUFFIX_RE = re.compile(r"\s+-\s+.*\b(remaster(ed)?|version|edit|mono|stereo|mix)\b.*$", re.I)
_FILENAME_RE = re.compile(r"^(?:(\d)[-.](?=\d))?(\d{1,3})[\s.\-_]+(.+)$")
_COVER_NAME_PREFERENCE = ("cover", "folder", "front")


def norm_title(title: str) -> str:
    title = _TITLE_NOISE_RE.sub("", title or "")
    return _TITLE_DASH_SUFFIX_RE.sub("", title).strip().lower()


def import_dir(import_id: str) -> Path:
    if not _ID_RE.match(import_id or ""):
        raise ValueError("Invalid import id")
    return config.IMPORT_DIR / import_id


def create_import() -> str:
    import_id = uuid.uuid4().hex[:12]
    import_dir(import_id).mkdir(parents=True)
    with db.session() as conn:
        conn.execute("INSERT INTO cd_imports (id, created_at, status, label) VALUES (?, ?, 'uploading', '')",
                     (import_id, db.now_iso()))
    return import_id


def save_upload(import_id: str, filename: str, fileobj) -> bool:
    """Store one uploaded file; returns False for file types we ignore (logs, cue sheets...)."""
    name = Path((filename or "").replace("\\", "/")).name
    suffix = Path(name).suffix.lower()
    if suffix not in tagging.AUDIO_EXTS | tagging.IMAGE_EXTS:
        return False
    name = re.sub(r"[^\w\-. ()\[\]&,+']", "_", name).lstrip(".") or f"file{suffix}"
    directory = import_dir(import_id)
    dest = directory / name
    counter = 1
    while dest.exists():
        dest = directory / f"{Path(name).stem} ({counter}){suffix}"
        counter += 1
    with open(dest, "wb") as out:
        shutil.copyfileobj(fileobj, out, 1024 * 1024)
    return True


def get_import(import_id: str) -> dict | None:
    with db.session() as conn:
        row = conn.execute("SELECT * FROM cd_imports WHERE id = ?", (import_id,)).fetchone()
    if row is None:
        return None
    data = dict(row)
    data["analysis"] = json.loads(row["analysis"]) if row["analysis"] else None
    return data


def list_imports() -> list[dict]:
    with db.session() as conn:
        rows = conn.execute("SELECT id, created_at, status, label, job_id FROM cd_imports "
                            "WHERE status != 'done' ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


def delete_import(import_id: str):
    shutil.rmtree(import_dir(import_id), ignore_errors=True)
    with db.session() as conn:
        conn.execute("DELETE FROM cd_imports WHERE id = ?", (import_id,))


def _set_status(import_id: str, status: str, **fields):
    assignments = ", ".join(["status = ?", *(f"{k} = ?" for k in fields)])
    with db.session() as conn:
        conn.execute(f"UPDATE cd_imports SET {assignments} WHERE id = ?", (status, *fields.values(), import_id))


# --- reading the upload -------------------------------------------------------------

def read_files(import_id: str) -> tuple[list[dict], list[str]]:
    files, warnings = [], []
    for path in sorted(import_dir(import_id).iterdir()):
        if path.suffix.lower() not in tagging.AUDIO_EXTS:
            continue
        try:
            info = tagging.read_source_file(path)
        except Exception as e:
            warnings.append(f"{path.name}: {e}")
            continue
        m = _FILENAME_RE.match(path.stem)
        if m and not info["track_number"]:
            info["track_number"] = int(m.group(2))
            if m.group(1):
                info["disc_number"] = int(m.group(1))
        if not info["title"]:
            info["title"] = m.group(3).strip() if m else path.stem
        info["has_picture"] = info.pop("picture") is not None
        info["name"] = path.name
        files.append(info)
    files.sort(key=lambda f: (f["disc_number"], f["track_number"] or 999, f["name"]))
    return files, warnings


def summarize_cd(files: list[dict]) -> dict:
    def most_common(key):
        values = [f[key] for f in files if f.get(key)]
        return Counter(values).most_common(1)[0][0] if values else ""

    return {"album": most_common("album"), "artist": most_common("album_artist") or most_common("artist"),
            "barcode": most_common("barcode"), "mb_album_id": most_common("mb_album_id"),
            "release_date": most_common("release_date"), "track_count": len(files),
            "disc_count": max((f["disc_number"] for f in files), default=1)}


# --- finding the album on Spotify -----------------------------------------------------

def find_candidates(sp, cd: dict, files: list[dict]) -> list[dict]:
    scored: dict[str, dict] = {}

    def add(summary: dict, score: float, reason: str):
        current = scored.get(summary["id"])
        if current is None or score > current["score"]:
            scored[summary["id"]] = {**summary, "score": round(score, 3), "reason": reason}

    barcode = cd["barcode"]
    if not barcode and cd["mb_album_id"]:
        barcode = services.fetch_release_barcode(cd["mb_album_id"]) or ""
    if barcode:
        for summary in spotify_client.find_albums_by_upc(sp, barcode):
            add(summary, 1.0, "barcode")

    isrcs = list(dict.fromkeys(f["isrc"] for f in files if f["isrc"]))[:6]
    if isrcs:
        counts: Counter = Counter()
        summaries: dict[str, dict] = {}
        for isrc in isrcs:
            albums_for_isrc = set()
            for t in spotify_client.find_tracks_by_isrc(sp, isrc):
                album = t.get("album") or {}
                if album.get("id"):
                    albums_for_isrc.add(album["id"])
                    summaries[album["id"]] = spotify_client.album_summary(album)
            counts.update(albums_for_isrc)
        for album_id, hits in counts.items():
            s = summaries[album_id]
            score = 0.75 * hits / len(isrcs)
            score += 0.1 if s["total_tracks"] == len(files) else 0
            score += 0.05 if s["album_type"] == "album" else 0
            add(s, min(score, 0.95), "isrc")

    if cd["album"]:
        queries = [f'album:"{cd["album"]}" artist:"{cd["artist"]}"' if cd["artist"] else f'album:"{cd["album"]}"',
                   f'{cd["artist"]} {cd["album"]}'.strip()]
        for query in queries:
            best = 0.0
            for s in spotify_client.search_albums(sp, query):
                name_sim = similarity(norm_title(s["name"]), norm_title(cd["album"]))
                artist_sim = similarity(s["artists"], cd["artist"]) if cd["artist"] else 0.5
                score = 0.45 * name_sim + 0.35 * artist_sim + (0.1 if s["total_tracks"] == len(files) else 0)
                add(s, score, "search")
                best = max(best, score)
            if best >= 0.75:
                break

    return sorted(scored.values(), key=lambda c: -c["score"])[:10]


def _pair_score(f: dict, s: dict) -> tuple[float, str]:
    if f["isrc"] and s.get("isrc") and f["isrc"] == s["isrc"].upper():
        return 1.0, "isrc"
    title = similarity(norm_title(f["title"]), norm_title(s["title"])) if f["title"] else 0.0
    duration = (max(0.0, 1 - abs(f["duration_s"] - s["duration_s"]) / 20)
                if f["duration_s"] and s.get("duration_s") else 0.5)
    position = 1.0 if (f["disc_number"], f["track_number"]) == (s["disc_number"], s["track_number"]) else 0.0
    score = 0.5 * title + 0.3 * duration + 0.2 * position
    if position and duration > 0.85 and title < 0.6:
        # Untagged rips ("Track 01") still match reliably by position + runtime.
        return max(score, 0.7), "position"
    return score, "title"


def match_files(files: list[dict], sp_tracks: list[dict]) -> list[dict]:
    """Greedy one-to-one assignment of files to Spotify tracks, best pairs first."""
    pairs = []
    for i, f in enumerate(files):
        for s in sp_tracks:
            score, via = _pair_score(f, s)
            if score >= 0.5:
                pairs.append((score, i, s["spotify_id"], via))
    pairs.sort(key=lambda p: -p[0])
    result = [{"spotify_id": None, "confidence": 0.0, "via": None} for _ in files]
    used_files, used_tracks = set(), set()
    for score, i, sid, via in pairs:
        if i in used_files or sid in used_tracks:
            continue
        used_files.add(i)
        used_tracks.add(sid)
        result[i] = {"spotify_id": sid, "confidence": round(score, 3), "via": via}
    return result


def _album_prefix(album: dict) -> str:
    return library.album_dir_rel(album["artists"], album["name"]) + "/"


def inspect_library(album: dict | None, sp_tracks: list[dict], mapping: list[dict]) -> dict:
    """What the library already holds for this album and what the import would replace."""
    view = {"existing": {}, "remaining": [], "elsewhere": {}, "album_dir": None}
    if album is None:
        return view
    prefix = _album_prefix(album)
    view["album_dir"] = prefix.rstrip("/")
    in_album = "substr(file_path, 1, ?) = ?"
    with db.session() as conn:
        for s in sp_tracks:
            row = conn.execute("SELECT spotify_id, file_path, origin FROM tracks WHERE spotify_id = ?",
                               (s["spotify_id"],)).fetchone()
            if row is None and s.get("isrc"):
                row = conn.execute(f"SELECT spotify_id, file_path, origin FROM tracks WHERE isrc = ? AND {in_album}",
                                   (s["isrc"], len(prefix), prefix)).fetchone()
            if row:
                view["existing"][s["spotify_id"]] = {"rel": row["file_path"], "origin": row["origin"],
                                                     "row_id": row["spotify_id"]}
        mapped = {m["spotify_id"] for m in mapping if m["spotify_id"]}
        claimed = {view["existing"][sid]["row_id"] for sid in mapped if sid in view["existing"]}
        for row in conn.execute(f"SELECT spotify_id, title, file_path, origin FROM tracks WHERE {in_album} "
                                f"ORDER BY file_path", (len(prefix), prefix)):
            if row["spotify_id"] not in claimed:
                view["remaining"].append(dict(row))
        by_id = {s["spotify_id"]: s for s in sp_tracks}
        for sid in mapped:
            isrc = by_id[sid].get("isrc")
            if not isrc:
                continue
            others = conn.execute(f"SELECT file_path, album, origin FROM tracks WHERE isrc = ? AND NOT {in_album}",
                                  (isrc, len(prefix), prefix)).fetchall()
            if others:
                view["elsewhere"][sid] = [dict(o) for o in others]
    return view


def _uploaded_cover(import_id: str) -> Path | None:
    images = [p for p in import_dir(import_id).iterdir() if p.suffix.lower() in tagging.IMAGE_EXTS]
    for preferred in _COVER_NAME_PREFERENCE:
        for p in images:
            if p.stem.lower().startswith(preferred):
                return p
    return images[0] if images else None


def cover_source(import_id: str, album: dict | None, files: list[dict], cd: dict) -> str | None:
    if album and album.get("image"):
        return "spotify"
    if _uploaded_cover(import_id):
        return "upload"
    if any(f["has_picture"] for f in files):
        return "embedded"
    if cd["mb_album_id"]:
        return "coverartarchive"
    return None


def local_cover_bytes(import_id: str, files: list[dict]) -> bytes | None:
    """Cover shipped with the rip: an image file in the upload, else the first embedded picture."""
    uploaded = _uploaded_cover(import_id)
    if uploaded:
        return uploaded.read_bytes()
    for f in files:
        if f["has_picture"]:
            picture = tagging.read_source_file(import_dir(import_id) / f["name"]).get("picture")
            if picture:
                return picture
    return None


def analyze(import_id: str, forced_album: str | None = None) -> dict:
    """Identify the upload and store the proposed mapping.

    Raises:
        ValueError: If the upload holds no readable audio files.
    """
    files, warnings = read_files(import_id)
    if not files:
        raise ValueError("The upload contains no readable audio files.")
    cd = summarize_cd(files)
    previous = (get_import(import_id) or {}).get("analysis") or {}

    candidates, album, sp_tracks, spotify_error = [], None, [], None
    try:
        sp = spotify_client.client()
        if forced_album:
            album, sp_tracks = spotify_client.get_album(sp, forced_album)
            candidates = [{**album, "score": 1.0, "reason": "manual"}]
            candidates += [c for c in previous.get("candidates", []) if c["id"] != album["id"]]
        else:
            candidates = find_candidates(sp, cd, files)
            if candidates:
                album, sp_tracks = spotify_client.get_album(sp, candidates[0]["id"])
    except spotify_client.SpotifyAuthRequired as e:
        spotify_error = str(e)
    except Exception as e:
        spotify_error = f"Spotify lookup failed: {e}"
        log.warning(spotify_error)

    mapping = match_files(files, sp_tracks)
    analysis = {
        "cd": cd,
        "files": files,
        "warnings": warnings,
        "spotify_error": spotify_error,
        "candidates": candidates,
        "album": album,
        "spotify_tracks": sp_tracks,
        "mapping": mapping,
        "library": inspect_library(album, sp_tracks, mapping),
        "cover_source": cover_source(import_id, album, files, cd),
    }
    label = " – ".join(x for x in (cd["artist"], cd["album"]) if x) or f"{len(files)} files"
    _set_status(import_id, "ready", analysis=json.dumps(analysis), label=label)
    return analysis


# --- applying the import -----------------------------------------------------------------

def _bonus_meta(f: dict, album: dict | None, cd: dict) -> dict:
    album_name = (album or {}).get("name") or f["album"] or cd["album"] or "Unknown Album"
    album_artist = (album or {}).get("artists") or f["album_artist"] or f["artist"] or cd["artist"] or "Unknown Artist"
    key = f"{album_artist}|{album_name}|{f['disc_number']}|{f['track_number']}|{f['title']}"
    return {
        # Tracks without a Spotify counterpart still need a stable primary key.
        "spotify_id": "local:" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:20],
        "isrc": f["isrc"] or None,
        "title": f["title"],
        "artist": f["artist"] or album_artist,
        "album_artist": album_artist,
        "album": album_name,
        "album_spotify_id": (album or {}).get("id"),
        "track_number": f["track_number"],
        "disc_number": f["disc_number"],
        "spotify_url": None,
        "cover_url": (album or {}).get("image"),
        "duration_s": f["duration_s"],
        "release_date": (album or {}).get("release_date") or f["release_date"] or cd["release_date"],
        "added_at": None,
    }


def _resolve_cover(import_id: str, analysis: dict) -> bytes | None:
    album = analysis["album"]
    if album and album.get("image"):
        cover = services.download_bytes(album["image"])
        if cover:
            return cover
    cover = local_cover_bytes(import_id, analysis["files"])
    if cover:
        return cover
    if analysis["cd"]["mb_album_id"]:
        return services.fetch_coverart(analysis["cd"]["mb_album_id"])
    return None


def _previous_row(conn, meta: dict, album: dict | None):
    row = conn.execute("SELECT * FROM tracks WHERE spotify_id = ?", (meta["spotify_id"],)).fetchone()
    if row is None and meta.get("isrc") and album:
        prefix = _album_prefix(album)
        row = conn.execute("SELECT * FROM tracks WHERE isrc = ? AND substr(file_path, 1, ?) = ?",
                           (meta["isrc"], len(prefix), prefix)).fetchone()
    return row


def _import_one(import_id: str, f: dict, meta: dict, confidence: float | None, opts: dict,
                cover: bytes | None, album: dict | None) -> dict:
    fmt = opts["cd_format"]
    rel = library.track_rel_path(meta, fmt)
    dest = library.abs_path(rel)
    with db.session() as conn:
        previous = _previous_row(conn, meta, album)

    tmp = library.tmp_path(f".{fmt}")
    try:
        library.transcode(import_dir(import_id) / f["name"], tmp, fmt, opts["cd_opus_bitrate"])
        synced, plain = (services.fetch_lyrics(meta["title"], meta["artist"], meta["album"],
                                               meta.get("duration_s") or f["duration_s"])
                         if opts["fetch_lyrics"] else (None, None))
        isrc = meta.get("isrc") or f["isrc"] or None
        genres = services.fetch_genres(isrc) if opts["fetch_genres"] else []
        meta = {**meta, "isrc": isrc, "added_at": previous["added_at"] if previous is not None else None}
        tagging.write_tags(tmp, meta, plain_lyrics=plain, cover=cover, genres=genres,
                           mark_genre_checked=bool(isrc and opts["fetch_genres"]), origin="cd")

        old_path = library.abs_path(previous["file_path"]) if previous is not None else None
        library.place_file(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)

    new_lrc = dest.with_suffix(".lrc")
    if old_path and old_path != dest:
        old_path.unlink(missing_ok=True)
        # Replacing "01 - X.mp3" by "01 - X.opus" shares the same "01 - X.lrc";
        # only a sidecar under a different name belongs to the old file.
        old_lrc = old_path.with_suffix(".lrc")
        if old_lrc != new_lrc and old_lrc.exists():
            if synced or new_lrc.exists():
                old_lrc.unlink()
            else:
                shutil.move(str(old_lrc), str(new_lrc))
        library.prune_dirs(old_path.parent)
    if synced:
        new_lrc.write_text(synced, encoding="utf-8")
    library.set_mtime_from_iso(dest, meta["added_at"])

    with db.session() as conn:
        upsert_track(conn, meta, rel, origin="cd", resolved_via="cd", youtube_url=None, confidence=confidence,
                     source_label=previous["source"] if previous is not None else "CD import", previous=previous)
        if previous is not None and previous["spotify_id"] != meta["spotify_id"]:
            conn.execute("UPDATE OR IGNORE source_tracks SET track_id = ? WHERE track_id = ?",
                         (meta["spotify_id"], previous["spotify_id"]))
            conn.execute("DELETE FROM source_tracks WHERE track_id = ?", (previous["spotify_id"],))
            conn.execute("DELETE FROM tracks WHERE spotify_id = ?", (previous["spotify_id"],))
        resolve_issues(conn, meta["spotify_id"], ("DOWNLOAD", "ERROR", "MATCH_UNCERTAIN"))
    return {"rel": rel, "previous": previous["file_path"] if previous is not None else None,
            "previous_origin": previous["origin"] if previous is not None else None}


def _starred_keys() -> set[tuple[str, str, str]]:
    return {(s.get("title", ""), s.get("album", ""), s.get("suffix", ""))
            for s in services.navidrome_starred_songs()}


def _restore_stars(replaced: list[tuple[dict, str]], before: set, fmt: str):
    """Re-star replaced songs if Navidrome did not carry the star over to the new file.

    Navidrome >= 0.55 usually keeps annotations when a file is replaced by an
    identically tagged one; this is the safety net for when it does not.
    """
    was_starred = [(meta, old_suffix) for meta, old_suffix in replaced
                   if (meta["title"], meta["album"], old_suffix) in before]
    if not was_starred:
        return
    log.info("Waiting for Navidrome scan to check favourites of replaced tracks...")
    services.navidrome_scan_and_wait()
    after = _starred_keys()
    restored = 0
    for meta, _ in was_starred:
        if (meta["title"], meta["album"], fmt) in after:
            continue
        song_id = services.navidrome_find_song(meta["title"], meta["artist"], meta["album"])
        if song_id and services.navidrome_star(song_id):
            restored += 1
    log.info(f"Favourites: {len(was_starred) - restored} carried over by Navidrome, {restored} re-starred.")


def apply(import_id: str, decisions: dict[int, str], reporter: Reporter) -> dict:
    """Run the confirmed import. ``decisions`` maps file index -> Spotify id, 'bonus' or 'skip'."""
    record = get_import(import_id)
    if record is None or record["analysis"] is None:
        raise ValueError("Import not found or not analysed")
    analysis = record["analysis"]
    files, album, cd = analysis["files"], analysis["album"], analysis["cd"]
    sp_by_id = {t["spotify_id"]: t for t in analysis["spotify_tracks"]}
    opts = settings.all_settings()
    cover = _resolve_cover(import_id, analysis)
    stars_before = _starred_keys() if config.navidrome_configured() else set()

    selected = [(i, decisions.get(i, "skip")) for i in range(len(files))]
    selected = [(i, choice) for i, choice in selected if choice != "skip"]
    stats = {"imported": 0, "replaced": 0, "replaced_cd": 0, "bonus": 0, "skipped": len(files) - len(selected),
             "failed": 0, "format": opts["cd_format"]}
    replaced: list[tuple[dict, str]] = []
    album_dirs: set[Path] = set()
    reporter.set_total(len(selected))

    for i, choice in selected:
        reporter.check_cancel()
        f = files[i]
        if choice == "bonus":
            meta, confidence = _bonus_meta(f, album, cd), None
        elif choice in sp_by_id:
            meta, confidence = dict(sp_by_id[choice]), analysis["mapping"][i]["confidence"] or None
        else:
            log.warning(f"Unknown mapping {choice!r} for {f['name']}, skipped.")
            stats["skipped"] += 1
            continue
        try:
            result = _import_one(import_id, f, meta, confidence, opts, cover, album)
            stats["imported"] += 1
            if choice == "bonus":
                stats["bonus"] += 1
            if result["previous"]:
                stats["replaced_cd" if result["previous_origin"] == "cd" else "replaced"] += 1
                replaced.append((meta, Path(result["previous"]).suffix.lstrip(".")))
            album_dirs.add(library.abs_path(result["rel"]).parent)
            log.info(f"Imported {f['name']} -> {result['rel']}"
                     + (f" (replaces {result['previous']})" if result["previous"] else ""))
        except JobCancelled:
            raise
        except Exception as e:
            stats["failed"] += 1
            log.error(f"Import of {f['name']} failed: {e}")
        reporter.advance(meta["title"])

    for directory in album_dirs:
        library.ensure_cover_file(directory, cover)

    if config.navidrome_configured():
        if stars_before and replaced:
            _restore_stars(replaced, stars_before, opts["cd_format"])
        elif stats["imported"] and opts["navidrome_rescan"]:
            services.navidrome_start_scan()

    if stats["failed"]:
        _set_status(import_id, "failed")
    else:
        shutil.rmtree(import_dir(import_id), ignore_errors=True)
        _set_status(import_id, "done")
    return stats
