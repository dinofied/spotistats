"""Genre lookup for songs that have not been processed yet.

For every unprocessed song, the first source that finds something wins:
  1. MusicBrainz, the song itself   - detailed, community-curated genres/tags
  2. MusicBrainz, the song's album  - cached per album
  3. Apple (iTunes Search)          - one broad genre for the song
  4. Deezer                         - broad genres of the song's album
  5. MusicBrainz, the artist        - cached per artist
  6. otherwise the song is marked processed with no genres ("Untagged").
Apple and Deezer need no key; they cover small artists MusicBrainz doesn't know.
They are also asked first: a new song shows their genre within minutes, and
switches to MusicBrainz's when that answers, which can take days (see "run").

Artist pictures come from Deezer too (run_pictures), most-listened artists first.

A song is looked up once. New listens of a known song need no API calls.
songCollector asks the services in the background (fetch) and saves their raw
answers; the app turns those into genres when it opens (process).

The queue lives on disk: queued songs and the answers fetched so far are in the
database, each service's timer in rate_limits.json. A shutdown or crash loses at
most the one request in flight; the collector picks up where it stopped.
"""
import os
import hashlib
import json
import logging
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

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


_RATE_FILE_LOCK = threading.Lock()  # the lookup threads share one timer file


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
        with _RATE_FILE_LOCK:  # read-change-write, so two threads can't undo each other's timers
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
PICTURE_LIMIT = RateLimiter("deezer-images", 1.0)  # Deezer's image server: 1 picture per second


def blocked_left(services=None):
    """Seconds until the longest wait after a refusal ends (0 = no service is blocked).
    `services` limits it to those queues' names."""
    now = time.time()
    waits = [float(e.get("next", 0)) - now for name, e in _read_rates().items()
             if isinstance(e, dict) and e.get("blocked") and (services is None or name in services)]
    return max([0.0, *waits])


JSON_MAX_BYTES = 5_000_000  # the services' answers are a few KB; never read more than this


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
                raw = resp.read(JSON_MAX_BYTES + 1)
            if len(raw) > JSON_MAX_BYTES:
                raise LookupError_(f"oversized answer from {host}")
            data = json.loads(raw.decode("utf-8"))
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


# ---------------------------------------------------------- artist pictures

PICTURE_RETRY = 30 * 86400      # an artist with no picture found is asked again after 30 days
PICTURE_MAX_BYTES = 2_000_000
PICTURE_HOSTS = re.compile(r"https://[\w-]+\.dzcdn\.net/")  # only ever download from Deezer's image server


# Deezer's grey "no photo" silhouette. It comes under a different address per artist,
# but always as this exact file.
DEEZER_STAND_IN_MD5 = {"c9d19c4bba2c1605876c762729974916"}
SAME_IMAGE = 12.0      # image_print distance below which two pictures are the same image
ALBUMS_TO_CHECK = 20   # the artist's albums on Deezer compared with their picture


def deezer_artist_picture(name):
    """(Deezer artist id, picture URL at 500x500), or None. Only an exact name match
    counts; with several, the one with the most fans."""
    data = _deezer("search/artist", q=name, limit=10)
    hits = [r for r in data.get("data") or [] if db.norm(r.get("name")) == db.norm(name)]
    hits.sort(key=lambda r: -(r.get("nb_fan") or 0))
    for r in hits:
        url = r.get("picture_big") or ""
        # Deezer's stand-in for "no picture" has an empty image id: .../artist//500x500-...
        if PICTURE_HOSTS.match(url) and "/artist//" not in url:
            return r.get("id"), url
    return None


BIG = "1000x1000"  # the size asked of Deezer's image server for the details and the large view
COVER = "300x300"  # a cover found on Deezer for the lists: the size Windows gives for the songs it plays
BIG_COVER_MIN_MS = 60 * 60_000  # a cover found on Deezer gets its 1000x1000 copy once the album has 1 hour of listening
BIG_RETRY = 86400  # a missed 1000x1000 copy is asked again after a day (Deezer's image server is sometimes slow to make a size)


def _sized(url, size):
    """The same Deezer image at another size, e.g. BIG; None if the URL isn't one of those."""
    new = re.sub(r"/\d+x\d+-([\w-]+)\.jpg$", rf"/{size}-\1.jpg", url)
    return new if new != url else None


def deezer_album_cover(artist, title):
    """Deezer's covers (URLs at 500x500) for albums matching this artist and title,
    best match first; checked against our own cover by the caller."""
    # A plain search: Deezer's strict 'artist:"…" album:"…"' form missed albums it has.
    # A wrong edition can't slip through: the caller compares the covers themselves.
    data = _deezer("search/album", q=f"{artist} {title}", limit=10)
    hits = [r for r in data.get("data") or []
            if _same((r.get("artist") or {}).get("name"), artist)
            and (_same(r.get("title"), title) or db.title_key(r.get("title")) == db.title_key(title))]
    hits.sort(key=lambda r: db.title_key(r.get("title")) != db.title_key(title))  # exact title first
    # an album without artwork has an empty image id: .../cover//500x500-...
    return [r["cover_big"] for r in hits[:3]
            if PICTURE_HOSTS.match(r.get("cover_big") or "") and "/cover//" not in r["cover_big"]]


def _thumb_url(url):
    """The same Deezer image as a 64x64 PNG (small, and readable without extra libraries)."""
    new = re.sub(r"/\d+x\d+-([\w-]+)\.jpg$", r"/64x64-\1.png", url)
    return new if new != url else None


# ---- telling pictures apart: a 16x16 grid of average colours (PNG only, stdlib only)

def _png_rgb(data):
    """(width, height, rows of RGB bytes) of an 8-bit, non-interlaced PNG, else None."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos, idat, hdr, plte = 8, [], None, b""
    while pos + 8 <= len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if kind == b"IHDR":
            hdr = struct.unpack(">IIBBBBB", body[:13])
        elif kind == b"PLTE":
            plte = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if not hdr:
        return None
    w, h, depth, ctype, _, _, interlace = hdr
    ch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if depth != 8 or interlace or ch is None or not 0 < w * h <= 1_000_000:
        return None
    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error:
        return None
    stride = w * ch
    if len(raw) < h * (stride + 1):
        return None
    prev, rows = bytearray(stride), []
    for y in range(h):
        start = y * (stride + 1)
        f, line = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        if f == 1:
            for i in range(ch, stride):
                line[i] = (line[i] + line[i - ch]) & 255
        elif f == 2:
            line = bytearray((a + b) & 255 for a, b in zip(line, prev))
        elif f == 3:
            for i in range(stride):
                line[i] = (line[i] + ((line[i - ch] if i >= ch else 0) + prev[i]) // 2) & 255
        elif f == 4:
            for i in range(stride):
                a = line[i - ch] if i >= ch else 0
                b, c = prev[i], (prev[i - ch] if i >= ch else 0)
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        elif f != 0:
            return None
        if ctype == 2:
            rgb = line
        elif ctype == 6:
            rgb = bytearray(len(line) * 3 // 4)
            rgb[0::3], rgb[1::3], rgb[2::3] = line[0::4], line[1::4], line[2::4]
        elif ctype == 3:
            rgb = bytearray(b"".join(plte[i * 3:i * 3 + 3] or b"\0\0\0" for i in line))
        else:  # grey (+ alpha)
            g = line[0::ch]
            rgb = bytearray(len(g) * 3)
            rgb[0::3] = rgb[1::3] = rgb[2::3] = g
        rows.append(rgb)
        prev = line
    return w, h, rows


def image_print(data):
    """A PNG's average colours on a 16x16 grid, as 768 bytes (hex), or None."""
    img = _png_rgb(data)
    if not img:
        return None
    w, h, rows = img
    out = []
    for gy in range(16):
        y0, y1 = gy * h // 16, max(gy * h // 16 + 1, (gy + 1) * h // 16)
        for gx in range(16):
            x0, x1 = gx * w // 16, max(gx * w // 16 + 1, (gx + 1) * w // 16)
            sums, n = [0, 0, 0], 0
            for y in range(y0, y1, max(1, (y1 - y0) // 6)):  # a few rows per cell is plenty
                row = rows[y]
                for x in range(x0, x1, max(1, (x1 - x0) // 6)):
                    sums[0] += row[3 * x]; sums[1] += row[3 * x + 1]; sums[2] += row[3 * x + 2]
                    n += 1
            out += [s // n for s in sums]
    return bytes(out).hex()


def print_distance(a, b):
    """Mean difference per colour value (0 = same image; a different image is ~25 or more)."""
    a, b = bytes.fromhex(a), bytes.fromhex(b)
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def _local_cover_prints(conn, artist_id):
    """Prints of the album covers saved for this artist's songs (worked out once per album)."""
    out = []
    for r in conn.execute(
            """SELECT DISTINCT al.id, al.cover, al.cover_print FROM albums al JOIN tracks t ON t.album_id=al.id
               WHERE (t.artist_id=? OR al.artist_id=?) AND al.cover IS NOT NULL""", (artist_id, artist_id)):
        p = r["cover_print"]
        if p is None:
            try:
                p = image_print((db.COVERS_DIR / r["cover"]).read_bytes()) or ""
            except OSError:
                p = ""
            conn.execute("UPDATE albums SET cover_print=? WHERE id=?", (p, r["id"]))
            conn.commit()
        if p:
            out.append(p)
    return out


def is_album_cover(conn, artist_id, deezer_id, url):
    """True if the artist's 'picture' is really one of their album covers (Deezer uses
    one when an artist has no photo). Compared first with the covers saved here, then
    with the artist's albums on Deezer."""
    thumb = _thumb_url(url)
    got = get_image(thumb, PICTURE_LIMIT) if thumb else None
    pic = image_print(got[0]) if got else None
    if not pic:
        return False  # can't tell; keep it
    if any(print_distance(pic, p) < SAME_IMAGE for p in _local_cover_prints(conn, artist_id)):
        return True
    albums = _deezer(f"artist/{deezer_id}/albums", limit=ALBUMS_TO_CHECK).get("data") or []
    for al in albums[:ALBUMS_TO_CHECK]:
        md5 = al.get("md5_image") or ""
        if not re.fullmatch(r"[0-9a-f]{32}", md5):
            continue
        got = get_image(f"https://cdn-images.dzcdn.net/images/cover/{md5}/64x64-000000-80-0-0.png", PICTURE_LIMIT)
        other = image_print(got[0]) if got else None
        if other and print_distance(pic, other) < SAME_IMAGE:
            return True
    return False


def get_image(url, limiter):
    """Downloads one JPEG/PNG (in the limiter's queue) from Deezer's image server.
    Returns (bytes, ext) or None."""
    if not url or not PICTURE_HOSTS.match(url):
        return None  # only ever download from Deezer's image server
    host = urllib.parse.urlsplit(url).netloc
    limiter.wait()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = resp.read(PICTURE_MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        if e.code in (429, 503):
            log.info("%s refused: HTTP %s, retry-after=%s", host, e.code, e.headers.get("Retry-After"))
            raise RateLimited(host, limiter.refused(_retry_after(e))) from e
        if e.code in (403, 404, 410):
            limiter.succeeded()
            return None
        raise LookupError_(f"HTTP {e.code} from {host}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise LookupError_(f"network error: {e}") from e
    limiter.succeeded()
    if len(data) > PICTURE_MAX_BYTES:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return data, "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return data, "png"
    return None  # not an image we serve


_PICTURE_QUEUE_SQL = """SELECT ar.id, ar.name FROM artists ar
    LEFT JOIN (SELECT t.artist_id, SUM(l.ms_listened) AS ms FROM listens l
               JOIN tracks t ON t.id=l.track_id GROUP BY t.artist_id) p ON p.artist_id=ar.id
    WHERE ar.picture IS NULL AND ar.picture_checked < ?
      AND EXISTS (SELECT 1 FROM tracks t WHERE t.artist_id=ar.id)
    ORDER BY COALESCE(p.ms, 0) DESC, ar.id"""


def pictures_queued(conn):
    """Artists still waiting for a picture lookup."""
    return conn.execute(f"SELECT COUNT(*) FROM ({_PICTURE_QUEUE_SQL})",
                        (time.time() - PICTURE_RETRY,)).fetchone()[0]


# Albums listened to that have no cover (Windows only gives covers for songs played while
# the collector runs, so imported albums have none), most-listened first.
_COVER_QUEUE_SQL = """SELECT al.id, al.title, ar.name AS artist FROM albums al
    JOIN artists ar ON ar.id=al.artist_id
    JOIN (SELECT t.album_id, SUM(l.ms_listened) AS ms FROM listens l
          JOIN tracks t ON t.id=l.track_id GROUP BY t.album_id) p ON p.album_id=al.id
    WHERE al.cover IS NULL AND al.cover_checked < ?
    ORDER BY p.ms DESC, al.id"""


def covers_queued(conn):
    """Albums still waiting for a cover lookup."""
    return conn.execute(f"SELECT COUNT(*) FROM ({_COVER_QUEUE_SQL})",
                        (time.time() - PICTURE_RETRY,)).fetchone()[0]


# Pictures that have a small copy here but no 1000x1000 one yet: artists with a Deezer
# photo, albums with a cover from Windows (Deezer's copy must show the same image), and
# albums with a cover from Deezer that have an hour of listening (the copy is Deezer's own).
_BIG_ARTISTS_SQL = """SELECT ar.id, ar.name, ar.picture FROM artists ar
    WHERE ar.picture IS NOT NULL AND ar.picture_big IS NULL AND ar.big_checked < ?
    ORDER BY ar.id"""
_BIG_ALBUMS_SQL = """SELECT al.id, al.title, al.cover, al.cover_print, al.cover_src, ar.name AS artist FROM albums al
    JOIN artists ar ON ar.id=al.artist_id
    LEFT JOIN (SELECT t.album_id, SUM(l.ms_listened) AS ms FROM listens l
               JOIN tracks t ON t.id=l.track_id GROUP BY t.album_id) p ON p.album_id=al.id
    WHERE al.cover IS NOT NULL AND al.cover_big IS NULL AND al.big_checked < ?
      AND (al.cover_src IS NULL OR COALESCE(p.ms, 0) >= """ + str(BIG_COVER_MIN_MS) + """)
    ORDER BY COALESCE(p.ms, 0) DESC, al.id"""


def bigs_queued(conn):
    """Artist pictures and album covers still waiting for their 1000x1000 copy."""
    since = time.time() - BIG_RETRY
    return sum(conn.execute(f"SELECT COUNT(*) FROM ({q})", (since,)).fetchone()[0]
               for q in (_BIG_ARTISTS_SQL, _BIG_ALBUMS_SQL))


def _get_big(url):
    """A 1000x1000 JPEG from Deezer's image server. It can answer 404 the first time a
    size is asked for (made on demand), so a miss is asked once more."""
    for _ in range(2):
        got = get_image(url, PICTURE_LIMIT)
        if got:
            return got if got[1] == "jpg" else None
    return None


def _save_picture(name, data):
    tmp = db.COVERS_DIR / (name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, db.COVERS_DIR / name)


def big_artist_picture(conn, row):
    """The artist's picture at 1000x1000. If Deezer's photo is no longer byte-for-byte the
    one saved here (re-encoded, or a new photo), it is checked as a new picture would be,
    and the small copy is replaced too, so lists and details show the same photo.
    File name, or None."""
    found = deezer_artist_picture(row["name"])
    if not found:
        return None
    got = get_image(found[1], PICTURE_LIMIT)
    if not got or got[1] != "jpg":
        return None
    try:
        same = got[0] == (db.COVERS_DIR / row["picture"]).read_bytes()
    except OSError:
        same = False
    if not same and (hashlib.md5(got[0]).hexdigest() in DEEZER_STAND_IN_MD5
                     or is_album_cover(conn, row["id"], *found)):
        return None  # keep the photo we have
    big = _get_big(_sized(found[1], BIG))
    if not big:
        return None
    if not same:
        small = f"artist-{row['id']}.jpg"
        _save_picture(small, got[0])
        conn.execute("UPDATE artists SET picture=? WHERE id=?", (small, row["id"]))
        if small != row["picture"]:
            (db.COVERS_DIR / row["picture"]).unlink(missing_ok=True)
    name = f"artist-{row['id']}-xl.jpg"
    _save_picture(name, big[0])
    return name


def album_cover(conn, row):
    """A cover from Deezer for an album that has none: the album with this exact artist
    and title (an exact title first). There is no cover here to compare it with, so the
    names are all it goes by. Saved at COVER size; file name, or None."""
    urls = deezer_album_cover(row["artist"], row["title"])
    small = _sized(urls[0], COVER) if urls else None
    got = get_image(small, PICTURE_LIMIT) if small else None
    if not got or got[1] != "jpg":
        return None
    name = f"album-{row['id']}.jpg"
    _save_picture(name, got[0])
    # Only if Windows didn't save a cover for it meanwhile (a song of it just played).
    if not conn.execute("UPDATE albums SET cover=?, cover_src=? WHERE id=? AND cover IS NULL",
                        (name, urls[0], row["id"])).rowcount:
        (db.COVERS_DIR / name).unlink(missing_ok=True)
        return None
    return name


def big_album_cover(conn, row):
    """The album's cover at 1000x1000 from Deezer. A cover that came from Deezer: its
    own copy. One from Windows: only if Deezer's shows the same image (compared on a tiny
    colour grid). File name, or None."""
    if row["cover_src"]:
        got = _get_big(_sized(row["cover_src"], BIG))
        if not got:
            return None
        name = f"album-{row['id']}-xl.jpg"
        _save_picture(name, got[0])
        return name
    mine = row["cover_print"]
    if mine is None:
        try:
            mine = image_print((db.COVERS_DIR / row["cover"]).read_bytes()) or ""
        except OSError:
            mine = ""
        conn.execute("UPDATE albums SET cover_print=? WHERE id=?", (mine, row["id"]))
        conn.commit()
    if not mine:
        return None  # can't compare (not a PNG): better no big cover than a wrong one
    for url in deezer_album_cover(row["artist"], row["title"]):
        thumb = get_image(_thumb_url(url), PICTURE_LIMIT)
        other = image_print(thumb[0]) if thumb else None
        if other and print_distance(mine, other) < SAME_IMAGE:
            got = _get_big(_sized(url, BIG))
            if got:
                name = f"album-{row['id']}-xl.jpg"
                _save_picture(name, got[0])
                return name
            return None
    return None


def _next_cover(conn):
    """One album without a cover: look for it on Deezer. False if none is waiting."""
    row = conn.execute(_COVER_QUEUE_SQL + " LIMIT 1", (time.time() - PICTURE_RETRY,)).fetchone()
    if row is None:
        return False
    name = album_cover(conn, row)
    conn.execute("UPDATE albums SET cover_checked=? WHERE id=?", (int(time.time()), row["id"]))
    conn.commit()
    log.info("cover for %s - %s: %s", row["artist"], row["title"], name or "none found on Deezer")
    return True


def _next_artist(conn):
    """One artist without a picture: look for one on Deezer. False if none is waiting."""
    row = conn.execute(_PICTURE_QUEUE_SQL + " LIMIT 1", (time.time() - PICTURE_RETRY,)).fetchone()
    if row is None:
        return False
    found = deezer_artist_picture(row["name"])
    got, why = None, "none found"
    if found and is_album_cover(conn, row["id"], *found):
        why = "only an album cover"
    elif found:
        got = get_image(found[1], PICTURE_LIMIT)
        if got and hashlib.md5(got[0]).hexdigest() in DEEZER_STAND_IN_MD5:
            got, why = None, "only Deezer's stand-in"
    name = None
    if got:
        data, ext = got
        name = f"artist-{row['id']}.{ext}"
        _save_picture(name, data)
    conn.execute("UPDATE artists SET picture=?, picture_checked=? WHERE id=?",
                 (name, int(time.time()), row["id"]))
    conn.commit()
    log.info("picture for %s: %s", row["name"], name or why)
    return True


def _next_big(conn):
    """One 1000x1000 copy: artists first, then albums most-listened first. False if
    none is waiting."""
    since = time.time() - BIG_RETRY
    row = conn.execute(_BIG_ARTISTS_SQL + " LIMIT 1", (since,)).fetchone()
    if row is not None:
        name = big_artist_picture(conn, row)
        conn.execute("UPDATE artists SET picture_big=?, big_checked=? WHERE id=?", (name, int(time.time()), row["id"]))
        conn.commit()
        log.info("big picture for %s: %s", row["name"], name or "Deezer's photo changed or none")
        return True
    row = conn.execute(_BIG_ALBUMS_SQL + " LIMIT 1", (since,)).fetchone()
    if row is None:
        return False
    name = big_album_cover(conn, row)
    conn.execute("UPDATE albums SET cover_big=?, big_checked=? WHERE id=?", (name, int(time.time()), row["id"]))
    conn.commit()
    log.info("big cover for %s - %s: %s", row["artist"], row["title"], name or "no matching cover on Deezer")
    return True


_pictures_lock = threading.Lock()


# Each round: this many album covers (2 requests each) per artist picture (an artist's
# picture is compared with their albums, so it costs several) and per 1000x1000 copy.
# The three take turns, so none waits hours behind the others after a big import.
COVERS_PER_ROUND = 4


def run_pictures():
    """Collector side: covers for albums that have none, pictures for artists that have
    none (both most-listened first) and 1000x1000 copies, taking turns, one request at a
    time (Deezer's queue, then its image server's).
    A refusal or network error ends the run; the collector tries again later."""
    if not _pictures_lock.acquire(blocking=False):
        return
    conn = db.connect()
    try:
        while True:
            did = False
            for _ in range(COVERS_PER_ROUND):
                if not _next_cover(conn):
                    break
                did = True
            did = _next_artist(conn) | did
            did = _next_big(conn) | did
            if not did:
                break
    except LookupError_ as e:
        log.warning("picture lookups stopped, will retry later: %s", e)
    except Exception:  # never take the collector down
        log.exception("picture lookup failed")
    finally:
        conn.close()
        _pictures_lock.release()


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
#
# MusicBrainz is slow (1 request per 2 s, 2-6 per song) and often too busy to
# answer for hours, so a new song is asked in two passes, each in its own thread:
#   quick (run_fetch):       Apple, then Deezer. The song gets their genre right
#                            away and is marked mb_wait=1.
#   MusicBrainz (run_musicbrainz): the whole chain again for mb_wait songs, most
#                            listened first. Only MusicBrainz is asked (Apple's and
#                            Deezer's answers are kept), and the song's genres
#                            become what the full chain gives: the same result as
#                            if MusicBrainz had answered first.

QUEUED, DONE, FETCHED = 0, 1, 2
CHAIN = ("track", "album", "apple", "deezer", "artist")  # tried in this order
MUSICBRAINZ = {"track", "album", "artist"}               # the links MusicBrainz answers
QUICK = {"apple", "deezer"}

_run_lock = threading.Lock()  # the quick pass (and processing, in the app)
_mb_lock = threading.Lock()   # the MusicBrainz pass
QUEUE_REREAD = 60             # seconds between re-reads of a queue, so songs heard meanwhile join it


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


_PENDING_SQL = """SELECT t.id, t.title, t.album_id, t.artist_id, t.mb_wait, a.name AS artist, al.title AS album,
                         al.tags_checked AS album_checked, a.tags_checked AS artist_checked
                  FROM tracks t JOIN artists a ON a.id=t.artist_id
                  LEFT JOIN albums al ON al.id=t.album_id
                  WHERE t.processed=? ORDER BY t.id"""
_ONE_SQL = _PENDING_SQL.replace("WHERE t.processed=? ORDER BY t.id", "WHERE t.id=?")

# The lookup queues, most-listened songs first.
_BY_LISTENING = """SELECT t.id FROM tracks t
                   LEFT JOIN (SELECT track_id, SUM(ms_listened) AS ms FROM listens GROUP BY track_id) p
                          ON p.track_id=t.id
                   WHERE {} ORDER BY COALESCE(p.ms, 0) DESC, t.id"""
_QUICK_QUEUE = _BY_LISTENING.format(f"t.processed={QUEUED}")
# A song back in the quick queue (processed=0) is the quick pass's until it is done there.
_MB_QUEUE = _BY_LISTENING.format(f"t.mb_wait=1 AND t.processed<>{QUEUED}")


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


def fetch_track(conn, cfg, t, ask=frozenset(CHAIN)):
    """Collector side: walk the chain, asking only the services in `ask` for answers
    not saved yet, until a link has a usable genre. Returns True when the chain is
    settled (no earlier link is still unasked), False when MusicBrainz is still to ask."""
    unasked = False
    for source in CHAIN:
        step = _step(conn, cfg, t, source, fetch=source in ask)
        if step is None:
            continue
        _, _, raw, exclude, cached = step
        if cached is None and raw is None:  # a service not asked in this pass
            unasked = True
            continue
        if cached or (raw and clean(raw, cfg, exclude=exclude)):
            break
    return not unasked


def _quick_track(conn, cfg, t):
    settled = fetch_track(conn, cfg, t, QUICK)
    conn.execute("UPDATE tracks SET processed=?, mb_wait=? WHERE id=? AND processed=?",
                 (FETCHED, 0 if settled else 1, t["id"], QUEUED))
    conn.commit()


def _musicbrainz_track(conn, cfg, t):
    fetch_track(conn, cfg, t)  # Apple's and Deezer's answers are saved, so only MusicBrainz is asked
    conn.execute("UPDATE tracks SET processed=?, mb_wait=0 WHERE id=? AND mb_wait=1 AND processed<>?",
                 (FETCHED, t["id"], QUEUED))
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
    (source, tags), or None if an answer is missing (the collector isn't done).

    For a song still waiting for MusicBrainz (mb_wait), MusicBrainz's missing
    answers are skipped: it gets Apple's or Deezer's genres for now, and its saved
    answers are kept for when MusicBrainz's arrive."""
    tags, source, unasked = [], "none", False
    for src in CHAIN:
        step = _step(conn, cfg, t, src, fetch=False)
        if step is None:
            continue
        owner, oid, raw, exclude, cached = step
        if cached is not None:
            found = cached
        elif raw is None and t["mb_wait"] and src in MUSICBRAINZ:
            unasked = True
            continue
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
    if unasked:
        # Only if the collector didn't finish MusicBrainz meanwhile (then this song is
        # FETCHED with mb_wait=0, and the next pass gives its final genres).
        conn.execute("UPDATE tracks SET processed=?, tag_source=? WHERE id=? AND processed=? AND mb_wait=1",
                     (DONE, source, t["id"], FETCHED))
    else:
        conn.execute("DELETE FROM fetched WHERE owner='track' AND owner_id=?", (t["id"],))
        conn.execute("UPDATE tracks SET processed=?, tag_source=?, mb_wait=0 WHERE id=?", (DONE, source, t["id"]))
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
                t = conn.execute(_ONE_SQL, (t["id"],)).fetchone()
                if t is None:
                    continue
                done = process_track(conn, cfg, t)
                if done:
                    n += 1
                    log.info("%s - %s -> %s %s%s", t["artist"], t["title"], done[0], [x for x, _ in done[1]],
                             " (for now; MusicBrainz still to ask)" if t["mb_wait"] else "")
            return n
        finally:
            conn.close()


def _run_queue(lock, queue_sql, handle, what):
    """Works through one lookup queue, one song at a time, most listened first.

    When a service refuses, the song goes back in line and that service waits
    (30 minutes, or a few if it is just busy; the thread sleeps until then). Other errors (network down)
    end the run; the collector tries again later. Everything needed to resume is
    on disk, so a shutdown mid-run loses nothing.
    """
    if not lock.acquire(blocking=False):
        return
    conn = db.connect()
    try:
        cfg = db.load_config()
        requeued = set()  # refused songs, tried again after the rest
        queue, read_at = [], 0.0
        while True:
            if not queue or time.monotonic() - read_at > QUEUE_REREAD:
                # Re-read now and then, so songs heard meanwhile join in their place.
                queue = [r["id"] for r in conn.execute(queue_sql).fetchall()]
                read_at = time.monotonic()
                if not queue:
                    break
                if all(i in requeued for i in queue):
                    requeued.clear()  # everything left was refused once: start another round
                queue = [i for i in queue if i not in requeued]
            t = conn.execute(_ONE_SQL, (queue.pop(0),)).fetchone()
            if t is None:
                continue
            try:
                handle(conn, cfg, t)
            except RateLimited as e:
                requeued.add(t["id"])
                log.info("%s; '%s - %s' back in the %s queue", e, t["artist"], t["title"], what)
    except LookupError_ as e:
        log.warning("%s lookups stopped, will retry later: %s", what, e)
    except Exception:  # never take the collector down
        log.exception("%s lookups failed", what)
    finally:
        conn.close()
        lock.release()


def run_fetch():
    """Collector side, quick pass: Apple's and Deezer's answers for every queued song."""
    _run_queue(_run_lock, _QUICK_QUEUE, _quick_track, "genre")


def run_musicbrainz():
    """Collector side, second pass: MusicBrainz's answers for songs that have Apple's
    or Deezer's genres for now. Its own thread, since MusicBrainz can be busy for hours."""
    _run_queue(_mb_lock, _MB_QUEUE, _musicbrainz_track, "MusicBrainz")


def queued_count(conn):
    """Songs still waiting for the collector to ask the services."""
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE processed=?", (QUEUED,)).fetchone()[0]


def fetched_count(conn):
    """Songs whose answers are saved, waiting for the app to process them."""
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE processed=?", (FETCHED,)).fetchone()[0]


def musicbrainz_count(conn):
    """Songs with Apple's or Deezer's genres for now, waiting for MusicBrainz."""
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE mb_wait=1 AND processed<>?", (QUEUED,)).fetchone()[0]


def untagged_count(conn):
    return conn.execute("SELECT COUNT(*) FROM tracks WHERE processed=1 AND tag_source='none' AND mb_wait=0").fetchone()[0]


def requeue_untagged(conn):
    """Queue songs that found no genres for another lookup (e.g. after new
    sources were added). Albums and artists that found nothing are re-checked too, since
    they are the fallbacks; their old answers are dropped so they are asked again.
    Songs that have genres, or still wait for MusicBrainz, are left alone. Returns the count."""
    n = conn.execute("UPDATE tracks SET processed=0 WHERE processed=1 AND tag_source='none' AND mb_wait=0").rowcount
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
    run_musicbrainz()
    print("processed:", process_fetched())
