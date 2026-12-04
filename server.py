"""Tiny local HTTP server: static frontend + JSON API. Standard library only.

Listens on 127.0.0.1 only, so nothing outside this PC can reach it.
"""
import json
import logging
import mimetypes
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import db
import enrich
import stats

STATIC = Path(__file__).parent / "static"
_local = threading.local()


def conn():
    """One read connection per server thread."""
    c = getattr(_local, "conn", None)
    if c is None:
        c = _local.conn = db.connect()
    return c


SETTINGS_KEYS = {"lastfm_api_key", "min_listen_seconds", "max_tags_per_track", "min_tag_score", "skip_tags"}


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
        self.end_headers()
        self.wfile.write(data)

    def range_args(self, q):
        rng = q.get("range", ["30d"])[0]
        return stats.resolve_range(rng, q.get("from", [None])[0], q.get("to", [None])[0])

    # ------------------------------------------------------------- routes
    def do_GET(self):
        url = urlsplit(self.path)
        q = parse_qs(url.query)
        path = url.path
        try:
            if path == "/api/home":
                a, b = self.range_args(q)
                c = conn()
                return self.send_json({
                    "summary": stats.summary(c, a, b),
                    "songs": stats.top_tracks(c, a, b, 3),
                    "artists": stats.top_artists(c, a, b, 3),
                    "genres": stats.top_genres(c, a, b, 3),
                })
            if path == "/api/insights":
                a, b = self.range_args(q)
                return self.send_json(stats.insights(conn(), a, b, q.get("bucket", ["auto"])[0]))
            m = re.fullmatch(r"/api/top/(songs|artists|genres)", path)
            if m:
                a, b = self.range_args(q)
                limit = min(int(q.get("limit", ["100"])[0]), 500)
                offset = max(int(q.get("offset", ["0"])[0]), 0)
                c = conn()
                return self.send_json({
                    "summary": stats.summary(c, a, b),
                    "items": stats.TOP[m.group(1)](c, a, b, limit, offset),
                })
            if path == "/api/status":
                return self.send_json(enrich.STATUS)
            if path == "/api/settings":
                cfg = db.load_config()
                return self.send_json({k: cfg[k] for k in SETTINGS_KEYS})
            m = re.fullmatch(r"/covers/([\w.-]+)", path)
            if m:
                return self.send_file(db.COVERS_DIR / m.group(1), cache=True)
            if path == "/":
                return self.send_file(STATIC / "index.html")
            m = re.fullmatch(r"/static/([\w.-]+)", path)
            if m:
                return self.send_file(STATIC / m.group(1))
            self.send_error(404)
        except (ValueError, KeyError):
            self.send_json({"error": "bad request"}, 400)
        except Exception as e:
            logging.getLogger("server").exception("GET %s failed", self.path)
            self.send_json({"error": str(e)}, 500)

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/api/refresh":
            enrich.start_background()
            return self.send_json({"ok": True})
        if path == "/api/settings":
            try:
                length = int(self.headers.get("Content-Length", 0))
                incoming = json.loads(self.rfile.read(length) or b"{}")
                cfg = db.load_config()
                for k in SETTINGS_KEYS & incoming.keys():
                    cfg[k] = incoming[k]
                cfg["lastfm_api_key"] = str(cfg["lastfm_api_key"]).strip()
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
