"""Spotify Web API access: OAuth via pasted redirect URL, link parsing, track fetching.

Since the February 2026 Development Mode changes, batch endpoints such as
``GET /tracks?ids=`` may be refused, playlist items only come back for
playlists the user owns or collaborates on, and search returns at most 10
results per page. Every call here is written to degrade gracefully under
those limits.
"""

import logging
import re

import spotipy
from spotipy.cache_handler import CacheFileHandler
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyOAuth

from . import config

log = logging.getLogger("spotify2repo")

# Must stay identical to the CLI's scope, otherwise spotipy rejects the cached token.
SCOPE = "playlist-read-private playlist-read-collaborative user-library-read"
SEARCH_LIMIT = 10

LIKED_SONGS_ALIASES = {"liked songs", "liked", "lieblingssongs", "your library", "meine musik"}
LIKED_SONGS_LABEL = "Liked Songs"

_LINK_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z]{2}/)?(?:embed/)?|spotify:)"
    r"(track|album|playlist|artist)[/:]([A-Za-z0-9]{22})"
)


class SpotifyAuthRequired(RuntimeError):
    """Raised when no valid OAuth token is cached and a user login is needed."""


def parse_link(text: str) -> tuple[str, str] | None:
    """Return ``(kind, id)`` for a Spotify URL/URI, ``("liked", "liked")`` for the Liked Songs alias."""
    text = (text or "").strip()
    if text.lower() in LIKED_SONGS_ALIASES:
        return "liked", "liked"
    m = _LINK_RE.search(text)
    return (m.group(1), m.group(2)) if m else None


def is_configured() -> bool:
    return bool(config.SPOTIFY_CLIENT_ID and config.SPOTIFY_CLIENT_SECRET)


def _auth_manager() -> SpotifyOAuth:
    return SpotifyOAuth(
        client_id=config.SPOTIFY_CLIENT_ID,
        client_secret=config.SPOTIFY_CLIENT_SECRET,
        redirect_uri=config.SPOTIFY_REDIRECT_URI,
        scope=SCOPE,
        cache_handler=CacheFileHandler(cache_path=str(config.SPOTIFY_TOKEN_CACHE)),
        open_browser=False,
    )


def is_authenticated() -> bool:
    if not is_configured():
        return False
    am = _auth_manager()
    try:
        return am.validate_token(am.cache_handler.get_cached_token()) is not None
    except Exception as e:
        log.warning(f"Spotify token validation failed: {e}")
        return False


def get_authorize_url() -> str:
    return _auth_manager().get_authorize_url()


def complete_login(redirected_url: str):
    """Exchange the ``code`` from the pasted redirect URL for a cached token.

    Spotify only accepts HTTPS or loopback redirect URIs, so the browser lands
    on an unreachable 127.0.0.1 page and the user pastes that URL back to us.
    """
    am = _auth_manager()
    code = am.parse_response_code(redirected_url.strip())
    if not code or code == redirected_url.strip():
        raise ValueError("The pasted URL contains no 'code' parameter.")
    am.get_access_token(code, as_dict=False, check_cache=False)


def logout():
    config.SPOTIFY_TOKEN_CACHE.unlink(missing_ok=True)


def client() -> spotipy.Spotify:
    if not is_configured():
        raise SpotifyAuthRequired("SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET are not set.")
    if not is_authenticated():
        # Without this guard spotipy would block on input() inside a worker thread.
        raise SpotifyAuthRequired("Not logged in to Spotify. Log in on the Spotify page of the web UI.")
    return spotipy.Spotify(auth_manager=_auth_manager(), requests_timeout=20, retries=5)


def current_user_name(sp: spotipy.Spotify) -> str:
    me = sp.current_user() or {}
    return me.get("display_name") or me.get("id") or "?"


def _image(images: list | None) -> str | None:
    return images[0]["url"] if images else None


def _join_artists(artists: list | None) -> str:
    return ", ".join(a["name"] for a in (artists or []) if a.get("name"))


def track_dict(t: dict, added_at: str | None = None, album: dict | None = None) -> dict | None:
    """Normalize a Spotify track object (full or simplified plus ``album``) into the pipeline's track dict."""
    if not t or t.get("is_local") or t.get("type", "track") != "track" or not t.get("id"):
        return None
    album = album or t.get("album") or {}
    track_artist = _join_artists(t.get("artists"))
    album_artist = _join_artists(album.get("artists")) or track_artist
    return {
        "spotify_id": t["id"],
        "isrc": (t.get("external_ids") or {}).get("isrc"),
        "title": t.get("name") or "",
        "artist": track_artist,
        "album_artist": album_artist,
        "album": album.get("name") or "",
        "album_spotify_id": album.get("id"),
        "track_number": t.get("track_number") or 0,
        "disc_number": t.get("disc_number") or 1,
        "spotify_url": (t.get("external_urls") or {}).get("spotify") or f"https://open.spotify.com/track/{t['id']}",
        "cover_url": _image(album.get("images")),
        "duration_s": round((t.get("duration_ms") or 0) / 1000),
        "explicit": t.get("explicit"),
        "added_at": added_at,
        "release_date": album.get("release_date") or "",
    }


def album_summary(a: dict) -> dict:
    return {
        "id": a["id"],
        "name": a.get("name") or "",
        "artists": _join_artists(a.get("artists")),
        "release_date": a.get("release_date") or "",
        "total_tracks": a.get("total_tracks") or 0,
        "album_type": a.get("album_type") or "",
        "image": _image(a.get("images")),
        "upc": (a.get("external_ids") or {}).get("upc"),
        "url": (a.get("external_urls") or {}).get("spotify") or f"https://open.spotify.com/album/{a['id']}",
    }


def get_liked_songs(sp: spotipy.Spotify) -> list[dict]:
    tracks, offset = [], 0
    while True:
        page = sp.current_user_saved_tracks(limit=50, offset=offset)
        for item in page.get("items") or []:
            td = track_dict(item.get("track"), item.get("added_at"))
            if td:
                tracks.append(td)
        if not page.get("next"):
            return tracks
        offset += 50


def get_playlist_meta(sp: spotipy.Spotify, playlist_id: str) -> dict:
    pl = sp.playlist(playlist_id, fields="id,name,images,owner(display_name)")
    return {"id": pl["id"], "name": pl.get("name") or playlist_id, "image": _image(pl.get("images"))}


def get_playlist_tracks(sp: spotipy.Spotify, playlist_id: str) -> list[dict]:
    tracks, offset = [], 0
    while True:
        page = sp.playlist_items(playlist_id, limit=50, offset=offset, additional_types=("track",))
        if page is None or "items" not in page:
            raise ValueError("Spotify returned no items for this playlist. Since 2026 only playlists you "
                             "own or collaborate on can be read; copy it into your own playlist first.")
        for entry in page["items"] or []:
            # The 2026 API renamed the per-entry "track" key to "item"; accept both.
            td = track_dict(entry.get("item") or entry.get("track"), entry.get("added_at"))
            if td:
                tracks.append(td)
        if not page.get("next"):
            return tracks
        offset += 50


def find_playlist_id_by_name(sp: spotipy.Spotify, name: str) -> str:
    offset, wanted = 0, name.lower().strip()
    while True:
        page = sp.current_user_playlists(limit=50, offset=offset)
        for pl in page.get("items") or []:
            if pl and (pl.get("name") or "").lower().strip() == wanted:
                return pl["id"]
        if not page.get("next"):
            raise ValueError(f"No playlist named '{name}' found in this account.")
        offset += 50


def list_user_playlists(sp: spotipy.Spotify) -> list[dict]:
    result, offset = [], 0
    me = sp.current_user() or {}
    while True:
        page = sp.current_user_playlists(limit=50, offset=offset)
        for pl in page.get("items") or []:
            if not pl:
                continue
            owner = pl.get("owner") or {}
            count_obj = pl.get("items") or pl.get("tracks") or {}
            result.append({
                "id": pl["id"],
                "name": pl.get("name") or "",
                "image": _image(pl.get("images")),
                "owner": owner.get("display_name") or owner.get("id") or "",
                "own": owner.get("id") == me.get("id") or bool(pl.get("collaborative")),
                "total": count_obj.get("total") if isinstance(count_obj, dict) else None,
            })
        if not page.get("next"):
            return result
        offset += 50


def _fetch_full_tracks(sp: spotipy.Spotify, ids: list[str]) -> dict[str, dict]:
    """Fetch full track objects (with ISRC), falling back to one request per track."""
    full: dict[str, dict] = {}
    try:
        for i in range(0, len(ids), 50):
            for t in (sp.tracks(ids[i:i + 50]) or {}).get("tracks") or []:
                if t:
                    full[t["id"]] = t
        return full
    except SpotifyException as e:
        log.debug(f"Batch track endpoint unavailable ({e.http_status}), fetching individually.")
    for tid in ids:
        if tid in full:
            continue
        try:
            full[tid] = sp.track(tid)
        except SpotifyException as e:
            log.warning(f"Could not fetch track {tid}: {e}")
    return full


def get_album(sp: spotipy.Spotify, album_id: str) -> tuple[dict, list[dict]]:
    """Return the album summary and its tracks as pipeline track dicts, in disc/track order."""
    album = sp.album(album_id)
    embedded = album.get("tracks") or {}
    simplified = list(embedded.get("items") or [])
    # Page via /albums/{id}/tracks when the album object omits or truncates its track list.
    has_more = bool(embedded.get("next")) or not simplified
    while has_more:
        page = sp.album_tracks(album_id, limit=50, offset=len(simplified)) or {}
        items = page.get("items") or []
        simplified.extend(items)
        has_more = bool(items and page.get("next"))

    full = _fetch_full_tracks(sp, [t["id"] for t in simplified if t and t.get("id")])
    tracks = []
    for t in simplified:
        if not t or not t.get("id"):
            continue
        merged = dict(t)
        if t["id"] in full:
            merged["external_ids"] = full[t["id"]].get("external_ids")
        td = track_dict(merged, None, album)
        if td:
            tracks.append(td)
    tracks.sort(key=lambda x: (x["disc_number"], x["track_number"]))
    return album_summary(album), tracks


def get_track(sp: spotipy.Spotify, track_id: str) -> dict | None:
    return track_dict(sp.track(track_id))


def search_albums(sp: spotipy.Spotify, query: str) -> list[dict]:
    try:
        res = sp.search(q=query, type="album", limit=SEARCH_LIMIT)
    except SpotifyException as e:
        log.warning(f"Spotify album search failed for '{query}': {e}")
        return []
    return [album_summary(a) for a in (res.get("albums") or {}).get("items") or [] if a]


def find_albums_by_upc(sp: spotipy.Spotify, barcode: str) -> list[dict]:
    digits = re.sub(r"\D", "", barcode or "")
    if not digits:
        return []
    # Rippers write UPC-A (12 digits) or EAN-13 (leading 0) interchangeably.
    variants = dict.fromkeys([digits, digits.lstrip("0"), digits.zfill(12), digits.zfill(13)])
    for variant in variants:
        if not variant:
            continue
        found = search_albums(sp, f"upc:{variant}")
        if found:
            return found
    return []


def find_tracks_by_isrc(sp: spotipy.Spotify, isrc: str) -> list[dict]:
    try:
        res = sp.search(q=f"isrc:{isrc}", type="track", limit=SEARCH_LIMIT)
    except SpotifyException as e:
        log.warning(f"Spotify ISRC search failed for {isrc}: {e}")
        return []
    return [t for t in (res.get("tracks") or {}).get("items") or [] if t]
