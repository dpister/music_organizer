"""Songs a job left open that are done by themselves later, as a small job of their own (docs/outages.md, "Follow-up").

    follow_up.add({track_id: Open(entry)}, until, job_id)   # the job ends; nothing waits for these songs

They wait for AnisongDB's song search (http.SongSearchOff), whose end is known, or for answers a database still owes them
(services/collector.py), or for both. Then `start` (set by app.py) gets them. Only in memory: after a restart they stay
Incomplete.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from music_organizer.metadata import http
from music_organizer.services import collector, jobs
from music_organizer.services.search_log import service_name

log = logging.getLogger("libsync")

TICK = 5.0       # seconds between two looks (not one long wait: the computer may sleep)
GATHER = 60.0    # songs that are ready wait that long for the others: one job, not one each
MOST_TRIES = 3   # a song the song search is off for that often stays Incomplete
MOST_ROUNDS = 20  # one that waits for answers: each round brings at least one


@dataclass
class Open:
    """A song left open."""
    entry: int | None = None  # its History entry: the follow-up goes on with it
    tries: int = 0            # follow-ups it had
    song_search: bool = True  # it waits for AnisongDB's song search (also for answers: collector.waits)


_lock = threading.Lock()
_songs: dict[int, Open] = {}
_at = 0.0  # (time.time()) when the song search is back
_thread: threading.Thread | None = None

start: Callable[[dict[int, Open]], None] = lambda songs: None


def may_follow(o: Open) -> bool:
    return o.tries < (MOST_TRIES if o.song_search else MOST_ROUNDS)


def add(songs: dict[int, Open], at: float, job_id: int | None = None) -> int:
    """These songs are done later: after `at` (Open.song_search), and when their requests of job `job_id` are answered.
    Returns how many of them will be."""
    global _at, _thread
    songs = {tid: o for tid, o in songs.items() if may_follow(o)}
    if not songs:
        return 0
    with _lock:
        for tid in songs:
            collector.hand_over((job_id, tid), (collector.FOLLOW, tid))
        _songs.update(songs)
        if any(o.song_search for o in songs.values()):
            _at = max(at, _at)
        if _thread is None:
            _thread = threading.Thread(target=_wait, name="follow-up", daemon=True)
            _thread.start()
    return len(songs)


def finished(track_ids: list[int]) -> None:
    """A follow-up of these songs has ended: what was remembered for them goes, unless they follow again."""
    with _lock:
        for tid in track_ids:
            if tid not in _songs:
                collector.leave((collector.FOLLOW, tid))


def drop() -> None:
    """They aren't done any more (jobs panel): they stay Incomplete."""
    global _at
    with _lock:
        _forget()
        _at = 0.0


def _forget() -> None:
    """(_lock held)"""
    for tid in _songs:
        collector.leave((collector.FOLLOW, tid))
    _songs.clear()


def waiting() -> dict | None:
    """For the jobs panel: how many songs, when they start ("at 04:24", "when VocaDB answers") and what holds them up."""
    with _lock:
        if not _songs:
            return None
        off = sum(o.song_search for o in _songs.values())
        names = services()
        when = "" if off and names else f"at {clock(_at)}" if off else names or "in a moment"
        return {"songs": len(_songs), "when": when, "off": off, "at": clock(_at) if off else "", "services": names}


def services() -> str:
    """"when VocaDB answers": whose answers the songs wait for; "": none."""
    names = [service_name(s) for s in collector.services(collector.FOLLOW)]
    return f"when {' and '.join(', '.join(names).rsplit(', ', 1))} answer{'s' if len(names) == 1 else ''}" if names else ""


def clock(at: float) -> str:
    return f"{datetime.fromtimestamp(at):%H:%M}"


def _ready(now: float) -> dict[int, Open]:
    """(_lock held) Those that needn't wait any more. One that got none of its answers (given up) is dropped."""
    ready = {}
    for tid, o in list(_songs.items()):
        who = (collector.FOLLOW, tid)
        if o.song_search and _at > now or collector.waits(who):
            continue
        if o.song_search or collector.gained(who) or not collector.lacks(who):
            ready[tid] = o
        else:
            del _songs[tid]
            collector.leave(who)
    return ready


def _wait() -> None:
    global _at, _thread
    since = None  # when the first one was ready
    while True:
        with _lock:
            if http.song_search_off():  # (refused again meanwhile: later than thought)
                _at = max(_at, http.song_search_until())
            now = time.time()
            ready = _ready(now)
            since = (since or now) if ready else None
            songs = {}
            if ready and (len(ready) == len(_songs) or now - since >= GATHER):
                songs, since = ready, None
                for tid in songs:
                    del _songs[tid]
            over = not _songs
            if over:
                _at, _thread = 0.0, None
        if songs:
            try:
                start(songs)
            except Exception:  # noqa: BLE001 - nobody is there to see it: the songs stay Incomplete
                log.exception("The follow-up of %s songs could not be started", len(songs))
        if over:
            return
        try:
            jobs.sleep(TICK)
        except jobs.JobCancelled:  # the app is closing
            with _lock:
                _forget()
                _at, _thread = 0.0, None
            return
