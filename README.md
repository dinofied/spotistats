# SpotiStats

Local listening stats for the Spotify desktop app on Windows. A tiny background
program (**songCollector**) records what Spotify plays; the **SpotiStats** app shows
your top songs, albums, artists and genres ranked by time listened, plus insights, charts and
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

songCollector looks after itself: if Windows' media info ever stops answering, it
reconnects, and if it still gets stuck it restarts itself within about two minutes.
Opening SpotiStats also starts it if it isn't running.

Don't want anything recorded? Switch off **Settings → Recording**. songCollector then
stops reading Spotify (within a few seconds, no restart); your stats, imports and genre
lookups keep working.

## Genres

Genres come from [MusicBrainz](https://musicbrainz.org), whose detailed genres are
curated by its community. No accounts or keys needed. For each new song the first that
has genres wins:

1. the song itself
2. the song's album
3. the artist

Songs are looked up most-listened first. MusicBrainz is slow (one request every 2 seconds,
a few per song) and at busy hours it turns many requests away, so a large import can take
weeks to get all its genres; songs MusicBrainz doesn't know at all stay Untagged. Apple's
and Deezer's genres are not used: they are store categories, and most songs came out
"Alternative".

**Faster, with a free ListenBrainz token (optional).** [ListenBrainz](https://listenbrainz.org)
serves the same MusicBrainz genres in batches: it matches 50 songs per request and returns
the song, album and artist genres of up to 1000 songs in one more, so thousands of songs
take minutes. Sign up at listenbrainz.org, copy the token from listenbrainz.org/settings
and paste it into **Settings → Genre lookups**; the app checks it with ListenBrainz before
saving it. Its matches are kept only when the artist and title agree with yours; songs it
can't match go to MusicBrainz's one-at-a-time search as before. Without a token nothing
changes. Requests go 1 every 2 seconds (ListenBrainz allows 30 per 10 seconds).
With a token, song lengths come along with the genres; songs whose genres came earlier
are asked for their length once, in batches, after the genre queue is empty.

**Most specific genres.** The Genres page can show **All genres** or **Most specific**.
Most specific leaves a broad genre out of a song that also has a more specific form of it
(a longer name ending in it: *rock* next to *indie rock* or *pop rock*), so each song
counts toward the genres that describe it best.

**Artist pictures** come from Deezer too. Windows only gets the album cover from Spotify,
so the collector looks each artist up on Deezer once (most-listened first, 1 request a
second) and saves the picture. Where Deezer has no photo (or only one of the artist's
album covers), the artist shows the cover of the album of theirs you've listened to most,
and Deezer is asked again after 30 days.

**Album covers** come from Spotify through Windows, but only for songs played while the
collector runs, so albums from an imported Spotify history have none at first. The
collector finds those on Deezer (most-listened first, by exact artist and album title)
and saves a 300x300 copy, about 20 KB each. Album covers, artist pictures and the large
copies below take turns, so after a big import none of them waits hours for the others.

**Sharp pictures in the details.** Windows saves album covers at 300x300, so the collector
also fetches 1000x1000 copies from Deezer, in the same queue: the artist photos, and each
album's cover, kept only if it shows the very same image as the one from Spotify (a wrong
edition's cover is never used). Covers found on Deezer get their 1000x1000 copy once you've
listened to the album for an hour (to keep the covers folder small). The rest keep their
300x300 cover, and are never stretched past it.

Click any song, album, artist or genre for its details, and any picture there to see it at full size. Artists and genres list their albums and
songs ranked by time (Songs only, when none of the songs has album info); an album lists its songs.
In the details, the artists and album of a song and the rows of those lists open their own
details, with **Back** to return. **Search** (top left; Ctrl+K jumps there) finds songs, albums,
artists and genres by name.

**Featured artists count.** A song's time counts toward every artist on it: the main one
and the ones the title features ("Song (feat. A & B)", "(with A)"). Featured artists get
their own page and picture like any other.

**Song lengths** come from Spotify for songs played while the collector runs, and from
MusicBrainz (through its search or ListenBrainz) for the rest; the MusicBrainz length is
only shown, never used to merge listens.

**Insights** has a GitHub-style **Listening activity** calendar: a square per day, greener
the more you listened. Ranges over a year show one year at a time; click a day to see just
that day. **Custom** in the time range opens a picker: the first day on the left, the last
on the right, each with its own month and year lists (or arrows, or the mouse wheel over it).

The mouse's back and forward side buttons (or Alt+Left / Alt+Right) step through the pages
you opened, each back where you had scrolled to.

The work is split so the collector stays light and the app never waits on the network:

- **songCollector** asks MusicBrainz about each new song in the background, about 20 seconds
  after recording it (and every 2 minutes for anything still queued). It only saves the raw
  answers, stopping at the first (song, album, artist) that has a genre.
- **The app** turns those saved answers into genres when it opens, and whenever more arrive.
  This takes milliseconds, so your stats are complete right away. It all happens quietly;
  click **Update now** to see how many songs are still waiting for genres.

Requests wait in one queue per service, with wide gaps well under each limit: MusicBrainz
1 every 2 seconds, ListenBrainz 1 every 2 seconds, Deezer 1 a second. If a service still refuses a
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

## Importing your Spotify history

SpotiStats only sees what the desktop app plays from the day it's installed. To fill in
everything before that, and plays on your phone or other devices, ask Spotify for your
history:

1. On [spotify.com](https://www.spotify.com/account/privacy/), open **Account → Privacy →
   Download your data**.
2. Tick **Extended streaming history** (every play over the whole life of your account).
   The plain **Account data** download works too, but only covers the past year.
3. Spotify emails you a `.zip` when it's ready (this can take a while). In SpotiStats,
   choose **Settings → Your data → Import data…** and pick that `.zip` (or one of the
   `.json` files inside it).

Each play comes with the exact time listened, so it counts the same as a recorded one.
Podcasts, videos and plays shorter than the minimum listen are left out. Plays already
here are skipped, including ones songCollector recorded on this PC, so you can import
a newer download later to pick up your phone plays. New songs get their genres looked
up in the background like any other.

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

## Privacy and security

- **Nothing leaves your PC except genre and picture lookups.** MusicBrainz (and
  ListenBrainz, if you add a token) gets a song's title, artist and album, Deezer an
  artist's name and an album's title (for the pictures); your history, settings and
  covers stay local.
- **The ListenBrainz token stays on your PC.** It is kept in `config.json`, sent only to
  ListenBrainz, never shown back by the app's page, and not part of exports.
- **The app's web server only answers your own app.** It listens on 127.0.0.1 only, so
  other computers can't reach it. Websites you visit can't use it either: every request
  must be addressed to 127.0.0.1/localhost and carry a secret that is new at each launch
  and only the app's own page receives. Requests a browser marks as coming from another
  site are refused outright, pictures included, so a site can't even tell SpotiStats is
  installed.
- **Names can't become code.** Song, artist and album names come from Spotify, so anyone
  can write them; the app always shows them as plain text, and the page only runs its own
  script file (a Content-Security-Policy), so a name made to look like code never runs.
- **Only pictures are saved as pictures.** Covers and photos are kept only if they really
  are a PNG or JPEG under 5 MB, and pictures are only ever downloaded from Deezer's own
  image server.
- **Only you pick files.** Export and import to a file go through the app window's own
  file dialog; no request to the server can name a file on your PC.
- **Packages are pinned** to exact versions in `requirements.txt`, so installing or
  updating never pulls in an unreviewed release.

## Where things are

| | |
|---|---|
| `%USERPROFILE%\.spotistats\spotistats.db` | your listening history (SQLite) |
| `%USERPROFILE%\.spotistats\covers\` | album art saved from Spotify, artist pictures and 1000x1000 copies (`*-xl.jpg`) from Deezer |
| `%USERPROFILE%\.spotistats\config.json` | settings (tag filters, the ListenBrainz token if you added one) |
| `%USERPROFILE%\.spotistats\window.json` | where the app window was last closed (delete it to open maximized again) |
| `%USERPROFILE%\.spotistats\webview\` | the app window's own cache (compiled graphics, the time range you picked); safe to delete |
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
| `enrich.py` | genre lookup for new songs (MusicBrainz), covers and artist pictures (Deezer) |
| `stats.py` | rankings and insights queries |
| `portable.py` | export/import of all data as one .zip |
| `spotify_history.py` | import of Spotify's own listening history download |
| `server.py` / `app.py` | local web server (127.0.0.1 only) and the app window |
| `winplace.py` | remembers the window's place, size and screen between launches |
| `static/` | the interface (plain HTML/CSS/JS); `static/fonts/` holds the bundled Manrope font (SIL Open Font License, see `OFL.txt`) |
| `build.ps1` | builds the two .exe files with PyInstaller |
