"""Background listener: records what the local Spotify client plays.

Reads the track Spotify reports to Windows (the media overlay info), adds up
the time it is actually playing, and writes one row per listen to SQLite.
Background threads ask the genre services about new songs and save their raw
answers: ListenBrainz in batches when Settings has a token (enrich.run_listenbrainz),
MusicBrainz's search one song at a time otherwise (enrich.run_fetch). The app turns
the answers into genres when it opens.
Run with pythonw so there is no console window.

Design for lightness:
  * one cheap poll per second (a property read, no network);
  * nothing is written until a listen passes min_listen_seconds, so skips
    never touch the disk;
  * the open listen is saved every flush_seconds and on track change/stop,
    so a crash or shutdown loses at most ~30 s;
  * a song picked up again right after its last listen (a pause, a jump back)
    continues that listen, unless together they pass its length + 10 s;
  * genre requests run one at a time in per-service queues with wide gaps; a
    refused request is requeued and that service waits (30 minutes, or 1, 2,
    4... minutes when it is just busy for everyone);
  * the genre queue is kept on disk, so after a shutdown it resumes where it was;
  * recording can be switched off in Settings: then only the genre lookups run
    (for imported songs) and Spotify isn't read at all;
  * every call into Windows' media controls has a time limit, and a watchdog
    restarts the collector if its loop still gets stuck, so it never silently
    stops recording.
"""
import asyncio
import ctypes
import faulthandler
import logging
import logging.handlers
import os
import subprocess
import sys
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone

import db

PLAYING = 4  # GlobalSystemMediaTransportControlsSessionPlaybackStatus.Playing
LOOKUP_CHECK_SECONDS = 120  # how often the lookup thread checks for queued songs
LOOKUP_DELAY_SECONDS = 20   # after a new listen: wait a bit, so a run of skips is batched
IDLE_SECONDS = 5            # while recording is off: how often to check whether it's back on
WINRT_TIMEOUT = 10          # longest wait for an answer from Windows' media controls
STUCK_SECONDS = 90          # main loop silent this long: the watchdog restarts the collector

log = logging.getLogger("songCollector")


@dataclass
class Snapshot:
    """What Spotify is showing right now."""
    title: str
    artist: str
    album: str
    album_artist: str
    playing: bool
    position: float  # seconds into the track (estimated)
    duration: float = 0.0  # song length in seconds (0 if Spotify didn't say)

    @property
    def key(self):
        return (db.norm(self.artist), db.title_key(self.title))


def is_ad(s):
    return (
        not s.title or not s.artist
        or db.norm(s.artist) == "spotify"
        or db.norm(s.title) in ("advertisement", "spotify")
    )


class Tracker:
    """Turns a stream of snapshots into listens. No WinRT here, so it can be
    driven by fake snapshots in tests."""

    def __init__(self, conn, cfg, on_new_listen=None):
        self.conn = conn
        self.on_new_listen = on_new_listen
        self.min_ms = int(cfg["min_listen_seconds"] * 1000)
        self.flush_every = cfg["flush_seconds"]
        self.max_step = max(3.0, cfg["poll_seconds"] * 3)
        self._reset()
        self.last_tick = None
        self.prev = self._last_listen()

    def _last_listen(self):
        """The newest saved listen, so a song resumed after a restart can continue it."""
        r = self.conn.execute(
            "SELECT l.id, l.ms_listened, l.track_id, t.artist_credit, t.title FROM listens l "
            "JOIN tracks t ON t.id = l.track_id ORDER BY l.started_at DESC, l.id DESC LIMIT 1"
        ).fetchone()
        if r is None:
            return None
        return {"id": r[0], "ms": r[1], "track_id": r[2], "key": (db.norm(r[3]), db.title_key(r[4]))}

    def _reset(self):
        self.current = None       # Snapshot of the song being listened to
        self.started_at = None    # unix seconds when the listen began
        self.ms = 0               # time spent playing
        self.listen_id = None     # row id once written
        self.track_id = None
        self.album_id = None
        self.last_flush = 0.0
        self.last_pos = None
        self.cover_pending = False
        self.merging = None       # the previous listen of this same song, being continued

    # -- called once per poll
    def tick(self, snap, now=None):
        now = time.time() if now is None else now
        step = 0.0 if self.last_tick is None else min(now - self.last_tick, self.max_step)
        self.last_tick = now

        if snap is None or is_ad(snap):
            # Spotify closed, or an ad: count the time up to now, then close the listen.
            if self.current and self._was_playing:
                self.ms += int(step * 1000)
            self.finish()
            return

        if self.current is None or snap.key != self.current.key or self._restarted(snap):
            if self.current and self._was_playing:
                self.ms += int(step * 1000)
            self.finish()
            self.current = snap
            self.started_at = int(now)
            if self.prev and self.prev["key"] == snap.key:
                self.merging = self.prev  # same song again right after: continue that listen
            else:
                self.cover_pending = True
        else:
            # Same song: the time since the last poll counts if it was playing then.
            if self._was_playing:
                self.ms += int(step * 1000)
            self.current = snap

        self._was_playing = snap.playing
        self.last_pos = snap.position

        if (self.ms >= self.min_ms or self.merging) and now - self.last_flush >= self.flush_every:
            self.flush(now)

    _was_playing = False

    def _restarted(self, snap):
        """Same song played again (repeat, or jumped back to the start)."""
        return (
            self.last_pos is not None
            and snap.position < 10
            and snap.position + 15 < self.last_pos
        )

    def _limit_ms(self, track_id):
        """Most a single listen of this song can hold: its length + 10 s (-1 if unknown)."""
        dur = int(self.current.duration * 1000)
        if not dur:
            row = self.conn.execute("SELECT duration_ms FROM tracks WHERE id=?", (track_id,)).fetchone()
            dur = (row and row[0]) or 0
        return dur + db.MERGE_SLACK_MS if dur else -1

    def _save_duration(self):
        """Remember the song's length (used to tell a resumed listen from a second play)."""
        if self.current.duration:
            self.conn.execute("UPDATE tracks SET duration_ms=? WHERE id=?",
                              (int(self.current.duration * 1000), self.track_id))

    def flush(self, now=None):
        if self.current is None:
            return
        c = self.conn
        now = time.time() if now is None else now
        if self.merging is not None:
            m = self.merging
            if m["ms"] + self.ms <= self._limit_ms(m["track_id"]):
                if self.ms:  # still fits in one play of the song: add to the earlier listen
                    if self.listen_id is None:
                        self.listen_id, self.track_id = m["id"], m["track_id"]
                        self._save_duration()
                        log.info("listen continued: %s - %s", self.current.artist, self.current.title)
                    c.execute("UPDATE listens SET ms_listened=? WHERE id=?", (m["ms"] + self.ms, m["id"]))
                    c.commit()
                    self.last_flush = now
                return
            # Past the song's length: it is a second play after all.
            if self.listen_id is not None:
                c.execute("UPDATE listens SET ms_listened=? WHERE id=?", (m["ms"], m["id"]))
                c.commit()
            self.merging = self.listen_id = None
        if self.ms < self.min_ms:
            return
        if self.listen_id is None:
            s = self.current
            self.track_id, self.album_id = db.get_or_create_track(
                c, s.artist, s.title, s.album, s.album_artist
            )
            self._save_duration()
            self.listen_id = c.execute(
                "INSERT INTO listens (track_id, started_at, ms_listened) VALUES (?, ?, ?)",
                (self.track_id, self.started_at, self.ms),
            ).lastrowid
            log.info("listen: %s - %s", s.artist, s.title)
            if self.on_new_listen:
                self.on_new_listen()
        else:
            c.execute("UPDATE listens SET ms_listened=? WHERE id=?", (self.ms, self.listen_id))
        c.commit()
        self.last_flush = now

    def finish(self):
        if self.current is not None:
            self.flush()
            if self.listen_id is not None:
                ms = self.ms + (self.merging["ms"] if self.merging else 0)
                self.prev = {"id": self.listen_id, "ms": ms, "track_id": self.track_id, "key": self.current.key}
        self._reset()

    def album_needing_cover(self):
        """Album id whose cover should be saved now, if any.

        Waits until the listen is written (and a few seconds in), because
        Spotify can briefly report the previous song's art after a change.
        """
        if not self.cover_pending or self.album_id is None:
            return None
        row = self.conn.execute("SELECT cover FROM albums WHERE id=?", (self.album_id,)).fetchone()
        if row and row[0]:
            self.cover_pending = False
            return None
        return self.album_id


# ----------------------------------------------------------------- lookups

class LookupWorker(threading.Thread):
    """Fetches genre answers for queued songs, in the background.

    Wakes every LOOKUP_CHECK_SECONDS, or soon after a new listen is written.
    enrich.run_fetch does the queueing: one request at a time, each waiting its
    turn in that service's queue (wide gaps, kept across restarts). A refused
    request goes back in line and that service waits (see enrich.RateLimiter).
    No genre processing here: the raw answers are saved for the app.
    """

    def __init__(self):
        super().__init__(name="lookups", daemon=True)
        self.wake = threading.Event()

    def nudge(self):
        self.wake.set()

    def run(self):
        import enrich  # network code stays out of the hot polling path
        time.sleep(LOOKUP_DELAY_SECONDS)
        while True:
            try:
                with closing(db.connect()) as c:
                    queued = enrich.queued_count(c)
                if queued:
                    log.info("fetching genre answers for %d song(s)", queued)
                    enrich.run_fetch()  # sleeps through any service's wait; that's fine here
            except Exception:
                log.exception("lookup pass failed")
            if self.wake.wait(LOOKUP_CHECK_SECONDS):
                self.wake.clear()
                time.sleep(LOOKUP_DELAY_SECONDS)


class ListenBrainzWorker(LookupWorker):
    """With a ListenBrainz token in Settings: genres for queued songs in batches, then
    the lengths of songs Spotify never reported one for.
    Its own thread, so it isn't held up while MusicBrainz's search waits out a refusal."""

    def __init__(self):
        threading.Thread.__init__(self, name="listenbrainz", daemon=True)
        self.wake = threading.Event()

    def run(self):
        import enrich
        time.sleep(LOOKUP_DELAY_SECONDS)
        while True:
            try:
                if enrich.listenbrainz_token(db.load_config()):
                    with closing(db.connect()) as c:
                        waiting = enrich.listenbrainz_count(c) + enrich.lengths_count(c)  # genres, then lengths
                    if waiting:
                        log.info("asking ListenBrainz about %d song(s)", waiting)
                        enrich.run_listenbrainz()
            except Exception:
                log.exception("ListenBrainz pass failed")
            if self.wake.wait(LOOKUP_CHECK_SECONDS):
                self.wake.clear()
                time.sleep(LOOKUP_DELAY_SECONDS)


class PictureWorker(LookupWorker):
    """Looks up album covers and artist pictures (Deezer), most-listened first. Its own
    thread, so a long wait on a genre service doesn't hold pictures back."""

    def __init__(self):
        threading.Thread.__init__(self, name="pictures", daemon=True)
        self.wake = threading.Event()

    def run(self):
        import enrich
        time.sleep(LOOKUP_DELAY_SECONDS)
        while True:
            try:
                with closing(db.connect()) as c:
                    covers, queued, bigs = enrich.covers_queued(c), enrich.pictures_queued(c), enrich.bigs_queued(c)
                if covers or queued or bigs:
                    log.info("looking up covers for %d album(s), pictures for %d artist(s), 1000px copies for %d",
                             covers, queued, bigs)
                    enrich.run_pictures()
            except Exception:
                log.exception("picture pass failed")
            if self.wake.wait(LOOKUP_CHECK_SECONDS):
                self.wake.clear()
                time.sleep(LOOKUP_DELAY_SECONDS)


# ------------------------------------------------------------------ WinRT

async def _ask(call):
    """Await a WinRT call, but never forever: a stuck media session (seen during
    track changes) would otherwise freeze the collector."""
    return await asyncio.wait_for(call, WINRT_TIMEOUT)


async def read_snapshot(mgr):
    """Returns (Snapshot, session) for Spotify, or (None, None)."""
    session = next(
        (s for s in mgr.get_sessions() if "spotify" in (s.source_app_user_model_id or "").lower()),
        None,
    )
    if session is None:
        return None, None
    props = await _ask(session.try_get_media_properties_async())
    info = session.get_playback_info()
    playing = int(info.playback_status) == PLAYING
    tl = session.get_timeline_properties()
    pos = tl.position.total_seconds()
    try:
        duration = max(0.0, (tl.end_time - tl.start_time).total_seconds())
    except (TypeError, AttributeError):  # no length reported
        duration = 0.0
    if playing and tl.last_updated_time:
        # Spotify only updates the position on changes; extrapolate.
        pos += (datetime.now(timezone.utc) - tl.last_updated_time).total_seconds()
    snap = Snapshot(
        title=props.title or "",
        artist=props.artist or "",
        album=props.album_title or "",
        album_artist=props.album_artist or "",
        playing=playing,
        position=max(0.0, pos),
        duration=duration,
    )
    return snap, session


async def save_cover(session, tracker):
    from winrt.windows.storage.streams import Buffer, InputStreamOptions

    album_id = tracker.album_needing_cover()
    if album_id is None:
        return
    props = await _ask(session.try_get_media_properties_async())
    # Make sure the art still belongs to the song we are tracking.
    if not props.thumbnail or db.title_key(props.title) != db.title_key(tracker.current.title):
        return
    stream = await _ask(props.thumbnail.open_read_async())
    size = stream.size
    if not size:
        return
    buf = Buffer(size)
    await _ask(stream.read_async(buf, size, InputStreamOptions.READ_AHEAD))
    data = bytes(buf)
    ext = db.image_ext(data)
    if ext is None:  # not a PNG/JPEG, or absurdly big: keep no cover rather than a strange file
        tracker.cover_pending = False
        return
    name = f"album-{album_id}.{ext}"
    (db.COVERS_DIR / name).write_bytes(data)
    tracker.conn.execute("UPDATE albums SET cover=? WHERE id=?", (name, album_id))
    tracker.conn.commit()
    tracker.cover_pending = False


async def run():
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as Manager,
    )

    cfg = db.load_config()
    conn = db.connect()
    db.init_schema(conn)
    merged = db.merge_split_listens(conn)  # older listens a pause split in two
    if merged:
        log.info("joined %d listen(s) that a pause had split", merged)
    worker, listenbrainz, pictures = LookupWorker(), ListenBrainzWorker(), PictureWorker()
    worker.start()
    listenbrainz.start()
    pictures.start()

    def new_listen():
        worker.nudge()
        listenbrainz.nudge()
        pictures.nudge()  # maybe a new artist
    tracker = Tracker(conn, cfg, on_new_listen=new_listen)
    mgr = await _ask(Manager.request_async())
    log.info("songCollector started")
    seen_cfg, recording = _config_stamp(), cfg.get("record", True)
    if not recording:
        log.info("recording is off in Settings")
    try:
        while True:
            _beat()
            stamp = _config_stamp()
            if stamp != seen_cfg:  # Settings changed: apply without a restart
                seen_cfg, cfg = stamp, db.load_config()
                listenbrainz.nudge()  # maybe a ListenBrainz token was added
                tracker.min_ms = int(cfg["min_listen_seconds"] * 1000)
                if cfg.get("record", True) != recording:
                    recording = not recording
                    log.info("recording turned %s in Settings", "on" if recording else "off")
                    if not recording:
                        tracker.finish()  # keep the listen so far, then stop reading Spotify
            if not recording:
                await asyncio.sleep(IDLE_SECONDS)
                continue
            try:
                snap, session = await read_snapshot(mgr)
                tracker.tick(snap)
                if session is not None and tracker.listen_id is not None and tracker.cover_pending:
                    await save_cover(session, tracker)
            except asyncio.TimeoutError:  # Windows' media controls stopped answering: reconnect
                log.warning("Spotify's media info didn't answer within %d s; reconnecting", WINRT_TIMEOUT)
                try:
                    mgr = await _ask(Manager.request_async())
                except Exception:
                    log.exception("reconnecting failed; trying again next poll")
            except Exception:  # keep running through odd WinRT hiccups
                log.exception("poll failed")
            await asyncio.sleep(cfg["poll_seconds"])
    finally:
        tracker.finish()
        conn.close()


def _config_stamp():
    """Changes whenever config.json is saved (a cheap check, once per poll)."""
    try:
        return db.CONFIG_PATH.stat().st_mtime_ns
    except OSError:
        return None


MUTEX_NAME = "Local\\SpotiStatsSongCollector"  # app.py checks it to see if we run


def single_instance():
    """Only one songCollector may run, or listens would be counted twice.
    Our handle stays open for the life of the process; that is the lock."""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    h = k32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS: let go, or it would never vanish
        k32.CloseHandle(ctypes.c_void_p(h))
        return False
    return bool(h)


# ------------------------------------------------------------------ watchdog

_last_beat = time.monotonic()


def _beat():
    global _last_beat
    _last_beat = time.monotonic()


def restart_command():
    """How to start a fresh collector: the built .exe, or this script."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--restart"]
    return [sys.executable, os.path.abspath(__file__), "--restart"]


def watchdog(log_handler):
    """If the main loop stops moving (a call that never returns), note where it
    was stuck, start a fresh collector and end this one. The open listen was
    saved at most flush_seconds ago; SQLite keeps the file consistent."""
    while True:
        time.sleep(15)
        stuck = time.monotonic() - _last_beat
        if stuck < STUCK_SECONDS:
            continue
        log.error("main loop stuck for %d s; restarting the collector. Where it was:", stuck)
        try:
            faulthandler.dump_traceback(file=log_handler.stream, all_threads=True)  # current file, after rotations
            log_handler.stream.flush()
        except Exception:
            pass
        try:
            subprocess.Popen(restart_command(), close_fds=True,
                             creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        except Exception:
            log.exception("could not start a new collector")
        logging.shutdown()
        os._exit(3)


def main():
    db.ensure_dirs()
    handler = logging.handlers.RotatingFileHandler(
        db.DATA_DIR / "songCollector.log", maxBytes=512_000, backupCount=1, encoding="utf-8"
    )
    logging.basicConfig(
        level=logging.INFO,
        handlers=[handler, logging.StreamHandler()],
        format="%(asctime)s %(levelname)s %(message)s",
    )
    # A restart (from the watchdog) waits for the stuck collector to finish exiting.
    tries = 40 if "--restart" in sys.argv else 1
    for i in range(tries):
        if single_instance():
            break
        time.sleep(0.5)
    else:
        log.info("another songCollector is already running; exiting")
        return
    if "--restart" in sys.argv:
        log.info("restarted by the watchdog")
    threading.Thread(target=watchdog, args=(handler,), name="watchdog", daemon=True).start()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
