"""The time a job still takes, in the jobs panel (services/time_left.py)."""
import threading

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from music_organizer import app as app_module
from music_organizer.app import app
from music_organizer.db import session as db_session
from music_organizer.db.models import Job
from music_organizer.services import jobs, time_left


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time_left.time, "monotonic", lambda: now[0])
    return now


def work(pace, clock, songs, each, total):
    for _ in range(songs):
        clock[0] += each
        pace.progress(pace.done + 1, total)


def test_the_words():
    words = {5: "less than 1 min", 60: "about 1 min", 61: "about 2 min", 20 * 60: "about 20 min", 21 * 60: "about 25 min",
             59 * 60: "about 1 h", 79 * 60: "about 1 h 20 min", 120 * 60: "about 2 h"}
    assert {s: time_left.duration(s) for s in words} == words


def test_from_the_expected_speed_to_its_own(clock):
    pace = time_left._Pace(7, 100)
    assert pace.left() == 700  # before it starts
    pace.progress(0, 100)
    work(pace, clock, 5, 2, 100)
    assert 2 < pace.per_song() < 7
    work(pace, clock, 20, 2, 100)
    assert pace.per_song() == 2 and pace.left() == 150
    clock[0] += 1
    assert pace.left() == 149  # goes on during a song
    clock[0] += 500
    assert pace.left() == 148  # a slow one: not below the songs after it
    work(pace, clock, 35, 10, 100)
    assert pace.per_song() == 10  # only its last songs


def test_short_jobs_show_nothing(clock):
    pace = time_left._Pace(2, 10)
    assert pace.left() is None
    pace.progress(0, 10)
    work(pace, clock, 3, 20, 10)
    assert pace.left() is not None  # it takes longer than expected
    work(pace, clock, 7, 0.1, 10)
    assert pace.left() is None  # all done


def test_waiting_does_not_count(clock, monkeypatch):
    pace = time_left._Pace(5, 100)
    monkeypatch.setitem(time_left._paces, -1, pace)
    pace.progress(0, 100)
    clock[0] += 1
    with time_left.paused(-1):
        clock[0] += 3600
        assert pace.left() is None
    clock[0] += 1
    pace.progress(1, 100)
    assert pace.seconds == 2


def test_songs_done_again_and_another_count(clock):
    pace = time_left._Pace(5, 100)
    pace.progress(0, 100)
    work(pace, clock, 10, 3, 100)
    pace.progress(10, 100)  # another message
    pace.progress(6, 100)   # four songs again
    assert (pace.seconds, pace.songs, pace.done) == (30, 10, 6)
    pace.progress(0, 40)    # it counts something else now
    assert (pace.songs, pace.per_song()) == (0, 5)


def test_later_jobs_expect_the_slowest_of_the_last_three(env):
    def job_x(ctx, ids):
        pass
    with Session(db_session.get_engine()) as s:
        s.add_all([Job(kind="x", task="job_x", status="done", pace=p) for p in (50, 2, 4, None, 3)])
        s.commit()
        job = Job(kind="x", task="job_x")
        s.add(job)
        s.commit()
        time_left.queued(s, job, 100)
        assert time_left._paces[job.id].expected == 4
        assert time_left.text(job) == "takes about 7 min"
        time_left.ended(job.id)


def test_in_the_panel_and_kept_for_later(env, monkeypatch):
    started, go_on = threading.Event(), threading.Event()

    def job_check_db(ctx, ids):
        for i in range(6):
            ctx.progress(i, len(ids), "song")
        started.set()
        go_on.wait(5)
    ids = list(range(9001, 9101))
    with TestClient(app) as client:
        first = jobs.submit_tracks("check", "First", job_check_db, ids)
        second = jobs.submit_tracks("check", "Second", job_check_db, ids)
        try:
            assert started.wait(5)
            page = client.get("/jobs").text
            assert "min left" in page and "takes about 12 min" in page
            jobs.cancel(second)
        finally:
            go_on.set()
        jobs.wait_idle()
        assert "min left" not in client.get("/jobs").text
    with Session(db_session.get_engine()) as s:
        assert s.get(Job, first).task == "job_check_db" and s.get(Job, first).pace is not None
        assert s.get(Job, second).pace is None  # never ran
    assert not {first, second} & set(time_left._paces)


def test_every_default_names_a_job():
    from music_organizer.services import tools
    names = {n for module in (app_module, tools) for n in vars(module) if n.startswith("job_")}
    assert set(time_left.DEFAULTS) <= names
    assert names - set(time_left.DEFAULTS) <= {"job_export", "job_merge"}  # no songs to count, one song
