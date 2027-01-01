"""Answers of the music and anime databases, kept for a while: a song checked again, or another song by the same
artist, asks nothing (docs/apis.md#kept-answers). Its own file in this computer's folder
(`local_dir()/cache/answers.sqlite`), not the library database: it is only a copy of what the services say, and
losing it costs nothing but calls.

- Only reads of the services in AGES are kept, and only real answers: never an error (also not "no such entry").
- Searches are kept for 30 days, everything else (an entry by its id) for 90.
- `fresh()`: answers are asked again (and kept anew), e.g. a search of one song you started yourself.
"""
from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

DAY = 86400
SEARCH_AGE = 30 * DAY
ENTRY_AGE = 90 * DAY
# services whose answers are kept (not: your YouTube account, images, downloads, the Wayback Machine, GitHub)
AGES = {p: (SEARCH_AGE, ENTRY_AGE) for p in (
    "deezer", "itunes", "musicbrainz", "acoustid", "animethemes", "jikan", "anilist", "ann", "anisongdb", "vocadb")}
# a URL with one of these asks a search (the rest reads an entry by its id); a POST body (AniList, AnisongDB,
# AcoustID) counts as a search too
SEARCH_MARKS = ("search", "query=", "term=", "q=", "filter")

_lock = threading.Lock()
_db: tuple[Path, sqlite3.Connection] | None = None
_local = threading.local()  # .fresh: ask again in this thread


def path() -> Path:
    from music_organizer.config import local_dir  # noqa: PLC0415
    return local_dir() / "cache" / "answers.sqlite"


def _conn() -> sqlite3.Connection:
    """(under _lock) The connection to this computer's file (tests: each has its own folder)."""
    global _db
    p = path()
    if _db is None or _db[0] != p:
        if _db is not None:
            _db[1].close()
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(p, check_same_thread=False, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS answer (key TEXT PRIMARY KEY, provider TEXT, at REAL, body BLOB)")
        _db = (p, conn)
    return _db[1]


def _key(parts: tuple) -> str:
    return hashlib.sha256(repr(parts).encode("utf-8", "surrogatepass")).hexdigest()


def max_age(provider: str, url: str, data: bytes | None) -> float:
    search, entry = AGES[provider]
    return search if data is not None or any(m in url.lower() for m in SEARCH_MARKS) else entry


def kept(provider: str, url: str, data: bytes | None, key: tuple) -> bytes | None:
    """The kept answer, if it is young enough (and not asked afresh)."""
    if provider not in AGES or getattr(_local, "fresh", False):
        return None
    try:
        with _lock:
            row = _conn().execute("SELECT at, body FROM answer WHERE key = ?", (_key(key),)).fetchone()
    except sqlite3.Error:
        return None  # (a broken file: asked online, as without it)
    if row is None or time.time() - row[0] > max_age(provider, url, data):
        return None
    return row[1]


def keep(provider: str, key: tuple, body: bytes) -> None:
    if provider not in AGES:
        return
    try:
        with _lock:
            c = _conn()
            c.execute("INSERT OR REPLACE INTO answer (key, provider, at, body) VALUES (?, ?, ?, ?)",
                      (_key(key), provider, time.time(), body))
            c.commit()
    except sqlite3.Error:
        pass


@contextmanager
def fresh() -> Iterator[None]:
    """Answers are asked again in this thread meanwhile (and kept anew)."""
    before = getattr(_local, "fresh", False)
    _local.fresh = True
    try:
        yield
    finally:
        _local.fresh = before


def size() -> tuple[int, int]:
    """(answers kept, bytes of the file): the Services page."""
    try:
        with _lock:
            n = _conn().execute("SELECT COUNT(*) FROM answer").fetchone()[0]
        p = path()
        return n, sum(f.stat().st_size for f in p.parent.glob(p.name + "*") if f.exists())
    except (sqlite3.Error, OSError):
        return 0, 0


def clear() -> None:
    """"Clear" on the Services page and in Settings: every answer is asked again."""
    with _lock:
        c = _conn()
        c.execute("DELETE FROM answer")
        c.commit()
        c.execute("VACUUM")
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # (the file is smaller only then)


def forget_old() -> None:
    """Answers too old to be used again (at app start)."""
    oldest = time.time() - max(ENTRY_AGE, SEARCH_AGE)
    try:
        with _lock:
            c = _conn()
            c.execute("DELETE FROM answer WHERE at < ?", (oldest,))
            c.commit()
    except sqlite3.Error:
        pass
