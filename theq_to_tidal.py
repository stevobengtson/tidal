#!/usr/bin/env python3
"""Sync songs played on 100.3 The Q! (theq.fm) into a TIDAL playlist.

Reads the station's broadcast history (the same JSON feed that powers
https://www.theq.fm/playlist/, covering the last 7 days), finds the studio
version of each song on TIDAL and appends any that are not already in the
playlist. Safe to run repeatedly, e.g. from cron:

  * Songs already in the playlist are skipped, matched by TIDAL id, ISRC and
    by normalised artist + title, so a different release of the same song
    (album vs. single vs. remaster) is not added twice.
  * Live, unplugged, acoustic, demo, remix, karaoke and cover versions are
    rejected. When the station itself lists a song as "(Live)", the studio
    original is looked up instead.
  * The station logs back-to-back songs as one entry ("Heartbreaker/Living
    Loving Maid"); those are added as separate songs, unless TIDAL has the
    whole title as one track ("Separate Ways (Worlds Apart)").
  * Search results are cached in theq_state.json next to this script, so
    later runs only search TIDAL for songs they have not seen before. Songs
    that could not be found are retried after RETRY_MISSING_DAYS.
  * Run in a terminal, a review screen (theq_tui.py) lists the tracks before
    they are added. Unchecked tracks are never offered again; songs not
    found can be searched for by hand or ignored from then on. These
    choices are kept in theq_state.json and also apply to cron runs.

Usage:
    pip install tidalapi requests textual

    python theq_to_tidal.py --dry-run          # show what would be added
    python theq_to_tidal.py                    # add new songs to "The Q"
    python theq_to_tidal.py --days 1           # only today's plays
    python theq_to_tidal.py --playlist "Other" # different playlist name
    python theq_to_tidal.py --allow-live       # live version if no studio one
    python theq_to_tidal.py --no-interactive   # no review screen

    # Why was a song not found (or matched to the wrong version)?
    python theq_to_tidal.py --explain "Black Sabbath - War Pigs"

Shares the login token file (~/.tidal_session.json) with the other
scripts. Matching and TIDAL helpers live in tidal_common.py.
Requires tidalapi >= 0.8.0 (tested against 0.8.11).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import requests
except ImportError:
    sys.exit("requests is not installed. Run: pip install requests")

import tidalapi

from tidal_common import (
    ADD_CHUNK,
    DEFAULT_DELAY,
    MIN_ARTIST_SCORE,
    MIN_TITLE_SCORE,
    SEARCH_LIMIT,
    SUFFIX_RE,
    UNWANTED_RE,
    TrackSearch,
    artist_score,
    core_title,
    describe,
    find_playlist,
    login,
    norm,
    playlist_tracks,
    song_title,
    title_score,
    unwanted_reason,
    with_retry,
    words_to_digits,
)

STATE_FILE = Path(__file__).resolve().parent / "theq_state.json"

STATION_API = "https://www.theq.fm/api/v1/music/broadcastHistory"
STATION_PLAYER_ID = "862"  # data-player on the theq.fm playlist widget
STATION_TZ = "America/Vancouver"
MAX_DAYS = 7  # the station only exposes today plus the previous 6 days

DEFAULT_PLAYLIST = "The Q"
PLAYLIST_DESCRIPTION = "Songs played on 100.3 The Q! — synced from theq.fm/playlist"
EXPLAIN_TOP = 5  # results per search shown by --explain
RETRY_MISSING_DAYS = 14

log = logging.getLogger("theq-to-tidal")


# --------------------------------------------------------------------------
# Station titles
# --------------------------------------------------------------------------

# Compilations are acceptable but a studio album or single is preferred.
REPRISE_RE = re.compile(r"\breprise\b", re.I)

COMPILATION_RE = re.compile(
    r"greatest hits|best of|\bhits\b|collection|anthology|essential|"
    r"\bgold\b|definitive|ultimate|decade|singles|now that'?s|various",
    re.I,
)


def split_medley(title: str) -> list[str]:
    """Split a station entry like "Heartbreaker/Living Loving Maid" in two.

    The station logs songs played back to back as one entry. Parts shorter
    than three characters are not split ("AC/DC"-style titles).
    """
    parts = [p.strip() for p in re.split(r"\s*/\s*", title)]
    if len(parts) > 1 and all(len(p) >= 3 for p in parts):
        return parts
    return [title]


def strip_unwanted_markers(title: str) -> str:
    """Remove "(Live)", "[Unplugged]", " - Live at X" etc. from a station title.

    Parentheticals that are part of the real title, like
    "(Don't Fear) The Reaper", are kept.
    """

    def drop(match: re.Match) -> str:
        return "" if UNWANTED_RE.search(match.group(0)) else match.group(0)

    cleaned = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", drop, title)
    cleaned = re.sub(r"\s+-\s+.*$", drop, cleaned)
    return cleaned.strip() or title.strip()


# --------------------------------------------------------------------------
# Station feed
# --------------------------------------------------------------------------


def song_key(artist: str, title: str) -> str:
    return f"{norm(artist)}|{core_title(title)}"


@dataclass
class Play:
    artist: str
    title: str  # as the station lists it
    search_title: str  # with "(Live)" etc. removed
    played_at: int  # unix timestamp of the earliest play seen

    @property
    def key(self) -> str:
        return song_key(self.artist, self.search_title)

    @property
    def part_keys(self) -> list[str]:
        return [song_key(self.artist, p) for p in split_medley(self.search_title)]

    def __str__(self) -> str:
        return f"{self.artist} - {self.title}"


def fetch_station_plays(days: int) -> list[Play]:
    """Return unique songs played over the last `days` days, oldest first."""
    http = requests.Session()
    http.headers["User-Agent"] = "Mozilla/5.0 (playlist sync script)"
    plays: dict[str, Play] = {}

    for day in range(0, -days, -1):
        params = {"day": day, "playerID": STATION_PLAYER_ID, "tz": STATION_TZ}
        try:
            resp = http.get(STATION_API, params=params, timeout=30)
            resp.raise_for_status()
            payload = resp.json()
        except (requests.RequestException, ValueError) as exc:
            log.warning("Could not fetch station history for day %s: %s", day, exc)
            continue

        if payload.get("status") != "success":
            log.warning("Station returned %r for day %s", payload.get("status"), day)
            continue

        data = payload.get("data") or {}
        songs = data.get("songs") or []
        log.info("%s: %d plays", data.get("date", f"day {day}"), len(songs))

        for song in songs:
            artist = (song.get("artist_name") or "").strip()
            title = (song.get("song_name") or "").strip()
            if not artist or not title:
                continue
            play = Play(
                artist=artist,
                title=title,
                search_title=strip_unwanted_markers(title),
                played_at=int(song.get("last_played") or 0),
            )
            existing = plays.get(play.key)
            if existing is None or play.played_at < existing.played_at:
                plays[play.key] = play

    return sorted(plays.values(), key=lambda p: p.played_at)


# --------------------------------------------------------------------------
# TIDAL


def track_key(track) -> str:
    artist = track.artist.name if getattr(track, "artist", None) else ""
    return f"{norm(artist)}|{core_title(song_title(track))}"


def primary_artist(artist: str) -> str:
    """First credited name: "U2 With Bb King" -> "U2"."""
    first = re.split(
        r"\s+(?:&|and|with|feat\.?|featuring|ft\.?)\s+", artist, flags=re.I
    )[0]
    return first.strip() or artist


def is_live_reason(reason: str) -> bool:
    return bool(re.search(r"\blive\b|unplugged|in concert", reason, re.I))


class Searcher(TrackSearch):
    """Finds studio versions on TIDAL, caching raw search results per run."""

    def __init__(
        self,
        session: tidalapi.Session,
        delay: float,
        allow_live: bool = False,
        explain: bool = False,
    ):
        super().__init__(session, delay, explain)
        self.allow_live = allow_live

    @staticmethod
    def _queries(artist: str, title: str) -> list[tuple[str, int]]:
        flat = title.replace("/", " ")
        core = SUFFIX_RE.sub("", title).strip().replace("/", " ") or flat
        primary = primary_artist(artist)
        candidates = [
            f"{artist} {flat}",
            f"{artist} {core}",
            f"{primary} {flat}",  # truncated/joint artist credits
            f"{primary} {words_to_digits(core)}",  # "Three" -> "3"
            flat,  # odd artist spellings
        ]
        queries, seen = [], set()
        for q in candidates:
            q = re.sub(r"\s+", " ", q).strip()
            if q and q.lower() not in seen:
                seen.add(q.lower())
                queries.append((q, SEARCH_LIMIT))
        # Last resort: the artist's top tracks, scored fuzzily. Catches
        # truncated or misspelt titles TIDAL's search does not.
        queries.append((primary, 50))
        return queries

    def find(
        self,
        artist: str,
        title: str,
        min_title: float = MIN_TITLE_SCORE,
        allow_live: bool = False,
    ):
        """Best studio-version match for one song, or None.

        With allow_live, a live version is returned when there is no studio one.
        """
        seen: set = set()
        best, best_rank = None, float("-inf")
        live, live_rank = None, float("-inf")

        for query, limit in self._queries(artist, title):
            results = self.search(query, limit)
            if self.explain:
                print(f"    top results for '{query}':")
                for track in results[:EXPLAIN_TOP]:
                    print(
                        f"      t={title_score(title, track):.2f} "
                        f"a={artist_score(artist, track):.2f} {describe(track)}"
                    )
                if not results:
                    print("      (none)")
            for position, track in enumerate(results):
                if track.id in seen:
                    continue
                seen.add(track.id)

                t_score = title_score(title, track)
                a_score = artist_score(artist, track)
                if t_score < min_title or a_score < MIN_ARTIST_SCORE:
                    if self.explain and t_score >= 0.6 and a_score >= 0.5:
                        print(
                            f"    no  t={t_score:.2f} a={a_score:.2f} "
                            f"{describe(track)}: title/artist too different"
                        )
                    continue

                album = getattr(track, "album", None)
                album_name = getattr(album, "name", "") or ""
                album_type = (getattr(album, "type", "") or "").upper()
                rank = 2 * t_score + a_score - 0.01 * position
                if album_type == "COMPILATION" or COMPILATION_RE.search(album_name):
                    rank -= 0.3
                if album_type in ("SINGLE", "EP"):
                    rank -= 0.05
                # "Song (Reprise)" shares the core title; prefer the song itself
                # unless the station asked for the reprise.
                full_name = getattr(track, "full_name", None) or track.name or ""
                if REPRISE_RE.search(full_name) and not REPRISE_RE.search(title):
                    rank -= 0.2

                reason = unwanted_reason(track, title)
                if reason is None and getattr(track, "available", True) is False:
                    reason = "not streamable"
                if self.explain:
                    verdict = f"no  ({reason})" if reason else f"ok  rank={rank:.2f}"
                    print(
                        f"    {verdict} t={t_score:.2f} a={a_score:.2f} "
                        f"{describe(track)}"
                    )
                if reason:
                    log.debug("  reject %s: %s", describe(track), reason)
                    if is_live_reason(reason) and rank > live_rank:
                        live, live_rank = track, rank
                    continue
                if rank > best_rank:
                    best, best_rank = track, rank

            if best is not None and best_rank >= 2.9:
                break  # near-perfect hit; no need for fallback queries

        if best is None and allow_live and live is not None:
            log.info("No studio version of %s - %s; using live", artist, title)
            return live
        return best

    def resolve(self, play: Play) -> tuple[list, list[str]]:
        """Return (tracks to add, titles not found) for one station entry.

        Studio versions are always tried first; live versions (with
        --allow-live) only fill in what is still missing at the end.
        """
        parts = split_medley(play.search_title)
        if len(parts) == 1:
            track = self.find(play.artist, play.search_title) or (
                self.allow_live
                and self.find(play.artist, play.search_title, allow_live=True)
            )
            return ([track], []) if track else ([], [play.search_title])

        # "Separate Ways/Worlds Apart" and "867-5309/Jenny" are one song;
        # only take the whole title when TIDAL has it nearly verbatim.
        whole = self.find(play.artist, play.search_title, min_title=0.95)
        if whole is not None:
            return [whole], []

        found, missing = [], []
        for part in parts:
            track = self.find(play.artist, part)
            if track is None:
                missing.append(part)
            elif all(t.id != track.id for t in found):
                found.append(track)

        if missing and self.allow_live:
            if not found:
                whole = self.find(
                    play.artist, play.search_title, min_title=0.95, allow_live=True
                )
                if whole is not None:
                    return [whole], []
            still_missing = []
            for part in missing:
                track = self.find(play.artist, part, allow_live=True)
                if track is None:
                    still_missing.append(part)
                elif all(t.id != track.id for t in found):
                    found.append(track)
            missing = still_missing
        return found, missing


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


STATE_VERSION = 2

# The user's own choices, kept when the search cache is cleared:
#   rejected: TIDAL track id -> track the user unchecked; never added again
#   ignored:  song key -> song not found that the user chose to ignore
#   manual:   song key -> track the user picked by hand for a song not found
DECISIONS = ("rejected", "ignored", "manual")


def load_state(path: Path) -> dict:
    fresh = {"version": STATE_VERSION, "matches": {}}
    fresh.update({name: {} for name in DECISIONS})
    if not path.exists():
        return fresh
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Could not read state file {path}: {exc}")
    if state.get("version") != STATE_VERSION:
        # Matching rules changed; old cached results would hide the fixes.
        log.info("Matching rules changed since the last run; clearing the cache")
        fresh.update({name: state.get(name) or {} for name in DECISIONS})
        return fresh
    state.setdefault("matches", {})
    for name in DECISIONS:
        state.setdefault(name, {})
    return state


def save_state(path: Path, state: dict) -> None:
    state["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def still_missing(state: dict, play: Play, entry: dict) -> list[str]:
    """Missing parts of a play the user has not matched by hand or ignored."""
    return [
        part
        for part in entry.get("missing", [])
        if song_key(play.artist, part) not in state["manual"]
        and song_key(play.artist, part) not in state["ignored"]
    ]


def cached_entry(state: dict, play: Play, retry_missing: bool) -> dict | None:
    """The cached result for a play, or None if it should be searched again."""
    entry = state["matches"].get(play.key)
    if entry is None:
        return None
    if not still_missing(state, play, entry):
        return entry
    if retry_missing:
        return None
    try:
        checked = datetime.fromisoformat(entry["checked"])
    except (KeyError, ValueError):
        return None
    if datetime.now(timezone.utc) - checked > timedelta(days=RETRY_MISSING_DAYS):
        return None
    return entry


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def explain(args: argparse.Namespace) -> int:
    """Print every TIDAL candidate for the given songs and why it was chosen."""
    session = login()
    searcher = Searcher(session, args.delay, allow_live=args.allow_live, explain=True)
    for spec in args.explain:
        artist, sep, title = spec.partition(" - ")
        if not sep:
            raise SystemExit(f"--explain needs 'Artist - Title', got {spec!r}")
        play = Play(artist.strip(), title.strip(), strip_unwanted_markers(title.strip()), 0)
        print(f"\n{play}  (searching for '{play.search_title}')")
        tracks, missing = searcher.resolve(play)
        for track in tracks:
            print(f"  => {describe(track)}")
        for part in missing:
            print(f"  => not found: {part}")
    return 0


@dataclass
class Pending:
    """A TIDAL track about to be added for a station play."""

    play: Play
    id: str
    isrc: str | None
    label: str
    single: bool  # the play is one song that matched this one track


def want_interactive(args: argparse.Namespace) -> bool:
    """Show the review screen only when a person is at a terminal."""
    if args.no_interactive or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    try:
        import theq_tui  # noqa: F401
    except ImportError:
        log.warning(
            "textual is not installed (pip install textual); "
            "adding songs without the review screen"
        )
        return False
    return True


def review_interactively(
    state: dict,
    searcher: Searcher,
    to_add: list[Pending],
    unmatched: list[tuple[Play, str]],
    have_ids: set[str],
    dry_run: bool,
) -> list[Pending] | None:
    """Let the user uncheck tracks and match missing songs by hand.

    Records the choices in state and returns the tracks to add, or None if
    the user quit.
    """
    from theq_tui import Candidate, Missing, review

    def label(track) -> str:
        minutes, seconds = divmod(int(getattr(track, "duration", 0) or 0), 60)
        text = f"{describe(track)}  {minutes}:{seconds:02d}"
        reason = unwanted_reason(track, track.name or "")
        if reason:
            text += f"  ({reason})"
        if str(track.id) in have_ids:
            text += "  (already in playlist)"
        return text

    candidates = [Candidate(f"{p.play}  →  {p.label}") for p in to_add]
    missing = [
        Missing(f"{play.artist} - {part}", f"{primary_artist(play.artist)} {part}")
        for play, part in unmatched
    ]

    # Log lines would scribble over the full-screen UI.
    logging.disable(logging.CRITICAL)
    try:
        result = review(
            candidates,
            missing,
            lambda query: searcher.search(query, SEARCH_LIMIT),
            label,
            dry_run=dry_run,
        )
    finally:
        logging.disable(logging.NOTSET)
    if result is None:
        return None

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for i in result.rejected:
        p = to_add[i]
        state["rejected"][p.id] = {
            "isrc": p.isrc,
            "song": p.play.key if p.single else None,
            "station": str(p.play),
            "match": p.label,
            "at": now,
        }
    keep = [to_add[i] for i in result.keep]
    ids = {p.id for p in keep} | have_ids
    for i in result.matched:
        play, part = unmatched[i]
        track = missing[i].match
        tidal_id, isrc = str(track.id), getattr(track, "isrc", None)
        state["manual"][song_key(play.artist, part)] = {
            "id": tidal_id,
            "isrc": isrc,
            "match": describe(track),
            "station": f"{play.artist} - {part}",
            "at": now,
        }
        if tidal_id not in ids:
            keep.append(Pending(play, tidal_id, isrc, describe(track), single=False))
            ids.add(tidal_id)
    for i in result.ignored:
        play, part = unmatched[i]
        state["ignored"][song_key(play.artist, part)] = {
            "station": f"{play.artist} - {part}",
            "at": now,
        }

    print(
        f"\nYour choices: {len(result.rejected)} unchecked, "
        f"{len(result.matched)} matched by hand, {len(result.ignored)} ignored."
    )
    return keep


def run(args: argparse.Namespace) -> int:
    if args.explain:
        return explain(args)
    interactive = want_interactive(args)

    plays = fetch_station_plays(args.days)
    if not plays:
        print("No songs found in the station history.")
        return 1
    log.info("%d unique songs played in the last %d day(s)", len(plays), args.days)

    state = load_state(args.state)
    session = login()
    playlist = find_playlist(
        session,
        args.playlist,
        args.playlist_id,
        create=args.create,
        description=PLAYLIST_DESCRIPTION,
    )
    existing = playlist_tracks(playlist)
    log.info("Playlist '%s' has %d tracks", playlist.name, len(existing))

    have_ids = {str(t.id) for t in existing}
    have_isrcs = {t.isrc for t in existing if getattr(t, "isrc", None)}
    have_keys = {track_key(t) for t in existing}

    rejected = state["rejected"]
    rejected_isrcs = {e["isrc"] for e in rejected.values() if e.get("isrc")}
    rejected_songs = {e["song"] for e in rejected.values() if e.get("song")}

    searcher = Searcher(session, args.delay, allow_live=args.allow_live)
    to_add: list[Pending] = []
    unmatched: list[tuple[Play, str]] = []
    skipped = declined = searched = 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    for play in plays:
        if play.key in have_keys or all(k in have_keys for k in play.part_keys):
            skipped += 1
            continue
        if play.key in rejected_songs:
            declined += 1
            continue

        entry = cached_entry(state, play, args.retry_missing)
        if entry is None:
            searched += 1
            tracks, missing = searcher.resolve(play)
            entry = {
                "artist": play.artist,
                "title": play.title,
                "tracks": [
                    {"id": str(t.id), "isrc": t.isrc, "match": describe(t)}
                    for t in tracks
                ],
                "missing": missing,
                "checked": now,
            }
            state["matches"][play.key] = entry
            if searched % 25 == 0:
                save_state(args.state, state)  # keep progress if interrupted

        tracks = list(entry["tracks"])
        for part in entry.get("missing", []):
            pick = state["manual"].get(song_key(play.artist, part))
            if pick:
                tracks.append(pick)
        single = len(tracks) == 1 and len(split_medley(play.search_title)) == 1

        new_here = declined_here = 0
        for track in tracks:
            tidal_id, isrc = track["id"], track.get("isrc")
            if tidal_id in have_ids or (isrc and isrc in have_isrcs):
                continue
            if tidal_id in rejected or (isrc and isrc in rejected_isrcs):
                declined_here += 1
                continue
            label = track.get("match") or tidal_id
            to_add.append(Pending(play, tidal_id, isrc, label, single))
            have_ids.add(tidal_id)
            if isrc:
                have_isrcs.add(isrc)
            new_here += 1
        if tracks and not new_here:
            if declined_here:
                declined += 1
            else:
                skipped += 1
        have_keys.add(play.key)
        unmatched += [(play, part) for part in still_missing(state, play, entry)]

    save_state(args.state, state)

    print(
        f"\n{len(plays)} songs from the station: {skipped} already in playlist, "
        f"{declined} unchecked before, {len(to_add)} new tracks, "
        f"{len(unmatched)} not found on TIDAL "
        f"({searched} songs searched, {searcher.calls} TIDAL searches this run)."
    )

    if interactive and (to_add or unmatched):
        chosen = review_interactively(
            state, searcher, to_add, unmatched, have_ids, args.dry_run
        )
        if chosen is None:
            print("Quit from the review screen: nothing was added or remembered.")
            return 0
        save_state(args.state, state)
        to_add = chosen
        for p in to_add:
            print(f"  + {p.play}  ->  {p.label}")
    else:
        for p in to_add:
            print(f"  + {p.play}  ->  {p.label}")
        if unmatched:
            print("\nNot found on TIDAL (studio version):")
            for play, part in unmatched:
                print(f"  ? {play.artist} - {part}")
            print("Check one with: python theq_to_tidal.py --explain 'Artist - Title'")
            print("Or run it in a terminal to search TIDAL for them yourself.")

    if not to_add:
        return 0
    if args.dry_run:
        print("\nDry run: nothing was added. Re-run without --dry-run to add.")
        return 0

    added = failed = 0
    ids = [p.id for p in to_add]
    for i in range(0, len(ids), ADD_CHUNK):
        chunk = ids[i : i + ADD_CHUNK]
        try:
            with_retry("adding tracks", playlist.add, chunk, allow_duplicates=False)
            added += len(chunk)
        except Exception as exc:
            failed += len(chunk)
            log.error("Failed to add %d tracks: %s", len(chunk), exc)
        time.sleep(args.delay)

    summary = f"\nAdded {added} tracks to '{playlist.name}'"
    print(summary + (f", {failed} failed." if failed else "."))
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--playlist", default=DEFAULT_PLAYLIST, help="playlist name (default: %(default)s)"
    )
    parser.add_argument("--playlist-id", help="playlist UUID; overrides --playlist")
    parser.add_argument(
        "--create", action="store_true", help="create the playlist if it is missing"
    )
    parser.add_argument(
        "--days",
        type=int,
        default=MAX_DAYS,
        choices=range(1, MAX_DAYS + 1),
        metavar=f"1-{MAX_DAYS}",
        help="days of station history to read (default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show what would be added, change nothing"
    )
    parser.add_argument(
        "--retry-missing",
        action="store_true",
        help="search again for songs not found on earlier runs",
    )
    parser.add_argument(
        "--state", type=Path, default=STATE_FILE, help="cache file (default: %(default)s)"
    )
    parser.add_argument(
        "--delay", type=float, default=DEFAULT_DELAY, help="seconds between TIDAL calls"
    )
    parser.add_argument(
        "--allow-live",
        action="store_true",
        help="use a live version when TIDAL has no studio version of a song",
    )
    parser.add_argument(
        "--no-interactive",
        action="store_true",
        help="skip the review screen and add every match (the screen is only "
        "shown when run in a terminal, so cron jobs never see it)",
    )
    parser.add_argument(
        "--explain",
        action="append",
        metavar="'ARTIST - TITLE'",
        help="show every TIDAL candidate for a song and why it was or was not "
        "chosen, then exit (repeatable; changes nothing)",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    # tidalapi/urllib3 are chatty at DEBUG; keep -v about this script.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("tidalapi").setLevel(logging.WARNING)
    return run(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nInterrupted. Re-run to pick up where it left off.")
