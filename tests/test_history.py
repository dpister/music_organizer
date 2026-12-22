"""The History: one entry per action, Undo and redo of the whole action (services/history.py)."""
from __future__ import annotations

from fastapi.testclient import TestClient
from sqlmodel import select

from music_organizer.app import app
from music_organizer.config import get_data_dir
from music_organizer.db.models import Action, ChangeLog, PlaylistEntry, Source, Track
from music_organizer.metadata.covers import save_cover
from music_organizer.services import history, jobs, matching
from music_organizer.services.edits import set_field
from music_organizer.services.library import add_to_playlist, create_playlist


def _song(session, **kw):
    t = Track(title="Gurenge", artist="LiSA", hinted_fields=[], **kw)
    session.add(t)
    session.commit()
    src = Source(track_id=t.id, external_id=f"vid{t.id}", url="u", title="LiSA - Gurenge", uploader="LiSA")
    session.add(src)
    session.commit()
    t.preferred_source_id = src.id
    session.add(t)
    session.commit()
    return t


def _found(session, t):
    t.db_status, t.db_source, t.db_id, t.db_url = "matched", "Deezer", "deezer:1", "https://www.deezer.com/track/1"
    t.data_status, t.year, t.title = "confident", "2019", "Gurenge (TV Size)"
    session.add(t)
    session.commit()


def _entries(session, t):
    session.expire_all()
    return list(session.exec(select(Action).where(Action.track_id == t.id).order_by(Action.id)))


def test_mark_wrong_is_one_entry_and_undo_brings_everything_back(env, session, monkeypatch):
    monkeypatch.setattr(matching, "redetect_cover", lambda *a, **kw: "none")
    t = _song(session)
    _found(session, t)
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/do/wrong")
        session.expire_all()
        t = session.get(Track, t.id)
        assert (t.db_status, t.db_rejected, t.title, t.year) == ("not_found", ["deezer:1"], "Gurenge", "")
        act, = _entries(session, t)
        assert act.key == "db_wrong"
        kinds = {r.kind for r in history.rows_of(session, act)}
        assert {"entry", "rejected", "field"} <= kinds
        page = client.get(f"/tracks/{t.id}").text
        assert "Mark wrong DB Entry" in page and "Wrong DB entries" in page
        client.post(f"/tracks/{t.id}/history/{act.id}/undo")
        session.expire_all()
        t = session.get(Track, t.id)
        assert (t.db_status, t.db_id, t.db_rejected, t.title, t.year) == ("matched", "deezer:1", [], "Gurenge (TV Size)", "2019")
        # a redo: the entry is wrong again
        undo = session.exec(select(Action).where(Action.undo_of == act.id)).one()
        assert undo.label == "Undo: Mark wrong DB Entry"
        assert "Redo" in client.get(f"/tracks/{t.id}").text
        client.post(f"/tracks/{t.id}/history/{undo.id}/undo")
        session.expire_all()
        t = session.get(Track, t.id)
        assert (t.db_status, t.db_rejected) == ("not_found", ["deezer:1"])
        redo = session.exec(select(Action).where(Action.undo_of == undo.id)).one()
        assert redo.label == "Redo: Mark wrong DB Entry" and history.in_effect(session, act)


def test_undo_of_an_edit_takes_its_hint_with_it(env, session):
    t = _song(session)
    t.artist = "LiSA"
    session.commit()
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/field/artist", data={"value": "Lisa", "mark": "hint"})
        session.expire_all()
        assert session.get(Track, t.id).hinted_fields == ["artist"]
        act = _entries(session, t)[-1]
        assert act.key == "edit"
        client.post(f"/tracks/{t.id}/history/{act.id}/undo")
    session.expire_all()
    t = session.get(Track, t.id)
    assert (t.artist, t.hinted_fields, t.db_dirty, t.db_edited) == ("LiSA", [], False, False)


def test_a_lock_alone_is_in_the_history(env, session):
    t = _song(session)
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/field/title", data={"value": "Gurenge", "mark": "lock"})
    act, = _entries(session, t)
    row, = [r for r in history.rows_of(session, act) if r.kind == "field"]
    assert (row.old_value, row.new_value) == ("Gurenge", "Gurenge (locked)")


def test_undo_is_refused_when_a_later_action_changed_the_same(env, session):
    """x -> y, y -> x, x -> y: the first can't be undone while the later ones are in effect (2.5 of the review)."""
    t = _song(session)
    for value in ("A", "Gurenge", "A"):
        with history.action(session, t, "edit"):
            set_field(session, t, "title", value)
        session.commit()
    first, second, third = _entries(session, t)
    problem = history.undo_problem(session, first)
    assert "Changed again afterwards" in problem and "undo that first" in problem
    history.undo(session, third)
    session.commit()
    assert "Changed again afterwards" in history.undo_problem(session, first)  # the second is still in effect
    history.undo(session, second)
    session.commit()
    assert history.undo_problem(session, first) == ""
    history.undo(session, first)
    session.commit()
    assert session.get(Track, t.id).title == "Gurenge"


def test_undo_is_refused_while_a_job_works_on_the_song(env, session, monkeypatch):
    t = _song(session)
    with history.action(session, t, "edit"):
        set_field(session, t, "title", "A")
    session.commit()
    act, = _entries(session, t)
    monkeypatch.setattr(jobs, "pending_for", lambda track_id: {"check"})
    with TestClient(app) as client:
        r = client.post(f"/tracks/{t.id}/history/{act.id}/undo")
        assert "A job works on this song" in r.text
        assert client.post(f"/tracks/{t.id + 1}/history/{act.id}/undo").status_code == 404  # another song's entry
    assert session.get(Track, t.id).title == "A"


def test_undo_of_a_search_says_how_to_keep_it(env, session, monkeypatch):
    t = _song(session)
    with history.action(session, t, "db_search", origin="auto"):
        t.db_status, t.db_id, t.db_source, t.data_status = "matched", "deezer:1", "Deezer", "confident"
        set_field(session, t, "title", "Gurenge (TV Size)", origin="database")
    session.commit()
    act, = _entries(session, t)
    with TestClient(app) as client:
        page = client.get(f"/tracks/{t.id}").text
        assert "by LibSync" in page
        page = client.post(f"/tracks/{t.id}/history/{act.id}/undo").text
    assert "The next search may find the same entry again" in page and "Mark wrong DB Entry" in page
    assert 'class="banner warn"' in page
    session.expire_all()
    assert (session.get(Track, t.id).db_status, session.get(Track, t.id).title) == ("", "Gurenge")


def test_undo_of_a_cover_brings_the_old_image_back(env, session):
    t = _song(session)
    t.cover_path, t.cover_source = save_cover(get_data_dir(), t.id, b"old image"), "youtube"
    session.commit()
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/cover", files={"image": ("c.png", _png(), "image/png")})
        session.expire_all()
        t = session.get(Track, t.id)
        assert t.cover_source == "manual" and (get_data_dir() / t.cover_path).read_bytes() != b"old image"
        act, = _entries(session, t)
        client.post(f"/tracks/{t.id}/history/{act.id}/undo")
    session.expire_all()
    t = session.get(Track, t.id)
    assert t.cover_source == "youtube" and (get_data_dir() / t.cover_path).read_bytes() == b"old image"
    assert len(list(history.kept_dir("covers").iterdir())) == 2  # both images: for a redo too


def _png() -> bytes:
    import io

    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(out, "PNG")
    return out.getvalue()


def test_undo_puts_a_song_back_at_its_place_in_the_playlist(env, session):
    pl = create_playlist(session, "Mine")
    songs = [_song(session) for _ in range(3)]
    for s in songs:
        add_to_playlist(session, pl.id, s.id)
    session.commit()
    middle = songs[1]
    with TestClient(app) as client:
        client.post(f"/tracks/{middle.id}/playlists", data={"playlist_id": pl.id, "member": "false"})
        act, = _entries(session, middle)
        client.post(f"/tracks/{middle.id}/history/{act.id}/undo")
    session.expire_all()
    order = [e.track_id for e in session.exec(select(PlaylistEntry).where(PlaylistEntry.playlist_id == pl.id)
                                              .order_by(PlaylistEntry.position))]
    assert order == [s.id for s in songs]


def test_a_bulk_action_is_undone_for_all_songs(env, session):
    a, b = _song(session), _song(session)
    with TestClient(app) as client:
        client.post("/tracks/bulk", data={"action": "set:year", "ids": [a.id, b.id], "value_year": "2020"})
        jobs.wait_idle()
        acts = [_entries(session, t)[0] for t in (a, b)]
        assert acts[0].batch and acts[0].batch == acts[1].batch
        assert "Undo for all" in client.get(f"/tracks/{a.id}").text
        client.post(f"/tracks/{a.id}/history/{acts[0].id}/undo", data={"every": "true"})
    session.expire_all()
    assert [session.get(Track, t.id).year for t in (a, b)] == ["", ""]


def test_nothing_changed_no_entry(env, session):
    t = _song(session)
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/do/forget")  # no wrong entries to forget
    assert _entries(session, t) == []


def test_typing_a_playlist_category_is_one_entry(env, session):
    pl = create_playlist(session, "Anime")
    t = _song(session)
    t.category, t.category_source = "Music", "guess"
    add_to_playlist(session, pl.id, t.id)
    session.commit()
    with TestClient(app) as client:
        for typed in ("A", "An", "Anime"):
            client.post(f"/playlists/{pl.id}/category", data={"category": typed})
    act, = _entries(session, t)
    row, = [r for r in history.rows_of(session, act) if r.kind == "field"]
    assert (row.old_value, row.new_value) == ("Music", "Anime")


def test_old_history_rows_become_entries(env, session):
    """Rows from before actions were kept: one entry each; an undone row is paired with the undo that undid it."""
    t = _song(session)
    t.title = "B"
    session.add_all([ChangeLog(track_id=t.id, field="title", old_value="Gurenge", new_value="A", origin="manual", undone=True),
                     ChangeLog(track_id=t.id, field="title", old_value="A", new_value="Gurenge", origin="undo"),
                     ChangeLog(track_id=t.id, field="title", old_value="Gurenge", new_value="B", origin="database"),
                     ChangeLog(track_id=t.id, field="merged", new_value="LiSA - Other", origin="merge")])
    session.commit()
    assert history.migrate_legacy(session) == 4
    session.commit()
    edit, undo, search, merge = _entries(session, t)
    assert (edit.label, edit.undone_by, undo.undo_of, undo.label) == ("Edit", undo.id, edit.id, "Undo: Edit")
    assert search.label == "Search Databases" and search.origin == "auto"
    assert history.undo_problem(session, merge) == "A merge can't be undone"
    assert history.undo_problem(session, edit) == "Already undone"
    history.undo(session, search)
    session.commit()
    t = session.get(Track, t.id)
    assert t.title == "Gurenge" and t.db_dirty  # no record of the entry around it: Check DB
