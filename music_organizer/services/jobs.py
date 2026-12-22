"""Tiny background job runner: one worker thread, progress stored in SQLite.

A job can be stopped (✕ Stop in the jobs panel, or the app closing). It stops at the next `ctx.progress()` (the
start of a song) or while it waits for a service (`jobs.sleep`, used by `metadata/http.py`); the song it was on
is not committed, so it stays as it was. The worker is a daemon thread: a job never keeps the app from exiting."""
from __future__ import annotations

import logging
import queue
import threading
from contextlib import contextmanager
from datetime import timedelta, timezone
from typing import Any, Callable

from sqlmodel import Session, select

from music_organizer.db.models import Job, utcnow
from music_organizer.db.session import get_engine
from music_organizer.services import rows

log = logging.getLogger(__name__)


class JobCancelled(BaseException):
    """The running job was asked to stop, or the app is closing. A BaseException, so the many
    `except Exception` around provider calls don't swallow it."""


_queue: queue.Queue[tuple[int, str, Callable[..., Any], tuple]] = queue.Queue()
_worker: threading.Thread | None = None
_state = threading.Condition()       # guards everything below
_unfinished = 0                      # submitted, not finished
_current: tuple[int, str] | None = None  # (job id, label) of the running job
_cancelled: set[int] = set()         # jobs asked to stop
_wake = threading.Event()            # set: the running job should stop now
_stopping = threading.Event()        # set: the app is closing, no job runs any more
_local = threading.local()           # .job_id on the worker thread while a job runs


class JobContext:
    def __init__(self, job_id: int):
        self.job_id = job_id

    def progress(self, done: int, total: int, message: str = "") -> None:
        """Show progress. Raises JobCancelled when the job was asked to stop (after saving `done`: the number of
        songs finished, which the stop message shows)."""
        with Session(get_engine()) as s:
            job = s.get(Job, self.job_id)
            job.progress, job.total, job.message = done, total, message[:500]
            s.add(job)
            s.commit()
        check_stop()


def submit(kind: str, label: str, fn: Callable[..., Any], *args: Any, quiet: bool = False) -> int:
    """quiet: not in the jobs panel (a check that LibSync starts on its own)."""
    global _unfinished, _worker
    with Session(get_engine()) as s:
        job = Job(kind=kind, label=label, dismissed=quiet)
        s.add(job)
        s.commit()
        job_id = job.id
    with _state:
        _unfinished += 1
        if _worker is None:
            _worker = threading.Thread(target=_work, name="job", daemon=True)
            _worker.start()
    _queue.put((job_id, label, fn, args))
    return job_id


# ---- stopping ----

def check_stop() -> None:
    """In a job: raise JobCancelled if it was asked to stop or the app is closing. Elsewhere: nothing."""
    job_id = getattr(_local, "job_id", None)
    if job_id is not None and (_stopping.is_set() or job_id in _cancelled):
        raise JobCancelled


def sleep(seconds: float) -> None:
    """time.sleep() that ends at once when the job is stopped (raises JobCancelled). Outside a job it ends (and
    raises) when the app is closing."""
    if seconds <= 0:
        return
    in_job = getattr(_local, "job_id", None) is not None
    if (_wake if in_job else _stopping).wait(seconds):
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
        if _current and _current[0] == job_id:
            _wake.set()
            return True
    _finish(job_id, "cancelled", "Stopped before it started.", only_if="queued")
    return True


def stopping(job_id: int) -> bool:
    """Asked to stop, still running (the panel says "stopping…")."""
    return _stopping.is_set() or job_id in _cancelled


def running_label() -> str | None:
    """The label of the job running now (Quit / Restart say what they would stop)."""
    with _state:
        return _current[1] if _current else None


def running() -> tuple[int, str] | None:
    """(id, label) of the job running now."""
    with _state:
        return _current


def request_stop() -> None:
    """The app is closing: the running job stops at its next check, no other job starts. Returns at once (safe in
    a signal handler); stop_all() also waits."""
    _stopping.set()
    _wake.set()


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
        return _state.wait_for(lambda: _current is None, timeout)


def resume() -> None:
    """Undo stop_all() (tests)."""
    _stopping.clear()
    with _state:
        if _current is None:
            _wake.clear()


# ---- the worker ----

def _work() -> None:
    global _unfinished
    while True:
        job_id, label, fn, args = _queue.get()
        try:
            _run(job_id, label, fn, args)
        except Exception:  # noqa: BLE001 - the worker must survive (e.g. the database went away in a test)
            log.exception("Job %s could not be run", job_id)
        finally:
            with _state:
                _unfinished -= 1
                _state.notify_all()


def _run(job_id: int, label: str, fn: Callable[..., Any], args: tuple) -> None:
    global _current
    with _state:
        skip = _stopping.is_set() or job_id in _cancelled
        if not skip:
            _current = (job_id, label)
            _wake.clear()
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
        try:
            result = fn(JobContext(job_id), *args)
            if isinstance(result, str):
                message = result
        except JobCancelled:
            status, message = "cancelled", _stopped_message(job_id)
        except Exception as e:  # noqa: BLE001 - shown to the user in the UI
            status = "failed"
            message = f"{type(e).__name__}: {e}"
            log.exception("Job '%s' failed", label)
        finally:
            _local.job_id = None
        _finish(job_id, status, message)
    finally:
        with _state:
            _current = None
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
        job.status = status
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


def submit_tracks(kind: str, label: str, fn: Callable[..., Any], track_ids: list[int], *args: Any) -> int:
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
    try:
        return submit(kind, label, wrapped, ids, *args)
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


def recent_jobs(session: Session, limit: int = 6) -> list[Job]:
    """The jobs panel: what is queued or running, and what finished a short while ago (not dismissed)."""
    now = utcnow()
    shown = []
    for job in session.exec(select(Job).where(Job.dismissed == False).order_by(Job.id.desc()).limit(60)):  # noqa: E712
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


def mark_interrupted_jobs() -> None:
    """Jobs left 'running' from a previous app run are dead."""
    with Session(get_engine()) as s:
        for job in s.exec(select(Job).where(Job.status.in_(["queued", "running"]))):
            job.status, job.message, job.finished_at = "failed", "Interrupted (app restarted)", utcnow()
            s.add(job)
        s.commit()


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


@contextmanager
def track_scope(kind: str, track_id: int, ctx: JobContext):
    """Wrap the work for one song: it stops showing as 'in progress' as soon as it's done."""
    try:
        yield
    finally:
        track_done(kind, track_id, ctx)
