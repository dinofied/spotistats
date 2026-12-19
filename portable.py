"""Export / import of all listening data as one portable .zip file.

The file is independent of the database layout: everything is stored by name
(artist, album, song), never by internal id, so it can be imported into any
SpotiStats install, and read by anything else.

Archive layout (format "spotistats-export", version 1):

    manifest.json   {"format", "version", "exported_at", "counts", ...}
    data.json       {
                      "artists": [{"name", "tags_checked", "tags": [[tag, weight], ...]}],
                      "albums":  [{"artist": <artist index>, "title", "cover": "covers/0.png" | null,
                                   "tags_checked", "tags"}],
                      "tracks":  [{"artist": <artist index>, "album": <album index> | null, "title",
                                   "credit", "processed", "tag_source", "tags"}],
                      "listens": [[<track index>, started_at, ms_listened, source], ...]
                    }
    covers/<n>.png|jpg

  started_at  = Unix time in seconds (UTC); ms_listened = milliseconds actually played.
  Indices point into the lists above (0-based). Settings are NOT exported.

import_file also accepts Spotify's own listening history (see spotify_history.py).

Importing MERGES into the current data: artists/albums/songs are matched by
name, listens already present (same song + same start time) are skipped, so
importing the same file twice changes nothing. Looked-up tags and covers in
the file are used only where this install doesn't have its own yet.
"""
import json
import os
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import db

FORMAT = "spotistats-export"
VERSION = 1

JOB = {"running": False, "kind": "", "phase": "", "done": 0, "total": 0, "error": "", "result": None}
_job_lock = threading.Lock()


class ImportError_(Exception):
    pass


def _progress(phase, done, total):
    JOB.update(phase=phase, done=done, total=total)


def _tags(conn, table, col, owner_id):
    return [[r[0], r[1]] for r in conn.execute(
        f"SELECT t.name, x.weight FROM {table} x JOIN tags t ON t.id=x.tag_id WHERE x.{col}=? ORDER BY x.weight DESC",
        (owner_id,))]


# ------------------------------------------------------------------ export

def export_archive(path, conn=None):
    """Write everything to `path` (.zip). Returns the counts."""
    own = conn is None
    conn = conn or db.connect()
    try:
        artists, albums, tracks = [], [], []
        a_idx, al_idx, t_idx = {}, {}, {}
        rows = conn.execute("SELECT id, name, tags_checked FROM artists ORDER BY id").fetchall()
        for r in rows:
            a_idx[r["id"]] = len(artists)
            artists.append({"name": r["name"], "tags_checked": bool(r["tags_checked"]),
                            "tags": _tags(conn, "artist_tags", "artist_id", r["id"])})
        covers = []
        for r in conn.execute("SELECT id, artist_id, title, cover, tags_checked FROM albums ORDER BY id"):
            i = len(albums)
            al_idx[r["id"]] = i
            cover = None
            if r["cover"] and (db.COVERS_DIR / r["cover"]).is_file():
                cover = f"covers/{i}{Path(r['cover']).suffix.lower()}"
                covers.append((db.COVERS_DIR / r["cover"], cover))
            albums.append({"artist": a_idx[r["artist_id"]], "title": r["title"], "cover": cover,
                           "tags_checked": bool(r["tags_checked"]),
                           "tags": _tags(conn, "album_tags", "album_id", r["id"])})
        for r in conn.execute("SELECT id, artist_id, album_id, title, artist_credit, processed, tag_source FROM tracks ORDER BY id"):
            t_idx[r["id"]] = len(tracks)
            tracks.append({"artist": a_idx[r["artist_id"]], "album": al_idx.get(r["album_id"]),
                           "title": r["title"], "credit": r["artist_credit"],
                           "processed": r["processed"] == 1, "tag_source": r["tag_source"],
                           "tags": _tags(conn, "track_tags", "track_id", r["id"])})
            if len(tracks) % 500 == 0:
                _progress("Reading songs", len(tracks), len(tracks))
        listens = [[t_idx[r[0]], r[1], r[2], r[3]] for r in conn.execute(
            "SELECT track_id, started_at, ms_listened, source FROM listens ORDER BY started_at, id")]
    finally:
        if own:
            conn.close()

    counts = {"artists": len(artists), "albums": len(albums), "tracks": len(tracks),
              "listens": len(listens), "covers": len(covers)}
    manifest = {
        "format": FORMAT, "version": VERSION, "app": "SpotiStats",
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "counts": counts,
        "notes": "started_at is Unix time in seconds (UTC); ms_listened is milliseconds actually played. "
                 "Indices refer to positions in the artists/albums/tracks lists of data.json.",
    }
    data = {"artists": artists, "albums": albums, "tracks": tracks, "listens": listens}

    path = Path(path)
    tmp = path.with_name(path.name + ".part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
        z.writestr("data.json", json.dumps(data, ensure_ascii=False, separators=(",", ":")))
        for n, (src, name) in enumerate(covers, 1):
            z.write(src, name, compress_type=zipfile.ZIP_STORED)  # images are compressed already
            _progress("Packing covers", n, len(covers))
    os.replace(tmp, path)
    return counts


# ------------------------------------------------------------------ import

def import_file(source, conn=None):
    """Import a SpotiStats export, or Spotify's own listening history (told apart by content)."""
    import spotify_history

    items = spotify_history.read(source)
    if items is not None:
        return spotify_history.import_history(items, conn)
    return import_archive(source, conn)


def _read(source):
    z = zipfile.ZipFile(source)
    try:
        manifest = json.loads(z.read("manifest.json"))
    except (KeyError, ValueError):
        raise ImportError_("This isn't a SpotiStats export or Spotify listening history.")
    if manifest.get("format") != FORMAT:
        raise ImportError_("This isn't a SpotiStats export.")
    if int(manifest.get("version", 0)) > VERSION:
        raise ImportError_("This export was made by a newer SpotiStats. Update this install first.")
    return z, manifest, json.loads(z.read("data.json"))


def _set_tags(conn, table, col, owner_id, tags):
    conn.execute(f"DELETE FROM {table} WHERE {col}=?", (owner_id,))
    for name, weight in tags:
        conn.execute(f"INSERT OR REPLACE INTO {table} ({col}, tag_id, weight) VALUES (?, ?, ?)",
                     (owner_id, db.get_or_create_tag(conn, name), weight))


def import_archive(source, conn=None):
    """Merge an export (path or file object) into this install. Returns counts."""
    z, manifest, data = _read(source)
    own = conn is None
    conn = conn or db.connect()
    db.init_schema(conn)
    written = []
    res = {"listens_added": 0, "listens_skipped": 0, "tracks_added": 0, "artists_added": 0,
           "albums_added": 0, "covers_added": 0, "tags_added": 0}
    try:
        conn.execute("BEGIN IMMEDIATE")
        before = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("artists", "albums", "tracks")}

        artist_ids = []
        for a in data["artists"]:
            aid = db.get_or_create_artist(conn, a["name"])
            artist_ids.append(aid)
            if a.get("tags_checked") and not conn.execute(
                    "SELECT tags_checked FROM artists WHERE id=?", (aid,)).fetchone()[0]:
                _set_tags(conn, "artist_tags", "artist_id", aid, a.get("tags", []))
                conn.execute("UPDATE artists SET tags_checked=1 WHERE id=?", (aid,))

        album_ids = []
        for n, al in enumerate(data["albums"], 1):
            alid = db.get_or_create_album(conn, artist_ids[al["artist"]], al["title"])
            album_ids.append(alid)
            row = conn.execute("SELECT cover, tags_checked FROM albums WHERE id=?", (alid,)).fetchone()
            # only real image types: an export from someone else can't plant other files
            if (al.get("cover") and not row["cover"]
                    and Path(al["cover"]).suffix.lower() in db.COVER_TYPES):
                try:
                    blob = z.read(al["cover"])
                except KeyError:
                    blob = None
                ext = db.image_ext(blob)  # a real PNG/JPEG, whatever the file name says
                if ext:
                    name = f"album-{alid}.{ext}"
                    (db.COVERS_DIR / name).write_bytes(blob)
                    written.append(db.COVERS_DIR / name)
                    conn.execute("UPDATE albums SET cover=? WHERE id=?", (name, alid))
                    res["covers_added"] += 1
            if al.get("tags_checked") and not row["tags_checked"]:
                _set_tags(conn, "album_tags", "album_id", alid, al.get("tags", []))
                conn.execute("UPDATE albums SET tags_checked=1 WHERE id=?", (alid,))
            if n % 200 == 0:
                _progress("Albums", n, len(data["albums"]))

        track_ids, new_ids, tagged = [], [], []
        for n, t in enumerate(data["tracks"], 1):
            aid = artist_ids[t["artist"]]
            key = db.title_key(t["title"])
            row = conn.execute("SELECT id, processed FROM tracks WHERE artist_id=? AND title_key=?", (aid, key)).fetchone()
            if row is None:
                tid = conn.execute(
                    "INSERT INTO tracks (artist_id, album_id, title, title_key, artist_credit) VALUES (?, ?, ?, ?, ?)",
                    (aid, album_ids[t["album"]] if t.get("album") is not None else None,
                     t["title"], key, t.get("credit") or t["title"])).lastrowid
                new_ids.append(tid)
                processed = 0
            else:
                tid, processed = row["id"], row["processed"]
            track_ids.append(tid)
            # Apple's and Deezer's genres aren't used any more: such songs are looked up again.
            if t.get("processed") and not processed and t.get("tag_source") not in ("apple", "deezer"):
                _set_tags(conn, "track_tags", "track_id", tid, t.get("tags", []))
                conn.execute("UPDATE tracks SET processed=1, tag_source=? WHERE id=?", (t.get("tag_source"), tid))
                tagged.append(tid)
                res["tags_added"] += 1
            if n % 200 == 0:
                _progress("Songs", n, len(data["tracks"]))

        have = set(conn.execute("SELECT track_id, started_at FROM listens").fetchall())
        have = {(r[0], r[1]) for r in have}
        batch = []
        total = len(data["listens"])
        for n, (ti, started, ms, source) in enumerate(data["listens"], 1):
            key = (track_ids[ti], int(started))
            if key in have:
                res["listens_skipped"] += 1
            else:
                have.add(key)
                batch.append((key[0], key[1], int(ms), source or "import"))
            if len(batch) >= 2000 or n == total:
                conn.executemany("INSERT INTO listens (track_id, started_at, ms_listened, source) VALUES (?, ?, ?, ?)", batch)
                res["listens_added"] += len(batch)
                batch = []
                _progress("Listens", n, total)

        db.link_artists(conn, new_ids)  # their featured artists
        for i in range(0, len(tagged), 500):
            db.mark_broad(conn, tagged[i:i + 500])
        after = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("artists", "albums", "tracks")}
        res.update(artists_added=after["artists"] - before["artists"], albums_added=after["albums"] - before["albums"],
                   tracks_added=after["tracks"] - before["tracks"])
        conn.commit()
    except Exception:
        conn.rollback()
        for f in written:
            f.unlink(missing_ok=True)
        raise
    finally:
        z.close()
        if own:
            conn.close()
    return res


# ------------------------------------------------------- background jobs

def start_job(kind, fn, *args):
    """Run export/import in the background; progress is in JOB. Returns False if busy."""
    if not _job_lock.acquire(blocking=False):
        return False
    JOB.update(running=True, kind=kind, phase="Starting", done=0, total=0, error="", result=None)

    def run():
        try:
            JOB["result"] = fn(*args)
        except ImportError_ as e:
            JOB["error"] = str(e)
        except (zipfile.BadZipFile, ValueError, KeyError, IndexError, TypeError):
            JOB["error"] = "The file is damaged, or isn't a SpotiStats export or Spotify listening history."
        except Exception as e:
            JOB["error"] = f"{type(e).__name__}: {e}"
        finally:
            JOB.update(running=False, finished_at=time.time())
            _job_lock.release()

    threading.Thread(target=run, name=f"{kind}-job", daemon=True).start()
    return True


def default_filename():
    return f"spotistats-export-{datetime.now():%Y-%m-%d}.zip"
