"""No internet connection: how it is found out, and what jobs and pages do (services/connection.py, docs/connection.md).
Nothing is asked: `net` says what Windows and the services say."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_outage_window import Ctx, _run, _until, asked, down  # noqa: F401 - asked, down: fixtures
from test_outages import _columns, two  # noqa: F401 - two: a fixture
from test_replay import _song, online  # noqa: F401 - online: a fixture

from music_organizer import app as app_module
from music_organizer.db.models import Job
from music_organizer.metadata import http
from music_organizer.services import connection, jobs, outages

REACHED = connection._reached  # the real ones (conftest replaces them in every test)
WINDOWS = connection.windows


@pytest.fixture
def net(down, monkeypatch):  # noqa: F811
    """level: what Windows says; up: whether the services answer; tests: how often they were asked."""
    state = SimpleNamespace(level=connection.INTERNET, up=True, tests=0)

    def reached():
        state.tests += 1
        return state.up
    monkeypatch.setattr(connection, "windows", lambda: state.level)
    monkeypatch.setattr(connection, "_reached", reached)
    monkeypatch.setattr(connection, "AGAIN", 0.05)
    monkeypatch.setattr(connection, "SETTLE", 0.02)
    http._load_usage()
    http._usage.pop("status", None)
    yield state
    http._usage.pop("status", None)


def _gone(net, down, *services):  # noqa: F811
    """The line is dead, Windows hasn't noticed."""
    net.up = False
    down.update(services)
    for s in services:
        http._note_status(s, False, "no connection")


def _back(net, down):  # noqa: F811
    net.level, net.up = connection.INTERNET, True
    down.clear()


# ---------------- finding out ----------------

def test_windows_can_be_asked():
    assert WINDOWS() in range(6)


def test_no_network_is_believed_and_internet_until_something_fails(net):
    net.level = connection.NONE
    assert connection.offline() and net.tests == 0
    net.level = connection.INTERNET
    assert not connection.offline() and net.tests == 1  # it was gone: tested
    assert not connection.offline() and net.tests == 1
    net.up = False
    assert connection.offline(sure=True)


def test_a_network_without_internet_is_tested(net):
    net.level = connection.LOCAL  # a VPN, a DNS blocker
    assert not connection.offline() and net.tests == 1


def test_a_fresh_answer_replaces_the_test_until_something_fails(net):
    net.up = False
    http._note_status("deezer", True)
    assert not connection.offline(sure=True) and net.tests == 0
    http._note_status("youtube", False, "no connection")
    http._usage["status"]["deezer"]["at"] -= 1
    assert connection.offline(sure=True)


@pytest.mark.parametrize("said, reached", [
    ({}, False), ({"images": True}, True), ({"musicbrainz": "HTTP 500"}, True), ({"deezer": "no answer (timeout)"}, False),
])
def test_one_answer_is_a_connection(net, monkeypatch, said, reached):
    seen = []

    def check(service):
        seen.append(service)
        what = said.get(service, "no connection")
        http._note_status(service, what is True, "" if what is True else what)
        return what is True
    monkeypatch.setattr(http, "check", check)
    assert REACHED() is reached
    if not reached:
        assert sorted(seen) == sorted(connection.SERVICES)


def test_a_service_that_hangs_does_not_hold_up_the_answer(net, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(http, "check", lambda s: s == "images" or release.wait(5))
    start = time.monotonic()
    try:
        assert REACHED() and time.monotonic() - start < 2
    finally:
        release.set()


def test_the_services_were_not_at_fault(net):
    net.level = connection.NONE
    assert connection.offline()
    for s, why in (("deezer", "no connection"), ("itunes", "HTTP 500")):
        http._note_status(s, False, why)
        http._down_until[s] = time.monotonic() + 300
    net.level = connection.INTERNET
    assert not connection.offline()
    assert not http.is_down("deezer") and http.is_down("itunes") and set(http.recently_silent()) == {"itunes"}


# ---------------- one song ----------------

def test_one_song_is_not_started(net, two, session):  # noqa: F811
    t = _song(session)
    before = _columns(session, t.id)
    net.up = False
    job = jobs.submit_tracks("check", "Check", app_module.job_check_db, [t.id])
    jobs.wait_idle(5)
    session.expire_all()
    done = session.get(Job, job)
    assert (done.status, done.message) == ("failed", connection.MESSAGE) and net.tests == 1
    assert _columns(session, t.id) == before


def test_one_file_is_imported_all_the_same(net):
    net.up = False
    assert _run(Ctx(), [1], outages.IMPORT, ["youtube"]) == [1]


# ---------------- several songs ----------------

def test_one_silent_service_is_enough_to_find_out(net, down, asked):  # noqa: F811
    _gone(net, down, "youtube")
    ctx = Ctx()
    assert _run(ctx, [1, 2], outages.DOWNLOAD, ["youtube"]) == []
    assert asked[0] == [({outages.OFFLINE}, "wait")]
    assert ctx.note == "Stopped: no internet connection. 2 songs not done."


def test_a_silent_service_alone_is_an_outage(net, down, asked):  # noqa: F811
    asked[1].append("stop")
    _gone(net, down, "youtube")
    net.up = True
    _run(Ctx(), [1, 2], outages.DOWNLOAD, ["youtube"])
    assert asked[0] == [({"youtube"}, "wait")]


@pytest.mark.parametrize("why", ["HTTP 500", "it takes LibSync for a bot", "today's budget is used up"])
def test_what_a_connection_does_not_explain_is_not_tested(net, down, asked, why):  # noqa: F811
    asked[1].append("stop")
    down.add("youtube")
    http._note_status("youtube", False, why)
    _run(Ctx(), [1, 2], outages.DOWNLOAD, ["youtube"])
    assert net.tests == 0 and asked[0] == [({"youtube"}, "wait")]


def test_no_network_the_services_are_not_asked(net, asked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(outages, "responds", lambda s: pytest.fail("asked"))
    net.level = connection.NONE
    asked[1].append("stop")
    assert _run(Ctx(), [1, 2], outages.SEARCH, outages.MUSIC) == [] and asked[0] == [({outages.OFFLINE}, "wait")]


def test_the_job_goes_on_when_it_is_back(net, down, asked, monkeypatch):  # noqa: F811
    """The song it was lost at is done again; gone a second time: no new window."""
    monkeypatch.setattr(outages, "WAIT_AT_MOST", 30)
    asked[1].append("wait")
    lost = []

    def song(key):
        if key in (2, 3) and key not in lost:
            lost.append(key)
            _gone(net, down, "deezer")
            http.note_result("deezer", "no connection")
            threading.Timer(0.2, _back, (net, down)).start()
    ctx = Ctx()
    assert _run(ctx, [1, 2, 3, 4], outages.SEARCH, song=song) == [1, 2, 2, 3, 3, 4]
    assert ctx.status == "done" and len(asked[0]) == 1


def test_windows_saying_it_is_back_is_tested_at_once(net, monkeypatch):
    monkeypatch.setattr(connection, "AGAIN", 60)
    net.level = connection.NONE
    watch = connection.Watch()
    assert not watch.back() and net.tests == 0
    net.level, net.up = connection.INTERNET, False
    assert not watch.back() and not watch.back() and net.tests == 1  # not yet: a moment later once more
    net.up = True
    time.sleep(0.03)
    assert watch.back() and net.tests == 2


def test_an_import_can_go_on_without(net, down, asked):  # noqa: F811
    asked[1].append("continue")
    _gone(net, down, "youtube")

    def song(key):
        if "youtube" in down:
            http.note_result("youtube", "no connection")
        if key == 2:
            _back(net, down)
            time.sleep(0.1)
    assert _run(Ctx(), [1, 2, 3], outages.IMPORT, ["youtube"], song) == [1, 2, 3, 1, 2]
    assert len(asked[0]) == 1


def test_waited_for_nothing_the_next_job_stops_too(net, down, asked):  # noqa: F811
    _gone(net, down, "youtube")
    _run(Ctx(1), [1, 2], outages.DOWNLOAD, ["youtube"])
    ctx = Ctx(2)
    assert _run(ctx, [1, 2], outages.SEARCH, ["youtube"]) == [] and ctx.status == "cancelled" and len(asked[0]) == 1


# ---------------- the pages ----------------

def test_the_window(net, down, session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(outages, "ASK_FOR", 30)
    ids = [_song(session, f"Song {i}").id for i in range(3)]
    monkeypatch.setattr(app_module, "download_track", lambda *a, **k: None)
    _gone(net, down, "youtube")
    with TestClient(app_module.app) as client:
        job = jobs.submit_tracks("download", "Download 3 songs", app_module.job_download, ids)
        _until(lambda: (outages.state(job) or {}).get("mode") == "asking")
        assert client.get("/app/health").json()["question"]["title"] == "No internet connection"
        window = client.get(f"/outage/{job}").text
        assert "No internet connection" in window and 'data-answer="wait"' in window and 'data-answer="continue"' not in window
        assert not outages.answer(job, "continue")
        assert client.post(f"/outage/{job}", data={"choice": "wait"}).status_code == 204
        _until(lambda: (outages.state(job) or {}).get("mode") == "waiting")
        assert "Waiting for the internet connection until" in client.get("/jobs").text
        _back(net, down)
        jobs.wait_idle(5)
        session.expire_all()
        assert session.get(Job, job).message.startswith("Downloaded 3/3")


def test_the_banner_comes_and_goes(net, session):
    said = "<strong>No internet connection.</strong>"
    with TestClient(app_module.app) as client:
        assert said not in client.get("/").text
        net.level = connection.NONE
        assert said in client.get("/").text and said in client.get("/jobs").text and net.tests == 0
        net.level = connection.INTERNET
        _until(lambda: said not in client.get("/jobs").text)
        tests = net.tests
        for _ in range(5):
            client.get("/jobs")
        assert net.tests == tests  # with a connection nothing is asked


def test_the_banner_tests_a_vpn_once(net):
    net.level = connection.LOCAL
    for _ in range(10):
        assert not connection.banner()
        time.sleep(0.02)
    assert net.tests == 1
