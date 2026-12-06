#!/usr/bin/env python3
"""Import a CSV of Title, Artist, Album rows into a TIDAL playlist.

Each row is looked up on TIDAL and appended to the playlist in CSV order.
Songs already in the playlist (same TIDAL id or ISRC) are skipped, so the
import is safe to re-run.

Matching uses the fuzzy title/artist rules in tidal_common.py, plus:

  * The Album column is used to prefer the right release.
  * A version named in the title ("Creep - Acoustic", "... - Single Version")
    is preferred over the plain studio track. Live, acoustic, remix etc.
    versions are rejected unless the CSV row asks for one.

Usage:
    pip install tidalapi requests

    python csv_to_tidal.py songs.csv --dry-run              # pick playlist, preview
    python csv_to_tidal.py songs.csv                        # pick playlist from a list
    python csv_to_tidal.py songs.csv --playlist "My List"   # by name
    python csv_to_tidal.py songs.csv --playlist-id UUID     # by id

The CSV needs a header row with Title and Artist columns; Album is optional.
Shares the login token file (~/.tidal_session.json) with the other scripts.
Requires tidalapi >= 0.8.0 (tested against 0.8.11).
"""

from __future__ import annotations

import argparse
import csv
import logging
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import tidalapi

from tidal_common import (
    ADD_CHUNK,
    DEFAULT_DELAY,
    MIN_ARTIST_SCORE,
    MIN_TITLE_SCORE,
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
    similarity,
    title_score,
    unwanted_reason,
    with_retry,
)

log = logging.getLogger("csv-to-tidal")


@dataclass
class Row:
    line: int
    title: str
    artist: str
    album: str

    def __str__(self) -> str:
        return f"{self.artist} - {self.title}"


def read_csv(path: Path) -> list[Row]:
    try:
        # utf-8-sig drops the BOM that Excel/Numbers exports add.
        with path.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            columns = {(c or "").strip().lower(): c for c in reader.fieldnames or []}
            if "title" not in columns or "artist" not in columns:
                raise SystemExit(
                    f"{path} needs Title and Artist columns, found {reader.fieldnames}"
                )
            rows = []
            for rec in reader:
                title = (rec.get(columns["title"]) or "").strip()
                artist = (rec.get(columns["artist"]) or "").strip()
                album = (rec.get(columns.get("album", ""), "") or "").strip()
                if not title or not artist:
                    log.warning("Line %d: missing title or artist, skipped", reader.line_num)
                    continue
                rows.append(Row(reader.line_num, title, artist, album))
            return rows
    except OSError as exc:
        raise SystemExit(f"Could not read {path}: {exc}") from exc


# --------------------------------------------------------------------------
# Playlist selection
# --------------------------------------------------------------------------


def own_playlists(session: tidalapi.Session) -> list:
    """Playlists the user can add tracks to, sorted by name."""
    found, offset = [], 0
    while True:
        page = with_retry(
            "listing playlists",
            session.user.playlist_and_favorite_playlists,
            offset=offset,
            limit=50,
        )
        found += [p for p in page or [] if isinstance(p, tidalapi.UserPlaylist)]
        if not page or len(page) < 50:
            break
        offset += 50
    return sorted(found, key=lambda p: (p.name or "").lower())


def choose_playlist(session: tidalapi.Session):
    """Show a numbered list of the user's playlists and ask for one."""
    if not sys.stdin.isatty():
        raise SystemExit("No terminal to pick from; pass --playlist or --playlist-id")
    playlists = own_playlists(session)
    if not playlists:
        raise SystemExit("You have no playlists of your own to import into")

    shown = playlists
    while True:
        print()
        for i, p in enumerate(shown, 1):
            print(f"  {i:3}. {p.name}  ({p.num_tracks} tracks)")
        answer = input("\nPlaylist number, or text to filter (q to quit): ").strip()
        if answer.lower() in ("q", "quit"):
            raise SystemExit("Cancelled")
        if answer.isdigit() and 1 <= int(answer) <= len(shown):
            return shown[int(answer) - 1]
        if answer:
            matches = [p for p in playlists if answer.lower() in (p.name or "").lower()]
            if matches:
                shown = matches
                if len(matches) == 1:
                    confirm = input(f"Use '{matches[0].name}'? [Y/n] ").strip().lower()
                    if confirm in ("", "y", "yes"):
                        return matches[0]
                continue
            print(f"No playlist name contains '{answer}'")
        shown = playlists


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------


def first_artist(artist: str) -> str:
    """'Kayzo, Sullivan King, Papa Roach' -> 'Kayzo'."""
    return re.split(r"\s*,\s*", artist)[0] or artist


def find_track(searcher: TrackSearch, row: Row, verbose: bool):
    """Best TIDAL match for one CSV row, or None."""
    wants_variant = bool(UNWANTED_RE.search(row.title))
    lead = first_artist(row.artist)
    core = SUFFIX_RE.sub("", row.title).strip() or row.title
    queries = dict.fromkeys(
        q.strip()
        for q in (f"{lead} {row.title}", f"{lead} {core}", row.title)
        if q.strip()
    )

    seen: set = set()
    best, best_rank = None, float("-inf")
    for query in queries:
        for position, track in enumerate(searcher.search(query)):
            if track.id in seen:
                continue
            seen.add(track.id)

            t = title_score(row.title, track)
            a = artist_score(row.artist, track)
            if t < MIN_TITLE_SCORE or a < MIN_ARTIST_SCORE:
                continue
            reason = unwanted_reason(track, row.title)
            if reason and not wants_variant:
                log.debug("  reject %s: %s", describe(track), reason)
                continue
            if getattr(track, "available", True) is False:
                continue

            # How closely the full title incl. version matches what was asked
            # for: "Creep - Acoustic" should beat the plain "Creep".
            full = getattr(track, "full_name", None) or track.name
            version = similarity(norm(row.title), norm(full))
            album_name = getattr(getattr(track, "album", None), "name", "") or ""
            album = (
                max(
                    similarity(norm(row.album), norm(album_name)),
                    similarity(core_title(row.album), core_title(album_name)),
                )
                if row.album
                else 0.0
            )
            rank = 2 * t + a + version + album - 0.01 * position
            if verbose:
                print(
                    f"    t={t:.2f} a={a:.2f} v={version:.2f} al={album:.2f} "
                    f"rank={rank:.2f} {describe(track)}"
                )
            if rank > best_rank:
                best, best_rank = track, rank

        # Exact title, artist, version and album: no need to search further.
        if best_rank >= 4.95:
            break
    return best


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    rows = read_csv(args.csv)
    if not rows:
        print(f"No rows found in {args.csv}")
        return 1
    log.info("%d rows in %s", len(rows), args.csv)

    session = login()
    if args.playlist or args.playlist_id:
        playlist = find_playlist(session, args.playlist or "", args.playlist_id, create=False)
    else:
        playlist = choose_playlist(session)
    existing = playlist_tracks(playlist)
    log.info("Playlist '%s' has %d tracks", playlist.name, len(existing))

    have_ids = {str(t.id) for t in existing}
    have_isrcs = {t.isrc for t in existing if getattr(t, "isrc", None)}

    searcher = TrackSearch(session, args.delay)
    to_add: list[tuple[Row, str, str]] = []
    present: list[tuple[Row, str]] = []
    missing: list[Row] = []

    for row in rows:
        if args.verbose:
            print(f"\n{row}  [{row.album}]")
        track = find_track(searcher, row, args.verbose)
        if track is None:
            missing.append(row)
            continue
        tidal_id, isrc = str(track.id), getattr(track, "isrc", None)
        if tidal_id in have_ids or (isrc and isrc in have_isrcs):
            present.append((row, describe(track)))
            continue
        to_add.append((row, tidal_id, describe(track)))
        have_ids.add(tidal_id)
        if isrc:
            have_isrcs.add(isrc)

    print(
        f"\n{len(rows)} rows: {len(present)} already in '{playlist.name}', "
        f"{len(to_add)} to add, {len(missing)} not found "
        f"({searcher.calls} TIDAL searches)."
    )
    for row, _, label in to_add:
        print(f"  + {row}  ->  {label}")
    if missing:
        print("\nNot found on TIDAL:")
        for row in missing:
            print(f"  ? line {row.line}: {row}  [{row.album}]")
        print("See the candidates with: --verbose")

    if not to_add:
        return 1 if missing else 0
    if args.dry_run:
        print("\nDry run: nothing was added. Re-run without --dry-run to add.")
        return 0

    added = failed = 0
    ids = [tidal_id for _, tidal_id, _ in to_add]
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
    return 1 if failed or missing else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("csv", type=Path, help="CSV file with Title, Artist, Album columns")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--playlist", help="playlist name (default: pick from a list)")
    target.add_argument("--playlist-id", help="playlist UUID")
    parser.add_argument(
        "--dry-run", action="store_true", help="show what would be added, change nothing"
    )
    parser.add_argument(
        "--delay", type=float, default=DEFAULT_DELAY, help="seconds between TIDAL calls"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="show every candidate and its scores"
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("tidalapi").setLevel(logging.WARNING)
    return run(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nInterrupted. Re-run to continue; songs already added are skipped.")
