"""Shared TIDAL helpers: login, playlists, and fuzzy song matching.

Used by theq_to_tidal.py and csv_to_tidal.py. Requires tidalapi >= 0.8.0
(tested against 0.8.11).
"""

from __future__ import annotations

import logging
import re
import sys
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

try:
    import tidalapi
    from tidalapi.exceptions import TooManyRequests
except ImportError:
    sys.exit("tidalapi is not installed. Run: pip install tidalapi")

SESSION_FILE = Path.home() / ".tidal_session.json"

SEARCH_LIMIT = 25
ADD_CHUNK = 50
DEFAULT_DELAY = 0.35  # seconds between TIDAL calls; TIDAL publishes no limits
MAX_RETRIES = 5

# Minimum similarity (0-1) for a TIDAL result to count as the same song.
MIN_TITLE_SCORE = 0.85
MIN_ARTIST_SCORE = 0.80

log = logging.getLogger("tidal")


# --------------------------------------------------------------------------
# Text normalisation and version detection
# --------------------------------------------------------------------------

# Words that mark a recording as something other than the studio original.
_UNWANTED = (
    r"live|unplugged|acoustic|demo|remix|re-?mix|karaoke|instrumental|cover|"
    r"tribute|re-?recorded|rehearsal|session|in concert|commentary|"
    r"sped up|slowed|lullaby|8-bit|piano version|orchestral|symphonic|"
    r"club mix|dub|extended mix|a cappella|acapella"
)
UNWANTED_RE = re.compile(rf"\b(?:{_UNWANTED})\b", re.I)

# Albums whose name says they are live recordings or tribute/karaoke sets.
LIVE_ALBUM_RE = re.compile(
    r"\blive\b\s*(?:at|in|from|on|!|$)|^live\b|\(live\)|\[live\]|unplugged|"
    r"in concert|mtv|bbc sessions|karaoke|tribute|made famous|"
    r"as performed by|in the style of",
    re.I,
)


# Bracketed or " - " suffixes, e.g. "Song (Live)", "Song - 2011 Remaster".
SUFFIX_RE = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]|\s+-\s+.*$")


_NUMBERS = {
    w: str(i)
    for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve "
        "thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split()
    )
}
# Spellings radio logs and TIDAL disagree on; mapped on both sides.
_SPELLINGS = {"tonite": "tonight", "nite": "night", "thru": "through", "n": "and"}
_NUMBER_WORD_RE = re.compile(rf"\b({'|'.join(_NUMBERS)})\b", re.I)


def norm(text: str | None) -> str:
    """Lower-case, strip accents and punctuation, drop a leading 'the'.

    Also makes "R.E.M." equal "REM", "Three" equal "3" and "Tonite" equal
    "Tonight", so the station's spelling and TIDAL's compare equal.
    """
    if not text:
        return ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().replace("&", " and ").replace("’", "'")
    # \w keeps letters from any script, so a title in Japanese or Cyrillic
    # does not collapse to an empty string.
    text = re.sub(r"[^\w ]+|_", " ", text.replace("'", ""))
    text = re.sub(r"\s+", " ", text).strip()
    # Join runs of single letters: "r e m" -> "rem", "b b king" -> "bb king".
    text = re.sub(r"\b(\w) (?=\w\b)", r"\1", text)
    words = [_SPELLINGS.get(w, _NUMBERS.get(w, w)) for w in text.split()]
    return re.sub(r"^the ", "", " ".join(words))


def words_to_digits(text: str) -> str:
    """'Three Dressed Up As A Nine' -> '3 Dressed Up As A 9' (for searching)."""
    return _NUMBER_WORD_RE.sub(lambda m: _NUMBERS[m.group(1).lower()], text)


def core_title(title: str | None) -> str:
    """Title without any bracketed or dashed suffix, normalised.

    "(Don't Fear) The Reaper" keeps "The Reaper"; that is fine because both
    sides of every comparison go through the same function.
    """
    return norm(SUFFIX_RE.sub("", title or "")) or norm(title)


# Words that make a " - " suffix a version tag ("Paranoid - 2012 Remaster")
# rather than the song title itself.
_VERSION_TAG_RE = re.compile(
    rf"\b(?:{_UNWANTED}|remaster(?:ed)?|version|edit|mix|mono|stereo|single|"
    r"bonus|deluxe|edition|take|\d{4})\b",
    re.I,
)


def song_title(track) -> str:
    """The TIDAL track title without a leading album or disc name.

    Some deluxe editions title tracks "Led Zeppelin I - Good Times Bad Times
    (Remaster)" on the album "Led Zeppelin (Deluxe Edition)". core_title()
    would keep only "Led Zeppelin I", so drop the prefix when it matches the
    album name and what follows is a song title, not a version tag.
    """
    name = track.name or ""
    prefix, sep, rest = name.partition(" - ")
    if not sep or not rest.strip():
        return name
    album = getattr(track, "album", None)
    album_core = core_title(getattr(album, "name", "") or "")
    prefix_norm = norm(prefix)
    if not album_core or not prefix_norm:
        return name
    if not (prefix_norm.startswith(album_core) or album_core.startswith(prefix_norm)):
        return name
    if _VERSION_TAG_RE.search(SUFFIX_RE.sub("", rest)):
        return name
    return rest.strip()


def title_variants(title: str, split_medley: bool = False) -> set[str]:
    variants = {norm(title), core_title(title)}
    if split_medley and "/" in title:
        # TIDAL titles like "War Pigs / Luke's Wall" should match "War Pigs".
        variants.add(core_title(title.split("/")[0]))
    return {v for v in variants if v}



def similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


# Two names joined by a hyphen, e.g. "Stills-Young", "Bachman-Turner".
_DUO_NAME_RE = re.compile(r"\b([^\W\d_]{3,})-([^\W\d_]{3,})\b")

_ARTIST_JOIN_RE = re.compile(r"\b(?:and|with|feat|featuring|ft|vs|x)\b|,")


def artist_score(station_artist: str, track) -> float:
    """How well a TIDAL track's artists match the station's artist string.

    Handles the station truncating long names ("Bob Seger And The Silver
    Bullet Ba"), dropping "The" ("Beatles"), shortening names ("Sweeney Todd"
    for "The Nick Gilder Sweeney Todd Group") and joint credits ("U2 With Bb
    King" vs. a track credited to "U2" and "B.B. King").
    """
    wanted = norm(station_artist)
    wanted_parts = {p.strip() for p in _ARTIST_JOIN_RE.split(wanted) if p.strip()}
    wanted_parts = {re.sub(r"^the ", "", p) for p in wanted_parts}
    names = [a.name for a in (getattr(track, "artists", None) or []) if a.name]
    if not names and getattr(track, "artist", None):
        names = [track.artist.name]
    candidates = [norm(n) for n in names]
    candidates.append(norm(" and ".join(names)))

    best = 0.0
    # "Neil Young" vs "The Stills-Young Band": the surname is one half of a
    # hyphenated duo name. Kept below a direct match so a track credited to
    # the artist alone still wins.
    wanted_words = wanted.split()
    if len(wanted_words) >= 2 and len(wanted_words[-1]) >= 4:
        surname = wanted_words[-1]
        for name in names:
            for pair in _DUO_NAME_RE.findall(name):
                if surname in (norm(p) for p in pair):
                    best = max(best, 0.85)

    for cand in filter(None, candidates):
        if cand == wanted:
            return 1.0
        if cand in wanted_parts:
            best = max(best, 0.95)  # one of several credited artists
        shorter, longer = sorted((cand, wanted), key=len)
        if len(shorter) >= 8 and longer.startswith(shorter):
            best = max(best, 0.95)  # truncated name
        if len(cand) >= 4 and re.search(rf"\b{re.escape(cand)}\b", wanted):
            best = max(best, 0.9)  # "Paul McCartney & Wings" vs "Wings"
        if len(wanted) >= 6 and re.search(rf"\b{re.escape(wanted)}\b", cand):
            best = max(best, 0.9)  # "Sweeney Todd" vs "Nick Gilder Sweeney Todd Group"
        best = max(best, similarity(cand, wanted))
    return best


def title_score(station_title: str, track) -> float:
    wanted = title_variants(station_title)
    found = title_variants(song_title(track), split_medley=True)
    best = 0.0
    for w in wanted:
        for f in found:
            best = max(best, similarity(w, f))
            # The station cuts long titles short: "It's The End Of The World"
            # for "...As We Know It (And I Feel Fine)". Compare the prefix,
            # fuzzily, so "Tonight Is A Wonderful Time" finds "Tonite Is...".
            if len(w) >= 12 and len(w.split()) >= 3 and len(f) > len(w):
                best = max(best, 0.95 * similarity(w, f[: len(w)]))
            # Shorter cuts ("Sgt. Pepper's" for "Sgt. Pepper's Lonely Hearts
            # Club Band") must match whole words exactly. Scored below a full
            # match so a song with exactly the station's title still wins.
            if len(w.split()) >= 2 and len(w) >= 8 and f.startswith(w + " "):
                best = max(best, 0.88)
    # A title made only of symbols (e.g. "?" or "!!!") normalises to nothing.
    return best


def unwanted_reason(track, station_title: str) -> str | None:
    """Why a TIDAL track is not a studio original, or None if it is fine."""
    version = getattr(track, "version", None) or ""
    if UNWANTED_RE.search(version):
        return f"version '{version}'"

    # Only look at the title's suffix: "Live And Let Die" or "Alive" are fine.
    title = song_title(track)
    suffix = title[len(SUFFIX_RE.sub("", title)) :]
    if UNWANTED_RE.search(suffix):
        return f"title '{track.name}'"

    album = getattr(track, "album", None)
    album_name = getattr(album, "name", "") or ""
    # A song called "Live Forever" on an album also called that is fine.
    if LIVE_ALBUM_RE.search(album_name) and core_title(station_title) not in norm(
        album_name
    ):
        return f"album '{album_name}'"
    return None

# --------------------------------------------------------------------------
# TIDAL
# --------------------------------------------------------------------------


def with_retry(what: str, func, *args, **kwargs):
    for attempt in range(MAX_RETRIES):
        try:
            return func(*args, **kwargs)
        except TooManyRequests:
            wait = 2 ** (attempt + 1)
            log.warning("Rate limited while %s, waiting %ss", what, wait)
            time.sleep(wait)
    raise SystemExit(f"Gave up {what} after {MAX_RETRIES} rate-limited attempts")


def login() -> tidalapi.Session:
    """Log in, reusing a cached token file when one is present."""
    session = tidalapi.Session()
    try:
        session.login_session_file(SESSION_FILE, do_pkce=False)
    except Exception as exc:  # network failure, corrupt token file, etc.
        raise SystemExit(f"Login failed: {exc}") from exc

    if not session.check_login():
        raise SystemExit(f"Login did not complete. Delete {SESSION_FILE} and retry.")

    log.info("Logged in as user %s", session.user.id)
    return session


def find_playlist(
    session: tidalapi.Session,
    name: str,
    playlist_id: str | None,
    create: bool = False,
    description: str = "",
):
    if playlist_id:
        playlist = session.playlist(playlist_id)
        if not isinstance(playlist, tidalapi.UserPlaylist):
            playlist = playlist.factory()
        if not isinstance(playlist, tidalapi.UserPlaylist):
            raise SystemExit(f"Playlist {playlist_id} is not one of your own playlists")
        return playlist

    matches = []
    offset = 0
    while True:
        page = with_retry(
            "listing playlists",
            session.user.playlist_and_favorite_playlists,
            offset=offset,
            limit=50,
        )
        if not page:
            break
        matches += [
            p
            for p in page
            if isinstance(p, tidalapi.UserPlaylist)
            and (p.name or "").strip().lower() == name.strip().lower()
        ]
        if len(page) < 50:
            break
        offset += 50

    if len(matches) > 1:
        ids = ", ".join(p.id for p in matches)
        raise SystemExit(
            f"Found {len(matches)} playlists named '{name}' ({ids}); "
            "pick one with --playlist-id"
        )
    if matches:
        return matches[0]
    if not create:
        raise SystemExit(f"No playlist named '{name}' found (use --create to make it)")

    log.info("Creating playlist '%s'", name)
    return session.user.create_playlist(name, description)


def playlist_tracks(playlist) -> list:
    """All tracks currently in the playlist."""
    tracks: list = []
    offset = 0
    while True:
        page = with_retry(
            "reading playlist", playlist.tracks, limit=100, offset=offset
        )
        if not page:
            break
        tracks += page
        offset += len(page)
    return tracks


def describe(track) -> str:
    artist = track.artist.name if getattr(track, "artist", None) else "?"
    album = track.album.name if getattr(track, "album", None) else "?"
    name = getattr(track, "full_name", None) or track.name
    return f"{artist} - {name} [{album}]"


class TrackSearch:
    """Runs TIDAL track searches, caching the results for the whole run."""

    def __init__(self, session: tidalapi.Session, delay: float, explain: bool = False):
        self.session = session
        self.delay = delay
        self.explain = explain
        self.calls = 0
        self._results: dict[tuple[str, int], list] = {}

    def search(self, query: str, limit: int = SEARCH_LIMIT) -> list:
        key = (query.lower(), limit)
        if key not in self._results:
            result = with_retry(
                f"searching '{query}'",
                self.session.search,
                query,
                models=[tidalapi.Track],
                limit=limit,
            )
            self.calls += 1
            time.sleep(self.delay)
            self._results[key] = list(result.get("tracks") or [])
            if self.explain:
                print(f"  search '{query}': {len(self._results[key])} results")
        return self._results[key]
