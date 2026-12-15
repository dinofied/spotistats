"""Shared storage layer: paths, config, schema and name normalization.

Used by the collector (writes listens and raw genre answers), the app (turns
answers into tags, reads stats). SQLite runs in WAL mode so the collector can keep
writing while the app reads.
"""
import json
import os
import re
import sqlite3
import unicodedata
from pathlib import Path

DATA_DIR = Path(os.environ.get("SPOTISTATS_HOME", Path.home() / ".spotistats"))
DB_PATH = DATA_DIR / "spotistats.db"
COVERS_DIR = DATA_DIR / "covers"
COVER_TYPES = (".jpg", ".jpeg", ".png")  # the only files covers/ may hold or serve
COVER_MAX_BYTES = 5_000_000  # a cover bigger than this isn't saved


def image_ext(data):
    """'png' or 'jpg' if the bytes are a PNG/JPEG image of a sane size, else None."""
    if not data or len(data) > COVER_MAX_BYTES:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    return None
CONFIG_PATH = DATA_DIR / "config.json"

DEFAULT_CONFIG = {
    "port": 5847,
    "record": True,  # songCollector records what Spotify plays (off: stats, imports and lookups only)
    "poll_seconds": 1.0,
    "flush_seconds": 30,
    "min_listen_seconds": 30,
    "max_tags_per_track": 5,
    "min_tag_score": 0.25,
    "listenbrainz_token": "",  # optional: genres in batches from ListenBrainz (see README)
    "skip_tags": [
        "seen live", "favorites", "favourites", "favorite", "favourite",
        "my favorite", "love", "loved", "loved tracks", "awesome", "beautiful",
        "amazing", "good", "cool", "best", "great", "spotify", "albums i own",
        "under 2000 listeners", "all", "music", "songs", "male vocalists",
        "female vocalists", "male vocalist", "female vocalist", "vocal",
        "american", "british", "usa", "uk", "english", "check out", "favorite songs",
    ],
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS artists (
    id           INTEGER PRIMARY KEY,
    name         TEXT    NOT NULL,
    name_key     TEXT    NOT NULL UNIQUE,
    tags_checked INTEGER NOT NULL DEFAULT 0,     -- artist-level tags fetched (fallback cache)
    picture      TEXT,                           -- artist picture, file name inside covers/
    picture_checked INTEGER NOT NULL DEFAULT 0,  -- unix time a picture was last looked for (0 = never)
    picture_big  TEXT,                           -- the same picture at 1000x1000, for the details
    big_checked  INTEGER NOT NULL DEFAULT 0      -- unix time picture_big was last looked for
);
CREATE TABLE IF NOT EXISTS albums (
    id           INTEGER PRIMARY KEY,
    artist_id    INTEGER NOT NULL REFERENCES artists(id),
    title        TEXT    NOT NULL,
    title_key    TEXT    NOT NULL,
    cover        TEXT,                           -- file name inside covers/
    cover_print  TEXT,                           -- tiny colour grid of the cover (enrich.image_print)
    tags_checked INTEGER NOT NULL DEFAULT 0,     -- album-level tags fetched (fallback cache)
    cover_big    TEXT,                           -- the same cover at 1000x1000 from Deezer, for the details
    big_checked  INTEGER NOT NULL DEFAULT 0,     -- unix time cover_big was last looked for
    cover_src    TEXT,                           -- Deezer's address of the cover, when it came from Deezer
    cover_checked INTEGER NOT NULL DEFAULT 0,    -- unix time Deezer was last asked for a missing cover
    UNIQUE (artist_id, title_key)
);
CREATE TABLE IF NOT EXISTS tracks (
    id            INTEGER PRIMARY KEY,
    artist_id     INTEGER NOT NULL REFERENCES artists(id),   -- primary artist, used for rankings
    album_id      INTEGER REFERENCES albums(id),
    title         TEXT    NOT NULL,
    title_key     TEXT    NOT NULL,
    artist_credit TEXT    NOT NULL,              -- full artist string as Spotify shows it
    processed     INTEGER NOT NULL DEFAULT 0,    -- 0 queued, 2 answers fetched, 1 genres done
    tag_source    TEXT,                          -- track | album | artist | none
    lb_tried      INTEGER NOT NULL DEFAULT 0,    -- ListenBrainz matching version the song was asked with (enrich.LB_MATCHING)
    duration_ms   INTEGER,                       -- song length as Spotify reports it (if seen)
    UNIQUE (artist_id, title_key)
);
CREATE TABLE IF NOT EXISTS tags (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS track_tags (
    track_id INTEGER NOT NULL REFERENCES tracks(id),
    tag_id   INTEGER NOT NULL REFERENCES tags(id),
    weight   REAL    NOT NULL,
    PRIMARY KEY (track_id, tag_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS album_tags (
    album_id INTEGER NOT NULL REFERENCES albums(id),
    tag_id   INTEGER NOT NULL REFERENCES tags(id),
    weight   REAL    NOT NULL,
    PRIMARY KEY (album_id, tag_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS artist_tags (
    artist_id INTEGER NOT NULL REFERENCES artists(id),
    tag_id    INTEGER NOT NULL REFERENCES tags(id),
    weight    REAL    NOT NULL,
    PRIMARY KEY (artist_id, tag_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS listens (
    id          INTEGER PRIMARY KEY,
    track_id    INTEGER NOT NULL REFERENCES tracks(id),
    started_at  INTEGER NOT NULL,                -- unix seconds
    ms_listened INTEGER NOT NULL DEFAULT 0,      -- time actually playing, pauses excluded
    source      TEXT    NOT NULL DEFAULT 'collector'
);
CREATE INDEX IF NOT EXISTS listens_started ON listens (started_at);
CREATE INDEX IF NOT EXISTS listens_track   ON listens (track_id);
CREATE INDEX IF NOT EXISTS tracks_pending  ON tracks (processed);
-- Raw answers from the genre services ({genre: count}), saved by the collector and
-- turned into genres by the app. Rows are deleted once processed.
CREATE TABLE IF NOT EXISTS fetched (
    owner      TEXT    NOT NULL,                 -- track | album | artist
    owner_id   INTEGER NOT NULL,
    source     TEXT    NOT NULL,                 -- track | album | artist
    data       TEXT    NOT NULL,
    fetched_at INTEGER NOT NULL,
    PRIMARY KEY (owner, owner_id, source)
) WITHOUT ROWID;
"""


def ensure_dirs():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    COVERS_DIR.mkdir(parents=True, exist_ok=True)


def connect():
    ensure_dirs()
    conn = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_schema(conn):
    conn.executescript(SCHEMA)
    # columns added later, for databases made before them
    track_cols = {r[1] for r in conn.execute("PRAGMA table_info(tracks)")}
    if "duration_ms" not in track_cols:
        conn.execute("ALTER TABLE tracks ADD COLUMN duration_ms INTEGER")
    if "lb_tried" not in track_cols:
        conn.execute("ALTER TABLE tracks ADD COLUMN lb_tried INTEGER NOT NULL DEFAULT 0")
    # Apple and Deezer no longer give genres (store categories: nearly all "Alternative").
    # Songs that got theirs go back in the queue for MusicBrainz; their answers are dropped.
    conn.execute("DELETE FROM track_tags WHERE track_id IN "
                 "(SELECT id FROM tracks WHERE tag_source IN ('apple', 'deezer'))")
    conn.execute("UPDATE tracks SET processed=0, tag_source=NULL WHERE tag_source IN ('apple', 'deezer')")
    conn.execute("DELETE FROM fetched WHERE source IN ('apple', 'deezer')")
    if "mb_wait" in track_cols:  # from the version that showed Apple's/Deezer's genres while waiting
        conn.execute("DROP INDEX IF EXISTS tracks_mb_wait")
        try:
            conn.execute("ALTER TABLE tracks DROP COLUMN mb_wait")
        except sqlite3.OperationalError:
            pass  # an SQLite too old to drop columns: the unused column does no harm
    album_cols = {r[1] for r in conn.execute("PRAGMA table_info(albums)")}
    if "cover_print" not in album_cols:
        conn.execute("ALTER TABLE albums ADD COLUMN cover_print TEXT")
    if "cover_big" not in album_cols:
        conn.execute("ALTER TABLE albums ADD COLUMN cover_big TEXT")
    if "big_checked" not in album_cols:
        conn.execute("ALTER TABLE albums ADD COLUMN big_checked INTEGER NOT NULL DEFAULT 0")
    if "cover_src" not in album_cols:
        conn.execute("ALTER TABLE albums ADD COLUMN cover_src TEXT")
    if "cover_checked" not in album_cols:
        conn.execute("ALTER TABLE albums ADD COLUMN cover_checked INTEGER NOT NULL DEFAULT 0")
    artist_cols = {r[1] for r in conn.execute("PRAGMA table_info(artists)")}
    if "picture" not in artist_cols:
        conn.execute("ALTER TABLE artists ADD COLUMN picture TEXT")
    if "picture_checked" not in artist_cols:
        conn.execute("ALTER TABLE artists ADD COLUMN picture_checked INTEGER NOT NULL DEFAULT 0")
    if "picture_big" not in artist_cols:
        conn.execute("ALTER TABLE artists ADD COLUMN picture_big TEXT")
    if "big_checked" not in artist_cols:
        conn.execute("ALTER TABLE artists ADD COLUMN big_checked INTEGER NOT NULL DEFAULT 0")
    conn.commit()


MERGE_SLACK_MS = 10_000  # back-to-back parts of one song are one listen up to its length + 10 s


def merge_split_listens(conn):
    """Joins back-to-back listens of the same song (a pause split them) while
    together they fit in the song's length + 10 s. Longer means it really was
    played twice, so those stay separate. Songs whose length isn't known yet
    are left alone. Returns how many listens were folded into the one before."""
    rows = conn.execute(
        "SELECT l.id, l.track_id, l.ms_listened, t.duration_ms FROM listens l "
        "JOIN tracks t ON t.id = l.track_id ORDER BY l.started_at, l.id"
    ).fetchall()
    merged, prev = 0, None  # prev: [listen id, track id, ms]
    for lid, tid, ms, dur in rows:
        if prev and prev[1] == tid and dur and prev[2] + ms <= dur + MERGE_SLACK_MS:
            prev[2] += ms
            conn.execute("UPDATE listens SET ms_listened=? WHERE id=?", (prev[2], prev[0]))
            conn.execute("DELETE FROM listens WHERE id=?", (lid,))
            merged += 1
        else:
            prev = [lid, tid, ms]
    if merged:
        conn.commit()
    return merged


# ---------------------------------------------------------------- config

def load_config():
    ensure_dirs()
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return cfg


def save_config(cfg):
    ensure_dirs()
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


# ---------------------------------------------------------- normalization

_VERSION_NOISE = re.compile(
    r"\s*[\(\[][^\)\]]*(remaster|remastered|feat\.|ft\.|featuring|mono|stereo)[^\)\]]*[\)\]]"
    r"|\s+-\s+.*\b(remaster|remastered|mono version|stereo version)\b.*$",
    re.IGNORECASE,
)


def norm(text):
    """Key used to decide whether two names are the same thing."""
    text = unicodedata.normalize("NFKC", text or "").casefold()
    return re.sub(r"\s+", " ", text).strip()


def title_key(title):
    """Same song despite '(Remastered 2011)' / '(feat. X)' suffixes."""
    return norm(_VERSION_NOISE.sub("", title or "")) or norm(title)


def primary_artist(artist, album_artist):
    """Spotify reports multiple artists as 'A, B'. Rankings credit the main one.

    If the album artist is a prefix (handles names with commas, e.g.
    'Tyler, The Creator'), use it; otherwise take the first comma-separated name.
    """
    artist = (artist or "").strip()
    album_artist = (album_artist or "").strip()
    if album_artist and norm(artist).startswith(norm(album_artist)):
        return album_artist
    return artist.split(", ")[0].strip() or artist


def norm_tag(name):
    tag = norm(name).replace("_", " ")
    tag = re.sub(r"\s*-\s*", " ", tag)      # hip-hop == hip hop
    return re.sub(r"\s+", " ", tag).strip()


# ------------------------------------------------------------ get-or-create

def get_or_create_artist(conn, name):
    key = norm(name)
    row = conn.execute("SELECT id FROM artists WHERE name_key=?", (key,)).fetchone()
    if row:
        return row[0]
    return conn.execute("INSERT INTO artists (name, name_key) VALUES (?, ?)", (name, key)).lastrowid


def get_or_create_album(conn, artist_id, title):
    if not title:
        return None
    key = norm(title)
    row = conn.execute(
        "SELECT id FROM albums WHERE artist_id=? AND title_key=?", (artist_id, key)
    ).fetchone()
    if row:
        return row[0]
    return conn.execute(
        "INSERT INTO albums (artist_id, title, title_key) VALUES (?, ?, ?)", (artist_id, title, key)
    ).lastrowid


def get_or_create_track(conn, artist, title, album, album_artist):
    """Returns (track_id, album_id). One row per song, however many listens."""
    main = primary_artist(artist, album_artist)
    artist_id = get_or_create_artist(conn, main)
    album_artist_id = get_or_create_artist(conn, album_artist) if album_artist else artist_id
    album_id = get_or_create_album(conn, album_artist_id, album)
    key = title_key(title)
    row = conn.execute(
        "SELECT id, album_id FROM tracks WHERE artist_id=? AND title_key=?", (artist_id, key)
    ).fetchone()
    if row:
        return row[0], row[1] or album_id
    track_id = conn.execute(
        "INSERT INTO tracks (artist_id, album_id, title, title_key, artist_credit) VALUES (?, ?, ?, ?, ?)",
        (artist_id, album_id, title, key, artist or main),
    ).lastrowid
    return track_id, album_id


def get_or_create_tag(conn, name):
    row = conn.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()
    if row:
        return row[0]
    return conn.execute("INSERT INTO tags (name) VALUES (?)", (name,)).lastrowid
