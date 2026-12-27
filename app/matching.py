"""Decide whether a YouTube Music result is the same recording as a Spotify track.

Pure functions without network access. Wrong versions (live, remix, cover, ...)
usually share title and artist with the right one, so those are compared
explicitly instead of being left to string similarity.
"""

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

MIN_TITLE_SIM = 0.75
# Spotify and YouTube Music round differently and trim silence slightly differently.
DURATION_TOLERANCE_S = 3
# Beyond this the result is a different cut. Concerts are told apart by little else than
# their length, so live recordings have to match more closely.
MAX_DURATION_GAP_S = 15
MAX_LIVE_DURATION_GAP_S = 5
UNCERTAIN_CAP = 0.5

_FEAT = re.compile(r"\s*[(\[](?:feat|ft|featuring|with|mit)\b\.?[^)\]]*[)\]]|\s+(?:feat|ft)\.\s.*$", re.I)
_BRACKETS = re.compile(r"[(\[]([^()\[\]]*)[)\]]")

# Kinds that make two recordings different even if everything else agrees.
_VERSION_KINDS = {
    "live": r"\blive\b|\bunplugged\b|\bin concert\b|\blive-?version\b",
    "remix": r"\bremix(?:ed)?\b|\brmx\b|\bbootleg\b|\bmash-?up\b|\brework\b|\bmix\b",
    "acoustic": r"\bacoustic\b|\bakustik\w*|\bstripped\b|\bpiano version\b",
    "instrumental": r"\binstrumental\b|\bkaraoke\b|\bbacking track\b",
    "acapella": r"\ba ?cc?app?ella\b",
    "tempo": r"\bsped[ -]?up\b|\bspeed up\b|\bslowed\b|\bnightcore\b|\b8d\b",
    "demo": r"\bdemo\b|\brehearsal\b|\bouttake\b|\balternat(?:e|ive) (?:take|version)\b|\bearly version\b",
    "cover": r"\bcover\b|\btribute\b|\bmade famous\b|\bin the style of\b|\boriginally performed\b",
    "rerecorded": r"\btaylor'?s version\b|\bre-?recorded\b",
    "orchestral": r"\borchestra\w*|\bsymphonic\b",
}
_VERSION_RES = {kind: re.compile(rx, re.I) for kind, rx in _VERSION_KINDS.items()}
# Labels disagree on whether these are spelled out; the duration tells such versions apart.
_NEUTRAL = re.compile(
    r"\b(?:original|radio|single|album|extended|stereo|mono|club|main|\d{4}) (?:mix|edit|version)\b"
    r"|\b(?:edit|extended|explicit|clean|bonus track|deluxe)\b|\bre-?master(?:ed)?\b|\b(?:single|album) version\b", re.I)
_GENERIC_WORDS = {"remix", "remixed", "rmx", "mix", "rework", "bootleg", "mashup", "edit", "radio", "version", "extended",
                  "the", "by", "official", "original", "club", "feat", "live", "remaster", "remastered"}


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, (a or "").lower().strip(), (b or "").lower().strip()).ratio()


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", (text or "").casefold().replace("&", " and "))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^\w\s]|_", " ", text.replace("'", "").replace("’", "")).split())


@dataclass(frozen=True)
class Title:
    base: str
    kinds: frozenset[str]
    remix_words: frozenset[str]


def _kinds(text: str) -> set[str]:
    text = _NEUTRAL.sub(" ", text.replace("’", "'"))
    return {kind for kind, rx in _VERSION_RES.items() if rx.search(text)}


def parse_title(title: str) -> Title:
    """Split a title into its base name and version information.

    Only bracketed parts and " - " suffixes count as version information, so
    "Live and Let Die" is not mistaken for a live recording.
    """
    title = _FEAT.sub("", title or "")
    kinds: set[str] = set()
    remix_words: set[str] = set()

    def is_version(part: str) -> bool:
        found = _kinds(part)
        kinds.update(found)
        if "remix" in found:
            remix_words.update(set(normalize(part).split()) - _GENERIC_WORDS)
        return bool(found or _NEUTRAL.search(part))

    base = _BRACKETS.sub(lambda m: " " if is_version(m.group(1)) else m.group(0), title)
    head, *suffixes = base.split(" - ")
    base = " ".join([head, *(s for s in suffixes if not is_version(s))])
    return Title(normalize(base) or normalize(title), frozenset(kinds), frozenset(remix_words))


def _numbers(title: Title) -> list[str]:
    return re.findall(r"\d+", title.base)


def _title_similarity(a: Title, b: Title) -> float:
    if a.base == b.base:
        return 1.0
    ratio = SequenceMatcher(None, a.base, b.base).ratio()
    # Classical and soundtrack releases prefix the composer or work ("Einaudi: Nuvole Bianche").
    contained = f" {a.base} " in f" {b.base} " or f" {b.base} " in f" {a.base} "
    return max(ratio, 0.8) if contained else ratio


def _same_version(track: dict, wanted: Title, album: str, found: Title) -> bool:
    if wanted.kinds - {"live"} != found.kinds - {"live"}:
        return False
    if wanted.remix_words and found.remix_words and not wanted.remix_words & found.remix_words:
        return False
    if ("live" in wanted.kinds) != ("live" in found.kinds):
        # Live albums often leave "live" out of the track titles.
        unlabelled_album = album if "live" in wanted.kinds else track.get("album")
        return "live" in _kinds(unlabelled_album or "")
    return True


def _artist_score(track: dict, result: dict) -> float:
    found = f" {normalize(' '.join(a.get('name') or '' for a in result.get('artists') or []))} "
    wanted = [normalize(a) for a in track["artist"].split(",")]
    wanted = [a for a in wanted if a]
    if not wanted or not found.strip():
        return 0.0
    if f" {wanted[0]} " in found or SequenceMatcher(None, wanted[0], found.strip()).ratio() > 0.85:
        return 1.0
    return 0.8 if any(f" {a} " in found for a in wanted[1:]) else 0.0


def _duration_gap(track: dict, result: dict) -> int | None:
    target, actual = track.get("duration_s"), result.get("duration_seconds")
    return abs(actual - target) if target and actual else None


def album_name(result: dict) -> str:
    album = result.get("album")
    return (album.get("name") if isinstance(album, dict) else album) or ""


def is_isrc_hit(result: dict, track: dict) -> bool:
    """Whether a result of an ISRC search really is the track.

    YouTube Music pads ISRC searches with unrelated songs, so the hit has to be
    confirmed. Version labels are only checked for contradictions the duration
    cannot reveal, because the ISRC already identifies the recording.
    """
    gap = _duration_gap(track, result)
    if gap is None or gap > DURATION_TOLERANCE_S:
        return False
    wanted, found = parse_title(track["title"]), parse_title(result.get("title") or "")
    if {"instrumental", "acapella", "cover"} & (wanted.kinds ^ found.kinds):
        return False
    return _title_similarity(wanted, found) >= MIN_TITLE_SIM and _artist_score(track, result) > 0


def same_recording(a: dict, b: dict) -> bool:
    """Whether two YouTube Music results are one recording, possibly on different releases.

    YouTube Music does not expose the ISRC, so title, version, artist and
    length all have to agree; if in doubt the answer is no.
    """
    gap = abs(a["duration_seconds"] - b["duration_seconds"]) if a.get("duration_seconds") and b.get("duration_seconds") else None
    if gap is None or gap > DURATION_TOLERANCE_S:
        return False
    title_a, title_b = parse_title(a.get("title") or ""), parse_title(b.get("title") or "")
    # "Interlude 1" and "Interlude 2" are nearly identical strings but different songs.
    if _title_similarity(title_a, title_b) < MIN_TITLE_SIM or _numbers(title_a) != _numbers(title_b):
        return False
    if not _same_version({"album": album_name(a)}, title_a, album_name(b), title_b):
        return False
    if a.get("isExplicit") is not None and b.get("isExplicit") is not None and a["isExplicit"] != b["isExplicit"]:
        return False
    return _artist_score({"artist": ",".join(x.get("name") or "" for x in a.get("artists") or [])}, b) > 0


def score(result: dict, track: dict) -> float:
    """Confidence (0..1) that a text search result is the track; 0 means a different song or version."""
    wanted, found = parse_title(track["title"]), parse_title(result.get("title") or "")
    title, artist = _title_similarity(wanted, found), _artist_score(track, result)
    if title < MIN_TITLE_SIM or not artist or not _same_version(track, wanted, album_name(result), found):
        return 0.0
    gap = _duration_gap(track, result)
    if gap is None:
        return UNCERTAIN_CAP
    if gap > (MAX_LIVE_DURATION_GAP_S if "live" in wanted.kinds else MAX_DURATION_GAP_S):
        return 0.0
    duration = max(0.0, 1 - max(0, gap - DURATION_TOLERANCE_S) / 12)
    album = similarity(normalize(album_name(result)), normalize(track.get("album") or ""))
    value = 0.4 * title + 0.2 * artist + 0.3 * duration + 0.1 * album
    if track.get("explicit") is not None and result.get("isExplicit") is not None \
            and bool(track["explicit"]) != bool(result["isExplicit"]):
        value -= 0.1
    return min(value, UNCERTAIN_CAP) if gap > 10 else value
