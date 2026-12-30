"""The Data label: which fields are verified (services/verified.py), the automatic values behind your hints and locks
(services/automatic.py), and that only a search looks something up."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from test_outages import DOWN, NOTHING, _search, two  # noqa: F401 - two: a fixture
from test_replay import Ctx, _found, _jpeg, _song, online  # noqa: F401 - online: a fixture

from music_organizer.config import get_data_dir, load_config, save_config
from music_organizer.db.models import Action, Source, Track
from music_organizer.metadata import covers, musicdb
from music_organizer.services import anime_info, automatic, file_info, matching, naming, verified
from music_organizer.services.edits import set_field


def _get(session, t):
    session.expire_all()
    return session.get(Track, t.id)


def _mark(session, t, field, value, lock=False):
    set_field(session, t, field, value, lock=lock)
    session.commit()


# ---------------- which fields are verified ----------------

def test_a_match_verifies_the_names_and_nothing_missing_is_fine(two, session):
    t = _song(session)
    assert set(verified.unverified(t)) == {"title", "artist"}  # not searched yet
    two["deezer"] = _found()
    _search(session, t.id)
    t = _get(session, t)
    assert verified.unverified(t) == {} and not t.data_conflict and not t.series and not t.year


def test_not_found_and_locks(two, session):
    t = _song(session)
    _search(session, t.id)
    t = _get(session, t)
    assert verified.unverified(t) == dict.fromkeys(("title", "artist"), "no database entry confirms it")
    _mark(session, t, "title", "Gurenge", lock=True)
    assert set(verified.unverified(t)) == {"artist"}
    _mark(session, t, "artist", "LiSA", lock=True)
    assert not t.data_conflict


def test_a_hint_counts_once_a_search_confirmed_it(two, session):
    t = _song(session)
    two["deezer"] = _found()
    _search(session, t.id)
    t = _get(session, t)
    _mark(session, t, "artist", "lisa")  # after the match: orange until searched
    assert "hint" in verified.unverified(t)["artist"] and t.data_conflict
    _search(session, t.id)
    t = _get(session, t)
    assert (t.artist, t.hinted_fields, verified.unverified(t)) == ("LiSA", ["artist"], {})  # corrected, still a hint
    two["deezer"] = NOTHING
    _mark(session, t, "artist", "Aimer")
    _search(session, t.id)
    assert "artist" in verified.unverified(_get(session, t))


def test_a_service_that_did_not_respond_leaves_its_fields_open(two, session):
    t = _song(session)
    two["deezer"] = DOWN
    _search(session, t.id)
    t = _get(session, t)
    assert "Deezer did not respond" in verified.unverified(t)["title"] and "year" in verified.unverified(t)
    t.data_approved = True
    assert not t.data_conflict


@pytest.mark.parametrize("category, series, theme, listed, known, unsure", [
    ("Anime", "Demon Slayer", "OP1", True, True, set()),
    ("Anime", "Demon Slayer", "OP1", False, True, {"theme"}),       # AniList knows the anime, nobody lists the song
    ("Anime", "Demon Slayer", "OST", False, True, set()),           # no database lists soundtrack pieces
    ("Anime", "Nonsense", "OP1", False, False, {"series", "theme"}),
    ("Anime", "", "", False, False, set()),                         # looked for, in no anime
    ("Game", "Persona 5", "OST", False, False, {"series", "theme"}),
    ("Music", "Stray Sheep", "", False, False, {"series"}),
    ("Music", "", "", False, False, set())])
def test_series_and_info(env, session, category, series, theme, listed, known, unsure):
    from types import SimpleNamespace
    t = Track(title="A", artist="B", category=category, series=series, theme=theme, data_status="confident", data_open={})
    found = SimpleNamespace(series=series) if listed else None
    anime_info._judge(t, replace(env, anime_lookup=True), found, known)
    assert set(verified.unverified(t)) == unsure


def test_the_album_of_a_file_is_confirmed_by_the_entry(env):
    t = Track(title="Lemon", artist="B", series="Stray Sheep", data_status="confident", data_open={})
    anime_info._judge(t, env, candidate=musicdb.DbCandidate("Deezer", "deezer:1", "u", "Lemon", "B", album="STRAY SHEEP"))
    assert not verified.unverified(t)


def test_songs_searched_before_this_was_kept():
    assert not Track(title="A", artist="B", series="X", data_status="confident").data_conflict
    t = Track(title="A", artist="B", series="X", data_status="conflict", data_note="The video names the series Y, not X")
    assert verified.unverified(t) == {"series": "the video names the series Y, not X"}
    assert set(verified.unverified(Track(title="A", artist="B", data_status="unverified", data_note="No match"))) == {"title", "artist"}
    assert not Track(title="A", artist="B", data_status="confident", hinted_fields=["artist"]).data_conflict


def test_an_approval_ends_when_other_fields_are_open(two, session):
    t = _song(session)
    _search(session, t.id)
    t = _get(session, t)
    t.data_approved = True
    session.commit()
    _search(session, t.id)
    assert _get(session, t).data_approved  # judged the same
    t = _get(session, t)
    t.data_open = None  # searched before the fields were kept: nothing to compare
    session.commit()
    _search(session, t.id)
    assert _get(session, t).data_approved
    two["deezer"] = _found()
    from music_organizer.app import job_check_db
    job_check_db(Ctx(), [t.id], False, "", "you", True)  # (not from the kept answers)
    assert not _get(session, t).data_approved


# ---------------- the automatic values ----------------

def test_reset_gives_the_last_searchs_value_back(two, session, env):
    t = _song(session, title="Gurenge (Official)", video="LiSA - Gurenge (Official)")
    two["deezer"] = _found("Gurenge", "LiSA")
    _search(session, t.id)
    t = _get(session, t)
    _mark(session, t, "title", "Mine")
    _mark(session, t, "title", "Mine 2", lock=True)
    assert t.auto_values["title"] == "Gurenge" and t.db_dirty and t.db_edited
    naming.reset_field(session, t, "title", env)
    assert (t.title, t.auto_values, t.locked_fields, t.db_dirty, t.db_edited, t.data_conflict) == \
        ("Gurenge", {}, [], False, False, False)
    assert not naming.reset_field(session, t, "title", env)  # nothing of yours: nothing to reset


def test_another_edit_or_reason_keeps_search_db(two, session, env):
    t = _song(session)
    _search(session, t.id)
    t = _get(session, t)
    _mark(session, t, "title", "Mine")
    _mark(session, t, "artist", "Me")
    naming.reset_field(session, t, "title", env)
    assert t.db_dirty and t.db_edited  # the artist is still to be searched with
    naming.reset_field(session, t, "artist", env)
    assert not t.db_dirty and not t.db_edited
    matching.might_be_found_now(session, t)
    _mark(session, t, "title", "Mine")
    naming.reset_field(session, t, "title", env)
    assert t.db_dirty and not t.db_edited


def test_a_search_made_with_a_lock_knows_the_value_without_it(two, session, env):
    t = _song(session)
    _mark(session, t, "artist", "lisa", lock=True)
    two["deezer"] = _found("Gurenge", "LiSA")
    _search(session, t.id)
    t = _get(session, t)
    assert (t.artist, t.auto_values["artist"], t.db_status) == ("lisa", "LiSA", "matched")
    naming.reset_field(session, t, "artist", env)
    assert (t.artist, t.db_dirty) == ("LiSA", False)  # the entry's: the match holds
    # nothing found with the lock: without it the search might find something
    _mark(session, t, "artist", "Nobody", lock=True)
    two["deezer"] = NOTHING
    _search(session, t.id)
    t = _get(session, t)
    naming.reset_field(session, t, "artist", env)
    assert (t.artist, t.db_dirty) == ("LiSA", True)


def test_a_removed_entry_takes_its_values_along(two, session, env):
    from music_organizer.app import drop_entry
    t = _song(session, video="lisa - gurenge")
    two["deezer"] = json.dumps({"data": [{"id": 1, "title": "Gurenge", "artist": "LiSA"}]}).encode()
    _search(session, t.id)
    t = _get(session, t)
    _mark(session, t, "title", "Mine", lock=True)
    drop_entry(session, t)
    naming.reset_field(session, t, "title", env)
    assert (t.title, t.artist, t.db_status) == ("gurenge", "lisa", "")


def test_undo_of_an_edit_puts_the_automatic_value_away(two, session):
    from music_organizer.app import app
    t = _song(session)
    _search(session, t.id)
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/field/title", data={"value": "Mine", "mark": "hint"})
        assert _get(session, t).auto_values["title"] == "Gurenge"
        action = session.exec(select(Action).where(Action.track_id == t.id, Action.key == "edit")).one()
        client.post(f"/tracks/{t.id}/history/{action.id}/undo")
    t = _get(session, t)
    assert (t.title, t.auto_values, t.db_dirty) == ("Gurenge", {}, False)


# ---------------- only a search looks something up ----------------

@pytest.mark.parametrize("act", ["db_remove", "db_wrong", "reset_song", "data_auto", "reset"])
def test_putting_names_back_asks_no_database(two, session, monkeypatch, act):
    from music_organizer.app import app
    save_config(replace(load_config(), anime_lookup=True, music_db_lookup=True))
    asked = []
    monkeypatch.setattr(naming, "lookup_theme", lambda *a, **k: asked.append(a))
    monkeypatch.setattr(naming, "series_info", lambda *a, **k: asked.append(a))
    t = _song(session, title="Guren no Yumiya", artist="Linked Horizon", video="Attack on Titan Opening 1 - Guren no Yumiya")
    t.category, t.series, t.theme, t.db_status, t.db_id, t.hinted_fields = "Anime", "Attack on Titan", "OP1", "matched", "deezer:1", ["artist"]
    session.commit()
    with TestClient(app) as client:
        if act == "reset":
            client.post(f"/tracks/{t.id}/field/artist", data={"value": "", "mark": "reset"})
        else:
            client.post(f"/tracks/{t.id}/act/{act}")
    t = _get(session, t)
    assert not asked and (t.title, t.theme) == ("Guren no Yumiya", "OP1")
    naming.start_from_video(session, t, load_config(), lookup=True)
    assert asked  # a search does ask


def test_an_import_leaves_the_look_up_to_its_search(env, session, monkeypatch):
    from music_organizer.importers import youtube_playlist
    asked = []
    monkeypatch.setattr(naming, "lookup_theme", lambda *a, **k: asked.append(a))
    entry = {"id": "aaaaaaaaaa1", "title": "Attack on Titan Opening 1", "channel": "x"}
    for searches in (True, False):  # without a search after it, the import asks itself
        cfg = replace(env, anime_lookup=True, music_db_lookup=searches)
        youtube_playlist.import_entry(session, cfg, {**entry, "id": f"aaaaaaaaaa{int(searches)}"}, youtube_playlist.ImportReport(),
                                      fetch_covers=False)
        assert bool(asked) is not searches


def test_the_search_after_an_import_says_which_songs_are_there_twice(two, session):
    from music_organizer.app import job_check_db
    two["deezer"] = _found()
    _song(session)
    new = _song(session, title="gurenge full", artist="", video="LiSA - Gurenge")
    assert "1 may be in the library twice now" in job_check_db(Ctx(), [new.id], False, "", "auto")
    assert "twice" not in job_check_db(Ctx(), [new.id])


# ---------------- the automatic covers ----------------

def test_covers_are_not_loaded_twice(env, session, monkeypatch):
    t = _song(session)
    t.db_status, t.db_cover_url = "matched", "https://img.test/entry.jpg"
    session.commit()
    loaded = []

    def fetch(urls, timeout=15):
        loaded.append(urls[0])
        return _jpeg("red" if "entry" in urls[0] else "blue")
    monkeypatch.setattr(matching, "fetch_image", fetch)
    assert matching.redetect_cover(session, t) == "database"
    t.db_status = ""
    assert matching.redetect_cover(session, t) == "youtube" and len(loaded) == 2
    path = get_data_dir() / t.cover_path
    thumbnail = path.read_bytes()
    t.cover_path = covers.save_cover(get_data_dir(), t.id, covers.normalize_cover(_jpeg("green")))  # your own
    t.cover_source = "manual"
    assert matching.redetect_cover(session, t, force=True) == "youtube" and path.read_bytes() == thumbnail
    t.db_status = "matched"
    assert matching.redetect_cover(session, t) == "database" and len(loaded) == 2
    from PIL import Image
    assert Image.open(path).size == (1000, 1000)
    t.db_cover_url = "https://img.test/another-entry.jpg"  # not the picture it has
    matching.redetect_cover(session, t)
    assert len(loaded) == 3
    from music_organizer.services.library import delete_song
    delete_song(session, t)
    assert not list((get_data_dir() / "covers").rglob("*.jpg"))


def test_the_entrys_cover_leaves_with_it_also_offline(env, session, monkeypatch):
    t = _song(session)
    t.db_status, t.db_id, t.cover_path, t.cover_source = "matched", "deezer:1", "covers/1.jpg", "database"
    monkeypatch.setattr(matching, "fetch_image", lambda urls: None)
    matching.remove_entry(session, t)
    assert (t.cover_path, t.cover_source) == (None, "")


# ---------------- old approvals, the file's tag ----------------

def test_old_approvals_approve_both(tmp_path, monkeypatch):
    from music_organizer.db import session as db_session
    monkeypatch.setenv("MUSIC_ORGANIZER_DATA", str(tmp_path))
    con = sqlite3.connect(tmp_path / "library.db")
    con.execute("CREATE TABLE track (id INTEGER PRIMARY KEY, title VARCHAR NOT NULL, user_approved BOOLEAN, data_approved BOOLEAN)")
    con.execute("INSERT INTO track VALUES (1, 'A', 1, 0), (2, 'B', 0, 0)")
    con.commit()
    con.close()
    read = "SELECT data_approved FROM track ORDER BY id"
    db_session.reset_engine()
    with db_session.get_engine().begin() as conn:
        assert conn.exec_driver_sql(read).scalars().all() == [1, 0]
        conn.exec_driver_sql("UPDATE track SET data_approved = 0")
    db_session.reset_engine()
    with db_session.get_engine().connect() as conn:
        assert conn.exec_driver_sql(read).scalars().all() == [0, 0]  # only once
    db_session.reset_engine()


def _through_the_tag(session, t, change=lambda info: None):
    from types import SimpleNamespace
    info = json.loads(file_info.pack(session, t, None, None))
    change(info)
    new = Track(title="x")
    tags = SimpleNamespace(title=t.title, artist=t.artist, album=t.series, genre=t.category, variant=t.variant, year=t.year)
    assert file_info.restore_song(new, file_info.unpack(json.dumps(info)), tags)
    return new


def test_the_files_tag_keeps_it(env, session):
    t = _song(session)
    t.user_approved, t.data_open, t.data_status = True, {"title": "no database entry confirms it"}, "unverified"
    _mark(session, t, "artist", "Me")
    new = _through_the_tag(session, t)
    assert (new.user_approved, new.data_approved, new.data_open) == (True, False, t.data_open)
    assert new.auto_values["artist"] == "LiSA" and new.auto_values["edited"] == ["artist"]
    old = _through_the_tag(session, t, lambda info: info.pop("db_only"))  # written before "Approve DB"
    assert old.user_approved and old.data_approved

    def spoil(info):
        info["song"]["auto_values"] = {"artist": 5, "edited": ["x", "title"], "z": "q"}
        info["song"]["data_open"] = {"title": 1, "bad": "x"}
    new = _through_the_tag(session, t, spoil)
    assert (new.auto_values, new.data_open) == ({"edited": ["title"]}, {})
    assert automatic.clean("x") == {} and verified.clean([]) is None


@pytest.mark.parametrize("act", ["db_wrong", "db_remove"])
def test_data_is_open_without_its_entry(env, session, act):
    """The entry that confirmed the names is gone: Data isn't green until a search or your approval."""

    from music_organizer.app import app
    t = Track(title="Homura", artist="LiSA", db_status="matched", db_source="Deezer", db_id="deezer:1",
              data_status="confident", data_open={}, cover_source="none")
    session.add(t)
    session.commit()
    assert not t.data_conflict
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/act/{act}")
    session.refresh(t)
    assert t.data_conflict and {"title", "artist"} <= set(verified.unverified(t))
