"""Reading and writing audio tags for MP3 (ID3), Opus and FLAC (Vorbis comments).

``meta`` dicts use the pipeline's track keys: title, artist, album_artist,
album, track_number, disc_number, isrc, release_date, spotify_url, added_at.
"""

import base64
import logging
import os
from pathlib import Path

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, APIC, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, TSRC, TXXX, USLT
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus

log = logging.getLogger("spotify2repo")

LIBRARY_EXTS = {".mp3", ".opus", ".flac"}
AUDIO_EXTS = LIBRARY_EXTS | {".ogg", ".m4a", ".wav", ".aiff", ".aif", ".ape", ".wv"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png"}

_ID3_TEXT_MAP = {"TIT2": "title", "TPE1": "artist", "TPE2": "albumartist", "TALB": "album",
                 "TRCK": "tracknumber", "TPOS": "discnumber", "TSRC": "isrc", "TDRC": "date"}
_MP4_MAP = {"\xa9nam": "title", "\xa9ART": "artist", "aART": "albumartist", "\xa9alb": "album", "\xa9day": "date"}


def image_mime(data: bytes) -> str:
    return "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"


def _picture_block(cover: bytes) -> Picture:
    pic = Picture()
    pic.data = cover
    pic.type = 3
    pic.mime = image_mime(cover)
    return pic


def _write_mp3(path: Path, meta: dict, plain_lyrics, cover, genres, mark_genre_checked, origin):
    audio = MP3(path, ID3=ID3)
    if audio.tags is None:
        audio.add_tags()
    t = audio.tags
    t.setall("TIT2", [TIT2(encoding=3, text=meta["title"])])
    t.setall("TPE1", [TPE1(encoding=3, text=meta["artist"])])
    t.setall("TPE2", [TPE2(encoding=3, text=meta.get("album_artist") or meta["artist"])])
    t.setall("TALB", [TALB(encoding=3, text=meta["album"])])
    if meta.get("track_number"):
        t.setall("TRCK", [TRCK(encoding=3, text=str(meta["track_number"]))])
    if meta.get("disc_number"):
        t.setall("TPOS", [TPOS(encoding=3, text=str(meta["disc_number"]))])
    if meta.get("isrc"):
        t.setall("TSRC", [TSRC(encoding=3, text=meta["isrc"])])
    if meta.get("release_date"):
        t.setall("TDRC", [TDRC(encoding=3, text=meta["release_date"])])
    if genres:
        t.setall("TCON", [TCON(encoding=3, text="; ".join(genres))])
    if plain_lyrics:
        t.add(USLT(encoding=3, lang="eng", desc="", text=plain_lyrics))
    if meta.get("spotify_url"):
        t.add(TXXX(encoding=3, desc="SPOTIFY_URL", text=meta["spotify_url"]))
    if meta.get("added_at"):
        t.add(TXXX(encoding=3, desc="SPOTIFY_ADDED_AT", text=meta["added_at"]))
    if mark_genre_checked:
        t.add(TXXX(encoding=3, desc="GENRE_LOOKUP_DONE", text="1"))
    if origin:
        t.add(TXXX(encoding=3, desc="SOURCE_ORIGIN", text=origin))
    if cover:
        t.setall("APIC", [APIC(encoding=3, mime=image_mime(cover), type=3, desc="Cover", data=cover)])
    audio.save()


def _set_vorbis(audio, meta: dict, plain_lyrics, genres, mark_genre_checked, origin):
    audio["title"] = meta["title"]
    audio["artist"] = meta["artist"]
    audio["albumartist"] = meta.get("album_artist") or meta["artist"]
    audio["album"] = meta["album"]
    if meta.get("track_number"):
        audio["tracknumber"] = str(meta["track_number"])
    if meta.get("disc_number"):
        audio["discnumber"] = str(meta["disc_number"])
    if meta.get("isrc"):
        audio["isrc"] = meta["isrc"]
    if meta.get("release_date"):
        audio["date"] = meta["release_date"]
    if genres:
        audio["genre"] = genres
    if plain_lyrics:
        audio["lyrics"] = plain_lyrics
    if meta.get("spotify_url"):
        audio["spotify_url"] = meta["spotify_url"]
    if meta.get("added_at"):
        audio["spotify_added_at"] = meta["added_at"]
    if mark_genre_checked:
        audio["genre_lookup_done"] = "1"
    if origin:
        audio["source_origin"] = origin


def _write_opus(path: Path, meta: dict, plain_lyrics, cover, genres, mark_genre_checked, origin):
    audio = OggOpus(path)
    _set_vorbis(audio, meta, plain_lyrics, genres, mark_genre_checked, origin)
    if cover:
        audio["metadata_block_picture"] = [base64.b64encode(_picture_block(cover).write()).decode("ascii")]
    audio.save()


def _write_flac(path: Path, meta: dict, plain_lyrics, cover, genres, mark_genre_checked, origin):
    audio = FLAC(path)
    _set_vorbis(audio, meta, plain_lyrics, genres, mark_genre_checked, origin)
    if cover:
        audio.clear_pictures()
        audio.add_picture(_picture_block(cover))
    audio.save()


_WRITERS = {".mp3": _write_mp3, ".opus": _write_opus, ".flac": _write_flac}


def write_tags(path: Path, meta: dict, *, plain_lyrics: str | None = None, cover: bytes | None = None,
               genres: list[str] | None = None, mark_genre_checked: bool = False, origin: str | None = None,
               keep_mtime: bool = False) -> bool:
    """Write tags in place. ``None`` arguments leave the existing frame untouched.

    ``keep_mtime`` matters for already placed files: the mtime carries the
    Spotify "added_at" date that star ordering relies on.
    """
    writer = _WRITERS.get(path.suffix.lower())
    if writer is None:
        return False
    stat = path.stat() if keep_mtime else None
    try:
        writer(path, meta, plain_lyrics, cover, genres, mark_genre_checked, origin)
    except Exception as e:
        log.error(f"Tagging failed for {path}: {e}")
        return False
    if stat:
        os.utime(path, (stat.st_atime, stat.st_mtime))
    return True


def read_library_tags(path: Path) -> dict:
    """Tags relevant for the metadata backfill check of a file written by this app."""
    try:
        suffix = path.suffix.lower()
        if suffix == ".mp3":
            tags = MP3(path, ID3=ID3).tags
            if tags is None:
                return {}

            def get(key):
                frame = tags.get(key)
                return str(frame.text[0]) if frame and getattr(frame, "text", None) else ""

            txxx = {f.desc: str(f.text[0]) for f in tags.getall("TXXX") if f.text}
            return {"title": get("TIT2"), "artist": get("TPE1"), "album_artist": get("TPE2"),
                    "album": get("TALB"), "track_number": get("TRCK"), "disc_number": get("TPOS"),
                    "isrc": get("TSRC"), "date": get("TDRC"), "genre": get("TCON"),
                    "genre_checked": txxx.get("GENRE_LOOKUP_DONE") == "1", "origin": txxx.get("SOURCE_ORIGIN", "")}
        if suffix in (".opus", ".flac"):
            audio = OggOpus(path) if suffix == ".opus" else FLAC(path)

            def get(key):
                values = audio.get(key)
                return values[0] if values else ""

            return {"title": get("title"), "artist": get("artist"), "album_artist": get("albumartist"),
                    "album": get("album"), "track_number": get("tracknumber"), "disc_number": get("discnumber"),
                    "isrc": get("isrc"), "date": get("date"), "genre": get("genre"),
                    "genre_checked": get("genre_lookup_done") == "1", "origin": get("source_origin")}
    except Exception as e:
        log.warning(f"Could not read tags from {path}: {e}")
    return {}


def _first_int(value) -> int:
    if isinstance(value, tuple):
        value = value[0]
    try:
        return int(str(value).split("/")[0].strip() or 0)
    except ValueError:
        return 0


def read_source_file(path: Path) -> dict:
    """Read whatever a CD ripper wrote into a file, normalized for the import matcher.

    Raises:
        ValueError: If mutagen cannot parse the file as audio.
    """
    audio = mutagen.File(path)
    if audio is None:
        raise ValueError(f"Not a readable audio file: {path.name}")
    flat: dict[str, str] = {}
    picture: bytes | None = None
    tags = audio.tags

    if isinstance(tags, ID3):
        for frame in tags.values():
            fid = frame.FrameID
            if fid == "TXXX" and frame.text:
                flat.setdefault(frame.desc.lower(), str(frame.text[0]))
            elif fid == "APIC" and picture is None:
                picture = frame.data
            elif fid in _ID3_TEXT_MAP and getattr(frame, "text", None):
                flat.setdefault(_ID3_TEXT_MAP[fid], str(frame.text[0]))
    elif isinstance(audio, MP4) and tags is not None:
        for key, values in tags.items():
            if key in _MP4_MAP and values:
                flat[_MP4_MAP[key]] = str(values[0])
            elif key == "trkn" and values:
                flat["tracknumber"] = str(values[0][0])
            elif key == "disk" and values:
                flat["discnumber"] = str(values[0][0])
            elif key == "covr" and values and picture is None:
                picture = bytes(values[0])
            elif key.startswith("----:") and values:
                raw = values[0]
                flat[key.rsplit(":", 1)[-1].lower()] = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    elif tags is not None:
        for key in tags.keys():
            value = tags[key]
            value = value[0] if isinstance(value, list) and value else value
            flat[key.lower()] = str(value)
        if isinstance(audio, FLAC) and audio.pictures:
            picture = audio.pictures[0].data
        elif "metadata_block_picture" in flat:
            try:
                picture = Picture(base64.b64decode(flat["metadata_block_picture"])).data
            except Exception:
                pass

    def pick(*keys):
        for k in keys:
            if flat.get(k):
                return flat[k].strip()
        return ""

    return {
        "title": pick("title"),
        "artist": pick("artist"),
        "album_artist": pick("albumartist", "album artist", "album_artist"),
        "album": pick("album"),
        "track_number": _first_int(pick("tracknumber", "track")),
        "disc_number": _first_int(pick("discnumber", "disc")) or 1,
        "isrc": pick("isrc").upper().replace("-", ""),
        "barcode": pick("barcode", "upc", "ean"),
        "mb_album_id": pick("musicbrainz_albumid", "musicbrainz album id"),
        "release_date": pick("date", "year", "originaldate"),
        "duration_s": round(getattr(audio.info, "length", 0) or 0),
        "picture": picture,
    }
