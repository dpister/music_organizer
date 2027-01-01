"""YouTube's hourly limit (docs/apis.md): jobs wait, 30 calls stay free for the quick lane and the pages, pages are refused."""
import time

import pytest
from fastapi.testclient import TestClient
from test_jobs import _job, _wait_for, resumed  # noqa: F401 - fixture

from music_organizer.app import app
from music_organizer.db.models import Track
from music_organizer.metadata import http
from music_organizer.services import jobs, outages, time_left

FAST = http.Limit(0.0, None, 3000, "test", per_hour=300)


@pytest.fixture(autouse=True)
def youtube(env, monkeypatch):
    """Without the gap and the limit per minute: only the hour counts."""
    monkeypatch.setitem(http.LIMITS, "youtube", FAST)
    yield
    for job_id in http.waiting_for_the_hour():
        jobs.cancel(job_id)
    jobs.wait_idle(10)


def used(n, ago=1800.0):
    """n calls were made `ago` seconds ago."""
    with http._lock:
        http._load_usage()
        http._usage["hour"]["youtube"] = [time.time() - ago] * n


def asked():
    with http._lock:
        http._load_usage()
        return len(http._last_hour("youtube"))


def ask(ctx):
    ctx.progress(0, 1, "")
    http.acquire("youtube")
    return "asked"


def bulk():
    job_id = jobs.submit("check", "Many songs", ask)
    _wait_for(lambda: http.hour_wait(job_id) or _job(job_id).status == "done")
    return job_id


def test_the_271st_call_of_a_bulk_job_waits_a_quick_one_does_not():
    used(269)
    assert _job(bulk()).status == "done" and asked() == 270
    waiting = bulk()
    assert http.hour_wait(waiting) == f"YouTube's hourly limit: goes on at {http._clock(time.time() + 1800 + 59)}"
    quick = jobs.submit("check", "One song", ask, quick=True)
    _wait_for(lambda: _job(quick).status == "done")  # not behind the one that waits: no slot was reserved
    assert asked() == 271 and _job(waiting).status == "running"


def test_a_quick_job_waits_when_all_are_used():
    used(300)
    job_id = jobs.submit("check", "One song", ask, quick=True)
    _wait_for(lambda: http.hour_wait(job_id))
    assert asked() == 300


def test_it_goes_on_by_itself():
    used(270, ago=3599.0)
    job_id = jobs.submit("check", "Many songs", ask)
    _wait_for(lambda: _job(job_id).status == "done")
    assert asked() == 1 and not http.hour_wait(job_id)


def test_stop_ends_the_wait():
    used(270)
    job_id = bulk()
    t0 = time.monotonic()
    jobs.cancel(job_id)
    jobs.wait_idle(5)
    assert time.monotonic() - t0 < 2 and _job(job_id).status == "cancelled"
    assert not http.hour_wait(job_id) and asked() == 270


def test_the_wait_is_no_work_and_no_outage():
    used(270)
    job_id = bulk()
    _wait_for(lambda: time_left._paces[job_id].waiting_since is not None)
    assert not outages.state(job_id) and not http.is_down("youtube") and not http.recently_silent()


def test_a_page_is_told_when_it_goes_on(env, session):
    used(299)
    http.acquire("youtube")  # a page may use the reserve
    with pytest.raises(http.HourUsedUp) as e:
        http.acquire("youtube")
    at = http._clock(time.time() + 1800 + 59)
    assert http.error_words("youtube", e.value) == f"YouTube's hourly limit: goes on at {at}"
    with TestClient(app) as client:
        song = Track(title="Gurenge", artist="LiSA")
        session.add(song)
        session.commit()
        answer = client.post(f"/tracks/{song.id}/sources", data={"url": "https://youtu.be/aaaaaaaaaaa"})
        assert "hourly limit: goes on at" in answer.text


def test_a_job_with_the_database_locked_does_not_wait(monkeypatch):
    used(270)
    monkeypatch.setattr(http.replay, "writing", lambda: True)
    monkeypatch.setattr(http.replay, "guard", lambda what: None)
    job_id = jobs.submit("check", "Many songs", ask)
    _wait_for(lambda: _job(job_id).status == "failed")
    assert "hourly limit" in _job(job_id).message


def test_the_count_survives_a_restart_and_midnight():
    used(200)
    http.save_usage()
    http._usage = {}  # (a new start: read from the file)
    assert asked() == 200
    http._usage["date"] = "2026-01-01"
    assert asked() == 200


def test_calls_older_than_an_hour_and_a_clock_set_back_do_not_count():
    used(300, ago=3601)
    assert asked() == 0
    used(300, ago=-7200)
    assert asked() == 0


def test_the_small_question_is_not_counted(monkeypatch):
    used(300)
    monkeypatch.setattr(http, "_open", lambda *a, **k: b"")
    assert http.check("youtube") is True and asked() == 300


def test_the_panel_shows_also_a_quiet_job_that_waits():
    used(270)
    with TestClient(app) as client:  # (first: a start of the app marks running jobs as interrupted)
        job_id = jobs.submit("untracked", "Check playlists", ask, quiet=True)
        _wait_for(lambda: http.hour_wait(job_id))
        panel = client.get("/jobs").text
        assert "Check playlists" in panel and "hourly limit: goes on at" in panel
        row = next(s for s in http.status_report() if s["provider"] == "youtube")
        assert row["note"].startswith("hourly limit until") and row["last_hour"] == 270 and row["state"] != "budget"
        assert "270 of 300 in the last hour" in client.get("/services").text
        jobs.cancel(job_id)
        jobs.wait_idle(5)
        assert "Check playlists" not in client.get("/jobs").text
