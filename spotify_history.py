"""Import of Spotify's own listening history (spotify.com: Account > Privacy >
Download your data), as the .zip Spotify sends or one .json file from it.

Two downloads are understood:
  * Extended streaming history: the whole lifetime of the account, every device.
      Streaming_History_Audio_*.json, entries {"ts": end time (UTC), "ms_played",
      "master_metadata_track_name", "master_metadata_album_artist_name",
      "master_metadata_album_album_name", ...}
  * Account data: the past year only.
      StreamingHistory_music_*.json (older: StreamingHistory*.json), entries
      {"endTime": "YYYY-MM-DD HH:MM" (UTC), "artistName", "trackName", "msPlayed"}
If a download holds both, the extended history is used.

Podcasts, videos, entries without a song name and plays shorter than the minimum
listen are left out. Nothing is counted twice: an entry is skipped when a listen
of the same song already here started up to an hour before it (pauses) and no
later than it ended (plus a minute, for the past-year download's rounded times). That covers importing again, importing both downloads, and
plays this PC's songCollector recorded too. Songs new to SpotiStats join the
genre queue like any other.
"""
import bisect
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import db

EXTENDED = re.compile(r"^Streaming_History_Audio_.*\.json$", re.I)
ACCOUNT = re.compile(r"^StreamingHistory(_music)?_?\d+\.json$", re.I)
PAUSE_SLACK = 3600  # a recorded listen may have started up to an hour earlier (paused)


def read(source):
    """The raw entries if `source` (path) is Spotify listening history, else None."""
    if zipfile.is_zipfile(source):
        with zipfile.ZipFile(source) as z:
            files = [n for n in z.namelist() if not n.endswith("/")]
            base = lambda n: n.rsplit("/", 1)[-1]
            pick = [n for n in files if EXTENDED.match(base(n))] or [n for n in files if ACCOUNT.match(base(n))]
            if not pick:
                return None
            items = []
            for name in sorted(pick):
                items += json.loads(z.read(name).decode("utf-8-sig"))
            return items
    try:
        data = json.loads(Path(source).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if isinstance(data, list) and data and isinstance(data[0], dict) and ("ts" in data[0] or "endTime" in data[0]):
        return data
    return None


def _time(text):
    dt = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    return int((dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp())


def _entries(items):
    """(end, ms, artist, title, album) per entry; None fields for podcasts/videos."""
    for e in items:
        if not isinstance(e, dict):
            continue
        try:
            if "ts" in e:
                yield (_time(e["ts"]), int(e.get("ms_played") or 0), e.get("master_metadata_album_artist_name"),
                       e.get("master_metadata_track_name"), e.get("master_metadata_album_album_name") or "")
            elif "endTime" in e:
                yield _time(e["endTime"]), int(e.get("msPlayed") or 0), e.get("artistName"), e.get("trackName"), ""
        except (TypeError, ValueError):
            continue


def import_history(items, conn=None):
    """Merge Spotify history entries into this install. Returns counts."""
    from portable import _progress

    own = conn is None
    conn = conn or db.connect()
    db.init_schema(conn)
    min_ms = int(db.load_config()["min_listen_seconds"] * 1000)
    res = {"spotify": True, "listens_added": 0, "listens_skipped": 0, "too_short": 0, "not_songs": 0,
           "tracks_added": 0, "artists_added": 0, "albums_added": 0, "covers_added": 0, "tags_added": 0}
    try:
        before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("artists", "albums", "tracks")}
        # Listens already here, per song: sorted start times, and [start, ms, ms matched] records.
        have = {}
        for tid, start, ms in conn.execute("SELECT track_id, started_at, ms_listened FROM listens ORDER BY started_at"):
            starts, recs = have.setdefault(tid, ([], []))
            starts.append(start)
            recs.append([start, ms, 0])
        tracks = {}
        entries = sorted(_entries(items), key=lambda x: x[0])
        for n, (end, ms, artist, title, album) in enumerate(entries, 1):
            if n % 2000 == 0:
                conn.commit()  # short write locks, so the collector is never held up
                _progress("Listens", n, len(entries))
            if not artist or not title:
                res["not_songs"] += 1
                continue
            if ms < min_ms:
                res["too_short"] += 1
                continue
            key = (artist, title, album)
            tid = tracks.get(key)
            if tid is None:
                tid = tracks[key] = db.get_or_create_track(conn, artist, title, album, artist)[0]
            start = end - ms // 1000
            starts, recs = have.setdefault(tid, ([], []))
            best = None
            # +60: the past-year download gives end times to the minute only.
            for r in recs[bisect.bisect_left(starts, start - PAUSE_SLACK):bisect.bisect_right(starts, end + 60)]:
                # Each listen here stands for one play; it can take a second entry only
                # if both together still fit (Spotify sometimes logs a resumed play twice).
                if (r[2] == 0 or r[2] + ms <= r[1] + db.MERGE_SLACK_MS) and (
                        best is None or abs(r[0] - start) < abs(best[0] - start)):
                    best = r
            if best is not None:
                best[2] += ms
                res["listens_skipped"] += 1
                continue
            conn.execute("INSERT INTO listens (track_id, started_at, ms_listened, source) VALUES (?, ?, ?, 'spotify')",
                         (tid, start, ms))
            i = bisect.bisect_right(starts, start)
            starts.insert(i, start)
            recs.insert(i, [start, ms, ms])
            res["listens_added"] += 1
        after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("artists", "albums", "tracks")}
        res.update(artists_added=after["artists"] - before["artists"], albums_added=after["albums"] - before["albums"],
                   tracks_added=after["tracks"] - before["tracks"])
        conn.commit()
        _progress("Listens", len(entries), len(entries))
    finally:
        if own:
            conn.close()
    return res
