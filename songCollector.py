"""Background listener: records what the local Spotify client plays.

Reads the track Spotify reports to Windows (the media overlay info), adds up
the time it is actually playing, and writes one row per listen to SQLite.
A second, background thread asks the genre services about new songs and saves
their raw answers (enrich.run_fetch); the app turns them into genres when it opens.
Run with pythonw so there is no console window.

Design for lightness:
  * one cheap poll per second (a property read, no network);
  * nothing is written until a listen passes min_listen_seconds, so skips
    never touch the disk;
  * the open listen is saved every flush_seconds and on track change/stop,
    so a crash or shutdown loses at most ~30 s;
  * genre requests run one song at a time behind enrich.py's rate limiters, and
    pause for 15 minutes if a service asks us to slow down.
"""
import asyncio
import ctypes
import logging
import logging.handlers
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone

import db

PLAYING = 4  # GlobalSystemMediaTransportControlsSessionPlaybackStatus.Playing
LOOKUP_CHECK_SECONDS = 120  # how often the lookup thread checks for queued songs
LOOKUP_DELAY_SECONDS = 20   # after a new listen: wait a bit, so a run of skips is batched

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
            self.cover_pending = True
        else:
            # Same song: the time since the last poll counts if it was playing then.
            if self._was_playing:
                self.ms += int(step * 1000)
            self.current = snap

        self._was_playing = snap.playing
        self.last_pos = snap.position

        if self.ms >= self.min_ms and now - self.last_flush >= self.flush_every:
            self.flush(now)

    _was_playing = False

    def _restarted(self, snap):
        """Same song played again (repeat, or jumped back to the start)."""
        return (
            self.last_pos is not None
            and snap.position < 10
            and snap.position + 15 < self.last_pos
        )

    def flush(self, now=None):
        if self.current is None or self.ms < self.min_ms:
            return
        c = self.conn
        if self.listen_id is None:
            s = self.current
            self.track_id, self.album_id = db.get_or_create_track(
                c, s.artist, s.title, s.album, s.album_artist
            )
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
        self.last_flush = time.time() if now is None else now

    def finish(self):
        if self.current is not None:
            self.flush()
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
    enrich.run_fetch does the queueing: one song at a time, every request
    waits its turn behind that service's rate limiter (kept across restarts),
    "slow down" replies are retried after the wait the service asks for, and a
    repeated one pauses all requests for 15 minutes. No genre processing here:
    the raw answers are saved for the app.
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
                if queued and not enrich.cooldown_left():
                    log.info("fetching genre answers for %d song(s)", queued)
                    enrich.run_fetch()
                    if enrich.STATUS.get("error"):
                        log.info("lookups: %s", enrich.STATUS["error"])
            except Exception:
                log.exception("lookup pass failed")
            if self.wake.wait(LOOKUP_CHECK_SECONDS):
                self.wake.clear()
                time.sleep(LOOKUP_DELAY_SECONDS)


# ------------------------------------------------------------------ WinRT

async def read_snapshot(mgr):
    """Returns (Snapshot, session) for Spotify, or (None, None)."""
    session = next(
        (s for s in mgr.get_sessions() if "spotify" in (s.source_app_user_model_id or "").lower()),
        None,
    )
    if session is None:
        return None, None
    props = await session.try_get_media_properties_async()
    info = session.get_playback_info()
    playing = int(info.playback_status) == PLAYING
    tl = session.get_timeline_properties()
    pos = tl.position.total_seconds()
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
    )
    return snap, session


async def save_cover(session, tracker):
    from winrt.windows.storage.streams import Buffer, InputStreamOptions

    album_id = tracker.album_needing_cover()
    if album_id is None:
        return
    props = await session.try_get_media_properties_async()
    # Make sure the art still belongs to the song we are tracking.
    if not props.thumbnail or db.title_key(props.title) != db.title_key(tracker.current.title):
        return
    stream = await props.thumbnail.open_read_async()
    size = stream.size
    if not size:
        return
    buf = Buffer(size)
    await stream.read_async(buf, size, InputStreamOptions.READ_AHEAD)
    data = bytes(buf)
    ext = "png" if data[:4] == b"\x89PNG" else "jpg"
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
    worker = LookupWorker()
    worker.start()
    tracker = Tracker(conn, cfg, on_new_listen=worker.nudge)
    mgr = await Manager.request_async()
    log.info("songCollector started")
    try:
        while True:
            try:
                snap, session = await read_snapshot(mgr)
                tracker.tick(snap)
                if session is not None and tracker.listen_id is not None and tracker.cover_pending:
                    await save_cover(session, tracker)
            except Exception:  # keep running through odd WinRT hiccups
                log.exception("poll failed")
            await asyncio.sleep(cfg["poll_seconds"])
    finally:
        tracker.finish()
        conn.close()


def single_instance():
    """Only one songCollector may run, or listens would be counted twice."""
    ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\SpotiStatsSongCollector")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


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
    if not single_instance():
        log.info("another songCollector is already running; exiting")
        return
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
