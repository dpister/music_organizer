"""No write lock while online: replay units (services/replay.py). The providers here go through metadata/http.py
(its `_fetch` is replaced), so the kept answers and the guard are the real ones."""
from __future__ import annotations

import io
import json
import threading
import time
import urllib.error
from dataclasses import replace

import pytest
from PIL import Image
from sqlmodel import Session, select

from music_organizer.config import get_data_dir, save_config
from music_organizer.db.models import Action, Source, Track
from music_organizer.db.session import get_engine
from music_organizer.metadata import http, musicdb
from music_organizer.metadata.covers import save_cover
from music_organizer.services import replay
from music_organizer.services.edits import set_field


class Ctx:
    job_id = 0

    def progress(self, *a):
        pass


def _jpeg(color) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (400, 400), color).save(out, format="JPEG")
    return out.getvalue()


@pytest.fixture
def online(monkeypatch):
    """http._fetch replaced: answers[(provider, url)] (bytes, or an exception to raise); every call is listed, with
    whether the thread held the write lock (it never should)."""
    http.reset()
    calls: list[tuple[str, str, bool]] = []
    answers: dict = {}
    hooks: list = []

    def fetch(url, provider, *a, **k):
        calls.append((provider, url, replay.writing()))
        for hook in hooks:
            hook(provider, url)
        answer = answers.get((provider, url), answers.get(provider, b"{}"))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(http, "_fetch", fetch)
    replay.guard_hits.clear()
    yield calls, answers, hooks
    http.reset()


def _song(session, title="Gurenge", artist="LiSA", video="LiSA - Gurenge"):
    t = Track(title=title, artist=artist, hinted_fields=[])
    session.add(t)
    session.commit()
    src = Source(track_id=t.id, external_id=f"vid{t.id}", url="u", title=video, uploader=artist, duration=236)
    session.add(src)
    session.commit()
    t.preferred_source_id = src.id
    session.add(t)
    session.commit()
    return t


def _deezer(title, artist):
    """A provider that asks 'Deezer' through http.py, as the real ones do."""
    data = http.get_json(f"https://deezer.test/search?q={title}|{artist}", "deezer")
    return [musicdb.DbCandidate("Deezer", f"deezer:{d['id']}", "u", d["title"], d["artist"], 236.0,
                                cover_url=d.get("cover", "")) for d in data.get("data", [])]


def _found(title="Gurenge", artist="LiSA", cover=""):
    return json.dumps({"data": [{"id": 1, "title": title, "artist": artist, "cover": cover}]}).encode()


# ---------------- the write flag ----------------

def test_writing_is_known_per_thread(env):
    with Session(get_engine()) as s:
        assert not replay.writing()
        s.add(Track(title="A"))
        s.flush()
        assert replay.writing()
        seen = []
        other = threading.Thread(target=lambda: seen.append(replay.writing()))
        other.start()
        other.join()
        assert seen == [False]  # another thread holds nothing
        s.commit()
        assert not replay.writing()
        s.add(Track(title="B"))
        s.flush()
    assert not replay.writing()  # closed without commit: rolled back


# ---------------- the unit ----------------

def test_a_unit_goes_online_without_the_lock_and_runs_again(env, session, online):
    calls, answers, _hooks = online
    t = _song(session)
    answers["deezer"] = b'{"n": 7}'
    runs = []

    def work(s):
        runs.append(1)
        track = s.get(Track, t.id)
        track.year = "2019"
        s.flush()  # the write lock is taken here
        n = http.get_json("https://deezer.test/x", "deezer")["n"]
        track.theme = f"OP{n}"
        s.commit()
        return n

    assert replay.unit(work) == 7
    assert len(runs) == 2 and calls == [("deezer", "https://deezer.test/x", False)]
    session.expire_all()
    assert (session.get(Track, t.id).year, session.get(Track, t.id).theme) == ("2019", "OP7")


def test_an_error_is_kept_and_raised_where_the_call_is(env, session, online):
    calls, answers, _hooks = online
    t = _song(session)
    answers["deezer"] = urllib.error.HTTPError("u", 404, "no", {}, None)
    seen = []

    def work(s):
        s.get(Track, t.id).year = "2019"
        s.flush()
        try:
            http.get_json("https://deezer.test/x", "deezer")
        except urllib.error.HTTPError as e:
            seen.append(e.code)
        s.commit()

    replay.unit(work)
    assert len(calls) == 1 and seen == [404]  # asked once; the run that went through saw the error


def test_a_run_that_is_thrown_away_puts_the_cover_back(env, session, online):
    calls, answers, hooks = online
    t = _song(session)
    path = get_data_dir() / save_cover(get_data_dir(), t.id, b"old")
    during = []
    hooks.append(lambda provider, url: during.append(path.read_bytes()))

    def work(s):
        save_cover(get_data_dir(), t.id, b"new")
        s.get(Track, t.id).year = "2019"
        s.flush()
        http.get_json("https://deezer.test/x", "deezer")
        s.commit()

    replay.unit(work)
    assert during == [b"old"] and path.read_bytes() == b"new"


def test_a_failing_run_puts_the_cover_back(env, session, online):
    t = _song(session)
    path = get_data_dir() / save_cover(get_data_dir(), t.id, b"old")

    def work(s):
        save_cover(get_data_dir(), t.id, b"new")
        raise ValueError("broken")

    with pytest.raises(ValueError):
        replay.unit(work)
    assert path.read_bytes() == b"old"


def test_a_song_that_keeps_asking_finishes_holding_the_lock(env, session, online):
    calls, _answers, _hooks = online
    t = _song(session)

    def work(s):
        s.get(Track, t.id).year = "2019"
        s.flush()
        for n in range(5):
            http.get_json(f"https://deezer.test/{n}", "deezer")
        s.commit()

    replay.unit(work, max_runs=3)
    assert [w for _p, _u, w in calls] == [False, False, False, True, True]  # the last two in the last resort
    assert not replay.guard_hits  # allowed there: only the log says so


# ---------------- the guard ----------------

def test_the_guard_reports_going_online_with_a_write_open(env, session, online, monkeypatch):
    monkeypatch.setattr(replay, "GUARD", "warn")  # (the app's; tests raise)
    t = _song(session)
    t.year = "2019"
    session.add(t)
    session.flush()
    http.get_json("https://deezer.test/x", "deezer")
    assert len(replay.guard_hits) == 1 and "test_replay" in replay.guard_hits[0]
    monkeypatch.setattr(replay, "GUARD", "raise")
    with pytest.raises(replay.OnlineWhileWriting):
        http.get_json("https://deezer.test/y", "deezer")
    session.commit()
    http.get_json("https://deezer.test/z", "deezer")  # nothing open: fine


# ---------------- a database check ----------------

def _check_on(env, monkeypatch):
    save_config(replace(env, music_db_lookup=True))
    monkeypatch.setattr(musicdb, "PROVIDERS", [_deezer])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])


def test_a_check_never_holds_the_lock_online_and_another_edit_goes_through(env, session, online, monkeypatch):
    from music_organizer.app import job_check_db
    calls, answers, hooks = online
    _check_on(env, monkeypatch)
    t, other = _song(session), _song(session, "Homura", "LiSA", "LiSA - Homura")
    answers["deezer"] = _found(cover="https://img.test/c.jpg")
    answers["images"] = _jpeg("red")
    took = []

    def edit_other(provider, url):
        if took:
            return
        start = time.monotonic()

        def edit():
            with Session(get_engine()) as s:
                set_field(s, s.get(Track, other.id), "year", "2020")
                s.commit()
        thread = threading.Thread(target=edit)
        thread.start()
        thread.join(10)
        took.append(time.monotonic() - start)

    hooks.append(edit_other)
    assert job_check_db(Ctx(), [t.id]).startswith("Searched 1: 1 found")
    assert calls and not any(w for _p, _u, w in calls)
    assert took[0] < 5  # not 30 s ("database is locked")
    session.expire_all()
    song = session.get(Track, t.id)
    assert (song.db_status, song.db_id, song.cover_source) == ("matched", "deezer:1", "database")
    assert (get_data_dir() / song.cover_path).is_file()
    assert session.get(Track, other.id).year == "2020"
    assert len(session.exec(select(Action).where(Action.track_id == t.id)).all()) == 1  # one History entry


def test_an_edit_made_during_a_check_is_kept(env, session, online, monkeypatch):
    from music_organizer.app import job_check_db
    calls, answers, hooks = online
    _check_on(env, monkeypatch)
    t = _song(session)
    answers["deezer"] = _found("Gurenge", "LiSA")

    def edit(provider, url):
        if len(calls) == 1:  # while the first search is under way: you lock the title
            def lock():
                with Session(get_engine()) as s:
                    set_field(s, s.get(Track, t.id), "title", "Gurenge (my title)")
                    s.commit()
            thread = threading.Thread(target=lock)
            thread.start()
            thread.join(10)

    hooks.append(edit)
    job_check_db(Ctx(), [t.id])
    session.expire_all()
    song = session.get(Track, t.id)
    assert song.title == "Gurenge (my title)" and song.is_locked("title")
    assert song.db_status in ("matched", "doubt", "not_found")  # checked, with your title


def test_counts_are_right_when_songs_ran_several_times(env, session, online, monkeypatch):
    from music_organizer.app import job_check_db
    _calls, answers, _hooks = online
    _check_on(env, monkeypatch)
    ids = [_song(session).id, _song(session, "Homura", "LiSA", "LiSA - Homura").id]
    answers["deezer"] = _found()
    msg = job_check_db(Ctx(), ids)
    assert msg.startswith("Searched 2:"), msg


def test_offline_changes_nothing_but_the_database_state(env, session, online, monkeypatch):
    from music_organizer.app import job_check_db
    _calls, answers, _hooks = online
    _check_on(env, monkeypatch)
    t = _song(session, "Some placeholder", "Someone", "LiSA - Gurenge")
    answers["deezer"] = urllib.error.URLError("no connection")
    job_check_db(Ctx(), [t.id])
    session.expire_all()
    song = session.get(Track, t.id)
    assert (song.title, song.artist) == ("Some placeholder", "Someone")  # not put back to the video
    assert (song.db_status, song.db_dirty) == ("unavailable", True)
