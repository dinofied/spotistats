"""Genre lookup for songs that have not been processed yet.

For every unprocessed song, the first source that finds something wins:
  1. MusicBrainz, the song itself   - detailed, community-curated genres/tags
  2. MusicBrainz, the song's album  - cached per album
  3. Apple (iTunes Search)          - one broad genre for the song
  4. Deezer                         - broad genres of the song's album
  5. MusicBrainz, the artist        - cached per artist
  6. otherwise the song is marked processed with no genres ("Untagged").
Apple and Deezer need no key; they cover small artists MusicBrainz doesn't know.

A song is looked up once. New listens of a known song need no API calls.
songCollector asks the services in the background (fetch) and saves their raw
answers; the app turns those into genres when it opens (process).

The queue lives on disk: queued songs and the answers fetched so far are in the
database, each service's timer in rate_limits.json. A shutdown or crash loses at
most the one request in flight; the collector picks up where it stopped.
"""
import os
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import db

log = logging.getLogger("enrich")

# MusicBrainz asks every app to name itself with a way to contact its maintainer.
USER_AGENT = "SpotiStats/1.0 ( https://github.com/dinofied/spotistats )"
MB_ROOT = "https://musicbrainz.org/ws/2/"
ITUNES_ROOT = "https://itunes.apple.com/search"
DEEZER_ROOT = "https://api.deezer.com/"


class LookupError_(Exception):
    """Network/service problem: stop and retry on the next run."""


class RateLimited(LookupError_):
    """A service refused a request. Its queue now waits `delay` seconds."""

    def __init__(self, service, delay, busy=False):
        why = "is busy" if busy else "asked us to slow down"
        super().__init__(f"{service} {why}; next request in {max(1, round(delay / 60))} min")
        self.delay = delay


RATE_FILE = db.DATA_DIR / "rate_limits.json"
BLOCK_WAIT = 30 * 60        # a refusal aimed at us: the service gets no request for 30 minutes
BUSY_WAIT = 60              # the service is just busy for everyone: 1, 2, 4... min, up to BLOCK_WAIT
MAX_RETRY_AFTER = 6 * 3600  # honor a longer Retry-After, up to this


def _retry_after(err):
    """The server's Retry-After in seconds, if it sent one."""
    try:
        return max(0.0, float(err.headers.get("Retry-After")))
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _read_rates():
    try:
        data = json.loads(RATE_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


class RateLimiter:
    """A queue for one service: every request waits its turn, `interval` seconds
    after the previous one. When the service refuses a request, the request goes
    back in line and the service waits: 30 minutes if the refusal was aimed at us
    (or longer if it asks); if it is only busy for everyone, 1, 2, 4... minutes.
    The timer is kept on disk, so a restart can't send a burst or skip a wait."""

    def __init__(self, name, interval):
        self.name = name
        self.interval = interval
        self.lock = threading.Lock()
        self.next_at = None   # wall-clock seconds when the next request may go
        self.blocked = False  # True while waiting after a refusal
        self.strikes = 0      # "busy" refusals in a row

    def _load(self):
        entry = _read_rates().get(self.name) or {}
        # Never wait longer than the longest possible wait (guards against clock jumps).
        self.next_at = min(float(entry.get("next", 0)), time.time() + MAX_RETRY_AFTER)
        self.blocked = bool(entry.get("blocked"))
        self.strikes = int(entry.get("strikes", 0))

    def _save(self):
        data = _read_rates()
        data[self.name] = {"next": self.next_at, "blocked": self.blocked, "strikes": self.strikes}
        tmp = RATE_FILE.with_suffix(".tmp")
        try:  # write-then-rename: a power cut can't leave a half-written timer file
            tmp.write_text(json.dumps(data))
            os.replace(tmp, RATE_FILE)
        except OSError:
            pass

    def wait(self):
        """Blocks until this request's turn."""
        with self.lock:
            if self.next_at is None:
                self._load()
            now = time.time()
            if now < self.next_at:
                time.sleep(self.next_at - now)
            self.next_at = max(now, self.next_at) + self.interval
            self._save()

    def succeeded(self):
        if self.blocked or self.strikes:
            with self.lock:
                self.blocked, self.strikes = False, 0
                self._save()

    def refused(self, retry_after=0.0, busy=False):
        """The service refused: wait 30 min, or 1, 2, 4... min if it is just busy
        (or what it asks, if longer). Returns the wait."""
        with self.lock:
            if busy:
                base = min(BUSY_WAIT * 2 ** self.strikes, BLOCK_WAIT)
                self.strikes += 1
            else:
                base = BLOCK_WAIT
            delay = max(base, min(retry_after, MAX_RETRY_AFTER))
            self.next_at = time.time() + delay
            self.blocked = True
            self._save()
            return delay


# Gaps per service, well under each one's published limit:
MB_LIMIT = RateLimiter("musicbrainz", 2.0)  # MusicBrainz allows 1/s; we send 1 per 2 s
ITUNES_LIMIT = RateLimiter("apple", 6.0)    # Apple allows ~20/min; we send 10/min
DEEZER_LIMIT = RateLimiter("deezer", 1.0)   # Deezer allows 50 per 5 s; we send 1/s


def blocked_left():
    """Seconds until the longest wait after a refusal ends (0 = no service is blocked)."""
    now = time.time()
    waits = [float(e.get("next", 0)) - now for e in _read_rates().values()
             if isinstance(e, dict) and e.get("blocked")]
    return max([0.0, *waits])


def get_json(url, limiter, slow_codes=(429, 503)):
    """One request, in the service's queue. A refusal raises RateLimited at once
    (the caller requeues); brief server/network hiccups get two quick retries."""
    host = urllib.parse.urlsplit(url).netloc
    for attempt in range(3):
        limiter.wait()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                                   "Accept-Language": "en"})  # Deezer localizes genre names
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            limiter.succeeded()
            return data
        except urllib.error.HTTPError as e:
            if e.code == 404:
                limiter.succeeded()
                return None
            if e.code in slow_codes:  # "slow down" (MusicBrainz uses 503, Apple 403/429)
                # Refusals because the whole site is over capacity (not because of us)
                # get short waits. MusicBrainz says so in its reply ("The MusicBrainz web
                # server is currently busy"), in its global and search zones alike; a
                # refusal aimed at us says "exceeding the allowable rate limit" instead.
                headers = getattr(e, "headers", None) or {}
                try:
                    body = e.read(300).decode("utf-8", "replace")
                except Exception:
                    body = ""
                busy = (headers.get("X-RateLimit-Zone", "").lower() == "global"
                        or (e.code == 503 and "currently busy" in body.lower()))
                # exactly what the service said, to tell its limits apart
                log.info("%s refused: HTTP %s, zone=%s, retry-after=%s, limit=%s, remaining=%s, said: %s",
                         host, e.code, headers.get("X-RateLimit-Zone"), headers.get("Retry-After"),
                         headers.get("X-RateLimit-Limit"), headers.get("X-RateLimit-Remaining"),
                         " ".join(body.split())[:200])
                raise RateLimited(host, limiter.refused(_retry_after(e), busy), busy) from e
            if e.code in (500, 502, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise LookupError_(f"HTTP {e.code} from {host}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            raise LookupError_(f"network error: {e}") from e
    raise LookupError_("gave up after retries")


# ------------------------------------------------------------ MusicBrainz

def _q(text):
    """Quote a value for a MusicBrainz (Lucene) phrase query."""
    return '"' + re.sub(r'(["\\])', r"\\\1", text) + '"'


def _mb_tags(entity):
    """Genres are curated; free tags are a fallback. Returns {name: count}."""
    out = {}
    for g in entity.get("genres") or []:
        out[g["name"]] = max(out.get(g["name"], 0), g.get("count", 1) or 1)
    if not out:
        for t in entity.get("tags") or []:
            if (t.get("count") or 0) > 0:
                out[t["name"]] = t["count"]
    return out


def _mb_search_lookup(kind, query, min_score=85):
    data = get_json(f"{MB_ROOT}{kind}?query={urllib.parse.quote(query)}&limit=3&fmt=json", MB_LIMIT)
    items = (data or {}).get(kind + "s") or (data or {}).get("release-groups") or []
    best = next((i for i in items if int(i.get("score", 0)) >= min_score), None)
    if not best:
        return {}
    detail = get_json(f"{MB_ROOT}{kind}/{best['id']}?inc=genres+tags&fmt=json", MB_LIMIT)
    return _mb_tags(detail or {})


_NOT_STUDIO = re.compile(r"\b(live|demo|remix|mix|instrumental|acoustic|karaoke|cover|edit|session)\b", re.I)


def mb_track(artist, title, album=None):
    """Song-level genres. A popular song has dozens of MusicBrainz recordings
    (live versions, remasters...) and usually only the studio one is tagged, so:
    search with the album first, skip live/demo/remix versions, prefer one that
    already carries tags."""
    base = f"recording:{_q(title)} AND artist:{_q(artist)}"
    queries = ([f"{base} AND release:{_q(album)}"] if album else []) + [base]
    for query in queries:
        data = get_json(f"{MB_ROOT}recording?query={urllib.parse.quote(query)}&limit=25&fmt=json", MB_LIMIT)
        cands = [
            r for r in (data or {}).get("recordings") or []
            if int(r.get("score", 0)) >= 85 and not _NOT_STUDIO.search(r.get("disambiguation") or "")
        ]
        if not cands:
            continue
        cands.sort(key=lambda r: (not r.get("tags"), -len(r.get("releases") or [])))
        detail = get_json(f"{MB_ROOT}recording/{cands[0]['id']}?inc=genres+tags&fmt=json", MB_LIMIT)
        tags = _mb_tags(detail or {})
        if tags:
            return tags
    return {}


def mb_album(artist, album):
    return _mb_search_lookup("release-group", f"releasegroup:{_q(album)} AND artist:{_q(artist)}")


def mb_artist(artist):
    return _mb_search_lookup("artist", f"artist:{_q(artist)}", min_score=90)


# ----------------------------------------------------------- Apple, Deezer

def _same(a, b):
    a, b = db.norm(a), db.norm(b)
    return bool(a and b) and (a == b or a.startswith(b) or b.startswith(a))


def itunes_track(artist, title, album=None):
    """Apple's genre for the song, e.g. 'Alternative'. Returns {genre: 1}."""
    qs = urllib.parse.urlencode({"term": f"{artist} {title}", "entity": "song", "limit": 10})
    data = get_json(f"{ITUNES_ROOT}?{qs}", ITUNES_LIMIT, slow_codes=(403, 429, 503)) or {}
    hits = [r for r in data.get("results") or []
            if _same(r.get("artistName"), artist) and db.title_key(r.get("trackName")) == db.title_key(title)]
    if album:  # the same song on its own album beats compilations and soundtracks
        hits.sort(key=lambda r: not _same(r.get("collectionName"), album))
    genre = hits[0].get("primaryGenreName") if hits else None
    return {genre: 1} if genre else {}


def _deezer(path, **params):
    url = f"{DEEZER_ROOT}{path}?{urllib.parse.urlencode(params)}" if params else f"{DEEZER_ROOT}{path}"
    data = get_json(url, DEEZER_LIMIT) or {}
    err = data.get("error") if isinstance(data, dict) else None
    if err and err.get("code") == 4:  # quota exceeded (sent with HTTP 200)
        raise RateLimited("api.deezer.com", DEEZER_LIMIT.refused())
    return {} if err else data


def deezer_track(artist, title, album=None):
    """Genres of the album Deezer has the song on. Returns {genre: 1, ...}."""
    data = _deezer("search", q=f"{artist} {title}", limit=10)
    hits = [r for r in data.get("data") or []
            if _same((r.get("artist") or {}).get("name"), artist) and db.title_key(r.get("title")) == db.title_key(title)]
    if album:
        hits.sort(key=lambda r: not _same((r.get("album") or {}).get("title"), album))
    if not hits:
        return {}
    detail = _deezer(f"album/{hits[0]['album']['id']}")
    return {g["name"]: 1 for g in (detail.get("genres") or {}).get("data") or [] if g.get("name")}


# Apple/Deezer names like "Hip-Hop/Rap" -> the genre names the rest of the app uses
# Catch-all store categories that distributors fill in by default; not real genres.
_JUNK_GENRES = {"worldwide", "music", "other", "various", "all"}

_GENRE_ALIASES = {"hip hop/rap": "hip hop", "r&b/soul": "r&b", "singer/songwriter": "singer songwriter",
                  "rap/hip hop": "hip hop", "dance/electronic": "electronic", "films/games": "soundtrack"}


# ----------------------------------------------------------------- clean

def clean(src, cfg, exclude=()):
    """Normalize one source's tags and keep the strongest.

    Scaled to 0..1 by the source's top tag. Junk tags ('seen live',
    'favorites', 'music', years, the artist's own name) are dropped.
    """
    skip = {db.norm_tag(t) for t in cfg["skip_tags"]} | {db.norm_tag(e) for e in exclude if e}
    tags = {}
    for name, count in src.items():
        tag = db.norm_tag(name)
        tag = _GENRE_ALIASES.get(tag, tag.replace("/", " "))
        if not tag or tag in skip or tag in _JUNK_GENRES or re.fullmatch(r"\d{4}s?", tag) or len(tag) > 40:
            continue
        tags[tag] = max(tags.get(tag, 0), count)
    top = max(tags.values(), default=0)
    ranked = sorted(((t, c / top) for t, c in tags.items()), key=lambda kv: -kv[1]) if top else []
    keep = [(t, round(sc, 3)) for t, sc in ranked if sc >= cfg["min_tag_score"]]
    return keep[: cfg["max_tags_per_track"]]


# ------------------------------------------------------------------- run
#
# Two halves, so the collector stays light and the app does the work:
#   fetch  (songCollector, background): asks the services, one song at a time,
#          and saves each raw answer ({genre: count}) to the `fetched` table.
#          Song state goes 0 (queued) -> 2 (answers saved).
#   process (the app, on launch and on each update): turns saved answers into
#          genres, fills the album/artist caches, marks the song 1 (done).
# The fetch side only checks whether an answer has a usable genre, to know when
# to stop asking further services; it never writes genres.

QUEUED, DONE, FETCHED = 0, 1, 2
CHAIN = ("track", "album", "apple", "deezer", "artist")  # tried in this order

_run_lock = threading.Lock()


def _store(conn, table, owner_col, owner_id, tags):
    for name, weight in tags:
        tag_id = db.get_or_create_tag(conn, name)
        conn.execute(
            f"INSERT OR REPLACE INTO {table} ({owner_col}, tag_id, weight) VALUES (?, ?, ?)",
            (owner_id, tag_id, weight),
        )


def _cached(conn, table, owner_col, owner_id):
    return [
        (r["name"], r["weight"])
        for r in conn.execute(
            f"SELECT t.name, x.weight FROM {table} x JOIN tags t ON t.id=x.tag_id WHERE x.{owner_col}=? ORDER BY x.weight DESC",
            (owner_id,),
        )
    ]


def _raw(conn, owner, owner_id, source):
    row = conn.execute("SELECT data FROM fetched WHERE owner=? AND owner_id=? AND source=?",
                       (owner, owner_id, source)).fetchone()
    return None if row is None else json.loads(row["data"])


def _save_raw(conn, owner, owner_id, source, data):
    conn.execute("INSERT OR REPLACE INTO fetched (owner, owner_id, source, data, fetched_at) VALUES (?, ?, ?, ?, ?)",
                 (owner, owner_id, source, json.dumps(data), int(time.time())))
    conn.commit()


_PENDING_SQL = """SELECT t.id, t.title, t.album_id, t.artist_id, a.name AS artist, al.title AS album,
                         al.tags_checked AS album_checked, a.tags_checked AS artist_checked
                  FROM tracks t JOIN artists a ON a.id=t.artist_id
                  LEFT JOIN albums al ON al.id=t.album_id
                  WHERE t.processed=? ORDER BY t.id"""


def _step(conn, cfg, t, source, fetch):
    """One link of the chain for song t. Returns (owner, owner_id, raw, exclude, cached).

    raw is the saved answer (fetched now if `fetch` and not saved yet), or None if
    it isn't there. cached is the album/artist genres when that was already done.
    """
    if source == "album":
        if not t["album_id"]:
            return None
        owner, oid, exclude = "album", t["album_id"], [t["artist"], t["album"]]
        if t["album_checked"]:
            return owner, oid, None, exclude, _cached(conn, "album_tags", "album_id", oid)
    elif source == "artist":
        owner, oid, exclude = "artist", t["artist_id"], [t["artist"]]
        if t["artist_checked"]:
            return owner, oid, None, exclude, _cached(conn, "artist_tags", "artist_id", oid)
    else:
        owner, oid, exclude = "track", t["id"], [t["artist"]]
    raw = _raw(conn, owner, oid, source)
    if raw is None and fetch:
        artist, title, album = t["artist"], t["title"], t["album"]
        raw = {"track": lambda: mb_track(artist, title, album),
               "album": lambda: mb_album(artist, album),
               "apple": lambda: itunes_track(artist, title, album),
               "deezer": lambda: deezer_track(artist, title, album),
               "artist": lambda: mb_artist(artist)}[source]()
        _save_raw(conn, owner, oid, source, raw)
    return owner, oid, raw, exclude, None


def fetch_track(conn, cfg, t):
    """Collector side: ask the services in order until one has a usable genre,
    saving each answer. Then the song waits for the app to process it."""
    for source in CHAIN:
        step = _step(conn, cfg, t, source, fetch=True)
        if step is None:
            continue
        _, _, raw, exclude, cached = step
        if cached or (raw and clean(raw, cfg, exclude=exclude)):
            break
    conn.execute("UPDATE tracks SET processed=? WHERE id=? AND processed=?", (FETCHED, t["id"], QUEUED))
    conn.commit()


def _finish_owner(conn, cfg, owner, oid, raw, exclude):
    """Album/artist answers become that album's/artist's cached genres."""
    tags = clean(raw or {}, cfg, exclude=exclude)
    table, col, parent = ("album_tags", "album_id", "albums") if owner == "album" else ("artist_tags", "artist_id", "artists")
    _store(conn, table, col, oid, tags)
    conn.execute(f"UPDATE {parent} SET tags_checked=1 WHERE id=?", (oid,))
    conn.execute("DELETE FROM fetched WHERE owner=? AND owner_id=?", (owner, oid))
    return tags


def process_track(conn, cfg, t):
    """App side: the first source in the chain with genres wins. Returns
    (source, tags), or None if an answer is missing (the collector isn't done)."""
    tags, source = [], "none"
    for src in CHAIN:
        step = _step(conn, cfg, t, src, fetch=False)
        if step is None:
            continue
        owner, oid, raw, exclude, cached = step
        if cached is not None:
            found = cached
        elif raw is None:
            # Not fetched: either the collector stopped at an earlier answer that
            # settings now filter out, or it isn't finished. Send it back to the queue.
            conn.execute("UPDATE tracks SET processed=? WHERE id=?", (QUEUED, t["id"]))
            conn.commit()
            return None
        elif owner == "track":
            found = clean(raw, cfg, exclude=exclude)
        else:
            found = _finish_owner(conn, cfg, owner, oid, raw, exclude)
        if found:
            tags, source = found, src
            break
    conn.execute("DELETE FROM track_tags WHERE track_id=?", (t["id"],))
    _store(conn, "track_tags", "track_id", t["id"], tags)
    conn.execute("DELETE FROM fetched WHERE owner='track' AND owner_id=?", (t["id"],))
    conn.execute("UPDATE tracks SET processed=?, tag_source=? WHERE id=?", (DONE, source, t["id"]))
    conn.commit()
    return source, tags


def process_fetched():
    """App side: turn every saved answer into genres. No network; milliseconds.
    Returns how many songs got done."""
    with _run_lock:
        conn = db.connect()
        try:
            cfg = db.load_config()
            n = 0
            for t in conn.execute(_PENDING_SQL, (FETCHED,)).fetchall():
                # album/artist flags may have changed while processing earlier songs
                t = conn.execute(_PENDING_SQL.replace("WHERE t.processed=?", "WHERE t.id=?"), (t["id"],)).fetchone()
                done = process_track(conn, cfg, t)
                if done:
                    n += 1
                    log.info("%s - %s -> %s %s", t["artist"], t["title"], done[0], [x for x, _ in done[1]])
            return n
        finally:
            conn.close()


def run_fetch():
    """Collector side: fetch answers for every queued song, one request at a time.

    When a service refuses, the song goes back in line and that service waits
    (30 minutes, or a few if it is just busy; the thread sleeps until then). Other errors (network down)
    end the run; the collector tries again later. Everything needed to resume is
    on disk, so a shutdown mid-run loses nothing.
    """
    if not _run_lock.acquire(blocking=False):
        return
    conn = db.connect()
    try:
        cfg = db.load_config()
        one = _PENDING_SQL.replace("WHERE t.processed=?", "WHERE t.id=?")
        requeued = []  # refused songs, tried again after the rest
        while True:
            # Re-read the queue each time, so songs heard meanwhile join it.
            queue = [r["id"] for r in conn.execute(_PENDING_SQL, (QUEUED,)).fetchall()]
            if not queue:
                break
            fresh = [i for i in queue if i not in requeued]
            if not fresh:
                requeued.clear()  # everything left was refused once: start another round
                fresh = queue
            t = conn.execute(one, (fresh[0],)).fetchone()
            try:
                fetch_track(conn, cfg, t)
            except RateLimited as e:
                requeued.append(t["id"])
                log.info("%s; '%s - %s' back in the queue", e, t["artist"], t["title"])
    except LookupError_ as e:
        log.warning("fetching stopped, will retry later: %s", e)
    except Exception:  # never take the collector down
        log.exception("fetch failed")
    finally:
        conn.close()
        _run_lock.release()


def queued_count(conn):
    """Songs still waiting for the collector to ask the services."""
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE processed=?", (QUEUED,)).fetchone()[0]


def fetched_count(conn):
    """Songs whose answers are saved, waiting for the app to process them."""
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE processed=?", (FETCHED,)).fetchone()[0]


def untagged_count(conn):
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE processed=1 AND tag_source='none'").fetchone()[0]


def requeue_untagged(conn):
    """Queue songs that found no genres for another lookup (e.g. after new
    sources were added). Albums and artists that found nothing are re-checked too, since
    they are the fallbacks; their old answers are dropped so they are asked again.
    Songs that have genres are left alone. Returns the count."""
    n = conn.execute("UPDATE tracks SET processed=0 WHERE processed=1 AND tag_source='none'").rowcount
    conn.execute("UPDATE albums SET tags_checked=0 WHERE tags_checked=1 "
                 "AND id NOT IN (SELECT album_id FROM album_tags)")
    conn.execute("UPDATE artists SET tags_checked=0 WHERE tags_checked=1 "
                 "AND id NOT IN (SELECT artist_id FROM artist_tags)")
    conn.execute("DELETE FROM fetched WHERE owner='track' AND owner_id IN (SELECT id FROM tracks WHERE processed=0)")
    conn.execute("DELETE FROM fetched WHERE owner='album' AND owner_id IN (SELECT id FROM albums WHERE tags_checked=0)")
    conn.execute("DELETE FROM fetched WHERE owner='artist' AND owner_id IN (SELECT id FROM artists WHERE tags_checked=0)")
    conn.commit()
    return n


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    with db.connect() as c:
        db.init_schema(c)
    run_fetch()
    print("processed:", process_fetched())
