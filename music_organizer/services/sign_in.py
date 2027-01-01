"""The sign-in window: a job that changes your YouTube playlists finds that Google ended the sign-in (docs/youtube-account.md).

`ask()` waits for your answer: signed in again (the job goes on where it stopped) or Cancel, also when the timer runs out. One
question for all jobs that wait. Called with neither the database write lock nor a playlist lock held.
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlmodel import Session, func, select

from music_organizer.config import Config
from music_organizer.db.models import Job
from music_organizer.db.session import get_engine
from music_organizer.services import jobs, outages, time_left
from music_organizer.sources import youtube_account

SIGN_IN_FOR = youtube_account.SIGN_IN_MINUTES * 60  # the timer after "Sign in again" (before: outages.ASK_FOR)
TITLE = "Your YouTube sign-in has ended"
CANCELLED = "Cancelled: the YouTube sign-in has ended."


@dataclass
class Question:
    token: str    # the sign-in that ended
    until: float  # (monotonic) then: Cancel
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    jobs: dict[int, tuple[str, int]] = field(default_factory=dict)  # the jobs that wait: (label, songs left)
    started: bool = False  # you clicked "Sign in again"
    problem: str = ""      # why the sign-in on Google's page didn't work
    changes: int = 0       # an open window is drawn again when this counts up
    answer: str = ""       # "signed_in" | "cancel"


_lock = threading.Lock()
_open: Question | None = None
_cancelled_up_to = 0  # the newest job when you cancelled: those that were waiting for their turn don't ask again


def ended(cfg: Config) -> bool:
    """Did Google end the sign-in? (Not: signed out by you, another problem, no connection.)"""
    return bool((youtube_account.account(cfg) or {}).get("ended"))


def ask(ctx: Any, cfg: Config, left: int = 0) -> bool:
    """In a job, when `ended`: True: you signed in again, go on. False: cancelled; ctx says so. left: songs not done."""
    global _open
    who = youtube_account.account(cfg)
    if who is not None and not who.get("ended"):
        return True  # signed in again just now
    if who is None or ctx.job_id <= _cancelled_up_to:
        return _stop(ctx, left)
    with _lock:
        if _open is None or _open.answer:
            _open = Question(who["refresh_token"], time.monotonic() + outages.ASK_FOR)
        q = _open
        q.jobs[ctx.job_id] = (jobs.label_of(ctx.job_id), left)
    try:
        with time_left.paused(ctx.job_id):
            while not q.answer:
                jobs.sleep(outages.TICK)
                now = youtube_account.account(cfg)  # (also from Settings or the banner)
                if now is not None and not now.get("ended") and now["refresh_token"] != q.token:
                    q.answer = q.answer or "signed_in"
                elif time.monotonic() >= q.until:
                    _cancel(q)
    finally:
        with _lock:
            q.jobs.pop(ctx.job_id, None)
            if not q.jobs and _open is q:
                _open = None
    return True if q.answer == "signed_in" else _stop(ctx, left)


def _stop(ctx: Any, left: int) -> bool:
    ctx.status = "cancelled"
    ctx.note = CANCELLED + (f" {left} song{'' if left == 1 else 's'} not done, unchanged in LibSync and on YouTube." if left else "")
    return False


def _cancel(q: Question) -> None:
    global _cancelled_up_to
    with Session(get_engine()) as s:
        _cancelled_up_to = s.exec(select(func.max(Job.id))).one() or 0
    q.answer = q.answer or "cancel"


def failed(problem: str) -> None:
    """Google's page came back without a sign-in: the window stays and says why."""
    if (q := _open) is not None:
        q.problem = problem
        q.changes += 1


# ---------------- for the pages ----------------

def state(job_id: int) -> dict[str, Any] | None:
    """What the sign-in window shows for this job; None: it doesn't wait for a sign-in."""
    q = _open
    if q is None or q.answer or job_id not in q.jobs:
        return None
    label, left = q.jobs[job_id]
    return {"job_id": job_id, "label": label, "songs": left, "question": q.id, "changes": q.changes, "title": TITLE,
            "started": q.started, "problem": q.problem, "seconds": max(0, round(q.until - time.monotonic()))}


def question() -> dict[str, str] | None:
    """The open question, for the launcher's notification."""
    q = _open
    if q is None or q.answer or not q.jobs:
        return None
    label = next(iter(list(q.jobs.values())))[0]
    return {"id": q.id, "title": TITLE,
            "text": f"{label}: sign in again to go on. Without an answer it is cancelled in {outages.ASK_FOR // 60} minutes."}


def answer(job_id: int, choice: str) -> bool:
    """sign_in: Google's page is open in your browser, the timer is longer now. cancel: for every job that waits."""
    q = _open
    if q is None or q.answer or job_id not in q.jobs:
        return False
    if choice == "cancel":
        _cancel(q)
    elif choice == "sign_in":
        q.until, q.started, q.problem = time.monotonic() + SIGN_IN_FOR, True, ""
        q.changes += 1
    return True
