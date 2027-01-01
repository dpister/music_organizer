"""The requests a database didn't answer, asked again in the background until it does (docs/collector.md).

    with collector.collecting(job_id, song):    # services/outages.songs, for the jobs that search
        ...the search of one song...            # a request without an answer raises http.Waiting, the search goes on

- One list per service, for the whole app, and one thread that asks it. The threads don't wait for each other. None opens
  a database session or works on a song.
- `finish` at the end of a search: something is missing, so the run is thrown away (SongWaits) and the song is searched again when
  its requests are answered. What was answered is kept (metadata/answers.py), so that is quick.
- Who waits is a pair: (job id, song), or (FOLLOW, song) after the job has ended (services/follow_up.py).
- Only in memory: gone when LibSync is closed.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Hashable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from music_organizer.metadata import answers, http
from music_organizer.services import connection, jobs

log = logging.getLogger("libsync")

Waiter = tuple[Hashable, Hashable]
FOLLOW = "follow-up"

TRY = 8                            # seconds a search waits for an answer, once
TIMEOUT = 15                       # the collector's (http.TIMEOUTS: VocaDB longer)
REFUSED_PAUSE = 2.0                # after "too many requests" / "overloaded", if it doesn't say how long
REFUSED_LONGER = 10                # refused that often in a row: twice as long, and again after as many more
REFUSED_AT_MOST = 30.0
PAUSES = (5.0, 10.0, 20.0, 40.0, 60.0)  # after the 1st, 2nd, ... failure in a row
BAD_REQUEST = 20                   # a request is given up after failing that often while others were answered in between (refusals don't count)
GIVE_UP = 3600                     # seconds of asking without any answer: the whole list is given up
TICK = 0.5


class SongWaits(BaseException):
    """The run of this song is thrown away: it is searched again when its requests are answered. A BaseException: the
    `except Exception` around a song must not take it for an error."""


@dataclass
class _Entry:
    request: http.Request
    waiters: set[Waiter]
    failed: int = 0   # while other requests were answered in between
    seen: int = 0     # _List.answers then


@dataclass
class _List:
    """One service's requests."""
    provider: str
    entries: dict[tuple, _Entry] = field(default_factory=dict)  # by http.Request.key, in the order asked
    answers: int = 0
    failures: int = 0    # in a row
    why: str = ""
    at: float = 0.0      # (monotonic) not asked before that
    silent: float = 0.0  # seconds spent asking without an answer (not: offline, or while the computer slept)


@dataclass
class _End:
    """How a request ended: its answer, or the error to raise. Remembered while a song waits that asks it again."""
    result: bytes | Exception
    waiters: set[Waiter]


class Song:
    """One run of a song's search."""

    def __init__(self, waiter: Waiter, final: bool):
        self.waiter, self.final = waiter, final
        self.missed = False   # a request without an answer is on a list
        self.put_off = False  # the run was thrown away


_lock = threading.RLock()
_lists: dict[str, _List] = {}
_ends: dict[tuple, _End] = {}
_gained: set[Waiter] = set()         # got at least one of the answers they wait for
_lacks: set[Waiter] = set()          # saved, or thrown away, without an answer
_seen: dict[Waiter, dict] = {}       # what a song's earlier runs were answered (replay.unit): covers, videos, its fingerprint


# ---------------- a search ----------------

@contextmanager
def collecting(job_id: Hashable, song: Hashable, final: bool = False) -> Iterator[Song]:
    """In this thread meanwhile, a request a database doesn't answer goes on its list. final: the song is saved all the same."""
    run = Song((job_id, song), final)
    http.collecting.ask = lambda request: _ask(run, request)
    http.collecting.song = run
    try:
        yield run
    finally:
        if getattr(http.collecting, "song", None) is run:  # (a generator can be closed later)
            _stop_collecting()
        if not run.put_off and not run.missed:
            leave(run.waiter)


def _stop_collecting() -> None:
    http.collecting.ask = http.collecting.song = None


def _ask(run: Song, request: http.Request) -> bytes:
    """For http.get_bytes: the answer, or Waiting: the request is on the service's list."""
    with _lock:
        end = _ends.get(request.key)
        if end is not None:
            end.waiters.add(run.waiter)
            if isinstance(end.result, Exception):
                raise end.result
            return end.result
        if request.song_search and http.song_search_off():
            raise http.SongSearchOff(request.provider)
        todo = _lists.get(request.provider)
        if todo is not None and (todo.failures or request.key in todo.entries):
            raise _add(todo, run, request)
    try:
        body = http.try_once(request, TRY)
    except (http.LimitReached, http.SongSearchOff):
        raise
    except Exception as e:
        if not _no_answer(request.provider, e):
            http.note_status(request.provider, True)
            raise
        why = http.error_words(request.provider, e)
        http.note_status(request.provider, False, why)
        with _lock:
            todo = _lists.get(request.provider)
            if todo is None:
                todo = _lists[request.provider] = _List(request.provider)
                threading.Thread(target=_work, args=(todo,), name=f"collector-{request.provider}", daemon=True).start()
            _failed(todo, e, why)
            waits = _add(todo, run, request)
        raise waits from None
    http.note_status(request.provider, True)
    return body


def _add(todo: _List, run: Song, request: http.Request) -> http.Waiting:
    todo.entries.setdefault(request.key, _Entry(request, set(), seen=todo.answers)).waiters.add(run.waiter)
    run.missed = True
    return http.Waiting(todo.why or "no answer")


def _no_answer(provider: str, e: Exception) -> bool:
    """Worth asking again (also iTunes' 403: asked too often)."""
    return http.is_outage(e) or provider == "itunes" and getattr(e, "code", 0) == 403


def finish(incomplete: bool) -> None:
    """At the end of a song's search, before anything is saved. Something is missing: raises SongWaits. What it missed made
    no difference (another service had the answer): it doesn't wait for it."""
    run = getattr(http.collecting, "song", None)
    if run is None or not run.missed:
        return
    if not incomplete:
        run.missed = False
        return
    with _lock:
        _lacks.add(run.waiter)
    if not run.final:
        run.put_off = True
        raise SongWaits


def seen() -> dict | None:
    """What this song's earlier runs were answered, for replay.unit (errors not: those are asked again)."""
    run = getattr(http.collecting, "song", None)
    if run is None:
        return None
    with _lock:
        kept = _seen[run.waiter] = {k: v for k, v in _seen.get(run.waiter, {}).items() if v[0]}
        return kept


# ---------------- who waits ----------------

def waits(waiter: Waiter) -> bool:
    """One of its requests isn't answered yet."""
    with _lock:
        return any(waiter in e.waiters for todo in _lists.values() for e in todo.entries.values())


def lacks(waiter: Waiter) -> bool:
    """Its last search missed an answer."""
    return waiter in _lacks


def gained(waiter: Waiter) -> bool:
    return waiter in _gained


def leave(waiter: Waiter) -> None:
    """It doesn't wait any more. Requests nobody waits for are dropped."""
    with _lock:
        for todo in _lists.values():
            for key, entry in list(todo.entries.items()):
                entry.waiters.discard(waiter)
                if not entry.waiters:
                    del todo.entries[key]
        for key, end in list(_ends.items()):
            end.waiters.discard(waiter)
            if not end.waiters:
                del _ends[key]
        _gained.discard(waiter)
        _lacks.discard(waiter)
        _seen.pop(waiter, None)


def hand_over(old: Waiter, new: Waiter) -> None:
    """`new` waits in the place of `old` (the job ends, its song follows)."""
    with _lock:
        for waiters in (*(e.waiters for todo in _lists.values() for e in todo.entries.values()),
                        *(end.waiters for end in _ends.values()), _gained, _lacks):
            if old in waiters:
                waiters.discard(old)
                waiters.add(new)
        _seen.pop(old, None)


def clear() -> None:
    with _lock:
        _lists.clear()
        _ends.clear()
        _gained.clear()
        _lacks.clear()
        _seen.clear()


def _job_ended(job_id: int, _idle: bool) -> None:
    _stop_collecting()
    with _lock:
        everyone = {w for todo in _lists.values() for e in todo.entries.values() for w in e.waiters} \
            | {w for end in _ends.values() for w in end.waiters} | _gained | _lacks | _seen.keys()
    for waiter in everyone:
        if waiter[0] == job_id:
            leave(waiter)


jobs.ended.append(_job_ended)


# ---------------- what you see ----------------

def services(job_id: Hashable) -> dict[str, int]:
    """{service: how many songs of this job (or FOLLOW) wait for it}"""
    with _lock:
        return dict(Counter(todo.provider for todo in _lists.values()
                            for _song in {w for e in todo.entries.values() for w in e.waiters if w[0] == job_id}))


def flaky(provider: str) -> int:
    """How many requests it still has to answer, if its last one failed; else 0."""
    with _lock:
        todo = _lists.get(provider)
        return len(todo.entries) if todo is not None and todo.failures else 0


# ---------------- asking ----------------

def _work(todo: _List) -> None:
    """The thread of one service: until its list is empty."""
    try:
        while True:
            with _lock:
                if _lists.get(todo.provider) is not todo:  # (clear)
                    return
                if not todo.entries:
                    del _lists[todo.provider]
                    return
                left = todo.at - time.monotonic()
                key, entry = next(iter(todo.entries.items()))
            if left > 0:
                jobs.sleep(min(left, TICK))
            elif connection.banner():  # no internet connection: nothing is asked (the banner tests when it is back)
                jobs.sleep(TICK)
            else:
                _ask_again(todo, key, entry)
    except jobs.JobCancelled:  # the app is closing
        with _lock:
            if _lists.get(todo.provider) is todo:
                del _lists[todo.provider]
    except Exception:  # noqa: BLE001 - nobody is there to see it: its songs stay Incomplete
        log.exception("The requests to %s could not be asked again", todo.provider)
        with _lock:
            if _lists.get(todo.provider) is todo:
                _give_up(todo, "could not be asked again")
                del _lists[todo.provider]


def _ask_again(todo: _List, key: tuple, entry: _Entry) -> None:
    provider, began = todo.provider, time.monotonic()
    try:
        if entry.request.song_search and http.song_search_off():
            raise http.SongSearchOff(provider)
        body = http.try_once(entry.request, http.TIMEOUTS.get(provider, TIMEOUT))
    except http.SongSearchOff as e:  # ranked began: its songs follow when it is over
        with _lock:
            for k, other in list(todo.entries.items()):
                if other.request.song_search:
                    _end(todo, k, e)
    except http.LimitReached as e:
        with _lock:
            for k in list(todo.entries):
                _end(todo, k, e)
    except Exception as e:  # noqa: BLE001 - asked again after a pause
        if not _no_answer(provider, e):  # (404: an answer)
            _answered(todo, key, e)
            return
        why = http.error_words(provider, e)
        http.note_status(provider, False, why, quiet=True)
        with _lock:
            _failed(todo, e, why)
            todo.silent += min(todo.at - began, 180.0)
            if todo.silent >= GIVE_UP:
                _give_up(todo, why)
                return
            if (now := todo.entries.pop(key, None)) is None:  # (nobody waits for it any more)
                return
            if todo.answers != now.seen and getattr(e, "code", 0) not in (429, 503):  # (a refusal says nothing about the request)
                now.failed, now.seen = now.failed + 1, todo.answers
            todo.entries[key] = now  # the others first
            if now.failed >= BAD_REQUEST:
                log.info("%s: a request is given up after %s tries (%s): %s", provider, now.failed, why, now.request.url)
                _end(todo, key, http.Waiting(why))
    else:
        answers.keep(provider, key, body)
        _answered(todo, key, body)


def _failed(todo: _List, e: Exception, why: str) -> None:
    """(_lock held)"""
    todo.failures += 1
    todo.why = why
    refused = min(REFUSED_AT_MOST, REFUSED_PAUSE * 2 ** min(todo.failures // REFUSED_LONGER, 10))
    pause = http.retry_after(e, refused) if getattr(e, "code", 0) in (429, 503) \
        else PAUSES[min(todo.failures, len(PAUSES)) - 1]
    todo.at = time.monotonic() + pause


def _answered(todo: _List, key: tuple, result: bytes | Exception) -> None:
    http.note_status(todo.provider, True)
    with _lock:
        if todo.failures:
            log.info("%s answered after %s failures, %s requests left", todo.provider, todo.failures, max(0, len(todo.entries) - 1))
        todo.answers += 1
        todo.failures, todo.silent, todo.why, todo.at = 0, 0.0, "", 0.0
        if key in todo.entries:
            _gained.update(todo.entries[key].waiters)
            _end(todo, key, result)


def _end(todo: _List, key: tuple, result: bytes | Exception) -> None:
    """(_lock held)"""
    _ends[key] = _End(result, set(todo.entries.pop(key).waiters))


def _give_up(todo: _List, why: str) -> None:
    """(_lock held)"""
    log.info("%s: %s requests are given up (%s)", todo.provider, len(todo.entries), why)
    for key in list(todo.entries):
        _end(todo, key, http.Waiting(why))
