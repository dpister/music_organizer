"""How long a job still takes, for the jobs panel ("about 14 min left"; docs/jobs.md, Time left).

At first from the seconds per song of earlier jobs of the same task (`Job.pace`) or DEFAULTS, both rather too long
than too short; after some songs from the job's own speed. Waiting for a service or for you (`paused`) doesn't count."""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import Iterator

from sqlmodel import Session, select

from music_organizer.db.models import Job

# Seconds per song (or per file, video, MB: what the job counts), by the name of the job's function. At the higher end:
# a job should rather end early than late. Measured: search, download, reset; the others follow from http.LIMITS.
DEFAULTS = {
    "job_check_db": 7.0, "job_follow_up": 2.0, "job_after_pick": 8.0, "job_download": 9.0, "job_convert": 2.5, "job_normalize": 0.6, "job_normalize_back": 0.3,
    "job_reset": 2.0, "job_reset_fields": 1.0, "job_covers": 3.0, "job_bulk_wrong": 2.0,
    "job_check_videos": 6.0, "job_find_sources": 15.0, "job_compare_sources": 20.0,
    "job_change_playlist": 2.0, "job_replace_on_youtube": 4.0, "job_local_only": 2.0, "job_undo": 3.0,
    "job_delete": 2.0, "job_delete_untracked": 2.0, "job_import_untracked": 6.0, "job_import_files": 3.0,
    "job_duplicates": 0.3, "job_sync_files": 1.0, "job_rename_all": 0.5, "job_move_library": 0.5,
    "job_artist_cleanup": 0.2, "job_import": 0.05, "job_check_untracked": 0.05, "job_download_tool": 0.3,
}
DEFAULT = 3.0
WORTH_IT = 60      # seconds: a shorter job shows no time
EARLIER_JOBS = 3   # of the same task: the slowest of them counts
ENOUGH = 5         # songs from which on a job's speed is kept for later jobs
RECENT = 30        # the job's own speed: that of its last songs
OWN_SPEED = 20     # songs after which only its own speed counts


class _Pace:
    def __init__(self, expected: float, total: int):
        self.expected, self.total, self.done = expected, total, 0
        self.recent: deque[tuple[float, int]] = deque(maxlen=RECENT)  # (seconds, songs)
        self.seconds, self.songs = 0.0, 0  # all of them
        self.mark: float | None = None  # when the song it is on began (the clock without the waits)
        self.waited = 0.0
        self.waiting_since: float | None = None
        self.shown = False

    def now(self) -> float:
        return (self.waiting_since or time.monotonic()) - self.waited

    def progress(self, done: int, total: int) -> None:
        now = self.now()
        if self.mark is None or total != self.total:  # it starts, or counts something else now
            self.recent.clear()
            self.seconds, self.songs = 0.0, 0
        elif done == self.done:  # the same song, another message
            return
        elif (songs := done - self.done) > 0:  # (less: songs are done again)
            self.recent.append((now - self.mark, songs))
            self.seconds += now - self.mark
            self.songs += songs
        self.done, self.total, self.mark = done, total, now

    def per_song(self) -> float:
        songs = sum(n for _s, n in self.recent)
        weight = max(0.0, 5 * (1 - songs / OWN_SPEED))  # the expected speed counts as 5 songs, then less and less
        return (weight * self.expected + sum(s for s, _n in self.recent)) / (weight + songs)

    def left(self) -> float | None:
        """Seconds; None: not worth showing, or not known while it waits."""
        each = self.per_song()
        self.shown = self.shown or each * self.total >= WORTH_IT
        if not self.shown or self.waiting_since is not None or self.done >= self.total:
            return None
        on_it = 0.0 if self.mark is None else min(self.now() - self.mark, each)
        return each * (self.total - self.done) - on_it


_paces: dict[int, _Pace] = {}  # queued and running jobs
_lock = threading.Lock()


def queued(s: Session, job: Job, total: int) -> None:
    """total: its songs, 0 if it counts them only later."""
    earlier = s.exec(select(Job.pace).where(Job.task == job.task, Job.pace != None)  # noqa: E711
                     .order_by(Job.id.desc()).limit(EARLIER_JOBS)).all()
    with _lock:
        _paces[job.id] = _Pace(max(earlier, default=DEFAULTS.get(job.task, DEFAULT)), total)


def progress(job_id: int, done: int, total: int) -> None:
    with _lock:
        if pace := _paces.get(job_id):
            pace.progress(done, total)


def ended(job_id: int) -> float | None:
    """Its seconds per song, for later jobs (None: too few songs)."""
    with _lock:
        pace = _paces.pop(job_id, None)
    return pace.seconds / pace.songs if pace and pace.songs >= ENOUGH else None


@contextmanager
def paused(job_id: int) -> Iterator[None]:
    """The job waits for a service or for you: that says nothing about its speed."""
    with _lock:
        pace = _paces.get(job_id)
        if pace:
            pace.waiting_since = time.monotonic()
    try:
        yield
    finally:
        with _lock:
            if pace and pace.waiting_since is not None:
                pace.waited += time.monotonic() - pace.waiting_since
                pace.waiting_since = None


def duration(seconds: float) -> str:
    """Rounded up: whole minutes, above 20 in steps of 5."""
    if seconds < 60:
        return "less than 1 min"
    minutes = math.ceil(seconds / 60)
    if minutes > 20:
        minutes = math.ceil(minutes / 5) * 5
    hours, minutes = divmod(minutes, 60)
    return "about " + " ".join([f"{hours} h"] * bool(hours) + [f"{minutes} min"] * bool(minutes))


def text(job: Job) -> str:
    """For the jobs panel; "" if there is nothing to say."""
    with _lock:
        pace = _paces.get(job.id)
        left = pace.left() if pace else None
    if left is None or job.status not in ("queued", "running"):
        return ""
    return f"takes {duration(left)}" if job.status == "queued" else f"{duration(left)} left"
