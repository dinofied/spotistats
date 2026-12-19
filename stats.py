"""Rankings by time listened, for any time range.

Songs, albums, artists and genres are ranked by total ms_listened (or plays). A
song's full time counts towards every one of its tags, and every artist credited
on it (featured ones included).
"""
import calendar
from datetime import datetime, timedelta

import db

def _months_back(dt, n):
    """dt moved n months earlier (negative n = later), clamping the day."""
    y, m0 = divmod(dt.year * 12 + dt.month - 1 - n, 12)
    m = m0 + 1
    return dt.replace(year=y, month=m, day=min(dt.day, calendar.monthrange(y, m)[1]))


def _day(text):
    """'YYYY-MM-DD' -> the start of that day."""
    return datetime.strptime(text, "%Y-%m-%d")


def resolve_range(rng, start=None, end=None):
    """Returns (start_ts, end_ts) in unix seconds, local time; end exclusive."""
    now = datetime.now()
    end_ts = int(now.timestamp()) + 1
    if rng in ("24h", "7d", "30d"):
        return end_ts - 1 - {"24h": 1, "7d": 7, "30d": 30}[rng] * 86400, end_ts
    if rng in ("3m", "6m", "12m"):
        return int(_months_back(now, int(rng[:-1])).timestamp()), end_ts
    if rng == "custom" and start and end:
        a, b = _day(start), _day(end)
        if b < a:
            a, b = b, a
        b += timedelta(days=1)  # `end` is included: stop at the start of the next day
        return int(a.timestamp()), int(b.timestamp())
    return 0, 2**40


def summary(conn, a, b):
    row = conn.execute(
        """SELECT COALESCE(SUM(l.ms_listened),0) AS ms, COUNT(*) AS plays,
                  COUNT(DISTINCT l.track_id) AS tracks,
                  (SELECT COUNT(DISTINCT ta.artist_id) FROM listens l2 JOIN track_artists ta ON ta.track_id=l2.track_id
                    WHERE l2.started_at>=? AND l2.started_at<?) AS artists
           FROM listens l
           WHERE l.started_at>=? AND l.started_at<?""",
        (a, b, a, b),
    ).fetchone()
    pending = conn.execute(
        """SELECT COUNT(*) FROM tracks WHERE processed<>1""").fetchone()[0]
    untagged = conn.execute(
        """SELECT COALESCE(SUM(l.ms_listened),0) FROM listens l JOIN tracks t ON t.id=l.track_id
           WHERE t.processed=1 AND t.tag_source='none' AND l.started_at>=? AND l.started_at<?""",
        (a, b),
    ).fetchone()[0]
    out = dict(row)
    out.update(pending_tracks=pending, untagged_ms=untagged)
    return out


# Ranking order: by time listened (default) or by number of plays; the other breaks ties.
_ORDER = {"time": "{ms} DESC, {plays} DESC", "plays": "{plays} DESC, {ms} DESC"}


def _order(sort, ms, plays):
    return _ORDER.get(sort, _ORDER["time"]).format(ms=ms, plays=plays)


def top_tracks(conn, a, b, limit=50, offset=0, sort="time"):
    rows = conn.execute(
        """SELECT t.id, t.title AS name, t.artist_credit AS sub, al.title AS album, al.cover,
                  SUM(l.ms_listened) AS ms, COUNT(*) AS plays
           FROM listens l JOIN tracks t ON t.id=l.track_id
           LEFT JOIN albums al ON al.id=t.album_id
           WHERE l.started_at>=? AND l.started_at<?
           GROUP BY t.id ORDER BY """ + _order(sort, "ms", "plays") + """, t.title, t.id LIMIT ? OFFSET ?""",
        (a, b, limit, offset),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["covers"] = [d.pop("cover")] if r["cover"] else []
        if d["album"]:
            d["sub"] = f"{d['sub']} · {d['album']}"
        out.append(d)
    return out


def top_albums(conn, a, b, limit=50, offset=0, sort="time"):
    """Albums ranked by the time (or plays) of their songs in the range. Songs with no
    album info are left out."""
    rows = conn.execute(
        """WITH per_album AS (
               SELECT t.album_id, SUM(l.ms_listened) AS ms, COUNT(*) AS plays,
                      COUNT(DISTINCT t.id) AS songs
               FROM listens l JOIN tracks t ON t.id=l.track_id
               WHERE l.started_at>=? AND l.started_at<? AND t.album_id IS NOT NULL
               GROUP BY t.album_id
               ORDER BY """ + _order(sort, "ms", "plays") + """, t.album_id LIMIT ? OFFSET ?)
           SELECT al.id, al.title AS name, ar.name AS artist, al.cover, p.ms, p.plays, p.songs
           FROM per_album p JOIN albums al ON al.id=p.album_id JOIN artists ar ON ar.id=al.artist_id
           ORDER BY """ + _order(sort, "p.ms", "p.plays") + """, al.title, al.id""",
        (a, b, limit, offset),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["covers"] = [d.pop("cover")] if r["cover"] else []
        d["sub"] = f"{d['artist']} · {d['songs']} song{'s' if d['songs'] != 1 else ''}"
        out.append(d)
    return out


# An artist's picture: their own photo if one was found, else the cover of the album of
# theirs listened to most (of all time, so it doesn't change with the range).
_ARTIST_PIC = """COALESCE({ar}.picture, (
    SELECT al.cover FROM track_artists ta JOIN tracks t ON t.id=ta.track_id JOIN albums al ON al.id=t.album_id
    JOIN listens l ON l.track_id=t.id
    WHERE ta.artist_id={ar}.id AND al.cover IS NOT NULL
    GROUP BY al.id ORDER BY MIN(ta.position) > 0, SUM(l.ms_listened) DESC, al.id LIMIT 1))"""
# The same for the details: the 1000x1000 copies where there are (lists keep the light ones).
_ARTIST_PIC_BIG = """COALESCE({ar}.picture_big, {ar}.picture, (
    SELECT COALESCE(al.cover_big, al.cover) FROM track_artists ta JOIN tracks t ON t.id=ta.track_id
    JOIN albums al ON al.id=t.album_id JOIN listens l ON l.track_id=t.id
    WHERE ta.artist_id={ar}.id AND al.cover IS NOT NULL
    GROUP BY al.id ORDER BY MIN(ta.position) > 0, SUM(l.ms_listened) DESC, al.id LIMIT 1))"""


def top_artists(conn, a, b, limit=50, offset=0, sort="time"):
    rows = conn.execute(
        """WITH per_artist AS (
               SELECT ta.artist_id, SUM(l.ms_listened) AS ms, COUNT(*) AS plays,
                      COUNT(DISTINCT ta.track_id) AS songs
               FROM listens l JOIN track_artists ta ON ta.track_id=l.track_id
               WHERE l.started_at>=? AND l.started_at<?
               GROUP BY ta.artist_id
               ORDER BY """ + _order(sort, "ms", "plays") + """, ta.artist_id LIMIT ? OFFSET ?)
           SELECT ar.id, ar.name, p.ms, p.plays, p.songs, """ + _ARTIST_PIC.format(ar="ar") + """ AS picture
           FROM per_artist p JOIN artists ar ON ar.id=p.artist_id
           ORDER BY """ + _order(sort, "p.ms", "p.plays") + """, ar.name""",
        (a, b, limit, offset),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["covers"] = [d.pop("picture")] if r["picture"] else []
        d["sub"] = f"{d['songs']} song{'s' if d['songs'] != 1 else ''}"
        out.append(d)
    return out


def _broad(specific, alias="tt"):
    """Most-specific mode: leave out a song's broad genres ("rock" next to "indie rock")."""
    return f" AND {alias}.broad=0" if specific else ""


def top_genres(conn, a, b, limit=50, offset=0, sort="time", specific=False):
    rows = conn.execute(
        """WITH per_tag AS (
               SELECT tt.tag_id, SUM(l.ms_listened) AS ms, COUNT(*) AS plays,
                      COUNT(DISTINCT l.track_id) AS songs
               FROM listens l JOIN track_tags tt ON tt.track_id=l.track_id""" + _broad(specific) + """
               WHERE l.started_at>=? AND l.started_at<?
               GROUP BY tt.tag_id
               ORDER BY """ + _order(sort, "ms", "plays") + """, tt.tag_id LIMIT ? OFFSET ?),
           art AS (   -- the genre's 4 most-listened album covers in this range
               SELECT tt.tag_id, al.cover,
                      ROW_NUMBER() OVER (PARTITION BY tt.tag_id ORDER BY SUM(l.ms_listened) DESC) AS rn
               FROM listens l JOIN track_tags tt ON tt.track_id=l.track_id""" + _broad(specific) + """
               JOIN tracks t ON t.id=l.track_id JOIN albums al ON al.id=t.album_id
               WHERE l.started_at>=? AND l.started_at<? AND al.cover IS NOT NULL
                 AND tt.tag_id IN (SELECT tag_id FROM per_tag)
               GROUP BY tt.tag_id, al.id)
           SELECT g.id, g.name, p.ms, p.plays, p.songs,
                  (SELECT GROUP_CONCAT(cover, '|') FROM (
                       SELECT cover FROM art WHERE art.tag_id=p.tag_id AND rn<=4 ORDER BY rn)) AS covers
           FROM per_tag p JOIN tags g ON g.id=p.tag_id
           ORDER BY """ + _order(sort, "p.ms", "p.plays") + """, g.name""",
        (a, b, limit, offset, a, b),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["covers"] = d["covers"].split("|") if d["covers"] else []
        d["sub"] = f"{d['songs']} song{'s' if d['songs'] != 1 else ''}"
        out.append(d)
    return out


def history(conn, a, b, limit=100, offset=0):
    """Listens in the range, newest first, one row per listen."""
    rows = conn.execute(
        """SELECT l.id, l.track_id, l.started_at, l.ms_listened AS ms, t.title AS name,
                  t.artist_credit AS artist, al.title AS album, al.cover
           FROM listens l JOIN tracks t ON t.id=l.track_id
           LEFT JOIN albums al ON al.id=t.album_id
           WHERE l.started_at>=? AND l.started_at<?
           ORDER BY l.started_at DESC, l.id DESC LIMIT ? OFFSET ?""",
        (a, b, limit, offset),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["covers"] = [d.pop("cover")] if r["cover"] else []
        d["sub"] = f"{d['artist']} · {d['album']}" if d["album"] else d["artist"]
        out.append(d)
    return out


def track_detail(conn, track_id, a, b):
    """One song for the detail panel: what it is, its length, and its plays and
    listening time in the range. None if there is no such song."""
    row = conn.execute(
        """SELECT t.id, t.title AS name, t.artist_credit AS artist, al.id AS album_id, al.title AS album,
                  al.cover, al.cover_big, COALESCE(t.duration_ms, t.length_ms) AS duration_ms,
                  (SELECT COUNT(*) FROM listens l
                    WHERE l.track_id=t.id AND l.started_at>=? AND l.started_at<?) AS plays,
                  (SELECT COALESCE(SUM(l.ms_listened), 0) FROM listens l
                    WHERE l.track_id=t.id AND l.started_at>=? AND l.started_at<?) AS ms
           FROM tracks t LEFT JOIN albums al ON al.id=t.album_id WHERE t.id=?""",
        (a, b, a, b, track_id),
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    cover, big = d.pop("cover"), d.pop("cover_big")
    d["covers"] = [big or cover] if cover else []  # the 1000x1000 copy, if there is one
    d["artists"] = credited(conn, track_id)
    return d


def credited(conn, track_id):
    """The artists on a song, main one first: [{id, name}]."""
    return [dict(r) for r in conn.execute(
        """SELECT ar.id, ar.name FROM track_artists ta JOIN artists ar ON ar.id=ta.artist_id
           WHERE ta.track_id=? ORDER BY ta.position""", (track_id,))]


def _with_covers(rows):
    """Rows as dicts: each one's cover moved into a covers list (as the lists have), and
    its 1000x1000 copy, if any, as big (for the large view)."""
    out = []
    for r in rows:
        d = dict(r)
        cover, big = d.pop("cover"), d.pop("cover_big")
        d["covers"] = [cover] if cover else []
        d["big"] = big if cover else None
        out.append(d)
    return out


def artist_detail(conn, artist_id, a, b):
    """One artist for the detail panel: picture, plays and time in the range, and
    their albums and songs in the range, each ranked by time. None if no such artist."""
    ar = conn.execute(f"SELECT id, name, {_ARTIST_PIC_BIG.format(ar='artists')} AS picture FROM artists WHERE id=?",
                      (artist_id,)).fetchone()
    if ar is None:
        return None
    songs = _with_covers(conn.execute(
        """SELECT t.id, t.title AS name, al.title AS album, al.cover, al.cover_big, SUM(l.ms_listened) AS ms, COUNT(*) AS plays
           FROM listens l JOIN track_artists ta ON ta.track_id=l.track_id AND ta.artist_id=?
           JOIN tracks t ON t.id=l.track_id LEFT JOIN albums al ON al.id=t.album_id
           WHERE l.started_at>=? AND l.started_at<?
           GROUP BY t.id ORDER BY ms DESC, plays DESC, t.title""", (artist_id, a, b)))
    albums = _with_covers(conn.execute(
        """SELECT al.id, al.title AS name, al.cover, al.cover_big, SUM(l.ms_listened) AS ms, COUNT(*) AS plays
           FROM listens l JOIN track_artists ta ON ta.track_id=l.track_id AND ta.artist_id=?
           JOIN tracks t ON t.id=l.track_id LEFT JOIN albums al ON al.id=t.album_id
           WHERE l.started_at>=? AND l.started_at<?
           GROUP BY al.id ORDER BY ms DESC, plays DESC, al.title""", (artist_id, a, b)))
    return {"id": ar["id"], "name": ar["name"], "covers": [ar["picture"]] if ar["picture"] else [],
            "ms": sum(s["ms"] for s in songs), "plays": sum(s["plays"] for s in songs),
            "albums": albums, "songs": songs}


def album_detail(conn, album_id, a, b):
    """One album for the detail panel: cover (the 1000x1000 copy, if there is one), its
    artist, plays and time in the range, and its songs in the range ranked by time.
    None if there is no such album."""
    al = conn.execute(
        """SELECT al.id, al.title AS name, ar.id AS artist_id, ar.name AS artist, al.cover, al.cover_big
           FROM albums al JOIN artists ar ON ar.id=al.artist_id WHERE al.id=?""", (album_id,)).fetchone()
    if al is None:
        return None
    songs = [dict(r) for r in conn.execute(
        """SELECT t.id, t.title AS name, t.artist_credit AS artist, SUM(l.ms_listened) AS ms, COUNT(*) AS plays
           FROM listens l JOIN tracks t ON t.id=l.track_id
           WHERE t.album_id=? AND l.started_at>=? AND l.started_at<?
           GROUP BY t.id ORDER BY ms DESC, plays DESC, t.title""", (album_id, a, b))]
    cover = al["cover_big"] or al["cover"]
    # "row_cover": the light copy, for the song rows (the 1000x1000 one is for the big picture)
    return {"id": al["id"], "name": al["name"], "artist": al["artist"], "artist_id": al["artist_id"],
            "covers": [cover] if cover else [],
            "row_cover": al["cover"],
            "ms": sum(s["ms"] for s in songs), "plays": sum(s["plays"] for s in songs),
            "albums": [], "songs": songs}


def genre_detail(conn, tag_id, a, b, specific=False):
    """One genre for the detail panel: up to 4 album covers, plays and time in the range
    (a song's full time counts, as in the ranking), and its albums and songs in the
    range, each ranked by time. None if there is no such genre."""
    g = conn.execute("SELECT id, name FROM tags WHERE id=?", (tag_id,)).fetchone()
    if g is None:
        return None
    songs = _with_covers(conn.execute(
        """SELECT t.id, t.title AS name, t.artist_credit AS artist, al.title AS album, al.cover, al.cover_big,
                  SUM(l.ms_listened) AS ms, COUNT(*) AS plays
           FROM listens l JOIN track_tags tt ON tt.track_id=l.track_id AND tt.tag_id=?""" + _broad(specific) + """
           JOIN tracks t ON t.id=l.track_id LEFT JOIN albums al ON al.id=t.album_id
           WHERE l.started_at>=? AND l.started_at<?
           GROUP BY t.id ORDER BY ms DESC, plays DESC, t.title""", (tag_id, a, b)))
    albums = _with_covers(conn.execute(
        """SELECT al.id, al.title AS name, ar.name AS artist, al.cover, al.cover_big, SUM(l.ms_listened) AS ms, COUNT(*) AS plays
           FROM listens l JOIN track_tags tt ON tt.track_id=l.track_id AND tt.tag_id=?""" + _broad(specific) + """
           JOIN tracks t ON t.id=l.track_id LEFT JOIN albums al ON al.id=t.album_id
           LEFT JOIN artists ar ON ar.id=al.artist_id
           WHERE l.started_at>=? AND l.started_at<?
           GROUP BY al.id ORDER BY ms DESC, plays DESC, al.title""", (tag_id, a, b)))
    covers = [al["big"] or al["covers"][0] for al in albums if al["covers"]][:4]  # 1000x1000 copies where there are
    return {"id": g["id"], "name": g["name"], "covers": covers,
            "ms": sum(s["ms"] for s in songs), "plays": sum(s["plays"] for s in songs),
            "albums": albums, "songs": songs}


TOP = {"songs": top_tracks, "albums": top_albums, "artists": top_artists, "genres": top_genres}

_LAST_PLAYED = {
    "track": "SELECT MAX(started_at) FROM listens WHERE track_id=?",
    "album": "SELECT MAX(l.started_at) FROM listens l JOIN tracks t ON t.id=l.track_id WHERE t.album_id=?",
    "artist": "SELECT MAX(l.started_at) FROM listens l JOIN track_artists ta ON ta.track_id=l.track_id WHERE ta.artist_id=?",
    "genre": "SELECT MAX(l.started_at) FROM listens l JOIN track_tags tt ON tt.track_id=l.track_id WHERE tt.tag_id=?",
}


def detail(conn, kind, item_id, a, b, **kw):
    """The details of a song, album, artist or genre in the range. When it has no plays
    there (opened from search, or a link to something played long ago), all of its time
    instead, marked all_time, with when it was last played, rather than an empty 0 plays."""
    fn = {"track": track_detail, "album": album_detail, "artist": artist_detail, "genre": genre_detail}[kind]
    d = fn(conn, item_id, a, b, **kw)
    if d is None or d["plays"]:
        return d
    whole = fn(conn, item_id, 0, 1 << 62, **kw)
    if not whole["plays"]:
        return d
    whole["all_time"] = True
    whole["last_played"] = conn.execute(_LAST_PLAYED[kind], (item_id,)).fetchone()[0]
    return whole


# ------------------------------------------------------------- insights

BUCKETS = ("hour", "day", "week", "month")
MAX_SPAN_DAYS = {"hour": 31, "day": 731, "week": 100000, "month": 100000}


def _bucket_start(dt, bucket):
    if bucket == "hour":
        return dt.replace(minute=0, second=0, microsecond=0)
    day = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if bucket == "day":
        return day
    if bucket == "week":
        return day - timedelta(days=day.weekday())  # weeks start on Monday
    return day.replace(day=1)


def _next_bucket(dt, bucket):
    if bucket == "hour":
        return dt + timedelta(hours=1)
    if bucket == "day":
        return dt + timedelta(days=1)
    if bucket == "week":
        return dt + timedelta(days=7)
    return _months_back(dt, -1)


def _auto_bucket(span_days):
    if span_days <= 2:
        return "hour"
    if span_days <= 92:
        return "day"
    if span_days <= 400:
        return "week"
    return "month"


def insights(conn, a, b, bucket="auto", specific=False):
    """Totals, habits and a time series for one range. Local time throughout."""
    rows = conn.execute(
        "SELECT started_at, ms_listened, track_id FROM listens WHERE started_at>=? AND started_at<? ORDER BY started_at",
        (a, b),
    ).fetchall()
    now = datetime.now()
    end = now if b > now.timestamp() else datetime.fromtimestamp(b - 1)  # b itself is excluded
    if a == 0:  # "all time" starts at the first listen ever
        first = conn.execute("SELECT MIN(started_at) FROM listens").fetchone()[0]
        start = datetime.fromtimestamp(first) if first else end
    else:
        start = datetime.fromtimestamp(a)
    span_days = max((end - start).total_seconds() / 86400, 1 / 24)

    allowed = [k for k in BUCKETS if span_days <= MAX_SPAN_DAYS[k]]
    if bucket not in allowed:
        bucket = _auto_bucket(span_days)

    total = sum(r["ms_listened"] for r in rows)
    by_hour = [0] * 24
    by_weekday = [0] * 7
    by_day = {}
    series = {}
    for r in rows:
        dt = datetime.fromtimestamp(r["started_at"])
        ms = r["ms_listened"]
        by_hour[dt.hour] += ms
        by_weekday[dt.weekday()] += ms
        by_day[dt.date()] = by_day.get(dt.date(), 0) + ms
        key = _bucket_start(dt, bucket)
        series[key] = series.get(key, 0) + ms

    # Continuous series, empty buckets included.
    points = []
    cur = _bucket_start(start, bucket)
    while cur <= end and len(points) < 2000:
        points.append({"t": int(cur.timestamp()), "ms": series.get(cur, 0)})
        cur = _next_bucket(cur, bucket)

    # Streaks of consecutive days with any listening.
    longest = run = 0
    prev = None
    for day in sorted(by_day):
        run = run + 1 if prev and (day - prev).days == 1 else 1
        longest = max(longest, run)
        prev = day
    current = 0
    if by_day:
        day = now.date() if now.date() in by_day else now.date() - timedelta(days=1)
        while day in by_day:
            current += 1
            day -= timedelta(days=1)

    busiest = max(by_day.items(), key=lambda kv: kv[1]) if by_day else None
    first_listen = dict(conn.execute("SELECT track_id, MIN(started_at) FROM listens GROUP BY track_id").fetchall())
    in_range = {r["track_id"] for r in rows}
    new_songs = sum(1 for t in in_range if a <= first_listen.get(t, 0) < b)
    genre = top_genres(conn, a, b, 1, specific=specific)

    return {
        "total_ms": total,
        "plays": len(rows),
        "songs": len(in_range),
        "new_songs": new_songs,
        "avg_ms_per_day": int(total / span_days) if rows else 0,
        "active_days": len(by_day),
        "range_days": (end.date() - start.date()).days + 1,  # calendar days the range touches
        "longest_streak": longest,
        "current_streak": current,
        "busiest_day": {"date": busiest[0].isoformat(), "ms": busiest[1]} if busiest else None,
        "peak_hour": max(range(24), key=lambda h: by_hour[h]) if rows else None,
        "peak_weekday": max(range(7), key=lambda d: by_weekday[d]) if rows else None,
        "top_genre": {"name": genre[0]["name"], "share": genre[0]["ms"] / total} if genre and total else None,
        "by_hour": by_hour,
        "by_weekday": by_weekday,
        "bucket": bucket,
        "buckets_allowed": allowed,
        "series": points,
        "start": start.date().isoformat(),  # the calendar's days: start..end, listening per day
        "end": end.date().isoformat(),
        "days": {d.isoformat(): ms for d, ms in by_day.items()},
    }


# ---------------------------------------------------------------- search

def search(conn, text, limit=6):
    """Songs, albums, artists and genres whose name contains the text (case and
    accents as typed), each kind most-listened (of all time) first."""
    key = db.norm(text)
    if not key:
        return {"songs": [], "albums": [], "artists": [], "genres": []}
    safe = key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    like, starts = f"%{safe}%", f"{safe}%"  # names that start with the text come first
    songs = conn.execute(
        """SELECT t.id, t.title AS name, t.artist_credit AS artist, al.title AS album, al.cover,
                  (SELECT COALESCE(SUM(ms_listened), 0) FROM listens WHERE track_id=t.id) AS ms
           FROM tracks t LEFT JOIN albums al ON al.id=t.album_id
           WHERE lower(t.title) LIKE ? ESCAPE '\\' OR t.title_key LIKE ? ESCAPE '\\'
           ORDER BY t.title_key LIKE ? ESCAPE '\\' DESC, ms DESC, t.title LIMIT ?""", (like, like, starts, limit)).fetchall()
    albums = conn.execute(
        """SELECT al.id, al.title AS name, ar.name AS artist, al.cover,
                  (SELECT COALESCE(SUM(l.ms_listened), 0) FROM tracks t JOIN listens l ON l.track_id=t.id
                    WHERE t.album_id=al.id) AS ms
           FROM albums al JOIN artists ar ON ar.id=al.artist_id
           WHERE al.title_key LIKE ? ESCAPE '\\'
           ORDER BY al.title_key LIKE ? ESCAPE '\\' DESC, ms DESC, al.title LIMIT ?""", (like, starts, limit)).fetchall()
    artists = conn.execute(
        """SELECT ar.id, ar.name, """ + _ARTIST_PIC.format(ar="ar") + """ AS picture,
                  (SELECT COALESCE(SUM(l.ms_listened), 0) FROM track_artists ta JOIN listens l ON l.track_id=ta.track_id
                    WHERE ta.artist_id=ar.id) AS ms
           FROM artists ar
           WHERE ar.name_key LIKE ? ESCAPE '\\' AND EXISTS (SELECT 1 FROM track_artists ta WHERE ta.artist_id=ar.id)
           ORDER BY ar.name_key LIKE ? ESCAPE '\\' DESC, ms DESC, ar.name LIMIT ?""", (like, starts, limit)).fetchall()
    genres = conn.execute(
        """SELECT g.id, g.name,
                  (SELECT COALESCE(SUM(l.ms_listened), 0) FROM track_tags tt JOIN listens l ON l.track_id=tt.track_id
                    WHERE tt.tag_id=g.id) AS ms
           FROM tags g
           WHERE g.name LIKE ? ESCAPE '\\' AND EXISTS (SELECT 1 FROM track_tags tt WHERE tt.tag_id=g.id)
           ORDER BY g.name LIKE ? ESCAPE '\\' DESC, ms DESC, g.name LIMIT ?""", (like, starts, limit)).fetchall()

    def item(r, sub, pic=None):
        d = dict(r)
        cover = d.pop(pic, None) if pic else None
        d["covers"] = [cover] if cover else []
        d["sub"] = sub
        return d
    return {
        "songs": [item(r, f"{r['artist']} · {r['album']}" if r["album"] else r["artist"], "cover") for r in songs],
        "albums": [item(r, r["artist"], "cover") for r in albums],
        "artists": [item(r, "Artist", "picture") for r in artists],
        "genres": [item(r, "Genre") for r in genres],
    }
