"""Tiny background job runner: one worker thread, progress stored in SQLite."""
from __future__ import annotations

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


def recent_jobs(session: Session, limit: int = 15) -> list[Job]:
    return list(session.exec(select(Job).order_by(Job.id.desc()).limit(limit)))


def mark_interrupted_jobs() -> None:
    """Jobs left 'running' from a previous app run are dead."""
    with Session(get_engine()) as s:
        for job in s.exec(select(Job).where(Job.status.in_(["queued", "running"]))):
            job.status, job.message = "failed", "Interrupted (app restarted)"
            s.add(job)
        s.commit()
