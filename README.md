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
show up after 30 seconds of playing. Pausing a song and picking it up later (even after
a restart) keeps it one listen, as long as both parts together are no longer than the
song plus 10 seconds; past that it counts as a second play.

## Genres

No accounts or keys needed. For each new song the first source that finds something wins:

1. [MusicBrainz](https://musicbrainz.org), the song itself (detailed, community-curated genres)
2. MusicBrainz, the song's album
3. Apple (iTunes Search), one broad genre for the song, e.g. "Alternative"
4. Deezer, the broad genres of the song's album
5. MusicBrainz, the artist

Apple and Deezer cover small artists MusicBrainz doesn't know.

The work is split so the collector stays light and the app never waits on the network:

- **songCollector** asks the services about each new song in the background, about 20 seconds
  after recording it (and every 2 minutes for anything still queued). It only saves their raw
  answers, stopping at the first service that has a genre.
- **The app** turns those saved answers into genres when it opens, and whenever more arrive.
  This takes milliseconds, so your stats are complete right away. It all happens quietly;
  click **Update now** to see how many songs are still waiting for genres.

Requests wait in one queue per service, with wide gaps well under each limit: MusicBrainz
1 every 2 seconds, Apple 10 a minute, Deezer 1 a second. If a service still refuses a
request, the song goes back in line and that service waits: 30 minutes if the refusal was
aimed at us (longer if it asks for longer). At busy hours MusicBrainz turns away part of
everyone's requests; those refusals only wait 1, 2, 4... minutes (up to 30). The queue, the answers saved so far and the timers are all kept on
disk, so turning your PC off loses nothing: the collector picks up where it left off at the
next login, and a restart can't send a burst. Settings has a button to retry songs that
found nothing.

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
