"""Stopping jobs: Stop in the jobs panel, and the app closing."""
import threading
import time

import pytest
from conftest import has_action
from fastapi.testclient import TestClient
from sqlmodel import Session

from music_organizer.db import session as db_session
from music_organizer.db.models import Job
from music_organizer.metadata import http
from music_organizer.services import jobs


def _job(job_id: int) -> Job:
    with Session(db_session.get_engine()) as s:
        return s.get(Job, job_id)


def _wait_for(cond, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


@pytest.fixture
def resumed():
    yield
    jobs.resume()


def test_a_running_job_stops_at_the_next_song(env):
    started, go_on = threading.Event(), threading.Event()
    seen = []

    def work(ctx):
        for i in range(10):
            ctx.progress(i, 10, f"song {i}")
            seen.append(i)
            if i == 2:
                started.set()
                go_on.wait(5)
        return "all done"

    job_id = jobs.submit("check", "Ten songs", work)
    assert started.wait(5)
    assert jobs.running_label() == "Ten songs"
    assert jobs.cancel(job_id) and jobs.stopping(job_id)
    go_on.set()
    jobs.wait_idle(5)
    job = _job(job_id)
    assert job.status == "cancelled"
    assert job.message == "Stopped after 3 of 10."  # songs 0, 1, 2 were finished
    assert seen == [0, 1, 2]
    assert jobs.running_label() is None
    assert not jobs.cancel(job_id)  # already ended


def test_a_wait_for_a_service_ends_at_once(env, monkeypatch):
    """A job waiting for a rate limit (here 60 s) stops within moments, not after the wait."""
    monkeypatch.setitem(http.LIMITS, "slowpoke", http.Limit(60.0, None, None, "test"))
    started = threading.Event()

    def work(ctx):
        http.acquire("slowpoke")  # the first call goes through
        started.set()
        http.acquire("slowpoke")  # the second one would wait 60 s
        return "never"

    job_id = jobs.submit("check", "Slow", work)
    assert started.wait(5)
    time.sleep(0.1)
    t0 = time.monotonic()
    jobs.cancel(job_id)
    jobs.wait_idle(5)
    assert time.monotonic() - t0 < 2
    assert _job(job_id).status == "cancelled"


def test_a_queued_job_never_starts_and_its_songs_stop_showing_checking(env):
    gate = threading.Event()
    ran = []
    first = jobs.submit("check", "Blocker", lambda ctx: gate.wait(5))
    second = jobs.submit_tracks("check", "Queued", lambda ctx, ids: ran.append(ids), [41, 42])
    assert jobs.pending_for(41) == {"check"}
    assert jobs.cancel(second)
    assert _job(second).status == "cancelled"  # at once, while it waits in the queue
    gate.set()
    jobs.wait_idle(5)
    assert ran == []
    assert _job(first).status == "done"
    assert _job(second).message == "Stopped before it started."
    assert jobs.pending_for(41) == set() and jobs.pending_for(42) == set()


def test_closing_the_app_stops_the_running_job_and_the_queued_ones(env, resumed):
    started = threading.Event()

    def work(ctx):
        started.set()
        jobs.sleep(60)  # e.g. waiting for AniList's Retry-After
        return "never"

    running = jobs.submit("check", "Running", work)
    queued = jobs.submit("check", "Queued", lambda ctx: "never")
    assert started.wait(5)
    t0 = time.monotonic()
    assert jobs.stop_all(timeout=5)
    assert time.monotonic() - t0 < 2
    jobs.wait_idle(5)
    assert _job(running).status == "cancelled"
    assert _job(queued).status == "cancelled"
    assert "LibSync closed" in _job(queued).message


def test_sleep_outside_a_job_ends_when_the_app_closes(env, resumed):
    jobs.stop_all(timeout=1)
    t0 = time.monotonic()
    with pytest.raises(jobs.JobCancelled):
        jobs.sleep(30)
    assert time.monotonic() - t0 < 1
    jobs.check_stop()  # outside a job: nothing to stop


def test_a_failing_job_still_reports_and_the_worker_goes_on(env):
    def boom(ctx):
        raise ValueError("bad")

    failed = jobs.submit("check", "Boom", boom)
    ok = jobs.submit("check", "Fine", lambda ctx: "fine")
    jobs.wait_idle(5)
    assert _job(failed).status == "failed" and "ValueError: bad" in _job(failed).message
    assert _job(ok).status == "done" and _job(ok).message == "fine"


def test_stop_button_in_the_jobs_panel(env):
    from music_organizer.app import app

    gate = threading.Event()
    with TestClient(app) as client:  # first: the app's start marks jobs left from an earlier run as interrupted
        job_id = jobs.submit("check", "Panel job", lambda ctx: (gate.wait(5), ctx.progress(1, 2))[-1])
        _wait_for(lambda: jobs.running_label() == "Panel job")
        html = client.get("/jobs").text
        assert f'hx-post="/jobs/{job_id}/stop"' in html and has_action(html, "job_stop")
        html = client.post(f"/jobs/{job_id}/stop").text
        assert "stopping…" in html
        gate.set()
        jobs.wait_idle(5)
        html = client.get("/jobs").text
        assert "cancelled" in html and "Stopped after 1 of 2." in html
        assert f'/jobs/{job_id}/stop' not in html


def test_a_job_of_one_song_doesnt_wait_behind_a_long_one(env):
    go_on, order = threading.Event(), []

    def long_job(ctx, ids):
        for tid in ids:
            with jobs.track_scope("check", tid, ctx):
                order.append(("long", tid))
                if tid == 1:
                    go_on.wait(5)

    def one_song(ctx, ids):
        with jobs.track_scope("download", ids[0], ctx):
            order.append(("quick", ids[0]))
            go_on.set()

    jobs.submit_tracks("check", "Many songs", long_job, [1, 2])
    _wait_for(lambda: order == [("long", 1)])
    jobs.submit_tracks("download", "One song", one_song, [9])
    jobs.wait_idle(5)
    assert order == [("long", 1), ("quick", 9), ("long", 2)]  # (the long one waited for go_on until then)


def test_two_jobs_never_work_on_one_song_at_once(env):
    inside, seen = threading.Event(), []

    def long_job(ctx, ids):
        with jobs.track_scope("check", 7, ctx):
            inside.set()
            time.sleep(0.3)
            seen.append("long done")

    def one_song(ctx, ids):
        with jobs.track_scope("download", 7, ctx):
            seen.append("quick")

    jobs.submit_tracks("check", "Two songs", long_job, [7, 8])
    assert inside.wait(5)
    jobs.submit_tracks("download", "Song 7", one_song, [7])
    jobs.wait_idle(5)
    assert seen == ["long done", "quick"]


def test_moving_the_library_runs_alone(env):
    started, go_on, seen = threading.Event(), threading.Event(), []

    def one_song(ctx, ids):
        started.set()
        go_on.wait(5)
        seen.append("song")

    jobs.submit_tracks("check", "One song", one_song, [1])
    assert started.wait(5)
    jobs.submit("move", "Move the library", lambda ctx: seen.append("move"))
    time.sleep(0.2)
    assert seen == []  # waits for the song's job
    go_on.set()
    jobs.wait_idle(5)
    assert seen == ["song", "move"]


# ---------------- the audio lane ----------------

def _held(name, started, go_on, seen):
    def work(ctx, *_a):
        started.set()
        go_on.wait(5)
        seen.append(name)
    return work


def test_downloads_do_not_wait_for_a_search(env):
    go_on, started, seen = threading.Event(), threading.Event(), []
    jobs.submit_tracks("check", "Search", _held("search", started, go_on, seen), [1, 2])
    assert started.wait(5)
    jobs.submit_tracks("download", "Download", lambda ctx, ids: seen.append("download"), [3, 4])
    jobs.submit("duplicates", "Compare", lambda ctx: seen.append("duplicates"))
    _wait_for(lambda: seen == ["download", "duplicates"])  # one after the other
    _wait_for(lambda: jobs.running_label() == "Search")  # (the comparison ends a moment after its line)
    go_on.set()
    jobs.wait_idle(5)


def test_a_download_waits_for_the_song_a_search_works_on(env):
    inside, seen = threading.Event(), []

    def search(ctx, ids):
        with jobs.track_scope("check", 7, ctx):
            inside.set()
            time.sleep(0.2)
            seen.append("searched")

    def download(ctx, ids):
        for tid in ids:
            with jobs.track_scope("download", tid, ctx):
                seen.append(tid)
    jobs.submit_tracks("check", "Search", search, [7, 8])
    assert inside.wait(5)
    jobs.submit_tracks("download", "Download", download, [7, 9])
    jobs.wait_idle(5)
    assert seen == ["searched", 7, 9]


def test_while_a_move_waits_no_other_bulk_job_starts(env):
    """Or it might never be its turn. The quick lane goes on meanwhile."""
    go_on, started, seen = threading.Event(), threading.Event(), []
    jobs.submit_tracks("download", "Download", _held("download", started, go_on, seen), [1, 2])
    assert started.wait(5)
    jobs.submit("move", "Move", lambda ctx: seen.append("move"))
    jobs.submit_tracks("download", "Another", lambda ctx, ids: seen.append("another"), [3, 4])
    jobs.submit_tracks("check", "One song", lambda ctx, ids: seen.append("one song"), [5])
    _wait_for(lambda: seen == ["one song"])
    go_on.set()
    jobs.wait_idle(5)
    assert seen == ["one song", "download", "move", "another"]


def test_a_move_that_is_stopped_holds_nobody_up(env):
    go_on, started, seen = threading.Event(), threading.Event(), []
    jobs.submit_tracks("check", "Search", _held("search", started, go_on, seen), [1, 2])
    assert started.wait(5)
    jobs.submit_tracks("download", "Download", _held("download", threading.Event(), go_on, seen), [1, 2])
    move = jobs.submit("move", "Move", lambda ctx: seen.append("move"))
    jobs.cancel(move)
    go_on.set()
    jobs.wait_idle(5)
    assert sorted(seen) == ["download", "search"]


def test_the_bulk_lanes_are_idle_when_neither_has_a_job_left(env, monkeypatch):
    """Your answers in the outage window are forgotten then (outages._job_ended)."""
    go_on, started, told = threading.Event(), threading.Event(), {}
    monkeypatch.setattr(jobs, "ended", [lambda job_id, idle: told.update({job_id: idle})])
    search = jobs.submit_tracks("check", "Search", _held("search", started, go_on, []), [1, 2])
    assert started.wait(5)
    download = jobs.submit_tracks("download", "Download", lambda ctx, ids: None, [3, 4])
    one = jobs.submit_tracks("check", "One song", lambda ctx, ids: None, [5])
    _wait_for(lambda: len(told) == 2 and sum(jobs._lanes[name].todo for name in jobs.BULK) == 1)  # (told just before they are counted out)
    go_on.set()
    jobs.wait_idle(5)
    assert told == {download: False, one: False, search: True}


def test_several_running_jobs_are_named_without_a_count(env):
    from music_organizer.app import app
    go_on, a, b = threading.Event(), threading.Event(), threading.Event()
    with TestClient(app) as client:
        jobs.submit_tracks("check", "Search", _held("", a, go_on, []), [1, 2])
        jobs.submit_tracks("download", "Download", _held("", b, go_on, []), [3, 4])
        assert a.wait(5) and b.wait(5)
        try:
            assert client.get("/app/health").json()["job"] == {"label": "Search and Download", "progress": 0, "total": 0}
        finally:
            go_on.set()
        jobs.wait_idle(5)
