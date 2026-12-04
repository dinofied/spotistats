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
songCollector runs the lookups in the background shortly after a new song is heard,
so the app never has to wait for them. A machine-wide mutex keeps it to one run at a
time across the collector and the app. Network failures leave the song unprocessed,
so it is retried on the next pass.
"""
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

USER_AGENT = "SpotiStats/0.1 (personal local listening stats)"
MB_ROOT = "https://musicbrainz.org/ws/2/"
ITUNES_ROOT = "https://itunes.apple.com/search"
DEEZER_ROOT = "https://api.deezer.com/"


class LookupError_(Exception):
    """Network/service problem: stop and retry on the next run."""


class RateLimited(LookupError_):
    """A service told us to slow down and retries didn't help: pause all lookups."""


COOLDOWN_SECONDS = 15 * 60
SOURCES_VERSION = 2  # bump when lookup sources change, so untagged songs are retried
COOLDOWN_FILE = db.DATA_DIR / "lookup_cooldown"


def cooldown_left():
    """Seconds until lookups may run again after being rate limited (0 = now)."""
    try:
        return max(0, float(COOLDOWN_FILE.read_text()) - time.time())
    except (OSError, ValueError):
        return 0


def _start_cooldown():
    try:
        COOLDOWN_FILE.write_text(str(time.time() + COOLDOWN_SECONDS))
    except OSError:
        pass


def _retry_after(err, attempt):
    """Wait time for a 429/503: the server's Retry-After if given, else 2, 4, 8 s."""
    try:
        return min(120.0, max(1.0, float(err.headers.get("Retry-After"))))
    except (TypeError, ValueError, AttributeError):
        return 2 ** attempt * 2


class RateLimiter:
    def __init__(self, interval):
        self.interval = interval
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            if now < self.next_at:
                time.sleep(self.next_at - now)
            self.next_at = max(now, self.next_at) + self.interval


MB_LIMIT = RateLimiter(1.1)       # MusicBrainz: 1 request/second average
ITUNES_LIMIT = RateLimiter(3.5)   # Apple: about 20 requests/minute
DEEZER_LIMIT = RateLimiter(0.25)  # Deezer: 50 requests per 5 seconds


def get_json(url, limiter, slow_codes=(429, 503)):
    for attempt in range(4):
        limiter.wait()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                                   "Accept-Language": "en"})  # Deezer localizes genre names
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in slow_codes:  # "slow down" (MusicBrainz uses 503, Apple 403/429)
                if attempt < 3:
                    time.sleep(_retry_after(e, attempt))
                    continue
                raise RateLimited(f"{urllib.parse.urlsplit(url).netloc} asked us to slow down") from e
            if e.code in (500, 502, 504) and attempt < 3:
                time.sleep(2 ** attempt * 2)
                continue
            raise LookupError_(f"HTTP {e.code} from {urllib.parse.urlsplit(url).netloc}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if attempt < 3:
                time.sleep(2 ** attempt)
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
    for attempt in range(4):
        data = get_json(url, DEEZER_LIMIT) or {}
        err = data.get("error") if isinstance(data, dict) else None
        if err and err.get("code") == 4:  # quota exceeded (sent with HTTP 200)
            if attempt < 3:
                time.sleep(2 ** attempt * 2)
                continue
            raise RateLimited("Deezer asked us to slow down")
        return {} if err else data
    return {}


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

STATUS = {"running": False, "starting": False, "done": 0, "total": 0, "current": "", "error": "", "finished_at": None}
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


def _album_tags(conn, cfg, album_id):
    row = conn.execute(
        "SELECT al.title, al.tags_checked, ar.name FROM albums al JOIN artists ar ON ar.id=al.artist_id WHERE al.id=?",
        (album_id,),
    ).fetchone()
    if row is None:
        return []
    if row["tags_checked"]:
        return _cached(conn, "album_tags", "album_id", album_id)
    tags = clean(mb_album(row["name"], row["title"]), cfg, exclude=[row["name"], row["title"]])
    _store(conn, "album_tags", "album_id", album_id, tags)
    conn.execute("UPDATE albums SET tags_checked=1 WHERE id=?", (album_id,))
    return tags


def _artist_tags(conn, cfg, artist_id):
    row = conn.execute("SELECT name, tags_checked FROM artists WHERE id=?", (artist_id,)).fetchone()
    if row is None:
        return []
    if row["tags_checked"]:
        return _cached(conn, "artist_tags", "artist_id", artist_id)
    tags = clean(mb_artist(row["name"]), cfg, exclude=[row["name"]])
    _store(conn, "artist_tags", "artist_id", artist_id, tags)
    conn.execute("UPDATE artists SET tags_checked=1 WHERE id=?", (artist_id,))
    return tags


def process_track(conn, cfg, t):
    artist, title, album = t["artist"], t["title"], t["album"]
    tags, source = clean(mb_track(artist, title, album), cfg, exclude=[artist]), "track"
    if not tags and t["album_id"]:
        tags, source = _album_tags(conn, cfg, t["album_id"]), "album"
    if not tags:
        tags, source = clean(itunes_track(artist, title, album), cfg, exclude=[artist]), "apple"
    if not tags:
        tags, source = clean(deezer_track(artist, title, album), cfg, exclude=[artist]), "deezer"
    if not tags:
        tags, source = _artist_tags(conn, cfg, t["artist_id"]), "artist"
    if not tags:
        source = "none"
    conn.execute("DELETE FROM track_tags WHERE track_id=?", (t["id"],))
    _store(conn, "track_tags", "track_id", t["id"], tags)
    conn.execute("UPDATE tracks SET processed=1, tag_source=? WHERE id=?", (source, t["id"]))
    conn.commit()
    return source, tags


def _machine_lock():
    """Named mutex so only one lookup run happens on this PC, even with two app
    windows open (two runs would double the request rate). Returns a handle or None."""
    import ctypes
    k32 = ctypes.windll.kernel32
    handle = k32.CreateMutexW(None, False, "Local\\SpotiStatsLookups")
    if handle and k32.WaitForSingleObject(handle, 0) in (0, 0x80):  # acquired / abandoned
        return handle
    if handle:
        k32.CloseHandle(handle)
    return None


def _machine_unlock(handle):
    import ctypes
    ctypes.windll.kernel32.ReleaseMutex(handle)
    ctypes.windll.kernel32.CloseHandle(handle)


def run_enrichment():
    """Process every unprocessed song. Safe to call repeatedly; one run at a time."""
    if not _run_lock.acquire(blocking=False):
        STATUS["starting"] = False  # a run is already going; "running" covers it
        return
    wait = cooldown_left()
    if wait:
        STATUS.update(starting=False, error=f"Paused after the music services asked us to slow down. Retrying in {int(wait // 60) + 1} min.")
        _run_lock.release()
        return
    machine = _machine_lock()
    if machine is None:  # another SpotiStats window is already looking up
        STATUS["starting"] = False
        _run_lock.release()
        return
    STATUS.update(running=True, starting=False, done=0, total=0, current="", error="")
    conn = db.connect()
    # The other process may have made its last request a moment ago, and rate limits
    # are kept per process: leave the slowest service's gap before our first request.
    if pending_count(conn):
        time.sleep(ITUNES_LIMIT.interval)
    try:
        cfg = db.load_config()
        if cfg.get("sources_version", 1) < SOURCES_VERSION:
            # New lookup sources: songs that found nothing before get another try.
            requeue_untagged(conn)
            cfg = {k: v for k, v in cfg.items() if k != "lastfm_api_key"}
            cfg["sources_version"] = SOURCES_VERSION
            db.save_config(cfg)
        pending = conn.execute(
            """SELECT t.id, t.title, t.album_id, t.artist_id, a.name AS artist, al.title AS album
               FROM tracks t JOIN artists a ON a.id=t.artist_id
               LEFT JOIN albums al ON al.id=t.album_id
               WHERE t.processed=0 ORDER BY t.id"""
        ).fetchall()
        STATUS["total"] = len(pending)
        for t in pending:
            STATUS["current"] = f"{t['artist']} - {t['title']}"
            source, tags = process_track(conn, cfg, t)
            log.info("%s - %s -> %s %s", t["artist"], t["title"], source, [n for n, _ in tags])
            STATUS["done"] += 1
    except RateLimited as e:
        _start_cooldown()
        STATUS["error"] = f"{e}. Lookups paused for {COOLDOWN_SECONDS // 60} min."
        log.warning("rate limited, cooling down: %s", e)
    except LookupError_ as e:
        STATUS["error"] = str(e)
        log.warning("lookup stopped: %s", e)
    except Exception as e:  # never take the app down
        STATUS["error"] = f"unexpected: {e}"
        log.exception("enrichment failed")
    finally:
        conn.close()
        STATUS.update(running=False, current="", finished_at=time.time())
        _machine_unlock(machine)
        _run_lock.release()


def pending_count(conn):
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE processed=0").fetchone()[0]


def untagged_count(conn):
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE processed=1 AND tag_source='none'").fetchone()[0]


def requeue_untagged(conn):
    """Queue songs that found no genres for another lookup (e.g. after new
    sources were added). Albums and artists that found nothing are re-checked too, since
    they are the fallbacks. Songs that have genres are left alone. Returns the count."""
    n = conn.execute("UPDATE tracks SET processed=0 WHERE processed=1 AND tag_source='none'").rowcount
    conn.execute("UPDATE albums SET tags_checked=0 WHERE tags_checked=1 "
                 "AND id NOT IN (SELECT album_id FROM album_tags)")
    conn.execute("UPDATE artists SET tags_checked=0 WHERE tags_checked=1 "
                 "AND id NOT IN (SELECT artist_id FROM artist_tags)")
    conn.commit()
    return n


def start_background():
    # Marked before the thread starts, so the app never shows stats from before the lookup.
    STATUS["starting"] = True
    threading.Thread(target=run_enrichment, name="enrich", daemon=True).start()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    c = db.connect()
    db.init_schema(c)
    c.close()
    run_enrichment()
    print(STATUS)
