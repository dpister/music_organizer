"""Requests a database doesn't answer are asked again in the background, and their songs searched again (services/collector.py,
docs/collector.md)."""
from __future__ import annotations

import threading
import time
import urllib.error
from types import SimpleNamespace

import pytest
from conftest import has_action
from fastapi.testclient import TestClient
from sqlmodel import select
from test_outage_window import Ctx, _until, asked, down  # noqa: F401 - fixtures
from test_outages import DOWN, NOTHING, two  # noqa: F401 - two: a fixture
from test_replay import _found, _song, online  # noqa: F401 - online: a fixture

from music_organizer import app as app_module
from music_organizer.db.models import Action, Job, Track
from music_organizer.metadata import answers, http
from music_organizer.services import collector, connection, follow_up, history, jobs, outages


def _error(code):
    return urllib.error.HTTPError("u", code, "x", {}, None)


@pytest.fixture(autouse=True)
def fast(env, monkeypatch):
    monkeypatch.setattr(collector, "TICK", 0.005)
    monkeypatch.setattr(collector, "PAUSES", (0.01,))
    monkeypatch.setattr(collector, "REFUSED_PAUSE", 0.01)
    monkeypatch.setattr(follow_up, "TICK", 0.02)
    monkeypatch.setattr(follow_up, "GATHER", 0.1)
    monkeypatch.setattr(connection, "banner", lambda: False)
    monkeypatch.setattr(connection, "offline", lambda sure=False: False)
    monkeypatch.setattr(connection, "windows", lambda: connection.INTERNET)
    yield
    collector.clear()


@pytest.fixture
def net(monkeypatch, fast):
    """http._fetch replaced: .says(provider, url) gives the answer (an exception: raised); .asked lists the calls."""
    http.reset()
    now = SimpleNamespace(says=lambda provider, url: b"ok", asked=[])

    def fetch(url, provider, *a, **k):
        now.asked.append((provider, url))
        answer = now.says(provider, url)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(http, "_fetch", fetch)
    yield now
    http.reset()


def run(songs, job_id=7, ctx=None, pause=0.0, **more):
    """A job that searches `songs` {key: [(provider, url)]}. Returns [(key, complete)] as they are saved."""
    saved, ctx = [], ctx or Ctx(job_id)
    for _done, key in outages.songs(ctx, list(songs), outages.SEARCH, collect=True, **more):
        missing = False
        for provider, url in songs[key]:
            try:
                http.get_bytes(url, provider)
            except Exception as e:  # noqa: BLE001 - as the searches do
                missing = missing or http.is_outage(e)
        time.sleep(pause)
        try:
            collector.finish(missing)
        except collector.SongWaits:
            continue
        saved.append((key, not missing))
    return saved


# ---------------- a job ----------------

def test_a_song_comes_again_when_its_request_is_answered(net):
    tries = iter([DOWN, _error(503), TimeoutError("timed out")])
    net.says = lambda provider, url: next(tries, b"ok") if provider == "vocadb" else b"ok"
    songs = {1: [("vocadb", "v1"), ("deezer", "d1")], **{n: [("deezer", f"d{n}")] for n in range(2, 12)}}
    saved = run(songs, pause=0.02)
    assert dict(saved) == dict.fromkeys(songs, True) and saved[0][0] == 2  # the others went on meanwhile
    assert net.asked.count(("deezer", "d1")) == 1 and net.asked.count(("vocadb", "v1")) == 4
    assert not collector._lists and not collector._ends and not collector._seen


def test_a_service_that_answers_every_fourth_request(net):
    count = iter(range(1000))
    net.says = lambda provider, url: b"ok" if next(count) % 4 == 3 else _error(503)
    songs = {n: [("musicbrainz", f"a{n}"), ("musicbrainz", f"b{n}")] for n in range(6)} | {
        n: [("deezer", str(n))] for n in range(6, 30)}
    real, net.says = net.says, lambda provider, url: b"ok" if provider == "deezer" else real(provider, url)
    assert dict(run(songs, pause=0.03)) == dict.fromkeys(songs, True)


def test_what_is_still_missing_at_the_end_is_saved_as_it_is(net):
    net.says = lambda provider, url: DOWN if provider == "vocadb" else b"ok"
    began = time.monotonic()
    assert run({1: [("vocadb", "v")], 2: [("deezer", "d")]}) == [(2, True), (1, False)]
    assert time.monotonic() - began < 1 and collector.lacks((7, 1)) and not collector.lacks((7, 2))


def test_a_flaky_service_is_left_to_the_collector(net, monkeypatch):
    """Its last request failed: a search doesn't wait for it again, the request goes on the list at once."""
    monkeypatch.setattr(collector, "PAUSES", (30.0,))
    net.says = lambda provider, url: DOWN
    run({n: [("vocadb", f"v{n}")] for n in range(5)})
    assert net.asked == [("vocadb", "v0")] and collector.services(7) == {"vocadb": 5} and collector.flaky("vocadb") == 5


def test_an_answer_that_made_no_difference_is_not_waited_for(net):
    net.says = lambda provider, url: DOWN
    with collector.collecting(7, 1) as song:
        with pytest.raises(http.Waiting):
            http.get_bytes("v", "vocadb")
        collector.finish(False)  # another service had the answer
    assert not song.put_off and not collector.waits((7, 1)) and not collector.lacks((7, 1))


def test_an_answer_that_comes_during_the_search_is_no_loss(net):
    """The run went on without it: the song is searched again all the same."""
    tries = iter([DOWN])
    net.says = lambda provider, url: next(tries, b"ok")
    with collector.collecting(7, 1) as song:
        with pytest.raises(http.Waiting):
            http.get_bytes("v", "vocadb")
        _until(lambda: not collector.waits((7, 1)))
        with pytest.raises(collector.SongWaits):
            collector.finish(True)
    assert song.put_off


def test_an_answer_leads_to_a_new_question_that_fails_too(net):
    failed = set()

    def says(provider, url):
        if provider == "deezer" or url in failed:
            return b"ok"
        failed.add(url)
        return DOWN
    net.says = says
    songs = {1: [("vocadb", "a"), ("musicbrainz", "b"), ("vocadb", "c")], **{n: [("deezer", str(n))] for n in range(2, 20)}}
    assert dict(run(songs, pause=0.02))[1] is True


def test_no_such_entry_is_an_answer(net):
    """404 isn't kept (metadata/answers.py): without remembering it the song would ask for ever."""
    tries = iter([DOWN, _error(404), DOWN, DOWN])
    net.says = lambda provider, url: next(tries) if provider == "vocadb" else b"ok"
    songs = {1: [("vocadb", "v")], **{n: [("deezer", str(n))] for n in range(2, 12)}}
    assert dict(run(songs, pause=0.02)) == dict.fromkeys(songs, True) and net.asked.count(("vocadb", "v")) == 2


def test_one_slow_service_does_not_hold_up_another(net):
    go_on = threading.Event()
    first = {"vocadb", "musicbrainz"}

    def says(provider, url):
        if provider in first:
            first.discard(provider)
            return DOWN
        if provider == "vocadb":
            go_on.wait(5)
        return b"ok"
    net.says = says
    run({1: [("vocadb", "v")], 2: [("musicbrainz", "m")]})
    try:
        _until(lambda: not collector.waits((7, 2)))
        assert collector.waits((7, 1))
    finally:
        go_on.set()
    _until(lambda: not collector.waits((7, 1)))


def test_a_song_that_needs_two_services_waits_for_both(net):
    down_ = {"vocadb", "musicbrainz"}
    net.says = lambda provider, url: DOWN if provider in down_ else b"ok"
    run({1: [("vocadb", "v"), ("musicbrainz", "m")], 2: []})
    assert collector.services(7) == {"vocadb": 1, "musicbrainz": 1}
    down_.discard("vocadb")
    _until(lambda: collector.services(7) == {"musicbrainz": 1})
    assert collector.waits((7, 1))
    down_.clear()
    _until(lambda: not collector.waits((7, 1)))


# ---------------- who waits ----------------

def test_two_jobs_wait_for_the_same_request_and_one_stops(net, monkeypatch):
    silent = {"vocadb"}
    net.says = lambda provider, url: DOWN if provider in silent else b"ok"
    for job_id in (1, 2):
        run({"a": [("vocadb", "same")], "b": []}, job_id)
    assert collector.flaky("vocadb") == 1
    collector._job_ended(1, False)
    assert collector.services(1) == {} and collector.services(2) == {"vocadb": 1}
    silent.clear()
    _until(lambda: not collector.waits((2, "a")))
    assert collector.gained((2, "a"))
    collector._job_ended(2, False)
    assert not collector._ends


def test_requests_nobody_waits_for_are_dropped(net):
    net.says = lambda provider, url: DOWN
    run({1: [("vocadb", "v")], 2: []})
    collector._job_ended(7, True)
    _until(lambda: not collector._lists)
    asked_ = len(net.asked)
    time.sleep(0.05)
    assert len(net.asked) == asked_


def test_closing_the_app_ends_the_asking(net):
    net.says = lambda provider, url: DOWN
    run({1: [("vocadb", "v")], 2: []})
    jobs.request_stop()
    try:
        _until(lambda: not collector._lists)
    finally:
        jobs.resume()


# ---------------- when it gives up ----------------

def test_an_overloaded_service_is_asked_less_often_when_it_keeps_refusing(monkeypatch):
    monkeypatch.setattr(collector, "REFUSED_PAUSE", 2.0)
    todo, pauses = collector._List("musicbrainz"), []
    for _ in range(50):
        collector._failed(todo, _error(503), "overloaded")
        pauses.append(round(todo.at - time.monotonic()))
    assert (pauses[0], pauses[8], pauses[9], pauses[19], pauses[49]) == (2, 2, 4, 8, 30)


def test_a_silent_service_is_given_up(net, monkeypatch):
    monkeypatch.setattr(collector, "GIVE_UP", 0.1)
    net.says = lambda provider, url: DOWN
    run({1: [("vocadb", "v")], 2: []})
    _until(lambda: not collector.waits((7, 1)))
    assert not collector.gained((7, 1))
    with collector.collecting(7, 1) as song, pytest.raises(http.Waiting):  # asked again by nobody: the song ends Incomplete
        http.get_bytes("v", "vocadb")
    assert not song.missed


def test_a_request_the_service_cannot_do_is_given_up_while_it_answers_others(net, monkeypatch):
    monkeypatch.setattr(collector, "BAD_REQUEST", 3)
    first = set()

    def says(provider, url):
        if url == "bad" or url not in first:
            first.add(url)
            return _error(500)
        return b"ok"
    net.says = says
    run({n: [("vocadb", url)] for n, url in enumerate(["bad", "a", "b", "c", "d", "e"])})
    _until(lambda: not collector._lists or collector.services(7) == {"vocadb": 1} and collector._lists["vocadb"].entries)
    for n in range(20):
        if not collector.waits((7, 0)):
            break
        first.discard(f"more{n}")
        run({f"s{n}": [("vocadb", f"more{n}")], "x": []})
        _until(lambda n=n: not collector.waits((7, f"s{n}")))
    assert not collector.waits((7, 0)) and not collector.gained((7, 0)) and collector.gained((7, 1))


def test_an_overloaded_service_gives_up_no_request(net, monkeypatch):
    """It answers every tenth request, whichever it is."""
    monkeypatch.setattr(collector, "BAD_REQUEST", 2)
    monkeypatch.setattr(collector, "REFUSED_LONGER", 1000)
    count = iter(range(10000))
    net.says = lambda provider, url: b"ok" if next(count) % 10 == 9 else _error(503)
    run({n: [("musicbrainz", f"m{n}")] for n in range(8)})
    _until(lambda: not collector._lists)
    assert all(collector.gained((7, n)) for n in range(8))


def test_ranked_time_ends_the_wait_for_a_song_search(net):
    tries = iter([DOWN, http.SongSearchOff("anisongdb")])
    net.says = lambda provider, url: next(tries, b"ok")
    run({1: [("anisongdb", "songs")], 2: []})
    _until(lambda: not collector.waits((7, 1)))
    with collector.collecting(7, 1), pytest.raises(http.SongSearchOff):
        http.get_bytes("songs", "anisongdb")


def test_a_used_up_budget_ends_it(net):
    tries = iter([DOWN, http.LimitReached("vocadb")])
    net.says = lambda provider, url: next(tries, b"ok")
    run({1: [("vocadb", "v")], 2: []})
    _until(lambda: not collector.waits((7, 1)))
    with collector.collecting(7, 1), pytest.raises(http.LimitReached):
        http.get_bytes("v", "vocadb")


def test_without_a_connection_nothing_is_asked(net, monkeypatch):
    offline = [True]
    monkeypatch.setattr(connection, "banner", lambda: offline[0])
    tries = iter([DOWN])
    net.says = lambda provider, url: next(tries, b"ok")
    run({1: [("vocadb", "v")], 2: []})
    time.sleep(0.05)
    assert len(net.asked) == 1 and collector._lists["vocadb"].silent == 0
    offline[0] = False
    _until(lambda: not collector.waits((7, 1)))


def test_one_try_is_one_call(env, monkeypatch):
    calls = []

    def urlopen(request, timeout, context):
        calls.append(timeout)
        raise _error(503)
    monkeypatch.setattr(http.urllib.request, "urlopen", urlopen)
    request = http.Request(("k",), "https://deezer.test", "deezer", 0, None, "*/*", "")
    with pytest.raises(urllib.error.HTTPError):
        http.try_once(request, 15)
    assert calls == [15] and not http.is_down("deezer")


# ---------------- the window ----------------

def test_one_silent_database_opens_no_window_all_of_them_do(net, down, asked):  # noqa: F811
    silent = {"deezer"}
    net.says = lambda provider, url: DOWN if provider in silent else b"ok"
    songs = {n: [(s, f"{s}{n}") for s in sorted(outages.MUSIC)] for n in range(4)}
    run(songs)
    assert asked[0] == []
    collector.clear()
    silent |= outages.MUSIC
    down |= outages.MUSIC
    asked[1].append("stop")
    ctx = Ctx(8)
    run({n: [(s, f"new {s}{n}") for s in sorted(outages.MUSIC)] for n in range(4)}, ctx=ctx)
    assert asked[0] == [(set(outages.MUSIC), "wait")] and ctx.status == "cancelled"


def test_a_lost_connection_opens_the_window(net, down, asked, monkeypatch):  # noqa: F811
    monkeypatch.setattr(connection, "offline", lambda sure=False: True)
    net.says = lambda provider, url: DOWN
    asked[1].append("stop")
    run({n: [("vocadb", str(n))] for n in range(4)})
    assert asked[0] == [({outages.OFFLINE}, "wait")]


def test_databases_are_not_asked_before_the_first_song(net, down, asked):  # noqa: F811
    down |= {"deezer", "vocadb"}
    run({1: [], 2: []}, needs=["deezer", "vocadb"])
    assert asked[0] == []


# ---------------- the search of real songs ----------------

@pytest.fixture
def songs(two, down, session, monkeypatch):  # noqa: F811
    """Two songs, both databases answer; Deezer knows Gurenge."""
    monkeypatch.setattr(app_module, "search_needs", lambda tracks, c: [])
    two["deezer"] = _found("Gurenge", "LiSA")
    return _song(session).id, _song(session, "Lemon", "Kenshi Yonezu", "Kenshi Yonezu - Lemon").id


def _job(ids):
    return jobs.submit_tracks("check", "Check", app_module.job_check_db, list(ids))


def _followed():
    """Waits until the songs have followed."""
    thread = follow_up._thread
    if thread is not None:
        thread.join(5)  # (it has started the job)
        assert not thread.is_alive()
    jobs.wait_idle(10)


def _message(session, job):
    session.expire_all()
    return session.get(Job, job).message


def test_nothing_is_saved_while_a_song_waits(two, songs, session, monkeypatch):  # noqa: F811
    first, second = songs
    two["deezer"] = DOWN
    at_second, before = {}, session.get(Track, first).model_copy()
    progress = jobs.JobContext.progress

    def seen(self, done, total, message=""):
        progress(self, done, total, message)
        if "Lemon" in message and not at_second:
            session.expire_all()
            t = session.get(Track, first)
            at_second.update(status=t.db_status, incomplete=t.incomplete, done=done, waits=collector.services(self.job_id),
                             entries=len(session.exec(select(Action)).all()), pending=jobs.pending_for(first))
            two["deezer"] = _found("Gurenge", "LiSA")
            _until(lambda: not collector.waits((self.job_id, first)))
    monkeypatch.setattr(jobs.JobContext, "progress", seen)
    job = _job(songs)
    jobs.wait_idle(10)
    assert at_second == {"status": before.db_status, "incomplete": {}, "done": 0, "waits": {"deezer": 1}, "entries": 0,
                         "pending": set()}
    assert "Searched 2: 1 found" in _message(session, job) and "follow" not in _message(session, job)
    t = session.get(Track, first)
    assert t.db_status == "matched" and not t.incomplete
    assert len(session.exec(select(Action).where(Action.track_id == first)).all()) == 1


def test_the_job_ends_and_its_song_follows_when_the_database_answers(two, songs, session):  # noqa: F811
    first, second = songs
    two["deezer"] = DOWN
    message = _message(session, _wait_for_job(songs))
    assert "2 songs follow when Deezer answers." in message and "Incomplete" not in message
    assert session.get(Track, first).incomplete and jobs.running() is None
    assert follow_up.waiting()["when"] == "when Deezer answers"
    two["deezer"] = _found("Gurenge", "LiSA")
    _followed()
    session.expire_all()
    t = session.get(Track, first)
    assert t.db_status == "matched" and not t.incomplete and not session.get(Track, second).incomplete
    act, = session.exec(select(Action).where(Action.track_id == first))  # one entry for both searches
    history.undo(session, act)
    assert t.db_status != "matched"
    assert not collector._ends and not collector._lacks and not collector._seen


def _wait_for_job(ids):
    job = _job(ids)
    jobs.wait_idle(10)
    return job


def test_a_song_changed_while_it_waits_keeps_the_change(two, songs, session):  # noqa: F811
    first, _second = songs
    two["deezer"] = DOWN
    _wait_for_job(songs)
    t = session.get(Track, first)
    with history.action(session, t, "edit"):
        t.theme = "OP1"
        t.locked_fields = [*(t.locked_fields or []), "theme"]
    session.commit()
    two["deezer"] = _found("Gurenge", "LiSA")
    _followed()
    session.expire_all()
    t = session.get(Track, first)
    assert t.theme == "OP1" and t.db_status == "matched"
    assert len(session.exec(select(Action).where(Action.track_id == first)).all()) == 3


def test_stop_leaves_waiting_songs_as_they_were(two, songs, session, monkeypatch):  # noqa: F811
    first, second = songs
    two["deezer"] = DOWN
    progress = jobs.JobContext.progress

    def stop(self, done, total, message=""):
        if "Lemon" in message:
            jobs.cancel(self.job_id)
        progress(self, done, total, message)
    monkeypatch.setattr(jobs.JobContext, "progress", stop)
    job = _wait_for_job(songs)
    session.expire_all()
    assert session.get(Job, job).status == "cancelled" and follow_up.waiting() is None
    assert not session.get(Track, first).incomplete and not session.exec(select(Action)).all()
    _until(lambda: not collector._lists)
    assert getattr(http.collecting, "ask", None) is None


def test_one_song_asks_as_before(two, songs, session):  # noqa: F811
    two["deezer"] = DOWN
    assert "Incomplete: 1 (a service did not respond, search again later)" in _message(session, _wait_for_job(songs[:1]))
    assert follow_up.waiting() is None and not collector._lists


def test_given_up_the_songs_stay_incomplete(two, songs, session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(collector, "GIVE_UP", 0.3)
    two["deezer"] = DOWN
    _wait_for_job(songs)
    _followed()
    session.expire_all()
    assert session.get(Track, songs[0]).incomplete and len(session.exec(select(Job).where(Job.kind == "check")).all()) == 1


def test_what_an_earlier_run_loaded_is_not_loaded_again(net):
    """Covers and videos aren't kept (metadata/answers.py), but a song that comes again has them."""
    from music_organizer.services import replay
    tries = iter([DOWN])
    net.says = lambda provider, url: next(tries, b"ok") if provider == "vocadb" else b"ok"

    def search(_s):
        http.get_bytes("cover", "images")
        try:
            http.get_bytes("v", "vocadb")
        except http.Waiting:
            collector.finish(True)
        return True
    with collector.collecting(7, 1), pytest.raises(collector.SongWaits):
        replay.unit(search, seen=collector.seen())
    _until(lambda: not collector.waits((7, 1)))
    with collector.collecting(7, 1):
        assert replay.unit(search, seen=collector.seen())
    assert net.asked.count(("images", "cover")) == 1


# ---------------- what you see ----------------

def test_the_panel_and_the_services_page(two, songs, session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(collector, "PAUSES", (30.0,))
    two["deezer"] = DOWN
    shown = []
    with TestClient(app_module.app) as client:
        progress = jobs.JobContext.progress

        def look(self, done, total, message=""):
            progress(self, done, total, message)
            if "Lemon" in message:
                shown.append(client.get("/jobs").text)
        monkeypatch.setattr(jobs.JobContext, "progress", look)
        _wait_for_job(songs)
        assert "Waiting for Deezer: 1 song" in shown[0]
        panel = client.get("/jobs").text
        assert "2 songs follow when Deezer answers" in panel and has_action(panel, "follow_up_drop")
        row = next(s for s in http.status_report() if s["provider"] == "deezer")
        assert row["state"] == "flaky" and "waiting: no connection" in row["note"] and "Flaky" in client.get("/services").text
        client.post("/jobs/follow-up/drop")
        assert follow_up.waiting() is None and collector.services(collector.FOLLOW) == {}


def test_ranked_time_and_answers_together(monkeypatch):
    monkeypatch.setattr(follow_up, "TICK", 5)
    monkeypatch.setattr(collector, "waits", lambda who: True)
    monkeypatch.setattr(collector, "services", lambda job: {"vocadb": 1})
    follow_up.add({1: follow_up.Open(), 2: follow_up.Open(song_search=False)}, time.time() + 600)
    now = follow_up.waiting()
    assert (now["songs"], now["off"], now["when"], now["services"]) == (2, 1, "", "when VocaDB answers")


def test_a_kept_answer_is_used(net):
    answers.keep("vocadb", ("http", "vocadb", "v", None, "*/*", None, "application/json"), b"kept")
    with collector.collecting(7, 1):
        assert http.get_bytes("v", "vocadb") == b"kept" and not net.asked
