"""Tiny background job runner: one worker thread, progress stored in SQLite."""
from __future__ import annotations

import threading
from contextlib import contextmanager
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from sqlmodel import Session, select

from music_organizer.db.models import Job, utcnow
from music_organizer.db.session import get_engine

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="job")


class JobContext:
    def __init__(self, job_id: int):
        self.job_id = job_id

    def progress(self, done: int, total: int, message: str = "") -> None:
        with Session(get_engine()) as s:
            job = s.get(Job, self.job_id)
            job.progress, job.total, job.message = done, total, message[:500]
            s.add(job)
            s.commit()


def submit(kind: str, label: str, fn: Callable[..., Any], *args: Any) -> int:
    with Session(get_engine()) as s:
        job = Job(kind=kind, label=label)
        s.add(job)
        s.commit()
        job_id = job.id
    _executor.submit(_run, job_id, fn, args)
    return job_id


# ---- per-song "work in progress" (rows show "Checking…" and refresh themselves until it's done) ----
_pending: dict[int, dict[str, int]] = {}  # track_id -> {kind: number of queued jobs}
_pending_lock = threading.Lock()


def submit_tracks(kind: str, label: str, fn: Callable[..., Any], track_ids: list[int], *args: Any) -> int:
    """Like submit(), for jobs that work through songs: `fn(ctx, track_ids, *args)` should call
    track_done(kind, id) after each song. Whatever is left is cleared when the job ends."""
    ids = list(track_ids)
    with _pending_lock:
        for tid in ids:
            kinds = _pending.setdefault(tid, {})
            kinds[kind] = kinds.get(kind, 0) + 1

    def wrapped(ctx: JobContext, *a: Any) -> Any:
        done: set[int] = set()
        ctx.done = done  # type: ignore[attr-defined]
        try:
            return fn(ctx, *a)
        finally:
            for tid in ids:
                if tid not in done:
                    track_done(kind, tid)

    return submit(kind, label, wrapped, ids, *args)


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


def pending_for(track_id: int) -> set[str]:
    with _pending_lock:
        return set(_pending.get(track_id, {}))


def _run(job_id: int, fn: Callable[..., Any], args: tuple) -> None:
    with Session(get_engine()) as s:
        job = s.get(Job, job_id)
        job.status = "running"
        s.add(job)
        s.commit()
    status, message = "done", None
    try:
        result = fn(JobContext(job_id), *args)
        if isinstance(result, str):
            message = result
    except Exception as e:  # noqa: BLE001 - shown to the user in the UI
        status = "failed"
        message = f"{type(e).__name__}: {e}"
        traceback.print_exc()
    with Session(get_engine()) as s:
        job = s.get(Job, job_id)
        job.status = status
        if message is not None:
            job.message = message[:2000]
        job.finished_at = utcnow()
        s.add(job)
        s.commit()


def wait_idle(timeout: float = 60) -> None:
    """Block until every queued job has run (tests: a job must not outlive the database it was started for)."""
    _executor.submit(lambda: None).result(timeout=timeout)


def recent_jobs(session: Session, limit: int = 15) -> list[Job]:
    return list(session.exec(select(Job).order_by(Job.id.desc()).limit(limit)))


def mark_interrupted_jobs() -> None:
    """Jobs left 'running' from a previous app run are dead."""
    with Session(get_engine()) as s:
        for job in s.exec(select(Job).where(Job.status.in_(["queued", "running"]))):
            job.status, job.message = "failed", "Interrupted (app restarted)"
            s.add(job)
        s.commit()


@contextmanager
def track_scope(kind: str, track_id: int, ctx: JobContext):
    """Wrap the work for one song: it stops showing as 'in progress' as soon as it's done."""
    try:
        yield
    finally:
        track_done(kind, track_id, ctx)
