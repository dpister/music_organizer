"""Covers and videos when there is no internet connection or a service is silent: what stays, what goes, what the labels
say (docs/states.md, docs/sources.md). `online` (test_replay) answers instead of the services."""
from __future__ import annotations

import os
import time
from urllib.error import URLError

import pytest
from conftest import has_action
from fastapi.testclient import TestClient
from sqlmodel import select
from test_connection import net  # noqa: F401 - a fixture
from test_outage_window import Ctx, down  # noqa: F401 - down: a fixture
from test_replay import _check_on, _jpeg, _song, online  # noqa: F401 - online: a fixture

from music_organizer import app as app_module
from music_organizer.config import get_data_dir
from music_organizer.db.models import Action, Source, Track, utcnow
from music_organizer.metadata import covers
from music_organizer.metadata.covers import save_cover
from music_organizer.services import connection, history, jobs, matching, videos

SAVE, WANTED = videos.save_thumbnails, videos.thumbnails_wanted  # the real ones (conftest replaces them in every test)


@pytest.fixture
def client(env):
    with TestClient(app_module.app) as c:
        yield c


def _covered(session, source, **columns):
    """A song with a cover of this kind; its video was checked."""
    t = _song(session)
    rel = save_cover(get_data_dir(), t.id, _jpeg("red"))
    for k, v in {"cover_path": rel, "cover_source": source, **columns}.items():
        setattr(t, k, v)
    session.get(Source, t.preferred_source_id).last_checked = utcnow()
    session.commit()
    return t


def _other(session, t, **columns):
    """Another source found for the song."""
    src = Source(track_id=t.id, external_id="other", url="https://youtu.be/other", title="Gurenge (Audio)", suggested=True,
                 origin="search", last_checked=utcnow(), **columns)
    session.add(src)
    session.commit()
    return src


def _picture(t):
    return (get_data_dir() / t.cover_path).read_bytes()


def _labels(client, t):
    return client.get(f"/tracks/{t.id}/row").text


# ---------------- the video ----------------

def test_a_video_youtube_never_answered_about(env, session, client, monkeypatch):
    t = _song(session)
    row = _labels(client, t)
    assert "Couldn't verify" in row and has_action(row, "video_check")
    src = session.get(Source, t.preferred_source_id)
    assert videos.video_label(src) == "Couldn't verify"
    src.last_checked = utcnow()
    session.commit()
    assert "Couldn't verify" not in _labels(client, t)
    for columns in ({"platform": "soundcloud"}, {"alive": False}, {"video_state": "age"}):
        other = Source(track_id=t.id, external_id="x", url="u", **columns)
        assert not videos.unchecked(other), columns


# ---------------- your own cover ----------------

@pytest.mark.parametrize("source, key, label", [("file", "cover_keep_file", "File Cover"),
                                                ("youtube", "cover_keep_thumbnail", "Thumbnail"),
                                                ("", "cover_keep_thumbnail", "Thumbnail")])
def test_keep_a_cover(env, session, client, online, source, key, label):  # noqa: F811
    t = _covered(session, source, db_status="matched", db_id="deezer:1", db_cover_url="https://c/1")
    online[1][("images", "https://c/1")] = _jpeg("blue")
    row = _labels(client, t)
    other = ({"cover_keep_file", "cover_keep_thumbnail"} - {key}).pop()
    assert label in row and has_action(row, key) and not has_action(row, other)
    before = _picture(t)
    client.post(f"/tracks/{t.id}/act/{key}")
    jobs.wait_idle()
    session.expire_all()
    row = _labels(client, t)
    assert t.cover_source == "manual" and "My Cover" in row and not has_action(row, key)
    assert matching.redetect_cover(session, t) == "kept" and _picture(t) == before
    history.undo(session, session.exec(select(Action).where(Action.key == key)).one())
    session.commit()
    session.expire_all()
    assert t.cover_source == source and _picture(t) == before


def test_keep_the_covers_of_several(env, session, client):
    songs = [_covered(session, s) for s in ("file", "file", "youtube")]
    client.post("/tracks/bulk", data={"action": "cover_keep_file", "ids": [t.id for t in songs]})
    jobs.wait_idle()
    session.expire_all()
    assert [t.cover_source for t in songs] == ["manual", "manual", "youtube"]


# ---------------- Automatic Cover ----------------

def test_automatic_cover_keeps_the_old_one_when_it_cant_be_loaded(env, session, client, net, online):  # noqa: F811
    """The thumbnail doesn't take the place of the entry's cover either."""
    t = _covered(session, "manual", db_status="matched", db_id="deezer:1", db_cover_url="https://c/1")
    before = _picture(t)
    online[1][("images", "https://c/1")] = URLError("no route")
    online[1]["images"] = _jpeg("green")
    assert app_module.run_song_action("cover_auto", t) == app_module.COVER_NOT_LOADED
    session.expire_all()
    assert (t.cover_source, _picture(t)) == ("manual", before)
    net.up = False
    assert app_module.run_song_action("cover_auto", t) == connection.MESSAGE
    session.expire_all()
    assert (t.cover_source, _picture(t)) == ("manual", before)
    assert session.exec(select(Action).where(Action.key == "cover_auto")).all() == []


def test_automatic_cover_of_several_says_which_stayed(env, session, online):  # noqa: F811
    songs = [_covered(session, "file", db_status="matched", db_id=f"deezer:{i}", db_cover_url=f"https://c/{i}") for i in (1, 2)]
    online[1][("images", "https://c/1")] = _jpeg("blue")
    online[1][("images", "https://c/2")] = URLError("no route")
    message = app_module.job_covers(Ctx(), [t.id for t in songs])
    session.expire_all()
    assert [t.cover_source for t in songs] == ["database", "file"]
    assert message == "1 of 2 songs got their cover. Cover images did not respond: 1 song kept the cover as it was."


# ---------------- Search DB ----------------

@pytest.mark.parametrize("source, gets", [("", "youtube"), ("none", "none")])
def test_a_search_without_a_match_brings_the_thumbnail(env, session, online, monkeypatch, source, gets):  # noqa: F811
    """Unless you chose No Cover."""
    _check_on(env, monkeypatch)
    online[1]["deezer"] = b'{"data": []}'
    t = _song(session)
    t.cover_source = source
    session.commit()
    online[1]["images"] = _jpeg("green")
    app_module.job_check_db(Ctx(), [t.id])
    session.expire_all()
    assert t.cover_source == gets and bool(t.cover_path) == (gets == "youtube")


# ---------------- another video ----------------

def _save(session, online, src, color="purple"):  # noqa: F811
    online[1]["images"] = _jpeg(color)
    SAVE(session, [src])
    online[1]["images"] = URLError("no route")


def test_the_thumbnails_of_found_sources_are_saved(env, session, client, online, monkeypatch):  # noqa: F811
    t = _covered(session, "youtube")
    src = _other(session, t)
    videos._thumbnails_tried.clear()
    address = f"/tracks/{t.id}/picker/{src.id}/thumbnail"
    assert WANTED([src]) and client.get(address).status_code == 404
    _save(session, online, src)
    assert client.get(address).content == _jpeg("purple") and not WANTED([src])
    assert client.get(f"/tracks/{t.id + 1}/picker/{src.id}/thumbnail").status_code == 404
    page = client.get(f"/tracks/{t.id}/picker").text
    assert "https://i.ytimg.com/vi/other/" in page and address in page  # YouTube's first, the saved one only if that fails
    # no longer suggested: deleted, but not on the first day
    saved = covers.saved_thumbnail(covers.source_thumbnails(src))
    src.rejected = True
    session.commit()
    SAVE(session, [])
    assert saved.is_file()
    os.utime(saved, (time.time() - 90000,) * 2)
    SAVE(session, [])
    assert not saved.is_file()


def test_a_source_without_a_thumbnail_is_asked_for_once(env, session, online):  # noqa: F811
    src = _other(session, _song(session))
    videos._thumbnails_tried.clear()
    online[1]["images"] = URLError("no route")
    SAVE(session, [src])
    assert not WANTED([src]) and covers.saved_thumbnail(covers.source_thumbnails(src)) is None


@pytest.mark.parametrize("saved", [True, False])
def test_another_video_offline(env, session, client, net, online, saved):  # noqa: F811
    """Its saved thumbnail, or no cover: the old one never stays. The search is left for later."""
    env.music_db_lookup = True
    app_module.save_config(env)
    t = _covered(session, "youtube", db_status="not_found")
    src = _other(session, t)
    if saved:
        _save(session, online, src)
    online[1]["images"] = URLError("no route")
    net.level = connection.NONE
    asked = len(online[0])
    client.post(f"/tracks/{t.id}/picker/{src.id}/local")
    jobs.wait_idle()
    session.expire_all()
    row = _labels(client, t)
    assert t.preferred_source_id == src.id and t.db_dirty and "Search DB" in row and "Incomplete" not in row
    assert {p for p, *_ in online[0][asked:]} <= {"images"}
    if saved:
        assert t.cover_source == "youtube" and "Thumbnail" in row
    else:
        assert (t.cover_path, t.cover_source) == (None, "") and "Missing Cover" in row


@pytest.mark.parametrize("source", ["database", "manual", "file"])
def test_another_video_leaves_other_covers(env, session, net, online, source):  # noqa: F811
    t = _covered(session, source)
    t.preferred_source_id = _other(session, t).id
    session.commit()
    online[1]["images"] = URLError("no route")
    before = _picture(t)
    app_module.lookup_after_pick(session, t, env, True, True)
    assert (t.cover_source, _picture(t)) == (source, before)


def test_the_same_video_again_keeps_the_thumbnail(env, session, net, online):  # noqa: F811
    t = _covered(session, "youtube")
    online[1]["images"] = URLError("no route")
    app_module.lookup_after_pick(session, t, env, changed=False, offline=True)
    assert t.cover_source == "youtube" and t.cover_path
