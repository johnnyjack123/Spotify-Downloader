"""Library check: match downloaded tracks again and let the user replace wrong recordings.

A check only stores suggestions. Files are touched by ``reload`` alone, and
only for suggestions the user confirmed.
"""

import json
import logging
import time

from . import config, db, matching, pipeline, services, settings, youtube
from .jobs import Reporter

log = logging.getLogger("spotify2repo")

CHECK_JOB = "check_library"
RELOAD_JOB = "reload_matches"

_RETRY_DELAY_S = 5
# YouTube is blocking us or down; going on would only prolong a block.
_MAX_CONSECUTIVE_FAILURES = 5

# Tracks whose link was chosen by the user are left alone, as are CD rips.
_CHECKABLE = ("t.origin = 'youtube' AND COALESCE(t.resolved_via, '') != 'override' "
              "AND NOT EXISTS (SELECT 1 FROM overrides o WHERE o.spotify_id = t.spotify_id)")
# A result is void once the track was downloaded from another link.
_CURRENT = f"{_CHECKABLE} AND c.old_url IS t.youtube_url"


# --- check --------------------------------------------------------------------

def _with_retry(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except youtube.LookupFailed as e:
        log.warning(f"{e} - trying again in {_RETRY_DELAY_S}s.")
        time.sleep(_RETRY_DELAY_S)
        return fn(*args, **kwargs)


def _compare(row, match: youtube.Match) -> tuple[str | None, dict | None]:
    """Compare the current link of a track with its new match.

    Returns:
        ``(reason, old_info)``. ``reason`` is ``None`` if the current link is
        fine, otherwise 'different', 'video' (music video or user upload
        instead of the studio recording), 'gone' or 'no_link'.
    """
    old_id = youtube.video_id(row["youtube_url"])
    if old_id is None:
        return "no_link", None
    if old_id == youtube.video_id(match.url):
        return None, None
    if row["resolved_via"] == "isrc" and match.via == "isrc":
        return None, None
    old = _with_retry(youtube.lookup, old_id)
    if old is None:
        return "gone", None
    same = matching.same_recording(old, match.info)
    is_studio = old["videoType"] == youtube.STUDIO_AUDIO
    if same and (is_studio or match.info.get("videoType") != youtube.STUDIO_AUDIO):
        return None, old
    if match.via != "isrc":
        # Without an ISRC the new match is a guess as well and has to be the better one.
        old_score = matching.score(old, dict(row))
        if (old_score if is_studio else min(old_score, matching.UNCERTAIN_CAP)) >= match.confidence:
            return None, old
    return ("video" if same else "different"), old


def _is_rejected(conn, track_id: str, match: youtube.Match) -> bool:
    """Whether the user already declined this recording, no matter on which release it was offered."""
    rows = conn.execute("SELECT youtube_url, info FROM match_rejections WHERE track_id = ?", (track_id,)).fetchall()
    return any(youtube.video_id(r["youtube_url"]) == youtube.video_id(match.url)
               or matching.same_recording(json.loads(r["info"] or "{}"), match.info) for r in rows)


def _check_track(row) -> str:
    match = _with_retry(youtube.find, dict(row), strict=True)
    reason, old = _compare(row, match) if match else (None, None)
    with db.session() as conn:
        if match is None:
            status = "no_match"
        elif reason is None:
            status = "ok"
        else:
            status = "rejected" if _is_rejected(conn, row["spotify_id"], match) else "mismatch"
        conn.execute(
            "INSERT OR REPLACE INTO match_checks (track_id, status, reason, old_url, old_info, new_url, new_info, "
            "confidence, via, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (row["spotify_id"], status, reason, row["youtube_url"], json.dumps(old) if old else None,
             match.url if match else None, json.dumps(match.info) if match else None,
             match.confidence if match else None, match.via if match else None, db.now_iso()))
    return status


def check(reporter: Reporter) -> dict:
    """Match every downloaded track again and store where the result differs.

    The tracks checked longest ago come first, so a cancelled run is
    effectively continued by the next one.

    Raises:
        RuntimeError: If YouTube Music fails for several tracks in a row.
    """
    with db.session() as conn:
        rows = conn.execute(f"SELECT t.* FROM tracks t LEFT JOIN match_checks c ON c.track_id = t.spotify_id "
                            f"WHERE {_CHECKABLE} ORDER BY COALESCE(c.checked_at, ''), t.artist, t.album, t.track_number"
                            ).fetchall()
    log.info(f"Checking {len(rows)} downloaded track(s); CD tracks and tracks with an override are skipped.")
    counts = {"checked": 0, "mismatch": 0, "no_match": 0, "rejected": 0, "unchecked": 0}
    reporter.set_total(len(rows))
    failures = 0
    for row in rows:
        reporter.check_cancel()
        label = f"{row['artist']} – {row['title']}"
        try:
            status = _check_track(row)
            failures = 0
            counts["checked"] += 1
            if status != "ok":
                counts[status] += 1
                log.info(f"{status}: {label}")
        except Exception as e:
            log.error(f"Could not check '{label}': {e}")
            counts["unchecked"] += 1
            failures += isinstance(e, youtube.LookupFailed)
            if failures >= _MAX_CONSECUTIVE_FAILURES:
                raise RuntimeError(f"YouTube Music is not reachable ({e}). Results so far are kept, "
                                   "start the check again later to continue.") from e
        reporter.advance(label)
    return counts


# --- results ------------------------------------------------------------------

def results(status: str) -> list[dict]:
    """Current results with the given status, including the track's library data."""
    with db.session() as conn:
        rows = conn.execute(
            f"SELECT t.title, t.artist, t.album, t.duration_s, t.file_path, t.spotify_url, c.* FROM match_checks c "
            f"JOIN tracks t ON t.spotify_id = c.track_id WHERE c.status = ? AND {_CURRENT} "
            f"ORDER BY t.artist COLLATE NOCASE, t.album COLLATE NOCASE, t.disc_number, t.track_number", (status,)).fetchall()
    return [{**dict(r), "old_info": json.loads(r["old_info"] or "null"), "new_info": json.loads(r["new_info"] or "null")}
            for r in rows]


def overview() -> dict:
    """Number of checkable and checked tracks and the time of the latest result."""
    with db.session() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM tracks t WHERE {_CHECKABLE}").fetchone()[0]
        checked, last = conn.execute(f"SELECT COUNT(*), MAX(c.checked_at) FROM match_checks c "
                                     f"JOIN tracks t ON t.spotify_id = c.track_id WHERE {_CURRENT}").fetchone()
    return {"total": total, "checked": checked, "last": last}


def open_count(conn) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM match_checks c JOIN tracks t ON t.spotify_id = c.track_id "
                        f"WHERE c.status = 'mismatch' AND {_CURRENT}").fetchone()[0]


def _open_suggestion(conn, track_id: str, new_url: str):
    """The check result, unless it changed or was dealt with since the user saw it."""
    return conn.execute(f"SELECT c.* FROM match_checks c JOIN tracks t ON t.spotify_id = c.track_id "
                        f"WHERE c.track_id = ? AND c.new_url = ? AND c.status = 'mismatch' AND {_CURRENT}",
                        (track_id, new_url)).fetchone()


# --- decisions ----------------------------------------------------------------

def reject(picks: list[tuple[str, str]]) -> int:
    """Remember suggestions as declined so that later checks do not report them again."""
    count = 0
    with db.session() as conn:
        for track_id, new_url in picks:
            suggestion = _open_suggestion(conn, track_id, new_url)
            if suggestion is None:
                continue
            conn.execute("INSERT OR REPLACE INTO match_rejections (track_id, youtube_url, info, created_at) "
                         "VALUES (?, ?, ?, ?)", (track_id, new_url, suggestion["new_info"], db.now_iso()))
            conn.execute("UPDATE match_checks SET status = 'rejected' WHERE track_id = ?", (track_id,))
            count += 1
    return count


def restore(track_id: str):
    """Undo ``reject`` for a track."""
    with db.session() as conn:
        conn.execute("DELETE FROM match_rejections WHERE track_id = ?", (track_id,))
        conn.execute("UPDATE match_checks SET status = 'mismatch' WHERE track_id = ? AND status = 'rejected'", (track_id,))


def _reload_one(track_id: str, new_url: str, opts: dict, stats: pipeline.SyncStats, covers: pipeline.CoverCache) -> bool:
    with db.session() as conn:
        suggestion = _open_suggestion(conn, track_id, new_url)
        row = conn.execute("SELECT * FROM tracks WHERE spotify_id = ?", (track_id,)).fetchone()
    if suggestion is None:
        log.info(f"Skipping {track_id}: the suggestion is no longer current.")
        return False
    match = youtube.Match(new_url, suggestion["confidence"], suggestion["via"])
    if not pipeline.download_track(dict(row), row, match, row["source"], opts, stats, covers):
        log.error(f"Download failed, keeping the current file: {row['file_path']}")
        return False
    with db.session() as conn:
        # A new download normally clears the cleanup state, but here the track itself did not change.
        conn.execute("UPDATE tracks SET removal_state = ?, removal_note = ? WHERE spotify_id = ?",
                     (row["removal_state"], row["removal_note"], track_id))
        conn.execute("UPDATE match_checks SET status = 'ok', reason = NULL, old_url = new_url, old_info = new_info "
                     "WHERE track_id = ?", (track_id,))
    log.info(f"Replaced: {row['artist']} – {row['title']}")
    return True


def reload(picks: list[tuple[str, str]], reporter: Reporter) -> dict:
    """Download confirmed suggestions and replace the current files.

    Args:
        picks: ``(track_id, new_url)`` as confirmed by the user.
    """
    opts, stats, covers = settings.all_settings(), pipeline.SyncStats(), pipeline.CoverCache()
    reporter.set_total(len(picks))
    replaced = 0
    try:
        for track_id, new_url in picks:
            reporter.check_cancel()
            try:
                replaced += _reload_one(track_id, new_url, opts, stats, covers)
            except Exception as e:
                log.error(f"Unexpected error for {track_id}: {e}")
                stats.failed += 1
            reporter.advance()
    finally:
        # Also after a cancellation: the files replaced so far are new to Navidrome.
        if replaced and opts["navidrome_rescan"] and config.navidrome_configured():
            services.navidrome_start_scan()
    return {"reloaded": replaced, "failed": stats.failed, "outdated": len(picks) - replaced - stats.failed}
