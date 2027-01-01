"""Songs a search left open because AnisongDB's song search was off: a small job of their own finishes them
(services/follow_up.py, docs/outages.md)."""
from __future__ import annotations

import time
from dataclasses import replace

import pytest
from conftest import has_action
from fastapi.testclient import TestClient
from sqlmodel import select
from test_replay import _song

from music_organizer import app as app_module
from music_organizer.config import save_config
from music_organizer.db.models import Action, Job, Track
from music_organizer.metadata import http
from music_organizer.services import follow_up, history, jobs


@pytest.fixture
def ranked(env, session, monkeypatch):
    """A search that finds the year, and the series only when ranked is over (ranked["over"]); .ids: two songs."""
    save_config(replace(env, music_db_lookup=True))
    monkeypatch.setattr(app_module, "search_needs", lambda tracks, c: [])
    monkeypatch.setattr(app_module.connection, "require", lambda *a, **k: None)
    monkeypatch.setattr(follow_up, "TICK", 0.02)
    now = {"over": False, "searched": [], "ids": [_song(session, f"Song {i}").id for i in range(2)]}

    def check_one(s, track, c, accept, own, unread):
        now["searched"].append(track.id)
        track.year, track.db_status, track.incomplete = "2019", "matched", {}
        if now["over"]:
            track.series = "Bleach"
        else:
            http._song_search_off_until = time.time() + 600  # (refused)
            track.incomplete = {"open": ["anime"], "log": [{
                "step": "anime", "service": "anisongdb", "ok": False, "error": http.SONG_SEARCH_OFF,
                "at": "2027-01-01T00:00:00+00:00", "verified": True}]}
        s.add(track)
        return "matched"
    monkeypatch.setattr(app_module, "_check_one", check_one)
    http._song_search_off_until = time.time() + 600
    return now


def _search(ids):
    job = jobs.submit_tracks("check", "Check", app_module.job_check_db, ids)
    jobs.wait_idle(10)
    return job


def _ranked_ends(ranked):
    """The time has come. Waits for the follow-up."""
    ranked["over"] = True
    http._song_search_off_until = 0.0
    with follow_up._lock:
        follow_up._at, waits = time.time(), follow_up._thread
    waits.join(5)  # (it has started the job)
    assert not waits.is_alive()
    jobs.wait_idle(10)


def _message(session, job):
    session.expire_all()
    return session.get(Job, job).message


def test_the_job_ends_and_its_songs_follow_when_ranked_is_over(ranked, session):
    ids = ranked["ids"]
    at = follow_up.clock(http.song_search_until())
    message = _message(session, _search(ids))
    assert f"2 songs follow at {at}, when AnisongDB's song search is back." in message and "Incomplete" not in message
    assert follow_up.waiting() == {"songs": 2, "when": f"at {at}", "off": 2, "at": at, "services": ""}
    assert jobs.running() is None  # nothing waits
    _ranked_ends(ranked)
    session.expire_all()
    assert ranked["searched"] == [*ids, *ids] and follow_up.waiting() is None
    for tid in ids:
        t = session.get(Track, tid)
        assert (t.series, t.incomplete) == ("Bleach", {})
        act, = session.exec(select(Action).where(Action.track_id == tid))  # one entry for both searches
        history.undo(session, act)
        assert (t.series, t.year) == ("", "")


def test_a_song_changed_meanwhile_gets_an_entry_of_its_own(ranked, session):
    first, second = ranked["ids"]
    _search(ranked["ids"])
    t = session.get(Track, first)
    with history.action(session, t, "edit"):
        t.theme = "OP1"
    session.commit()
    _ranked_ends(ranked)
    session.expire_all()
    assert len(session.exec(select(Action).where(Action.track_id == first)).all()) == 3
    assert len(session.exec(select(Action).where(Action.track_id == second)).all()) == 1


def test_only_songs_that_still_need_it_follow(ranked, session):
    first, second = ranked["ids"]
    _search(ranked["ids"])
    t = session.get(Track, first)
    t.user_approved = True
    session.add(t)
    session.commit()
    ranked["searched"].clear()
    _ranked_ends(ranked)
    assert ranked["searched"] == [second]


def test_still_refused_it_follows_again_but_not_for_ever(ranked, session):
    _search(ranked["ids"])
    for _ in range(follow_up.MOST_TRIES + 2):
        if follow_up.waiting():
            _ranked_ends({})  # (the search itself is still refused)
    assert len(ranked["searched"]) == 2 * (1 + follow_up.MOST_TRIES) and follow_up.waiting() is None


def test_a_search_of_one_song_has_no_follow_up(ranked, session):
    message = _message(session, _search(ranked["ids"][:1]))
    assert follow_up.waiting() is None
    assert "Incomplete: 1 (AnisongDB's song search was off, search it again later)" in message


def test_the_jobs_panel_shows_it_and_drops_it(ranked, session):
    _search(ranked["ids"])
    with TestClient(app_module.app) as client:
        panel = client.get("/jobs").text
        assert f"2 songs follow at {follow_up.waiting()['at']}" in panel and has_action(panel, "follow_up_drop")
        assert not has_action(client.post("/jobs/follow-up/drop").text, "follow_up_drop")
    assert follow_up.waiting() is None
    session.expire_all()
    assert session.get(Track, ranked["ids"][0]).incomplete


def test_closing_the_app_ends_the_wait(ranked, session):
    _search(ranked["ids"])
    jobs.request_stop()
    try:
        end = time.monotonic() + 5
        while follow_up._thread is not None:
            assert time.monotonic() < end, "timed out"
            time.sleep(0.01)
        assert follow_up.waiting() is None
    finally:
        jobs.resume()
