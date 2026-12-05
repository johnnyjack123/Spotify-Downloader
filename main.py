#!/usr/bin/env python3
"""Command-line entry point. The web server (``uvicorn app.web.server:app``) is the main interface;
this CLI runs the same pipeline for scripting and debugging, e.g. via ``docker compose exec``.

    python main.py --playlist "Roadtrip Mix"
    python main.py --playlist "Liked Songs"
    python main.py --album "Album Name"            # or a Spotify album URL/URI
    python main.py --link <spotify url>            # track, album or playlist
    python main.py --sync-all                      # every subscribed source
    python main.py --playlist X --use-overrides    # import <MUSIC_DIR>/overrides.txt first
"""

import argparse
import logging
import os
import sys
from pathlib import Path

from tqdm import tqdm

from app import config, db, spotify_client
from app.jobs import LOG_FORMAT, Reporter
from app.pipeline import sync_source, sync_subscribed

log = logging.getLogger("spotify2repo")


class _TqdmHandler(logging.Handler):
    def emit(self, record):
        try:
            tqdm.write(self.format(record))
        except Exception:
            self.handleError(record)


class TqdmReporter(Reporter):
    def __init__(self):
        self.bar: tqdm | None = None

    def set_total(self, total: int):
        if self.bar:
            self.bar.close()
        self.bar = tqdm(total=total, unit="song", dynamic_ncols=True)

    def advance(self, note: str = ""):
        if self.bar:
            self.bar.set_postfix_str(note[:40])
            self.bar.update(1)

    def note(self, text: str):
        if self.bar:
            self.bar.set_postfix_str(text[:40])

    def close(self):
        if self.bar:
            self.bar.close()


def _ensure_login():
    if spotify_client.is_authenticated():
        return
    if not spotify_client.is_configured():
        sys.exit("SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET are missing in the .env file.")
    print("Open this URL, log in and paste the URL you are redirected to:\n")
    print(spotify_client.get_authorize_url(), "\n")
    spotify_client.complete_login(input("Redirect URL: "))


def _import_overrides(path: Path):
    if not path.is_file():
        log.warning(f"Override file not found: {path}")
        return
    count = 0
    with db.session() as conn:
        for raw in path.read_text(encoding="utf-8").splitlines():
            parts = raw.split("#", 1)[0].split()
            link = spotify_client.parse_link(parts[0]) if len(parts) >= 2 else None
            if link and link[0] == "track":
                conn.execute("INSERT OR REPLACE INTO overrides (spotify_id, youtube_url, created_at) VALUES (?, ?, ?)",
                             (link[1], parts[1], db.now_iso()))
                count += 1
    log.info(f"Imported {count} override(s) from {path}.")


def _source_for(args, sp) -> tuple[str, str]:
    if args.link:
        parsed = spotify_client.parse_link(args.link)
        if not parsed or parsed[0] == "artist":
            sys.exit(f"Unsupported link: {args.link}")
        return parsed
    if args.album:
        parsed = spotify_client.parse_link(args.album)
        if parsed and parsed[0] == "album":
            return parsed
        found = spotify_client.search_albums(sp, args.album)
        if not found:
            sys.exit(f"No album named '{args.album}' found on Spotify.")
        log.info(f"Album found: '{found[0]['name']}' by {found[0]['artists']} ({found[0]['release_date'][:4]})")
        return "album", found[0]["id"]
    name = args.playlist or os.getenv("PLAYLIST_NAME", "").strip()
    if not name:
        sys.exit("No target: use --playlist, --album, --link or --sync-all (or set PLAYLIST_NAME in .env).")
    parsed = spotify_client.parse_link(name)
    if parsed:
        return parsed
    return "playlist", spotify_client.find_playlist_id_by_name(sp, name)


def main():
    parser = argparse.ArgumentParser(description="Spotify -> YouTube Music -> local music library")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--playlist", metavar="NAME", help="Playlist name or 'Liked Songs'.")
    group.add_argument("--album", metavar="NAME_OR_URL", help="Album name or Spotify album URL/URI.")
    group.add_argument("--link", metavar="URL", help="Any Spotify track/album/playlist URL.")
    group.add_argument("--sync-all", action="store_true", help="Sync every subscribed source.")
    parser.add_argument("--use-overrides", nargs="?", const="__default__", metavar="PATH",
                        help="Import an overrides file (default <MUSIC_DIR>/overrides.txt) before syncing.")
    args = parser.parse_args()

    log.setLevel(logging.INFO)
    log.propagate = False
    handler = _TqdmHandler()
    handler.setFormatter(LOG_FORMAT)
    log.addHandler(handler)

    db.init()
    if args.use_overrides:
        _import_overrides(config.MUSIC_DIR / "overrides.txt" if args.use_overrides == "__default__"
                          else Path(args.use_overrides))
    _ensure_login()
    sp = spotify_client.client()
    reporter = TqdmReporter()
    try:
        if args.sync_all:
            stats = sync_subscribed(reporter)
        else:
            kind, spotify_id = _source_for(args, sp)
            with db.session() as conn:
                conn.execute("INSERT OR IGNORE INTO sources (kind, spotify_id, name, created_at) VALUES (?, ?, ?, ?)",
                             (kind, spotify_id, spotify_id, db.now_iso()))
                source_id = conn.execute("SELECT id FROM sources WHERE kind = ? AND spotify_id = ?",
                                         (kind, spotify_id)).fetchone()["id"]
            stats = sync_source(source_id, reporter, sp)
    finally:
        reporter.close()
    log.info(f"Done: {stats}")


if __name__ == "__main__":
    main()
