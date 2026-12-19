"""Tiny local HTTP server: static frontend + JSON API. Standard library only.

Listens on 127.0.0.1 only, so nothing outside this PC can reach it. Websites
open in a browser on this PC can still send requests here, so:
  - requests must be addressed to 127.0.0.1/localhost (blocks DNS rebinding);
  - requests a browser marks as coming from another site are refused, pictures
    and the page included (so a site can't tell the app is installed);
  - every /api call must carry TOKEN, a secret made at each launch that only
    our own page receives (blocks forms and scripts on other sites);
  - nothing here takes a file path: export/import to a chosen file runs from
    the app window's native dialog (app.py), not through a web request.
"""
import hmac
import json
import logging
import mimetypes
import re
import secrets
import shutil
import tempfile
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import db
import enrich
import portable
import stats

STATIC = Path(__file__).parent / "static"
mimetypes.add_type("font/woff2", ".woff2")  # Windows' registry may not know it
_local = threading.local()
TOKEN = secrets.token_urlsafe(32)  # new every launch; handed only to our own page
# One is shown on the loading screen while the app gets ready.
QUIPS = ['Tuning up your stats…',
         'Rewinding the tape…',
         'Flipping the record to side B…',
         'Untangling the headphone cables…',
         'Counting how often you played that one song…',
         'Dusting off the vinyl…',
         'Warming up the amps…',
         'Asking the drummer to keep time…',
         'Sorting your guilty pleasures…',
         'Finding the beat…',
         'Reading the liner notes…',
         "Checking who's been on repeat…"]

TOKEN_HEADER = "X-SpotiStats-Token"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; "
       "font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def conn():
    """One read connection per server thread."""
    c = getattr(_local, "conn", None)
    if c is None:
        c = _local.conn = db.connect()
    return c


SETTINGS_KEYS = {"record", "min_listen_seconds", "max_tags_per_track", "min_tag_score", "skip_tags"}


class Handler(BaseHTTPRequestHandler):
    server_version = "SpotiStats"

    def log_message(self, *args):  # keep the console quiet
        pass

    # ------------------------------------------------------------ helpers
    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, cache=False):
        if not path.is_file():
            return self.send_error(404)
        data = path.read_bytes()
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")  # never run a file as anything but its type
        self.end_headers()
        self.wfile.write(data)

    def end_headers(self):
        # Every answer, pictures and the page included: browsers must not hand it to
        # another site's page (the backup for browsers that don't send Sec-Fetch-Site).
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        super().end_headers()

    def allowed(self, path, q):
        """Refuse (403) requests from other websites. True if the request may go on."""
        port = self.server.server_address[1]
        host = (self.headers.get("Host") or "").lower()
        ok = host in (f"127.0.0.1:{port}", f"localhost:{port}")
        # Browsers say where a request comes from. Only our own page ("same-origin") or
        # opening the app directly ("none") may use anything here, pictures included:
        # otherwise any site could load /covers/album-1.png to see that SpotiStats is
        # installed and count the pictures. Tools that don't send it (curl) aren't websites.
        if (self.headers.get("Sec-Fetch-Site") or "none").lower() not in ("same-origin", "none"):
            ok = False
        if ok and path.startswith("/api/"):
            # a header for fetch(); the query only for the plain download link
            sent = self.headers.get(TOKEN_HEADER) or (q.get("token", [""])[0] if path == "/api/export/download" else "")
            ok = hmac.compare_digest(sent.encode(), TOKEN.encode())
        if not ok:
            self.close_connection = True
            self.send_json({"error": "forbidden"}, 403)
        return ok

    def send_page(self):
        """index.html with this launch's token and a loading-screen quip filled in."""
        data = ((STATIC / "index.html").read_bytes().replace(b"{{TOKEN}}", TOKEN.encode())
                .replace(b"{{QUIP}}", secrets.choice(QUIPS).encode("utf-8")))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        # Only our own script and pictures may load, and the page talks only to this
        # server: if a song or artist name ever got into the page as code, it couldn't run.
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(data)

    @staticmethod
    def specific(q):
        """?genres=specific: broad genres left out where a song has a more specific one."""
        return q.get("genres", [""])[0] == "specific"

    def range_args(self, q):
        rng = q.get("range", ["30d"])[0]
        return stats.resolve_range(rng, q.get("from", [None])[0], q.get("to", [None])[0])

    # ------------------------------------------------------------- routes
    def do_GET(self):
        url = urlsplit(self.path)
        q = parse_qs(url.query)
        path = url.path
        if not self.allowed(path, q):
            return
        try:
            if path == "/api/home":
                a, b = self.range_args(q)
                c = conn()
                return self.send_json({
                    "summary": stats.summary(c, a, b),
                    "songs": stats.top_tracks(c, a, b, 3),
                    "albums": stats.top_albums(c, a, b, 3),
                    "artists": stats.top_artists(c, a, b, 3),
                    "genres": stats.top_genres(c, a, b, 3, specific=self.specific(q)),
                })
            if path == "/api/insights":
                a, b = self.range_args(q)
                return self.send_json(stats.insights(conn(), a, b, q.get("bucket", ["auto"])[0], self.specific(q)))
            m = re.fullmatch(r"/api/top/(songs|albums|artists|genres)", path)
            if m:
                a, b = self.range_args(q)
                limit = max(1, min(int(q.get("limit", ["100"])[0]), 500))
                offset = max(int(q.get("offset", ["0"])[0]), 0)
                c = conn()
                return self.send_json({
                    "summary": stats.summary(c, a, b),
                    "items": stats.TOP[m.group(1)](c, a, b, limit, offset, sort=q.get("sort", ["time"])[0],
                                                   **({"specific": self.specific(q)} if m.group(1) == "genres" else {})),
                })
            if path == "/api/changes":  # cheap fingerprint of what the collector has written
                c = conn()
                n, last, ms = c.execute("SELECT COUNT(*), COALESCE(MAX(id), 0), COALESCE(SUM(ms_listened), 0) FROM listens").fetchone()
                queued, fetched = enrich.queued_count(c), enrich.fetched_count(c)
                # the genre queue is part of it, so new genres also count as a change
                return self.send_json({"version": f"{n}-{last}-{ms}-{queued}-{fetched}",
                                       "pending": queued + fetched, "fetched": fetched})
            if path == "/api/status":
                c = conn()
                queued, fetched = enrich.queued_count(c), enrich.fetched_count(c)
                # Which service the waiting songs depend on; picture waits don't count.
                lb = bool(enrich.listenbrainz_token(db.load_config())) and enrich.listenbrainz_count(c) > 0
                service = "ListenBrainz" if lb else "MusicBrainz"
                left = enrich.blocked_left((service.lower(),))
                return self.send_json({"job": portable.JOB, "pending": queued + fetched, "fetched": fetched,
                                       "paused_min": int(left // 60) + 1 if left else 0, "paused_service": service})
            m = re.fullmatch(r"/api/artist/(\d+)", path)
            if m:
                a, b = self.range_args(q)
                d = stats.detail(conn(), "artist", int(m.group(1)), a, b)
                return self.send_json(d) if d else self.send_json({"error": "no such artist"}, 404)
            m = re.fullmatch(r"/api/album/(\d+)", path)
            if m:
                a, b = self.range_args(q)
                d = stats.detail(conn(), "album", int(m.group(1)), a, b)
                return self.send_json(d) if d else self.send_json({"error": "no such album"}, 404)
            m = re.fullmatch(r"/api/genre/(\d+)", path)
            if m:
                a, b = self.range_args(q)
                d = stats.detail(conn(), "genre", int(m.group(1)), a, b, specific=self.specific(q))
                return self.send_json(d) if d else self.send_json({"error": "no such genre"}, 404)
            m = re.fullmatch(r"/api/track/(\d+)", path)
            if m:
                a, b = self.range_args(q)
                d = stats.detail(conn(), "track", int(m.group(1)), a, b)
                return self.send_json(d) if d else self.send_json({"error": "no such song"}, 404)
            if path == "/api/search":
                return self.send_json(stats.search(conn(), q.get("q", [""])[0][:100]))
            if path == "/api/span":  # the first day with a listen, for the range picker
                first = conn().execute("SELECT MIN(started_at) FROM listens").fetchone()[0]
                return self.send_json({"first": first})
            if path == "/api/history":
                a, b = self.range_args(q)
                limit = max(1, min(int(q.get("limit", ["100"])[0]), 500))
                offset = max(int(q.get("offset", ["0"])[0]), 0)
                return self.send_json({"items": stats.history(conn(), a, b, limit, offset)})
            if path == "/api/export/download":  # browser fallback: plain download
                with tempfile.TemporaryDirectory() as folder:
                    tmp = Path(folder) / portable.default_filename()
                    portable.export_archive(tmp)
                    data = tmp.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{tmp.name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if path == "/api/settings":
                cfg = db.load_config()
                # The token itself never goes back to the page; only whether one is saved.
                return self.send_json({**{k: cfg[k] for k in SETTINGS_KEYS}, "untagged": enrich.untagged_count(conn()),
                                       "listenbrainz": bool(enrich.listenbrainz_token(cfg))})
            m = re.fullmatch(r"/covers/([\w.-]+)", path)
            if m and Path(m.group(1)).suffix.lower() in db.COVER_TYPES:
                return self.send_file(db.COVERS_DIR / m.group(1), cache=True)
            if path == "/":
                return self.send_page()
            m = re.fullmatch(r"/static/((?:fonts/)?[\w.-]+)", path)
            if m:
                return self.send_file(STATIC / m.group(1))
            self.send_error(404)
        except (ValueError, KeyError):
            self.send_json({"error": "bad request"}, 400)
        except Exception as e:
            logging.getLogger("server").exception("GET %s failed", self.path)
            self.send_json({"error": str(e)}, 500)

    def read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length) or b"{}")

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self.allowed(path, {}):
            return
        if path == "/api/refresh":  # turn the collector's saved answers into genres
            return self.send_json({"ok": True, "processed": enrich.process_fetched()})
        if path == "/api/listenbrainz-token":  # checked with ListenBrainz, then saved (or removed if empty)
            try:
                token = str(self.read_json().get("token") or "").strip()
            except (ValueError, AttributeError):
                return self.send_json({"error": "bad request"}, 400)
            if token and not re.fullmatch(r"[\w-]{8,100}", token):
                return self.send_json({"error": "That doesn't look like a ListenBrainz token."}, 400)
            user = None
            if token:
                try:
                    user = enrich.validate_listenbrainz_token(token)
                except enrich.LookupError_ as e:
                    return self.send_json({"error": f"Couldn't reach ListenBrainz ({e}). Try again in a minute."}, 502)
                if not user:
                    return self.send_json({"error": "ListenBrainz didn't accept this token."}, 400)
            cfg = db.load_config()
            cfg["listenbrainz_token"] = token
            db.save_config(cfg)
            return self.send_json({"ok": True, "user": user})
        if path == "/api/retry-untagged":  # the collector asks the services again
            with closing(db.connect()) as c:
                n = enrich.requeue_untagged(c)
            return self.send_json({"ok": True, "queued": n})
        if path == "/api/import/upload":  # browser fallback: file sent in the request body
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 2_000_000_000:
                return self.send_json({"error": "empty or too large"}, 400)
            tmp = Path(tempfile.mkdtemp()) / "upload"  # an export .zip, or Spotify history (.zip/.json)
            with open(tmp, "wb") as f:
                remaining = length
                while remaining:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            def import_then_delete(p):
                try:
                    return portable.import_file(p)
                finally:
                    shutil.rmtree(Path(p).parent, ignore_errors=True)

            ok = portable.start_job("import", import_then_delete, str(tmp))
            if not ok:
                shutil.rmtree(tmp.parent, ignore_errors=True)
            return self.send_json({"ok": ok} if ok else {"error": "another export/import is running"}, 200 if ok else 409)
        if path == "/api/settings":
            try:
                incoming = self.read_json()
                cfg = db.load_config()
                for k in SETTINGS_KEYS & incoming.keys():
                    cfg[k] = incoming[k]
                cfg["record"] = bool(cfg["record"])
                cfg["min_listen_seconds"] = max(0, int(cfg["min_listen_seconds"]))
                cfg["max_tags_per_track"] = max(1, min(20, int(cfg["max_tags_per_track"])))
                cfg["min_tag_score"] = max(0.0, float(cfg["min_tag_score"]))
                cfg["skip_tags"] = [str(t).strip() for t in cfg["skip_tags"] if str(t).strip()]
                db.save_config(cfg)
                return self.send_json({k: cfg[k] for k in SETTINGS_KEYS})
            except (ValueError, TypeError):
                return self.send_json({"error": "invalid settings"}, 400)
        self.send_error(404)


def start(port):
    """Start on `port`, or the next free one. Returns the server."""
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            break
        except OSError:
            continue
    else:
        raise RuntimeError("no free port")
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="http", daemon=True).start()
    return srv
