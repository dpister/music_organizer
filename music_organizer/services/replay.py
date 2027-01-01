"""No write lock while online: replay units (docs/replay.md).

SQLite has one write lock for the whole database. A session takes it with its first write (a flush) and keeps it
until commit. Work on one song that goes online in between would hold it for seconds, and every other write waits.

    status = replay.unit(lambda s: check_one_song(s, track_id))   # fn(session) commits at its end

The song's code runs as it is. Inside a unit, every online call (`http.get_bytes`, `remember`):
- made while this thread has no write open: is made, and its answer (or error) is kept for the unit;
- made while this thread has a write open: stops the run (`NeedOnline`). The session is closed (the lock is released
  at once), the call is made with no transaction open, and the song runs again from the start. Kept answers come
  back at once, so each run gets further; the last one is local work only and commits.
An edit made meanwhile is read by the next run. Files a run writes (`keep_for_run`) are put back when it is thrown
away.

Outside a unit, an online call with a write open is reported by `guard()` (a warning in the log, once per place; in
tests an error).
"""
from __future__ import annotations

import logging
import threading
import traceback
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from sqlalchemy import event
from sqlalchemy.orm import Session as OrmSession

from music_organizer import safe_files

log = logging.getLogger("libsync")
T = TypeVar("T")

MAX_RUNS = 60  # a song that still asks new questions after that many runs keeps the lock (today's behaviour)
GUARD = "warn"  # warn | raise (tests)
guard_hits: list[str] = []  # where the guard fired (tests read it)

_local = threading.local()


class NeedOnline(BaseException):
    """A run needs an answer it doesn't have while it holds the write lock. A BaseException: the `except Exception`
    around provider calls must not swallow it."""

    def __init__(self, key: tuple, fn: Callable[[], Any]):
        super().__init__(key[:2])
        self.key, self.fn = key, fn

    def fetch(self) -> None:
        try:
            _call(self.key, self.fn)
        except Exception:  # noqa: BLE001 - kept: the next run raises it where the call is made
            pass


class OnlineWhileWriting(RuntimeError):
    """The guard in tests: an online call while this thread holds the write lock."""


# ---------------- is a write open in this thread? ----------------

def _sessions() -> weakref.WeakSet:
    if not hasattr(_local, "sessions"):
        _local.sessions = weakref.WeakSet()
    return _local.sessions


@event.listens_for(OrmSession, "after_flush")
def _flushed(session, _ctx) -> None:
    _sessions().add(session)


@event.listens_for(OrmSession, "do_orm_execute")
def _executed(state) -> None:
    if state.is_insert or state.is_update or state.is_delete:
        _sessions().add(state.session)


@event.listens_for(OrmSession, "after_transaction_end")
def _ended(session, transaction) -> None:
    if transaction.parent is None:
        _sessions().discard(session)


def writing() -> bool:
    """Does this thread hold a write transaction (a session that flushed and hasn't committed or rolled back)?"""
    return any(s.in_transaction() for s in list(_sessions()))


# ---------------- kept answers ----------------

def _answers() -> dict | None:
    return getattr(_local, "answers", None)


def _call(key: tuple, fn: Callable[[], T]) -> T:
    """Make the call and keep its answer or its error (not a stop: JobCancelled is a BaseException)."""
    answers = _answers()
    try:
        value = fn()
    except Exception as e:  # noqa: BLE001 - kept: the next run sees the same error at the same place
        if answers is not None:
            answers[key] = (False, e)
        raise
    if answers is not None:
        answers[key] = (True, value)
    return value


def online(key: tuple, fn: Callable[[], T]) -> T:
    """An online call (or slow local work) `fn`, known by `key`. In a unit: a kept answer, or the call made now (no
    write open) or after the run is stopped (a write open). Outside a unit: made now."""
    answers = _answers()
    if answers is None:
        return fn()
    if key in answers:
        ok, value = answers[key]
        if ok:
            return value
        raise value
    if writing() and not getattr(_local, "allow", False):
        raise NeedOnline(key, fn)
    return _call(key, fn)


def remember(fn: Callable[..., T], *args: Any) -> T:
    """`online` for a function and its arguments (strings and numbers): a yt-dlp read, the audio fingerprint."""
    return online((f"{fn.__module__}.{fn.__qualname__}", *args), lambda: fn(*args))


# ---------------- files a run writes ----------------

def keep_for_run(path: Path) -> None:
    """`path` is about to be written: in a unit, a run that is thrown away puts it back as it was."""
    kept = getattr(_local, "files", None)
    if kept is None or path in kept:
        return
    kept[path] = path.read_bytes() if path.is_file() else None


def _put_back(kept: dict[Path, bytes | None]) -> None:
    for path, data in kept.items():
        try:
            if data is None:
                path.unlink(missing_ok=True)
            else:
                safe_files.write(path, data)
        except OSError:
            log.warning("Couldn't put %s back", path, exc_info=True)
    kept.clear()


# ---------------- the guard ----------------

_ROOT = str(Path(__file__).resolve().parents[2])  # the project folder (the app, its tests)
_SKIP = {str(Path(__file__).resolve()), str(Path(__file__).resolve().parents[1] / "metadata" / "http.py")}


def _ours(filename: str) -> bool:
    path = str(Path(filename).resolve()) if filename and not filename.startswith("<") else ""
    return path.startswith(_ROOT) and "site-packages" not in path and path not in _SKIP


def guard(what: str) -> None:
    """Called before every online call (`http.acquire`, `http.download`). Outside a unit, or in a unit's last run
    that keeps the lock, a write open in this thread is a mistake: reported once per place."""
    if getattr(_local, "allow", False) or not writing():
        return
    frames = [f for f in traceback.extract_stack()[:-1] if _ours(f.filename)]
    place = " < ".join(f"{Path(f.filename).stem}:{f.lineno}" for f in reversed(frames[-6:]))
    if GUARD == "raise":
        raise OnlineWhileWriting(f"{what} while holding the database write lock: {place}")
    if place in guard_hits:
        return
    guard_hits.append(place)
    log.warning("Online (%s) while holding the database write lock: %s\n%s", what, place,
                "".join(traceback.format_list(frames[-8:])))


@contextmanager
def online_while_writing() -> Iterator[None]:
    """Allow online calls with a write open (a unit's last resort)."""
    before = getattr(_local, "allow", False)
    _local.allow = True
    try:
        yield
    finally:
        _local.allow = before


# ---------------- the unit ----------------

def active() -> bool:
    return _answers() is not None


def unit(fn: Callable[[Any], T], max_runs: int = MAX_RUNS, seen: dict | None = None) -> T:
    """Run fn(session) until it gets through without needing a new online answer while it holds the write lock.
    fn commits at its end; what it returns is the unit's result. Count and collect only from the result: a run can
    be thrown away. seen: answers of an earlier unit of this song, to go on with (services/collector.py); gets the new ones."""
    from sqlmodel import Session  # noqa: PLC0415
    from music_organizer.db.session import get_engine  # noqa: PLC0415
    if active():
        raise RuntimeError("replay units don't nest")
    _local.answers, _local.files = {} if seen is None else seen, {}
    try:
        for _run in range(max_runs):
            try:
                with Session(get_engine()) as s:
                    result = fn(s)
                _local.files.clear()  # committed: the files stay
                return result
            except NeedOnline as need:
                _put_back(_local.files)
                need.fetch()  # (the session is closed: no transaction is open)
            except BaseException:
                _put_back(_local.files)
                raise
        log.warning("A song still needed new online answers after %d runs: done holding the write lock", max_runs)
        with online_while_writing(), Session(get_engine()) as s:
            return fn(s)
    finally:
        _local.answers = _local.files = None
