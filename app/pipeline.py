"""Spotify -> library synchronization: download missing tracks and keep existing ones tidy.

Album Artist vs Track Artist: folder placement and the album-artist tag both
use Spotify's album-level artist credit, so Navidrome groups albums correctly
even when individual tracks feature other artists. Already-downloaded tracks
are moved/retagged to match on every sync.

CD-imported tracks (origin 'cd') are never re-downloaded or replaced by a
sync; they only get their metadata refreshed.
"""

import json
import logging
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from . import config, db, library, services, settings, spotify_client, tagging, youtube
from .jobs import JobCancelled, Reporter

log = logging.getLogger("spotify2repo")


@dataclass
class SyncStats:
    new: int = 0
    skipped: int = 0
    failed: int = 0
    invalid: int = 0
    backfilled: int = 0
    moved: int = 0
    overridden: int = 0
    starred: int = 0
    removal_suggested: int = 0

    def add(self, other: "SyncStats"):
        for key, value in asdict(other).items():
            setattr(self, key, getattr(self, key) + value)


# --- issues -------------------------------------------------------------------

def log_issue(conn, track: dict, category: str, detail: str):
    """Record a problem once per (track, category); repeated syncs only refresh it."""
    sid = track.get("spotify_id")
    row = conn.execute("SELECT id FROM issues WHERE spotify_id IS ? AND category = ? AND resolved = 0",
                       (sid, category)).fetchone()
    if row:
        conn.execute("UPDATE issues SET detail = ?, updated_at = ? WHERE id = ?", (detail, db.now_iso(), row["id"]))
    else:
        conn.execute("INSERT INTO issues (spotify_id, category, artist, title, spotify_url, detail, created_at, updated_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (sid, category, track.get("artist"), track.get("title"), track.get("spotify_url"), detail,
                      db.now_iso(), db.now_iso()))


def resolve_issues(conn, spotify_id: str, categories: tuple[str, ...]):
    conn.execute(f"UPDATE issues SET resolved = 1, updated_at = ? WHERE spotify_id = ? AND resolved = 0 "
                 f"AND category IN ({','.join('?' * len(categories))})", (db.now_iso(), spotify_id, *categories))


def _issue(track: dict, category: str, detail: str):
    with db.session() as conn:
        log_issue(conn, track, category, detail)


# --- library rows ---------------------------------------------------------------

def find_existing(conn, track: dict):
    """Return ``(row, matched_by)`` where matched_by is 'id', 'isrc' or None."""
    row = conn.execute("SELECT * FROM tracks WHERE spotify_id = ?", (track["spotify_id"],)).fetchone()
    if row:
        return row, "id"
    if track.get("isrc"):
        row = conn.execute("SELECT * FROM tracks WHERE isrc = ? ORDER BY origin = 'cd' DESC LIMIT 1",
                           (track["isrc"],)).fetchone()
        if row:
            return row, "isrc"
    return None, None


def update_track_meta(conn, row_id: str, track: dict):
    conn.execute(
        "UPDATE tracks SET title = ?, artist = ?, album = ?, album_artist = ?, track_number = ?, disc_number = ?, "
        "isrc = COALESCE(?, isrc), album_spotify_id = COALESCE(?, album_spotify_id), release_date = ?, "
        "duration_s = ?, cover_url = COALESCE(?, cover_url), spotify_url = ?, updated_at = ? WHERE spotify_id = ?",
        (track["title"], track["artist"], track["album"], track.get("album_artist"), track.get("track_number"),
         track.get("disc_number"), track.get("isrc"), track.get("album_spotify_id"), track.get("release_date"),
         track.get("duration_s"), track.get("cover_url"), track.get("spotify_url"), db.now_iso(), row_id))


def upsert_track(conn, track: dict, rel: str, *, origin: str, resolved_via: str, youtube_url: str | None,
                 confidence: float | None, source_label: str, previous=None):
    """Insert or replace a library row, carrying over history fields from ``previous``."""
    prev = dict(previous) if previous is not None else {}
    conn.execute(
        "INSERT OR REPLACE INTO tracks (spotify_id, isrc, title, artist, album, album_artist, track_number, "
        "disc_number, album_spotify_id, release_date, duration_s, cover_url, spotify_url, youtube_url, resolved_via, "
        "file_path, source, added_at, downloaded_at, origin, match_confidence, removal_state, removal_note, "
        "navidrome_starred, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, "
        "NULL, ?, ?)",
        (track["spotify_id"], track.get("isrc"), track["title"], track["artist"], track["album"],
         track.get("album_artist"), track.get("track_number"), track.get("disc_number"), track.get("album_spotify_id"),
         track.get("release_date"), track.get("duration_s"), track.get("cover_url"), track.get("spotify_url"),
         youtube_url, resolved_via, rel, prev.get("source") or source_label,
         track.get("added_at") or prev.get("added_at"), db.now_iso(), origin, confidence,
         prev.get("navidrome_starred"), db.now_iso()))


def needs_backfill(existing: dict, track: dict) -> bool:
    checks = [
        ("title", track.get("title")),
        ("artist", track.get("artist")),
        ("album_artist", track.get("album_artist")),
        ("album", track.get("album")),
        ("track_number", str(track["track_number"]) if track.get("track_number") else None),
        ("disc_number", str(track["disc_number"]) if track.get("disc_number") else None),
        ("isrc", track.get("isrc")),
        ("date", track.get("release_date")),
    ]
    if any(value and not existing.get(field) for field, value in checks):
        return True
    return bool(track.get("isrc") and not existing.get("genre") and not existing.get("genre_checked"))


def reorganize(conn, row, track: dict) -> str:
    """Move an existing file to the path its current Spotify metadata implies; returns the new relative path."""
    old_rel = row["file_path"]
    ext = Path(old_rel).suffix.lstrip(".") or settings.get("output_format")
    new_rel = library.track_rel_path(track, ext)
    if new_rel == old_rel:
        return old_rel
    old_abs, new_abs = library.abs_path(old_rel), library.abs_path(new_rel)
    if not old_abs.exists():
        return old_rel
    if new_abs.exists():
        log.warning(f"Not moving {old_rel}: target {new_rel} already exists.")
        return old_rel
    new_abs.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.move(str(old_abs), str(new_abs))
        if old_abs.with_suffix(".lrc").exists():
            shutil.move(str(old_abs.with_suffix(".lrc")), str(new_abs.with_suffix(".lrc")))
    except OSError as e:
        log.error(f"Could not move {old_rel} -> {new_rel}: {e}")
        return old_rel
    conn.execute("UPDATE tracks SET file_path = ? WHERE spotify_id = ?", (new_rel, row["spotify_id"]))
    log.info(f"Re-filed (album artist correction): {old_rel} -> {new_rel}")
    old_cover = library.find_cover(old_abs.parent)
    if old_cover and not library.find_cover(new_abs.parent):
        shutil.copy2(old_cover, new_abs.parent / old_cover.name)
    library.prune_dirs(old_abs.parent)
    return new_rel


# --- per-track processing ---------------------------------------------------------

class CoverCache:
    def __init__(self):
        self._data: dict[str, bytes | None] = {}

    def get(self, url: str | None) -> bytes | None:
        if not url:
            return None
        if url not in self._data:
            if len(self._data) > 32:
                self._data.clear()
            self._data[url] = services.download_bytes(url)
        return self._data[url]


def _handle_existing(row, matched_by: str, track: dict, opts: dict, stats: SyncStats) -> str:
    # An ISRC match on a different Spotify ID is the same recording released
    # elsewhere (single vs album). Moving/retagging it would make the file
    # flip between both folders on alternating syncs, so leave it alone.
    if matched_by != "id":
        stats.skipped += 1
        return row["spotify_id"]
    with db.session() as conn:
        rel = reorganize(conn, row, track)
        if rel != row["file_path"]:
            stats.moved += 1
        path = library.abs_path(rel)
        if path.exists():
            existing_tags = tagging.read_library_tags(path)
            if existing_tags and needs_backfill(existing_tags, track):
                genres, mark = None, False
                if (opts["fetch_genres"] and track.get("isrc") and not existing_tags.get("genre")
                        and not existing_tags.get("genre_checked")):
                    genres, mark = services.fetch_genres(track["isrc"]), True
                meta = {**track, "added_at": track.get("added_at") or row["added_at"]}
                if tagging.write_tags(path, meta, genres=genres, mark_genre_checked=mark, keep_mtime=True):
                    stats.backfilled += 1
        update_track_meta(conn, row["spotify_id"], track)
    stats.skipped += 1
    return row["spotify_id"]


def download_track(track: dict, previous, chosen: youtube.Match | None, source_label: str, opts: dict,
                   stats: SyncStats, covers: CoverCache) -> str | None:
    """Download a track and record it in the library.

    Args:
        track: Pipeline track dict.
        previous: Library row to replace. Its file stays untouched until the
            new one is completely downloaded.
        chosen: Video picked or confirmed by the user; ``None`` searches for one.

    Returns:
        The library id, or ``None`` on failure (reported as an issue).
    """
    fmt = opts["output_format"]
    rel = library.track_rel_path(track, fmt)
    if previous is not None and rel != previous["file_path"] and library.abs_path(rel).exists():
        # Like reorganize(): the path is taken by another track, so stay where the old file is.
        rel = Path(previous["file_path"]).with_suffix(f".{fmt}").as_posix()
    dest = library.abs_path(rel)

    match = chosen
    if match is None:
        match = youtube.find(track)
        if match is None:
            _issue(track, "DOWNLOAD", "This recording was not found on YouTube Music, only other songs or versions "
                                      "at best (and no override)")
            stats.failed += 1
            return None
    url, confidence, via = match.url, match.confidence, match.via
    uncertain = chosen is None and confidence < opts["match_warn_threshold"]
    if uncertain:
        _issue(track, "MATCH_UNCERTAIN", f"Confidence only {confidence:.2f}, please check: {url}")

    old_path = library.abs_path(previous["file_path"]) if previous is not None else None
    if not youtube.download(url, dest, fmt):
        _issue(track, "DOWNLOAD", f"yt-dlp download failed ({url}, via {via})")
        stats.failed += 1
        return None
    if old_path and old_path != dest:
        library.remove_with_sidecars(old_path, replaced_by=dest)
        library.prune_dirs(old_path.parent)

    plain_lyrics = None
    if opts["fetch_lyrics"]:
        synced, plain_lyrics = services.fetch_lyrics(track["title"], track["artist"], track["album"],
                                                     track.get("duration_s"))
        if synced:
            dest.with_suffix(".lrc").write_text(synced, encoding="utf-8")
        else:
            _issue(track, "LYRICS", "Only unsynced lyrics found (no .lrc written)" if plain_lyrics
                   else "No lyrics found on LRCLIB")
    genres = services.fetch_genres(track.get("isrc")) if opts["fetch_genres"] else []
    cover = covers.get(track.get("cover_url"))
    added_at = track.get("added_at") or (previous["added_at"] if previous is not None else None)
    tagging.write_tags(dest, {**track, "added_at": added_at}, plain_lyrics=plain_lyrics, cover=cover, genres=genres,
                       mark_genre_checked=bool(track.get("isrc") and opts["fetch_genres"]), origin="youtube")
    library.set_mtime_from_iso(dest, added_at)
    library.ensure_cover_file(dest.parent, cover)

    with db.session() as conn:
        upsert_track(conn, track, rel, origin="youtube", resolved_via=via, youtube_url=url,
                     confidence=round(confidence, 3), source_label=source_label, previous=previous)
        resolve_issues(conn, track["spotify_id"],
                       ("DOWNLOAD", "ERROR") if uncertain else ("DOWNLOAD", "ERROR", "MATCH_UNCERTAIN"))
    stats.new += 1
    if via == "override":
        stats.overridden += 1
    return track["spotify_id"]


def process_tracks(tracks: list[dict], source_label: str, reporter: Reporter) -> tuple[SyncStats, list[tuple[str, str | None]]]:
    """Bring every track into the library.

    Returns:
        The stats and ``(library_track_id, added_at)`` for every track now in
        the library, in source order. The library id can differ from the
        source's Spotify id when the recording was matched by ISRC.
    """
    opts = settings.all_settings()
    with db.session() as conn:
        overrides = {r["spotify_id"]: r["youtube_url"] for r in conn.execute("SELECT * FROM overrides")}
    stats, entries, covers = SyncStats(), [], CoverCache()
    reporter.set_total(len(tracks))

    for track in tracks:
        reporter.check_cancel()
        label = f"{track.get('artist') or '?'} – {track.get('title') or '?'}"
        try:
            if not track["title"].strip() or not track["artist"].strip():
                _issue(track, "INVALID_METADATA", "Spotify returned an empty title/artist (region-locked or "
                                                  "removed from the catalog?) - check the link manually")
                stats.invalid += 1
                continue
            with db.session() as conn:
                row, matched_by = find_existing(conn, track)
            override_url = overrides.get(track["spotify_id"])
            redownload = (row is not None and matched_by == "id" and override_url and row["origin"] != "cd"
                          and row["youtube_url"] != override_url)
            if row is not None and override_url and row["origin"] == "cd":
                log.info(f"Ignoring override for '{label}': the library has the CD version.")
            if row is not None and not redownload:
                lib_id = _handle_existing(row, matched_by, track, opts, stats)
            else:
                if redownload:
                    log.info(f"Override for '{label}' - downloading again.")
                chosen = youtube.Match(override_url, 1.0, "override") if override_url else None
                lib_id = download_track(track, row if redownload else None, chosen, source_label, opts, stats, covers)
            if lib_id:
                entries.append((lib_id, track.get("added_at")))
        except JobCancelled:
            raise
        except Exception as e:
            log.error(f"Unexpected error for '{label}': {e}")
            _issue(track, "ERROR", str(e))
            stats.failed += 1
        finally:
            reporter.advance(label)
    return stats, entries


# --- sources ------------------------------------------------------------------------

def source_label(kind: str, name: str) -> str:
    # Same labels the CLI stored in tracks.source, so old and new rows read alike.
    if kind == "liked":
        return spotify_client.LIKED_SONGS_LABEL
    return {"playlist": "Playlist", "album": "Album", "track": "Track"}.get(kind, kind) + f": {name}"


def load_source(sp, src) -> tuple[list[dict], str, str | None]:
    kind, sid = src["kind"], src["spotify_id"]
    if kind == "liked":
        log.info("Loading Liked Songs...")
        return spotify_client.get_liked_songs(sp), spotify_client.LIKED_SONGS_LABEL, None
    if kind == "playlist":
        meta = spotify_client.get_playlist_meta(sp, sid)
        log.info(f"Loading playlist '{meta['name']}'...")
        return spotify_client.get_playlist_tracks(sp, sid), meta["name"], meta["image"]
    if kind == "album":
        summary, tracks = spotify_client.get_album(sp, sid)
        log.info(f"Loading album '{summary['name']}' by {summary['artists']}...")
        return tracks, f"{summary['artists']} – {summary['name']}", summary["image"]
    if kind == "track":
        track = spotify_client.get_track(sp, sid)
        if not track:
            return [], sid, None
        return [track], f"{track['artist']} – {track['title']}", track.get("cover_url")
    raise ValueError(f"Unknown source kind {kind!r}")


def _chunks(items: list, size: int = 500):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def update_membership(src, entries: list[tuple[str, str | None]]) -> tuple[int, set[str]]:
    """Store the source's current track set and flag tracks that vanished from Spotify.

    Returns:
        Number of new deletion suggestions and the ids newly added to this source.
    """
    with db.session() as conn:
        prev = {r["track_id"] for r in conn.execute("SELECT track_id FROM source_tracks WHERE source_id = ?", (src["id"],))}
        curr = {tid for tid, _ in entries}
        if prev and not curr:
            # Far more likely an API hiccup than the user emptying the playlist.
            log.warning("Source returned no tracks; keeping the previous snapshot.")
            return 0, set()
        suggested = 0
        if src["kind"] in ("liked", "playlist"):
            note = json.dumps({"source": src["name"], "date": db.now_iso()})
            for tid in prev - curr:
                if conn.execute("SELECT 1 FROM source_tracks WHERE track_id = ? AND source_id != ?",
                                (tid, src["id"])).fetchone():
                    continue
                suggested += conn.execute(
                    "UPDATE tracks SET removal_state = 'suggested', removal_note = ? "
                    "WHERE spotify_id = ? AND removal_state IS NULL AND origin != 'cd'", (note, tid)).rowcount
        for chunk in _chunks(list(curr)):
            conn.execute(f"UPDATE tracks SET removal_state = NULL, removal_note = NULL WHERE removal_state = 'suggested' "
                         f"AND spotify_id IN ({','.join('?' * len(chunk))})", chunk)
        conn.execute("DELETE FROM source_tracks WHERE source_id = ?", (src["id"],))
        conn.executemany("INSERT OR IGNORE INTO source_tracks (source_id, track_id, added_at) VALUES (?, ?, ?)",
                         [(src["id"], tid, added) for tid, added in entries])
    if suggested:
        log.info(f"{suggested} track(s) no longer on Spotify - offered for deletion on the cleanup page.")
    return suggested, curr - prev


def star_liked(entries: list[tuple[str, str | None]], newly_added: set[str], reporter: Reporter) -> int:
    """Star new Liked Songs on Navidrome in Spotify "added_at" order (oldest first).

    Navidrome records dateLoved at the moment of the star call, so starring in
    Spotify order makes "recently starred" views match the Spotify order.
    Tracks Navidrome has not indexed yet stay pending and are retried next sync.
    """
    if not config.navidrome_configured() or not settings.get("auto_star_liked"):
        return 0
    ids = [tid for tid, _ in entries]
    with db.session() as conn:
        pending = set()
        for chunk in _chunks(ids):
            pending |= {r["spotify_id"] for r in conn.execute(
                f"SELECT spotify_id FROM tracks WHERE navidrome_starred = 0 AND spotify_id IN ({','.join('?' * len(chunk))})",
                chunk)}
    to_star = newly_added | pending
    if not to_star:
        return 0
    added_at = {tid: added for tid, added in entries}
    ordered = sorted(to_star, key=lambda tid: added_at.get(tid) or "")
    log.info(f"Starring {len(ordered)} Liked Song(s) on Navidrome; waiting for its library scan first...")
    reporter.note("Navidrome scan")
    services.navidrome_scan_and_wait()
    reporter.set_total(len(ordered))
    starred = 0
    for tid in ordered:
        reporter.check_cancel()
        with db.session() as conn:
            row = conn.execute("SELECT title, artist, album FROM tracks WHERE spotify_id = ?", (tid,)).fetchone()
        ok = False
        if row:
            song_id = services.navidrome_find_song(row["title"], row["artist"], row["album"])
            ok = bool(song_id and services.navidrome_star(song_id))
            # Keeps dateLoved strictly increasing in the intended order.
            time.sleep(0.05)
        with db.session() as conn:
            conn.execute("UPDATE tracks SET navidrome_starred = ? WHERE spotify_id = ?", (1 if ok else 0, tid))
        starred += ok
        reporter.advance(row["title"] if row else tid)
    log.info(f"Starred {starred} of {len(ordered)} on Navidrome (the rest is retried next sync).")
    return starred


def sync_source(source_id: int, reporter: Reporter, sp=None) -> SyncStats:
    with db.session() as conn:
        src = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    if src is None:
        raise ValueError(f"Source {source_id} not found")
    sp = sp or spotify_client.client()
    tracks, name, image = load_source(sp, src)
    with db.session() as conn:
        conn.execute("UPDATE sources SET name = ?, image_url = COALESCE(?, image_url) WHERE id = ?", (name, image, source_id))
        src = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    label = source_label(src["kind"], name)
    log.info(f"{len(tracks)} tracks loaded ({label}).")

    stats, entries = process_tracks(tracks, label, reporter)
    stats.removal_suggested, newly_added = update_membership(src, entries)
    if src["kind"] == "liked":
        stats.starred = star_liked(entries, newly_added, reporter)
    if stats.new and settings.get("navidrome_rescan") and config.navidrome_configured():
        services.navidrome_start_scan()

    with db.session() as conn:
        conn.execute("UPDATE sources SET last_synced_at = ?, last_status = ? WHERE id = ?",
                     (db.now_iso(), json.dumps(asdict(stats)), source_id))
    log.info(f"Done with {label}: {asdict(stats)}")
    return stats


def sync_subscribed(reporter: Reporter) -> SyncStats:
    with db.session() as conn:
        sources = conn.execute("SELECT * FROM sources WHERE subscribed = 1 ORDER BY kind = 'liked' DESC, id").fetchall()
    total = SyncStats()
    if not sources:
        log.info("No subscriptions configured.")
        return total
    sp = spotify_client.client()
    for src in sources:
        reporter.check_cancel()
        try:
            total.add(sync_source(src["id"], reporter, sp))
        except (JobCancelled, spotify_client.SpotifyAuthRequired):
            raise
        except Exception as e:
            log.error(f"Sync of '{src['name']}' failed: {e}")
            with db.session() as conn:
                conn.execute("UPDATE sources SET last_synced_at = ?, last_status = ? WHERE id = ?",
                             (db.now_iso(), json.dumps({"error": str(e)}), src["id"]))
    return total


def retry_track(spotify_id: str, reporter: Reporter) -> SyncStats:
    sp = spotify_client.client()
    track = spotify_client.get_track(sp, spotify_id)
    if not track:
        raise ValueError(f"Track {spotify_id} not available on Spotify")
    stats, _ = process_tracks([track], "Override", reporter)
    if stats.new and settings.get("navidrome_rescan") and config.navidrome_configured():
        services.navidrome_start_scan()
    return stats


def delete_track(track_id: str):
    """Remove a track's files and every database reference to it."""
    with db.session() as conn:
        row = conn.execute("SELECT * FROM tracks WHERE spotify_id = ?", (track_id,)).fetchone()
        if row is None:
            return
        path = library.abs_path(row["file_path"])
        library.remove_with_sidecars(path)
        library.prune_dirs(path.parent)
        conn.execute("DELETE FROM source_tracks WHERE track_id = ?", (track_id,))
        conn.execute("DELETE FROM match_checks WHERE track_id = ?", (track_id,))
        conn.execute("DELETE FROM match_rejections WHERE track_id = ?", (track_id,))
        conn.execute("DELETE FROM tracks WHERE spotify_id = ?", (track_id,))
    log.info(f"Deleted {row['file_path']}")
