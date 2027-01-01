"""Work beside a job: one program per song (ffmpeg, fpcalc) runs in a pool while the job goes on with the next song
(docs/jobs.md, Work beside the job).

    with beside.Work(ctx, work, finish, drop) as at_work:
        for done, key in ...:
            at_work.at(done, total, "what the panel says")
            with at_work.opening("download", key) as song:
                song.give(prepare(key))     # without it the song ends here

- prepare: the job's thread. Database, online calls; puts the input into a folder of this computer.
- work(prepared): the pool. One program (`procs.run_stoppable`) on files outside of the library. No database, no online call, no ctx.
- finish(key, prepared, outcome): the job's thread. outcome() is what work returned, or raises what it raised. The library, the History.
  A song's failure is caught there: the others go on.
- drop(prepared): the song is over, whatever happened (or the job was stopped): its files are deleted.

A song is the job's own (`jobs.track_scope`) from prepare to finish. Before the job waits for long (a song of another lane,
the outage window, the hourly limit) the open songs are finished, so nobody waits for them."""
from __future__ import annotations

import os
import threading
from collections.abc import Callable, Hashable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from typing import Any

from music_organizer.services import jobs

AT_ONCE = 2  # programs at the same time
AHEAD = 3    # songs prepared and not finished


class Opening:
    """The song being prepared."""
    prepared: Any = None
    given = False

    def give(self, prepared: Any) -> None:
        self.prepared, self.given = prepared, True


class _Song:
    def __init__(self, scope: Any, prepared: Any, future: Future):
        self.scope, self.prepared, self.future = scope, prepared, future


class Work:
    def __init__(self, ctx: Any, work: Callable[[Any], Any], finish: Callable[[Any, Any, Callable[[], Any]], None],
                 drop: Callable[[Any], None] = lambda _prepared: None, at_once: int = AT_ONCE, ahead: int = AHEAD):
        self.ctx, self.work, self.finish, self.drop, self.ahead = ctx, work, finish, drop, ahead
        self.open: dict[Hashable, _Song] = {}
        self._reached = self._total = 0
        self._text = ""
        self._dropped = threading.Event()  # the programs still running end
        self._pool = ThreadPoolExecutor(min(at_once, max(1, (os.cpu_count() or 2) // 2)), thread_name_prefix="beside",
                                        initializer=jobs.help_with, initargs=(jobs.current_id(), self._dropped))

    def __enter__(self) -> Work:
        jobs.before_long_wait(self.finish_all)
        return self

    def __exit__(self, kind: Any, _e: Any, _tb: Any) -> None:
        try:
            if kind is None:
                self.finish_all()
        finally:
            jobs.before_long_wait(None)
            self._dropped.set()
            self._pool.shutdown(wait=True, cancel_futures=True)
            for key in list(self.open):  # (stopped) they stay as they were
                self._close(key)

    def at(self, done: int, total: int, text: str) -> None:
        """done: songs the job is through with, or has open. What is shown counts finished songs."""
        self._reached, self._total, self._text = done, total, text
        self._show()

    def _show(self) -> None:
        if self.ctx is not None:  # (None: not in a job)
            self.ctx.progress(max(0, self._reached - len(self.open)), self._total, self._text)

    @contextmanager
    def opening(self, kind: str, key: int) -> Iterator[Opening]:
        if key in self.open:  # (it comes again)
            self.finish_all()
        # Another lane may hold the song and wait for one of these: finished before this one is waited for
        scope = jobs.track_scope(kind, key, self.ctx, before_wait=self.finish_all)
        scope.__enter__()
        song = Opening()
        try:
            yield song
            if song.given:
                self.open[key] = _Song(scope, song.prepared, self._pool.submit(self.work, song.prepared))
        finally:
            if key not in self.open:
                if song.given:
                    self.drop(song.prepared)
                scope.__exit__(None, None, None)
        self._reached += 1
        self._finish_ready()
        while len(self.open) >= self.ahead:
            wait([s.future for s in self.open.values()], return_when=FIRST_COMPLETED)
            self._finish_ready()

    def finish_all(self) -> None:
        while self.open:
            self._finish(next(iter(self.open)))

    def _finish_ready(self) -> None:
        for key in [k for k, s in self.open.items() if s.future.done()]:
            self._finish(key)

    def _finish(self, key: Hashable) -> None:
        song = self.open[key]
        wait([song.future])
        try:
            self.finish(key, song.prepared, song.future.result)
        finally:
            self._close(key)
        self._show()

    def _close(self, key: Hashable) -> None:
        song = self.open.pop(key)
        try:
            self.drop(song.prepared)
        finally:
            song.scope.__exit__(None, None, None)
