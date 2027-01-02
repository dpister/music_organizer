"""Tiny background job runner: three worker threads (lanes), progress stored in SQLite.

- The long lane runs the jobs one after another, as they come.
- The audio lane does the same for the jobs that work on audio files (AUDIO_KINDS: downloads, comparing the sound): they
  don't wait for a search, and only one of them uses the processor at a time.
- The quick lane runs the jobs of one song (a search, a download, a video check) and the export of the playlists:
  they don't wait hours behind a bulk check. Two jobs never work on the same song at once (`track_scope` waits for
  the other lanes), and moving the library or renaming every file runs alone (EXCLUSIVE).

A job can be stopped (✕ Stop in the jobs panel, or the app closing). It stops at the next `ctx.progress()` (the
start of a song) or while it waits for a service (`jobs.sleep`, used by `metadata/http.py`); the song it was on
is not committed, so it stays as it was. The worker is a daemon thread: a job never keeps the app from exiting."""
from __future__ import annotations

import logging
import queue
import sys
import threading
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import timedelta, timezone
from typing import Any, Callable

from sqlmodel import Session, select

from music_organizer.db.models import Job, utcnow
from music_organizer.db.session import get_engine
from music_organizer.services import rows, time_left

log = logging.getLogger(__name__)


class JobCancelled(BaseException):
    """The running job was asked to stop, or the app is closing. A BaseException, so the many
    `except Exception` around provider calls don't swallow it."""


class JobRefused(Exception):
    """The job can't be done now, and nothing was changed: it ends as failed, its words are the job's message."""


QUICK_KINDS = {"export", "notice", "storage"}  # jobs that are short whatever they are given
AUDIO_KINDS = {"download", "convert", "normalize", "sound", "duplicates"}  # they work on audio files
EXCLUSIVE = {"move", "rename"}  # nothing else runs meanwhile


class _Lane:
    def __init__(self, name: str):
        self.name = name
        self.queue: queue.Queue[tuple[int, str, str, Callable[..., Any], tuple]] = queue.Queue()
        self.thread: threading.Thread | None = None
        self.current: tuple[int, str] | None = None  # (job id, label) of the running job
        self.kind = ""  # of the running job
        self.todo = 0   # its jobs that haven't ended
        self.alone = False  # its next job is EXCLUSIVE and waits for the other lanes
        self.wake = threading.Event()  # set: the running job should stop now


_lanes = {name: _Lane(name) for name in ("long", "audio", "quick")}
BULK = ("long", "audio")             # the lanes whose jobs may take hours
_state = threading.Condition()       # guards everything below and the lanes
_unfinished = 0                      # submitted, not finished
_cancelled: set[int] = set()         # jobs asked to stop
_stopping = threading.Event()        # set: the app is closing, no job runs any more
_local = threading.local()           # .job_id and .lane on a worker thread while a job runs


def _lane_for(kind: str, args: tuple) -> _Lane:
    one_song = bool(args) and isinstance(args[0], list) and len(args[0]) == 1
    if kind not in EXCLUSIVE and (kind in QUICK_KINDS or one_song):
        return _lanes["quick"]
    return _lanes["audio" if kind in AUDIO_KINDS else "long"]


class JobContext:
    def __init__(self, job_id: int):
        self.job_id = job_id
        self.status = "done"  # what a job that returns ends as ("cancelled": it stopped by itself, outages.py)
        self.note = ""        # said before its message

    def progress(self, done: int, total: int, message: str = "") -> None:
        """Show progress. Raises JobCancelled when the job was asked to stop (after saving `done`: the number of
        songs finished, which the stop message shows)."""
        with Session(get_engine()) as s:
            job = s.get(Job, self.job_id)
            job.progress, job.total, job.message = done, total, message[:500]
            s.add(job)
            s.commit()
        time_left.progress(self.job_id, done, total)
        check_stop()


def submit(kind: str, label: str, fn: Callable[..., Any], *args: Any, quiet: bool = False, quick: bool = False) -> int:
    """quiet: not in the jobs panel (a check that LibSync starts on its own). A job of one song (its first argument
    a list of one id: submit_tracks) or of QUICK_KINDS goes to the quick lane; quick: this one too."""
    global _unfinished
    with Session(get_engine()) as s:
        job = Job(kind=kind, label=label, dismissed=quiet, task=getattr(fn, "task", fn.__name__))
        s.add(job)
        s.commit()
        job_id = job.id
        time_left.queued(s, job, len(args[0]) if args and isinstance(args[0], list) else 0)
    lane = _lanes["quick"] if quick else _lane_for(kind, args)
    with _state:
        _unfinished += 1
        lane.todo += 1
        if lane.thread is None:
            lane.thread = threading.Thread(target=_work, args=(lane,), name=f"job-{lane.name}", daemon=True)
            lane.thread.start()
    lane.queue.put((job_id, kind, label, fn, args))
    return job_id


# ---- stopping ----

def check_stop() -> None:
    """In a job: raise JobCancelled if it was asked to stop or the app is closing. Elsewhere: nothing."""
    job_id, dropped = current_id(), getattr(_local, "dropped", None)
    if job_id is not None and (_stopping.is_set() or job_id in _cancelled) or dropped is not None and dropped.is_set():
        raise JobCancelled


def current_id() -> int | None:
    """The job this thread runs; None: a page, or another thread."""
    return getattr(_local, "job_id", None)


def help_with(job_id: int | None, dropped: threading.Event) -> None:
    """This thread works for that job (services/beside.py): check_stop() raises here too, also once `dropped` is set."""
    _local.job_id, _local.dropped = job_id, dropped


def before_long_wait(fn: Callable[[], None] | None) -> None:
    """What this thread's job does before it waits for long (services/beside.py)."""
    _local.before_long_wait = fn


def will_wait() -> None:
    """The job is about to wait for you, a service or an hourly limit."""
    if fn := getattr(_local, "before_long_wait", None):
        fn()


def in_bulk_lane() -> bool:
    return current_id() is not None and _local.lane.name in BULK


def sleep(seconds: float) -> None:
    """time.sleep() that ends at once when the job is stopped (raises JobCancelled). Outside a job it ends (and
    raises) when the app is closing."""
    if seconds <= 0:
        return
    in_job = current_id() is not None
    if (_local.lane.wake if in_job else _stopping).wait(seconds):
        if not in_job:
            raise JobCancelled
        check_stop()


def cancel(job_id: int) -> bool:
    """✕ Stop: a running job stops at its next check, a queued one never starts. False if it already ended."""
    with Session(get_engine()) as s:
        job = s.get(Job, job_id)
        if job is None or job.status not in ("queued", "running"):
            return False
    with _state:
        _cancelled.add(job_id)
        for lane in _lanes.values():
            if lane.current and lane.current[0] == job_id:
                lane.wake.set()
                return True
    _finish(job_id, "cancelled", "Stopped before it started.", only_if="queued")
    return True


def stopping(job_id: int) -> bool:
    """Asked to stop, still running (the panel says "stopping…")."""
    return _stopping.is_set() or job_id in _cancelled


def running_label() -> str | None:
    """The label of the job running now (Quit / Restart say what they would stop); several: all of them."""
    with _state:
        labels = [lane.current[1] for lane in _lanes.values() if lane.current]
    return " and ".join(", ".join(labels).rsplit(", ", 1) if len(labels) > 2 else labels) or None


def label_of(job_id: int) -> str:
    """The label of a running job ("" if it doesn't run)."""
    with _state:
        return next((lane.current[1] for lane in _lanes.values() if lane.current and lane.current[0] == job_id), "")


def running() -> tuple[int, str] | None:
    """(id, label) of the job running now (the long lane's first, then the audio lane's)."""
    with _state:
        return next((lane.current for lane in _lanes.values() if lane.current), None)


def request_stop() -> None:
    """The app is closing: the running job stops at its next check, no other job starts. Returns at once (safe in
    a signal handler); stop_all() also waits."""
    _stopping.set()
    for lane in _lanes.values():
        lane.wake.set()


def stop_all(timeout: float = 5.0) -> bool:
    """The app is closing: stop the running job, cancel the queued ones, wait up to `timeout` seconds for the
    running one to end. True if no job runs any more."""
    request_stop()
    with Session(get_engine()) as s:
        for job in s.exec(select(Job).where(Job.status == "queued")):
            job.status, job.message, job.finished_at = "cancelled", "Stopped before it started (LibSync closed).", utcnow()
            s.add(job)
        s.commit()
    with _state:
        return _state.wait_for(lambda: all(lane.current is None for lane in _lanes.values()), timeout)


def resume() -> None:
    """Undo stop_all() (tests)."""
    _stopping.clear()
    with _state:
        for lane in _lanes.values():
            if lane.current is None:
                lane.wake.clear()


# ---- the worker ----

# Called after each job with (its id, whether the bulk lanes have nothing more to do): services/outages.py
ended: list[Callable[[int, bool], None]] = []


def _keep_awake(on: bool) -> None:
    """Windows doesn't put the computer to sleep by itself while this thread asks for it (the bulk lanes' jobs may
    run all night). The screen may turn off."""
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415
        continuous, system_required = 0x80000000, 0x1
        ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(continuous | (system_required if on else 0)))


def _work(lane: _Lane) -> None:
    global _unfinished
    _local.lane = lane
    while True:
        job_id, kind, label, fn, args = lane.queue.get()
        try:
            _run(lane, job_id, kind, label, fn, args)
        except Exception:  # noqa: BLE001 - the worker must survive (e.g. the database went away in a test)
            log.exception("Job %s could not be run", job_id)
        finally:
            with _state:
                _unfinished -= 1
                lane.todo -= 1
                _state.notify_all()


def _may_start(lane: _Lane, kind: str) -> bool:
    """(under _state) An exclusive job starts when nothing else runs; nothing starts while one runs. While one waits for a
    bulk lane, no other bulk job starts, or it might never be its turn; the quick lane goes on until the bulk lanes are idle."""
    others = [x for x in _lanes.values() if x is not lane]
    lane.alone = kind in EXCLUSIVE
    if lane.alone:
        return all(x.current is None for x in others)
    if any(x.kind in EXCLUSIVE for x in others if x.current):
        return False
    return not any(x.alone for x in others) or lane.name == "quick" and any(_lanes[name].current for name in BULK)


def _run(lane: _Lane, job_id: int, kind: str, label: str, fn: Callable[..., Any], args: tuple) -> None:
    with _state:
        _state.wait_for(lambda: _may_start(lane, kind) or _stopping.is_set() or job_id in _cancelled)
        skip = _stopping.is_set() or job_id in _cancelled
        lane.alone = False
        _state.notify_all()
        if not skip:
            lane.current, lane.kind = (job_id, label), kind
            lane.wake.clear()
    if skip:
        with _state:
            _cancelled.discard(job_id)
        getattr(fn, "release", lambda: None)()  # its songs stop showing "Checking…"
        _finish(job_id, "cancelled", "Stopped before it started.", only_if="queued")
        return
    try:
        with Session(get_engine()) as s:
            job = s.get(Job, job_id)
            job.status = "running"
            s.add(job)
            s.commit()
        status, message = "done", None
        _local.job_id = job_id
        ctx = JobContext(job_id)
        if lane.name in BULK:
            _keep_awake(True)
        try:
            result = fn(ctx, *args)
            status = ctx.status
            if isinstance(result, str):
                message = f"{ctx.note} {result}".strip()
        except JobCancelled:
            status, message = "cancelled", _stopped_message(job_id)
        except JobRefused as e:
            status, message = "failed", str(e)
        except Exception as e:  # noqa: BLE001 - shown to the user in the UI
            status = "failed"
            message = f"{type(e).__name__}: {e}"
            log.exception("Job '%s' failed", label)
        finally:
            _local.job_id = None
            if lane.name in BULK:
                _keep_awake(False)
            with _state:  # (this job is still counted)
                idle = lane.name in BULK and sum(_lanes[name].todo for name in BULK) == 1
            for tell in ended:
                tell(job_id, idle)
        if getattr(ctx, "calls", None):  # (app.for_song: the online calls of its songs)
            from music_organizer.metadata import http  # noqa: PLC0415 - (http imports jobs)
            n = ctx.songs_counted
            log.info("Job '%s': %s songs went online; calls: %s; per song: %s", label, n, http.calls_text(ctx.calls),
                     ", ".join(f"{p} {c / n:.1f}" for p, c in ctx.calls.most_common() if not p.endswith(" kept")))
        _finish(job_id, status, message)
    finally:
        with _state:
            lane.current, lane.kind = None, ""
            _cancelled.discard(job_id)
            _state.notify_all()


def _stopped_message(job_id: int) -> str:
    with Session(get_engine()) as s:
        job = s.get(Job, job_id)
        done, total = (job.progress, job.total) if job else (0, 0)
    return f"Stopped after {done} of {total}." if total else "Stopped."


def _finish(job_id: int, status: str, message: str | None, only_if: str | None = None) -> None:
    with Session(get_engine()) as s:
        job = s.get(Job, job_id)
        if job is None or (only_if and job.status != only_if):
            return
        job.status, job.pace = status, time_left.ended(job_id)
        if message is not None:
            job.message = message[:2000]
        job.finished_at = utcnow()
        s.add(job)
        s.commit()


def wait_idle(timeout: float = 60) -> None:
    """Block until every queued job has run (tests: a job must not outlive the database it was started for)."""
    with _state:
        if not _state.wait_for(lambda: _unfinished == 0, timeout):
            raise TimeoutError("jobs still running")


# ---- per-song "work in progress" (rows show "Checking…" and refresh themselves until it's done) ----
_pending: dict[int, dict[str, int]] = {}  # track_id -> {kind: number of queued jobs}
_pending_lock = threading.Lock()


def submit_tracks(kind: str, label: str, fn: Callable[..., Any], track_ids: list[int], *args: Any, quick: bool = False) -> int:
    """Like submit(), for jobs that work through songs: `fn(ctx, track_ids, *args)` should call
    track_done(kind, id) after each song. Whatever is left is cleared when the job ends (also when it is
    stopped or never starts)."""
    ids = list(track_ids)
    with _pending_lock:
        for tid in ids:
            kinds = _pending.setdefault(tid, {})
            kinds[kind] = kinds.get(kind, 0) + 1
    rows.changes.touch(ids)  # their rows show it at the next poll of the library page

    def wrapped(ctx: JobContext, *a: Any) -> Any:
        done: set[int] = set()
        ctx.done = done  # type: ignore[attr-defined]
        try:
            return fn(ctx, *a)
        finally:
            for tid in ids:
                if tid not in done:
                    track_done(kind, tid)

    def release() -> None:  # the job never ran (stopped while queued)
        for tid in ids:
            track_done(kind, tid)

    wrapped.release = release  # type: ignore[attr-defined]
    wrapped.task = getattr(fn, "__name__", "")  # type: ignore[attr-defined]
    try:
        return submit(kind, label, wrapped, ids, *args, quick=quick)
    except BaseException:
        release()  # not queued: its songs mustn't show "Checking…" forever
        raise


def track_done(kind: str, track_id: int, ctx: JobContext | None = None) -> None:
    if ctx is not None and hasattr(ctx, "done"):
        if track_id in ctx.done:
            return
        ctx.done.add(track_id)
    with _pending_lock:
        kinds = _pending.get(track_id)
        if not kinds or kind not in kinds:
            return
        kinds[kind] -= 1
        if kinds[kind] <= 0:
            del kinds[kind]
        if not kinds:
            del _pending[track_id]
    rows.changes.touch([track_id])


def pending_for(track_id: int) -> set[str]:
    with _pending_lock:
        return set(_pending.get(track_id, {}))


# How long a finished job stays in the jobs panel (unless you dismiss it): long enough to read what happened.
SHOWN_AFTER_DONE = timedelta(minutes=2)
SHOWN_AFTER_PROBLEM = timedelta(minutes=10)  # failed or stopped: you may want to read why


def _finished_at(job: Job):
    fin = job.finished_at or job.created_at
    return fin.replace(tzinfo=timezone.utc) if fin.tzinfo is None else fin  # SQLite keeps no time zone


def recent_jobs(session: Session, limit: int = 6, also: Iterable[int] = ()) -> list[Job]:
    """The jobs panel: what is queued or running, and what finished a short while ago (not dismissed). also: jobs shown
    although they are quiet (they hold up the others)."""
    now = utcnow()
    shown = []
    for job in session.exec(select(Job).where((Job.dismissed == False) | Job.id.in_(list(also))).order_by(Job.id.desc()).limit(60)):  # noqa: E712
        if job.status in ("queued", "running"):
            shown.append(job)
            continue
        keep = SHOWN_AFTER_DONE if job.status == "done" else SHOWN_AFTER_PROBLEM
        if now - _finished_at(job) <= keep:
            shown.append(job)
    return shown[:limit]


def dismiss(session: Session, job_id: int | None = None) -> None:
    """✕ on a finished job (or "Clear": every finished job): it leaves the jobs panel."""
    query = select(Job).where(Job.status.not_in(["queued", "running"]), Job.dismissed == False)  # noqa: E712
    if job_id is not None:
        query = query.where(Job.id == job_id)
    for job in session.exec(query):
        job.dismissed = True
        session.add(job)
    session.commit()


def mark_interrupted_jobs() -> set[str]:
    """Jobs left 'running' from a previous app run are dead. Returns their kinds."""
    kinds = set()
    with Session(get_engine()) as s:
        for job in s.exec(select(Job).where(Job.status.in_(["queued", "running"]))):
            job.status, job.message, job.finished_at = "failed", "Interrupted (app restarted)", utcnow()
            kinds.add(job.kind)
            s.add(job)
        s.commit()
    return kinds


def finish_job(job_id: int, message: str) -> bool:
    """End a job that was still running when the database was copied (🚚 Move library): it finished after all."""
    with Session(get_engine()) as s:
        job = s.get(Job, job_id)
        if job is None:
            return False
        job.status, job.message, job.progress = "done", message, job.total
        job.finished_at = utcnow()
        s.add(job)
        s.commit()
    return True


_songs_at_work: dict[int, threading.Thread] = {}  # (under _state) song -> the worker working on it


@contextmanager
def track_scope(kind: str, track_id: int, ctx: JobContext | None, before_wait: Callable[[], None] | None = None):
    """Wrap the work for one song: it stops showing as 'in progress' as soon as it's done. While another lane
    works on the same song, this one waits for it (a stop ends the wait). before_wait: for a job that holds other songs
    meanwhile: gives them back first, or two jobs could wait for each other."""
    me = threading.current_thread()
    while True:
        with _state:
            if _songs_at_work.get(track_id, me) is me:
                mine = track_id not in _songs_at_work
                _songs_at_work[track_id] = me
                break
            if before_wait is None:
                _state.wait(0.5)
        if before_wait is not None:
            before_wait()
            before_wait = None
        check_stop()
    try:
        yield
    finally:
        if mine:
            with _state:
                _songs_at_work.pop(track_id, None)
                _state.notify_all()
        track_done(kind, track_id, ctx)
