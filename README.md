# SpotiStats

Local listening stats for the Spotify desktop app on Windows. A tiny background
program (**songCollector**) records what Spotify plays; the **SpotiStats** app shows
your top songs, artists and genres ranked by time listened, plus insights, charts and
a history of every listen, for any time range. Everything stays on your PC.

## Requirements

- Windows 10 or 11
- The Spotify **desktop** app (plays on your phone or the web player aren't seen)
- Python 3.12 (3.10+ works) — `winget install Python.Python.3.12`, or from python.org
- Git, to clone the repo — `winget install Git.Git`

## Install

```powershell
git clone https://github.com/dinofied/spotistats.git
cd spotistats
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

That one script (takes a couple of minutes the first time):

1. creates a Python environment in `%USERPROFILE%\.spotistats\venv`
2. builds `songCollector.exe` and `SpotiStats.exe` into `%USERPROFILE%\.spotistats\bin`
3. adds songCollector to your Startup folder, so it runs hidden at every login
4. puts a **SpotiStats** shortcut on your desktop
5. starts songCollector now

No admin rights are needed. Once it's running, play something on Spotify; listens
show up after 30 seconds of playing.

## Genres

No accounts or keys needed. For each new song the first source that finds something wins:

1. [MusicBrainz](https://musicbrainz.org), the song itself (detailed, community-curated genres)
2. MusicBrainz, the song's album
3. Apple (iTunes Search), one broad genre for the song, e.g. "Alternative"
4. Deezer, the broad genres of the song's album
5. MusicBrainz, the artist

Apple and Deezer cover small artists MusicBrainz doesn't know. songCollector looks up new
songs in the background, about 20 seconds after it records them (and checks every 2 minutes
for anything still queued), one song at a time. The app never waits for this: it opens with
your stats straight away, shows "Finding genres for N new songs" in the sidebar while songs
are queued, and swaps in the genres as they arrive.

Each service gets far fewer requests than its limit allows: MusicBrainz at most 1 a second,
Apple about 17 a minute, Deezer 4 a second. Only one lookup runs per PC, even with
several windows open. If a service still asks to slow down, SpotiStats waits as long as
it asks and retries. If that keeps happening, lookups pause for 15 minutes. Settings has
a button to retry songs that found nothing.

## Moving your data to another PC

**Settings → Your data → Export data…** saves everything (listens, songs, tags,
covers) to one `.zip`. On the other PC, install SpotiStats and use **Import data…**.
Importing merges with what's already there. A listen of the same song at the same
start time is skipped, so importing the same file twice changes nothing. Settings are
not included. The file format is described at the top of
`portable.py`.

## Update

```powershell
cd spotistats
git pull
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

## Uninstall

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
```

This removes the startup entry, the desktop shortcut and the built programs. Your
listening history stays in `%USERPROFILE%\.spotistats` — delete that folder to remove it too.

## Where things are

| | |
|---|---|
| `%USERPROFILE%\.spotistats\spotistats.db` | your listening history (SQLite) |
| `%USERPROFILE%\.spotistats\covers\` | album art saved from Spotify |
| `%USERPROFILE%\.spotistats\config.json` | settings (tag filters) |
| `%USERPROFILE%\.spotistats\songCollector.log` | collector log, if something seems off |

## Development

Run from source without installing:

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
& "$env:USERPROFILE\.spotistats\venv\Scripts\python.exe" app.py --browser
```

| File | What it does |
|---|---|
| `songCollector.py` | reads Spotify's now-playing info from Windows, writes listens to SQLite |
| `enrich.py` | genre lookup for new songs (MusicBrainz, Apple, Deezer) |
| `stats.py` | rankings and insights queries |
| `portable.py` | export/import of all data as one .zip |
| `server.py` / `app.py` | local web server (127.0.0.1 only) and the app window |
| `static/` | the interface (plain HTML/CSS/JS); `static/fonts/` holds the bundled Manrope font (SIL Open Font License, see `OFL.txt`) |
| `build.ps1` | builds the two .exe files with PyInstaller |
| `make_icon.py` | redraws the logo and icon |
