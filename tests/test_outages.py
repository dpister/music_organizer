"""A service that doesn't answer never costs a song its data (docs/states.md, "Databases unreachable"), and a short
failure is asked again before the service is paused (docs/apis.md, "Failures")."""
from __future__ import annotations

import http.client
import json
import urllib.error
from dataclasses import replace

import pytest
from sqlmodel import select
from test_replay import Ctx, _deezer, _found, _song, online  # noqa: F401 - online: a fixture

from music_organizer.config import save_config
from music_organizer.db.models import Action, AudioFile, Track
from music_organizer.metadata import fingerprint, http as net, musicdb
from music_organizer.services import matching

NOTHING = b'{"data": []}'
DOWN = urllib.error.URLError("no connection")


def _itunes(title, artist):
    data = net.get_json(f"https://itunes.test/search?term={title}|{artist}", "itunes")
    return [musicdb.DbCandidate("iTunes", f"itunes:{d['id']}", "u", d["title"], d["artist"], d.get("length", 236.0))
            for d in data.get("data", [])]


@pytest.fixture
def two(env, session, online, monkeypatch):  # noqa: F811
    """Deezer and iTunes, both finding nothing; the answers to change."""
    _calls, answers, _hooks = online
    save_config(replace(env, music_db_lookup=True))
    monkeypatch.setattr(musicdb, "PROVIDERS", [_deezer, _itunes])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    answers["deezer"] = answers["itunes"] = NOTHING
    return answers


def _matched(session, **more):
    """A song with an entry of Deezer: its names, year and cover came from it."""
    t = _song(session)
    values = {"year": "2019", "db_status": "matched", "db_source": "Deezer", "db_id": "deezer:1", "db_url": "u",
              "db_cover_url": "https://img.test/c.jpg", "cover_source": "database", "cover_path": "covers/1.jpg",
              "data_status": "confident", **more}
    for f, v in values.items():
        setattr(t, f, v)
    session.add(t)
    session.commit()
    return t


def _columns(session, song_id):
    session.expire_all()
    t = session.get(Track, song_id)
    return {f: getattr(t, f) for f in Track.model_fields}


def _search(session, song_id):
    """(columns before, columns after, the job's message) of a search."""
    from music_organizer.app import job_check_db
    before = _columns(session, song_id)
    message = job_check_db(Ctx(), [song_id])
    return before, _columns(session, song_id), message


# ---------------- the entry stays ----------------

def test_the_entrys_service_is_down_and_the_others_find_nothing(two, session):
    t = _matched(session)
    two["deezer"] = DOWN
    before, after, message = _search(session, t.id)
    assert after == before
    assert "0 not found" in message and "1 not finished" in message
    assert not session.exec(select(Action).where(Action.track_id == t.id)).all()  # nothing changed: no History entry


def test_offline_with_a_kept_answer(two, session):
    """Everything is down, but one service's "nothing found" is kept from another search: not an answer of all."""
    t = _matched(session)
    _itunes("Gurenge", "LiSA")
    two["deezer"] = two["itunes"] = DOWN
    before, after, _message = _search(session, t.id)
    assert after == before


def test_a_new_doubt_does_not_replace_the_entry(two, session):
    t = _matched(session)
    two["deezer"] = DOWN
    two["itunes"] = json.dumps({"data": [{"id": 9, "title": "Gurenge", "artist": "LiSA", "length": 89}]}).encode()
    before, after, _message = _search(session, t.id)
    assert after == before


def test_an_edited_song_still_waits_for_its_search(two, session):
    t = _matched(session, db_dirty=True, db_edited=True)
    two["deezer"] = DOWN
    _before, after, _message = _search(session, t.id)
    assert after["db_id"] == "deezer:1" and after["db_dirty"] and after["db_edited"]


@pytest.mark.parametrize("error, kept", [
    (net.ProviderDown("acoustid"), True),
    (TimeoutError("timed out"), True),
    (RuntimeError("AcoustID: invalid API key"), False),  # an answer: waiting for another one is no use
])
def test_an_entry_found_by_its_sound_stays_while_acoustid_is_down(two, env, session, monkeypatch, error, kept):
    save_config(replace(env, music_db_lookup=True, acoustid_api_key="key"))
    monkeypatch.setattr(matching, "file_exists", lambda cfg, f: True)
    monkeypatch.setattr(matching, "redetect_cover", lambda *a, **k: "youtube")
    monkeypatch.setattr(fingerprint, "fpcalc_path", lambda configured="": "fpcalc")

    def lookup(key, duration, fp):
        raise error
    lookup.__module__, lookup.__qualname__ = "fingerprint", "lookup"
    monkeypatch.setattr(fingerprint, "lookup", lookup)
    t = _matched(session)
    session.add(AudioFile(track_id=t.id, path="x.mp3", fingerprint="237:AQAA"))
    session.commit()
    _before, after, _message = _search(session, t.id)
    assert (after["db_id"] == "deezer:1") is kept


# ---------------- what a search still changes ----------------

def test_all_answered_and_nothing_found_takes_the_entry(two, session):
    t = _matched(session)
    _before, after, message = _search(session, t.id)
    assert (after["db_status"], after["db_id"]) == ("not_found", "") and "1 not found" in message


def test_a_match_of_another_service_counts(two, session):
    t = _matched(session)
    two["deezer"], two["itunes"] = DOWN, _found()
    _before, after, _message = _search(session, t.id)
    assert (after["db_status"], after["db_id"]) == ("matched", "itunes:1")


def test_a_song_without_an_entry_takes_what_the_others_say(two, session):
    t = _song(session)
    two["deezer"] = DOWN
    _before, after, _message = _search(session, t.id)
    assert after["db_status"] == "not_found"


# ---------------- asked again before the pause ----------------

class _Answer:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b"{}"


@pytest.fixture
def wire(monkeypatch, env):
    """urlopen gives these one after the other (an exception is raised); .asked: how often."""
    net.reset()
    todo: list = []
    asked: list = []

    def urlopen(request, timeout=0, context=None):
        asked.append(request.full_url)
        step = todo.pop(0) if todo else _Answer()
        if isinstance(step, BaseException):
            raise step
        return step
    monkeypatch.setattr(net.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(net, "_limit", lambda provider: net.Limit(0, None, None, "test"))
    monkeypatch.setattr(net.jobs, "sleep", lambda seconds: None)
    yield todo, asked
    net.reset()


def _http_error(code):
    return urllib.error.HTTPError("u", code, "x", {}, None)


@pytest.mark.parametrize("error", [TimeoutError("timed out"), DOWN, ConnectionResetError("reset"),
                                   http.client.IncompleteRead(b""), _http_error(502), _http_error(504)])
def test_a_short_failure_is_asked_again(wire, error):
    todo, asked = wire
    todo[:] = [error, error]
    assert net.get_json("https://deezer.test/x", "deezer") == {}
    assert len(asked) == 3 and not net.is_down("deezer")


def test_a_service_that_stays_silent_is_paused(wire):
    todo, asked = wire
    todo[:] = [TimeoutError("timed out")] * 9
    with pytest.raises(TimeoutError):
        net.get_json("https://deezer.test/x", "deezer")
    assert len(asked) == 3 and net.is_down("deezer")
    with pytest.raises(net.ProviderDown):
        net.get_json("https://deezer.test/y", "deezer")
    assert len(asked) == 3


@pytest.mark.parametrize("error", [_http_error(500), _http_error(404)])
def test_other_errors_are_not_asked_again(wire, error):
    todo, asked = wire
    todo[:] = [error]
    with pytest.raises(urllib.error.HTTPError):
        net.get_json("https://deezer.test/x", "deezer")
    assert len(asked) == 1


def test_a_change_on_youtube_is_never_sent_twice(wire):
    """The answer got lost, the change may have been made: sent again, a video would be in the playlist twice."""
    todo, asked = wire
    todo[:] = [TimeoutError("timed out")]
    with pytest.raises(TimeoutError):
        net.get_bytes("https://www.googleapis.com/youtube/v3/playlistItems", "youtube_api", data=b"{}", breaker=False)
    assert len(asked) == 1
