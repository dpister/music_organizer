"""Songs a job left open that are done by themselves later, as a small job of their own (docs/outages.md, "Follow-up").

    follow_up.add({track_id: Open(entry)}, until)   # the job ends; nothing waits for these songs

When the time has come, `start` (set by app.py) gets the songs. Only in memory: after a restart they stay Incomplete.
Today for AnisongDB's song search (http.SongSearchOff), whose end is known.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from music_organizer.metadata import http
from music_organizer.services import jobs

log = logging.getLogger("libsync")

TICK = 5.0      # seconds between two looks at the clock (not one long wait: the computer may sleep)
MOST_TRIES = 3  # a song that comes back open that often stays Incomplete


@dataclass
class Open:
    """A song left open."""
    entry: int | None = None  # its History entry: the follow-up goes on with it
    tries: int = 0            # follow-ups it had


_lock = threading.Lock()
_songs: dict[int, Open] = {}
_at = 0.0  # (time.time()) when they start
_thread: threading.Thread | None = None

start: Callable[[dict[int, Open]], None] = lambda songs: None


def add(songs: dict[int, Open], at: float) -> int:
    """These songs are done after `at`, with those that wait already. Returns how many of them will be."""
    global _at, _thread
    songs = {tid: o for tid, o in songs.items() if o.tries < MOST_TRIES}
    if not songs:
        return 0
    with _lock:
        _songs.update(songs)
        _at = max(at, _at)
        if _thread is None:
            _thread = threading.Thread(target=_wait, name="follow-up", daemon=True)
            _thread.start()
    return len(songs)


def drop() -> None:
    """They aren't done any more (jobs panel): they stay Incomplete."""
    global _at
    with _lock:
        _songs.clear()
        _at = 0.0


def waiting() -> dict | None:
    """For the jobs panel: how many songs, and when they start ("04:24")."""
    with _lock:
        return {"songs": len(_songs), "at": clock(_at)} if _songs else None


def clock(at: float) -> str:
    return f"{datetime.fromtimestamp(at):%H:%M}"


def _wait() -> None:
    global _at, _thread
    while True:
        with _lock:
            if http.song_search_off():  # (refused again meanwhile: later than thought)
                _at = max(_at, http.song_search_until())
            left = _at - time.time()
            if not _songs or left <= 0:
                songs = dict(_songs)
                _songs.clear()
                _at, _thread = 0.0, None
                break
        try:
            jobs.sleep(min(TICK, left))
        except jobs.JobCancelled:  # the app is closing
            with _lock:
                _songs.clear()
                _at, _thread = 0.0, None
            return
    if songs:
        try:
            start(songs)
        except Exception:  # noqa: BLE001 - nobody is there to see it: the songs stay Incomplete
            log.exception("The follow-up of %s songs could not be started", len(songs))
