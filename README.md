# tidal

Small Python scripts for managing a TIDAL account.

- `theq_to_tidal.py` — adds songs played on 100.3 The Q! (theq.fm) to a TIDAL playlist.
- `theq_tui.py` — the review screen `theq_to_tidal.py` shows before adding songs.
- `csv_to_tidal.py` — adds songs from a CSV (Title, Artist, Album) to a TIDAL playlist.
- `tidal_clear_favourites.py` — backs up, clears and restores favourite tracks, albums and artists.
- `tidal_common.py` — login, playlist and song-matching code shared by `theq_to_tidal.py` and `csv_to_tidal.py`.

## Requirements

- Python 3 (developed on 3.14)
- A TIDAL account
- `tidalapi` >= 0.8.0 (tested on 0.8.11) and `requests`
- `textual` for the review screen (tested on 8.2.8). Without it, `theq_to_tidal.py` adds songs without asking.

## Setup

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install "tidalapi>=0.8.0" requests textual
```

## First run: log in

```sh
python theq_to_tidal.py --dry-run
```

The first run prints a `link.tidal.com` URL and code. Open it in a browser and approve the login.
The script saves the token to `~/.tidal_session.json` and reuses it on later runs.
`tidal_clear_favourites.py` uses the same file.

If login stops working, delete `~/.tidal_session.json` and run the script again.

## Usage

```sh
python theq_to_tidal.py --dry-run                # show what would be added, change nothing
python theq_to_tidal.py --create                 # add new songs to "The Q", creating it if missing
python theq_to_tidal.py                          # add new songs to an existing "The Q" playlist
python theq_to_tidal.py --days 1                 # only today's plays (1-7, default 7)
python theq_to_tidal.py --playlist "Other"       # use a different playlist name
python theq_to_tidal.py --playlist-id <uuid>     # target a playlist by UUID
python theq_to_tidal.py --allow-live             # use a live version if no studio one exists
python theq_to_tidal.py --retry-missing          # search again for songs not found before
python theq_to_tidal.py --no-interactive         # skip the review screen
python theq_to_tidal.py --explain "Black Sabbath - War Pigs"  # debug a match
python theq_to_tidal.py -v                       # verbose logging
```

Run `python theq_to_tidal.py --help` to see every option.

### Review screen

Run in a terminal, the script opens a review screen before it adds anything. It has two tabs:

- **To add**: every track it found, all checked. `Space` unchecks a track. `a` checks all and `n` unchecks all.
  Unchecked tracks are remembered and never offered again, including on cron runs.
- **Not found**: songs it could not match. `Enter` opens a TIDAL search with the song's artist and title filled in.
  Edit the search and press `Enter` to search again, then pick a result.
  The match is added to the To add tab and remembered for later runs.
  `i` ignores the song, so it is never listed or searched for again. `x` clears a match or an ignore.

`s` saves your choices and adds the checked tracks. With `--dry-run` it saves your choices but adds nothing.
`q` quits without adding or remembering anything. `1` and `2` switch tabs.

The screen is not shown when there is nothing to review or when the script is not run in a terminal (cron).
Your choices are kept in `theq_state.json` under `rejected`, `ignored` and `manual`.
To undo one, delete its entry from that file.

### How it works

- Reads the station's last 7 days of plays from the JSON feed behind https://www.theq.fm/playlist/.
- Searches TIDAL for the studio version of each song. Live, acoustic, demo, remix, karaoke and cover versions are skipped.
- Skips songs already in the playlist, matched by TIDAL ID, ISRC, or artist and title.
- Saves search results to `theq_state.json` next to the script, so later runs only search for new songs. Songs it could not find are searched again after 14 days, or right away with `--retry-missing`.

Re-running the script is safe. It only adds songs that are not in the playlist yet.

## Importing a CSV

```sh
python csv_to_tidal.py songs.csv --dry-run                  # pick a playlist from a list, preview
python csv_to_tidal.py songs.csv                            # pick a playlist from a list, then add
python csv_to_tidal.py songs.csv --playlist "My Playlist"   # target a playlist by name
python csv_to_tidal.py songs.csv --playlist-id <uuid>       # target a playlist by UUID
python csv_to_tidal.py songs.csv -v                         # show every candidate and its scores
```

The CSV needs a header row with `Title` and `Artist` columns. `Album` is optional.

- Songs are added in CSV order. Songs already in the playlist (same TIDAL ID or ISRC) are skipped, so re-running is safe.
- The `Album` column picks the release when TIDAL has several.
- A version named in the title, like `Creep - Acoustic` or `Holding Out for a Hero - Single Version`, is preferred over the plain track. Live, acoustic and remix versions are skipped unless the title asks for one.
- Rows that cannot be found are listed at the end.

## Running on a schedule

The station feed only goes back 7 days, so run the script at least once a week. Example cron entry that runs daily at 06:00:

```cron
0 6 * * * cd /path/to/tidal && .venv/bin/python theq_to_tidal.py >> theq.log 2>&1
```

Log in once by hand before adding the cron entry. Cron cannot complete the browser login.
