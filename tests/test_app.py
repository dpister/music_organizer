import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from conftest import action_at, actions_in, has_action, has_mark, step
from music_organizer.app import app
from music_organizer.db.models import AudioFile, Source, Track


@pytest.fixture
def lemon(env, session):
    t = Track(title="Lemon", artist="Kenshi Yonezu")
    session.add(t)
    session.commit()
    return t


def test_pages_render(lemon):
    with TestClient(app) as client:
        for url in ["/", "/?status=fix", "/playlists", "/import", "/settings", f"/tracks/{lemon.id}", "/jobs", "/names"]:
            assert client.get(url).status_code == 200, url
        r = client.get("/?status=fix&q=Lemon")
        assert '<datalist id="labels-artist"><option value="Kenshi Yonezu">' in r.text and "Unresolved state" in r.text


def test_inline_edit_hint_lock_and_empty_title(lemon):
    with TestClient(app) as client:
        assert "<input" in client.get(f"/tracks/{lemon.id}/edit/title").text
        r = client.post(f"/tracks/{lemon.id}/field/title", data={"value": "Lemon (Remastered)"})  # Enter = hint
        assert r.status_code == 200 and "Lemon (Remastered)" in r.text and has_mark(r.text, "lightbulb")
        r = client.post(f"/tracks/{lemon.id}/field/title", data={"value": "Lemon (Remastered)", "mark": "lock"})
        assert has_mark(r.text, "lock") and not has_mark(r.text, "lightbulb")
        r = client.post(f"/tracks/{lemon.id}/field/title", data={"value": ""})
        assert "can&#39;t be empty" in r.text or "can't be empty" in r.text
        assert client.post(f"/tracks/{lemon.id}/act/db_approve").status_code == 200
        assert client.post(f"/tracks/{lemon.id}/act/db_unapprove").status_code == 200


def test_bulk_lines_apply_only_their_own_box(lemon, session):
    with TestClient(app) as client:
        assert client.post("/playlists", data={"name": "Anime"}, follow_redirects=False).status_code == 303
        client.post("/tracks/bulk", data={"ids": [lemon.id], "action": "set:variant", "value_variant": "Nightcore",
                                          "value_artist": "ignored", "back": "status=fix"})
        client.post("/tracks/bulk", data={"ids": [lemon.id], "action": "set:artist", "value_artist": "Yonezu"})
        client.post("/tracks/bulk", data={"ids": [lemon.id], "action": "add-playlist", "playlist_id": 1})
        client.post("/tracks/bulk", data={"ids": [lemon.id], "action": "db_approve"})
        client.post("/tracks/bulk", data={"action": "download"})  # nothing selected: no-op
        assert "Anime" in client.get("/").text
    session.expire_all()
    t = session.exec(select(Track)).one()
    assert (t.artist, t.variant, t.user_approved) == ("Yonezu", "nightcore", True)


def test_migration_adds_new_columns_to_old_database(tmp_path, monkeypatch):
    import sqlite3

    from music_organizer.db import session as db_session
    monkeypatch.setenv("MUSIC_ORGANIZER_DATA", str(tmp_path))
    # An "old" database without most columns: they are added, with their defaults
    con = sqlite3.connect(tmp_path / "library.db")
    con.execute("CREATE TABLE track (id INTEGER PRIMARY KEY, title VARCHAR NOT NULL)")
    con.execute("INSERT INTO track (id, title) VALUES (1, 'Old song')")
    con.commit()
    con.close()
    db_session.reset_engine()
    with db_session.get_engine().connect() as conn:
        rows = conn.exec_driver_sql("SELECT title, name_source, db_dirty FROM track ORDER BY id").all()
    with Session(db_session.get_engine()) as s:
        s.add(Track(title="New song"))
        s.commit()
    db_session.reset_engine()
    assert tuple(rows[0]) == ("Old song", "", 0)


def test_step_menus_order_and_options(env, session):
    t = Track(title="Song", db_status="not_found", cover_source="none")
    session.add(t)
    session.commit()
    from music_organizer.app import app as the_app
    with TestClient(the_app) as client:
        html = client.get("/").text
        row = html[html.index(f'id="track-{t.id}"'):]
        order = [row.index(step(x)) for x in ("No Video", "Not in DB", "Unsure Data", "No Cover")] + [row.index(">Audio File</span>")]  # (no video: nothing to download)
        assert order == sorted(order)  # Video -> Database -> Data -> Cover -> Audio File
        assert not has_action(row, "db_wrong") and not has_action(row, "db_remove")  # it has no entry
        for key in ("db_search", "db_own", "db_approve", "data_approve", "cover_upload"):
            assert has_action(row, key), key
        for key in ("data_auto", "cover_auto", "cover_none"):  # they would change nothing: no hint, no video, No Cover chosen
            assert not has_action(row, key), key
        assert 'data-tab="nodb">1<' in html and 'data-tab="notindb">1<' in html
        assert "Unresolved state <span class=\"count\" data-tab=\"fix\">1</span>" in html
        client.post(f"/tracks/{t.id}/act/db_approve")
        html = client.get("/").text
        assert 'data-tab="nodb">0<' in html and 'data-tab="dbapproved">1<' in html
        assert "Unresolved state <span class=\"count\" data-tab=\"fix\">1</span>" in html  # still has no video


def test_the_poll_draws_a_row_again_when_its_job_is_done(env, session):
    import threading

    from music_organizer import app as app_module
    t = Track(title="Song")
    session.add(t)
    session.commit()
    gate = threading.Event()

    def slow_check(ctx, ids):
        gate.wait(5)
        for tid in ids:
            with app_module.jobs.track_scope("check", tid, ctx):
                pass
        return "done"

    with TestClient(app_module.app) as client:
        app_module.jobs.submit_tracks("check", "slow", slow_check, [t.id])
        row = client.get(f"/tracks/{t.id}/row").text
        head = row.split(">")[0]
        assert "Searching…" in row and "data-pending" in head and "hx-trigger" not in head  # never a poll per row
        seq = client.get("/library-state?since=0").json()["seq"]
        assert client.get(f"/library-state?since={seq}").json()["changed"] == []
        gate.set()
        for _ in range(50):
            row = client.get(f"/tracks/{t.id}/row").text
            if "Searching…" not in row:
                break
            threading.Event().wait(0.1)
        assert "Searching…" not in row and "data-pending" not in row.split(">")[0]
        assert client.get(f"/library-state?since={seq}").json()["changed"] == [t.id]


def test_sorting_playlist_ticks_and_live_search(env, session):
    from music_organizer.db.models import Playlist, PlaylistEntry
    a, b, c = Track(title="Beta", artist="Zed"), Track(title="alpha", artist="Amy"), Track(title="Gamma", artist="")
    pl, pl2 = Playlist(name="Anime"), Playlist(name="Gym")
    session.add_all([a, b, c, pl, pl2])
    session.commit()
    from music_organizer.app import app as the_app
    with TestClient(the_app) as client:
        def order(url):
            html = client.get(url).text
            return [x for x in ("alpha", "Beta", "Gamma") if True and html.index(f">\n    {x}") >= 0] and \
                sorted(("alpha", "Beta", "Gamma"), key=lambda x: html.index(f">\n    {x}"))
        assert order("/?sort=title&dir=asc") == ["alpha", "Beta", "Gamma"]
        assert order("/?sort=title&dir=desc") == ["Gamma", "Beta", "alpha"]
        assert order("/?sort=artist&dir=asc") == ["alpha", "Beta", "Gamma"]   # empty artist last
        assert order("/?sort=artist&dir=desc") == ["Beta", "alpha", "Gamma"]  # ...in both directions
        html = client.get("/?sort=title&dir=asc").text
        assert 'href="/?sort=title&dir=desc"' in html and "Title</span> <svg class=\"i sortmark\"" in html and "#chevron-up" in html
        assert 'hx-trigger="input changed delay:300ms, search"' in html and 'id="track-rows"' in html
        # row tick boxes
        assert client.post(f"/tracks/{a.id}/playlist/{pl.id}", data={"member": "true"}).status_code == 204
        row = client.get(f"/tracks/{a.id}/row").text
        assert "Anime" in row and 'data-pls="' + str(pl.id) + '"' in row and 'summary class="plus"' in row
        client.post(f"/tracks/{a.id}/playlist/{pl.id}", data={})  # unticked
        # bulk tick boxes
        client.post("/tracks/bulk-playlist", data={"playlist_id": pl2.id, "ids": [a.id, b.id], "member": "true"})
    session.expire_all()
    members = {(e.playlist_id, e.track_id) for e in session.exec(select(PlaylistEntry))}
    assert members == {(pl2.id, a.id), (pl2.id, b.id)}


def test_sort_cycles_back_and_unsearched_hints_count_is_live(env, session):
    t = Track(title="Song")
    session.add(t)
    session.commit()
    from music_organizer.app import app as the_app
    with TestClient(the_app) as client:
        assert 'href="/?sort=title&dir=asc"' in client.get("/").text
        assert 'href="/?sort=title&dir=desc"' in client.get("/?sort=title&dir=asc").text
        html = client.get("/?sort=title&dir=desc").text
        assert '<a href="/?"><span class="thlabel">Title' in html  # third click: normal order again
        assert "<button>Search</button>" not in html and "search-icon" in html
        def unsearched():
            return client.get("/library-state").json()["counts"]["newmarks"]
        assert unsearched() == 0  # never checked isn't an unsearched hint
        client.post(f"/tracks/{t.id}/field/artist", data={"value": "lisa", "mark": "hint"})
        assert unsearched() == 1  # your hint is
        from music_organizer.app import fill_data
        session.expire_all()
        fill_data(session, session.get(Track, t.id))  # "Automatic Data" overwrites the hint
        session.commit()
        assert unsearched() == 0  # the edit is gone


def test_playlist_default_category_only_replaces_guesses(env, session):
    from music_organizer.db.models import Playlist, PlaylistEntry
    from music_organizer.services.edits import set_field
    guess = Track(title="A", category="Music", category_source="guess")
    detected = Track(title="B", category="Game", category_source="detected")
    mine = Track(title="C", category="Music")
    pl = Playlist(name="Anime songs")
    session.add_all([guess, detected, mine, pl])
    session.flush()
    set_field(session, mine, "category", "Music", lock=False)  # you chose it (✓)
    for i, t in enumerate([guess, detected, mine]):
        session.add(PlaylistEntry(playlist_id=pl.id, track_id=t.id, position=i))
    session.commit()
    from music_organizer.app import app as the_app
    with TestClient(the_app) as client:
        r = client.post(f"/playlists/{pl.id}/category", data={"category": "Anime"})
        assert "1 song updated" in r.text
        html = client.get("/playlists").text
        assert "Refresh playlists" in html and "Export now" not in html
        assert 'data-confirm="Delete playlist?"' in html and "confirm-dialog" in html  # asked in the app's own window
        assert "apply to all songs now" not in html
    session.expire_all()
    assert [session.get(Track, t.id).category for t in (guess, detected, mine)] == ["Anime", "Game", "Music"]


def test_library_state_counts_and_tab_membership_update_live(env, session):
    """The library page polls this: counts and which songs belong in the open tab follow the database."""
    t = Track(title="Lemon", artist="Kenshi Yonezu", cover_source="none")
    session.add(t)
    session.commit()
    with TestClient(app) as client:
        state = client.get("/library-state?status=nodb").json()
        assert state["counts"]["nodb"] == 1 and state["ids"] == [t.id]
        client.post(f"/tracks/{t.id}/act/db_approve")
        state = client.get("/library-state?status=nodb").json()
        assert state["counts"]["nodb"] == 0 and state["ids"] == []
        assert state["counts"][""] == 1
        assert "only happen" not in client.get("/").text and "recognised" in client.get("/").text


def test_approve_db_changes_only_the_label(env, session):
    """'Approve DB': you are done searching. The entry, the names, the search logs and the Data stay as they are; taking it
    back gives the last search's state."""
    from music_organizer.app import can_approve_db
    log = {"open": ["entry"], "log": []}
    t = Track(title="Song", db_status="matched", db_source="Deezer", db_id="deezer:1", db_dirty=True, db_note="fits",
              data_status="conflict", data_note="The video names X", incomplete=log)
    session.add(t)
    session.commit()
    with TestClient(app) as client:
        assert step("Incomplete") in client.get(f"/tracks/{t.id}/row").text
        row = client.post(f"/tracks/{t.id}/act/db_approve").text
        assert step("DB approved") in row and step("Unsure Data") in row and not has_action(row, "db_approve")
        assert 'id="search-logs"' in client.get(f"/tracks/{t.id}").text
        t, state = _state(session, t.id)
        assert state[:3] == ("matched", "deezer:1", True) and (t.incomplete, t.db_note, t.db_dirty) == (log, "fits", True)
        assert step("Incomplete") in client.post(f"/tracks/{t.id}/act/db_unapprove").text
        # a found entry is used, removed or marked wrong instead: the button isn't there and does nothing
        for status in ("matched", "doubt"):
            t = session.get(Track, t.id)
            t.db_status, t.db_dirty, t.incomplete = status, False, {}
            session.commit()
            assert not can_approve_db(t) and not has_action(client.get(f"/tracks/{t.id}/row").text, "db_approve")
            client.post(f"/tracks/{t.id}/act/db_approve")
            client.post(f"/tracks/{t.id}/reviewed", data={"value": "true"})
            client.post("/tracks/bulk", data={"ids": [t.id], "action": "db_approve"})
            assert _state(session, t.id)[1][2] is False


def test_data_flag_conflict_needs_fixing_and_can_be_approved(env, session):
    t = Track(title="Song", db_status="matched", db_source="Deezer", data_status="conflict",
              data_note="The video names A, not B")
    session.add(t)
    session.commit()
    with TestClient(app) as client:
        html = client.get("/").text
        assert 'data-tab="data">1<' in html
        assert step("Unsure Data") in html and "Artist: the video names A, not B" in html
        row = client.post(f"/tracks/{t.id}/act/data_approve").text
        assert step("Unsure Data") not in row and "Remove Data approval" in row
        assert client.get("/library-state").json()["counts"]["data"] == 0


def test_removing_a_data_approval_shows_the_same_open_fields_again(env, session):
    from music_organizer.services import verified
    t = Track(title="Homura", artist="LiSA", series="Demon Slayer", theme="ED1", year=2020, category="Anime",
              db_status="matched", db_source="Deezer", data_status="confident", hinted_fields=["year"],
              data_open={"theme": "no anime database lists this song"})
    session.add(t)
    session.commit()
    before = verified.unverified(t)
    assert "theme" in before and "title" not in before
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/act/data_approve")
        session.refresh(t)
        assert t.data_approved and not t.data_conflict and verified.unverified(t) == before
        row = client.post(f"/tracks/{t.id}/act/data_unapprove").text
    session.refresh(t)
    assert t.data_conflict and verified.unverified(t) == before
    assert step("Unsure Data") in row and "Info: no anime database lists this song" in row


def test_name_source_links_to_its_entry(env, session):
    """"name found in AnimeThemes" under the YouTube title opens the entry the names came from."""
    from music_organizer.db.models import Source
    t = Track(title="Gurenge", artist="LiSA", name_source="AnimeThemes",
              name_source_url="https://animethemes.moe/anime/kimetsu_no_yaiba")
    plain = Track(title="Unravel", artist="TK", name_source="MyAnimeList")
    session.add_all([t, plain])
    session.commit()
    for track, vid in ((t, "a"), (plain, "b")):
        src = Source(track_id=track.id, external_id=vid, url="u", title=f"{track.artist} - {track.title}", uploader="x")
        session.add(src)
        session.commit()
        track.preferred_source_id = src.id
        session.add(track)
    session.commit()
    with TestClient(app) as client:
        page = client.get("/").text
    assert 'href="https://animethemes.moe/anime/kimetsu_no_yaiba" target="_blank" rel="noopener" onclick="event.stopPropagation()"' in page
    assert "name found in MyAnimeList</span>" in page  # no link known: plain text
    plain.series_id = 101922
    assert plain.name_link == "https://anilist.co/anime/101922"  # found before links were kept: the AniList page


def test_hint_lock_and_reset_to_the_video(env, session):
    """💡 keeps the value as a search hint, 🔒 locks it, 🗑 puts back what an import of the video gives."""
    from music_organizer.db.models import Source
    t = Track(title="Gurenge", artist="LiSA")
    session.add(t)
    session.commit()
    src = Source(track_id=t.id, external_id="abc", url="u", title="LiSA - Gurenge (Official Video)", uploader="LiSA")
    session.add(src)
    session.commit()
    t.preferred_source_id = src.id
    session.add(t)
    session.commit()
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/field/artist", data={"value": "lisa", "mark": "hint"})
        client.post(f"/tracks/{t.id}/field/title", data={"value": "Red Lotus", "mark": "lock"})
        session.expire_all()
        t = session.get(Track, t.id)
        assert (t.artist, t.hinted_fields, t.locked_fields) == ("lisa", ["artist"], ["title"])
        page = client.get(f"/tracks/{t.id}").text
        assert page.count('value="reset"') >= 7  # 💡 🔒 🗑 on every field of the song page
        r = client.post(f"/tracks/{t.id}/field/title", data={"value": "", "mark": "reset", "page": "detail"},
                        follow_redirects=False)
        assert r.status_code == 303
    session.expire_all()
    t = session.get(Track, t.id)
    assert (t.title, t.locked_fields, t.hinted_fields) == ("Gurenge", [], ["artist"])


def test_check_starts_from_the_video_and_keeps_hints(env, session, monkeypatch):
    """Names written by an earlier (wrong) match are discarded before searching; a hint is searched
    with, may be corrected by the match, and stays a hint."""
    from music_organizer.app import job_check_db
    from music_organizer.db.models import ChangeLog, Source
    from music_organizer.metadata import musicdb
    t = Track(title="Music mode", artist="Amk", db_status="matched", hinted_fields=[])
    session.add(t)
    session.commit()
    src = Source(track_id=t.id, external_id="go", url="u", title="Konran-P - GAME OVER", uploader="Konran-P")
    session.add(src)
    session.commit()
    t.preferred_source_id = src.id
    session.add(t)
    session.commit()
    searched = []

    def fake(title, artist):
        searched.append((title, artist))
        return [musicdb.DbCandidate("Deezer", "deezer:9", "u", "GAME OVER", "Konran-P")]

    from dataclasses import replace

    from music_organizer.config import save_config
    save_config(replace(env, music_db_lookup=True))  # providers are faked: no network
    monkeypatch.setattr(musicdb, "PROVIDERS", [fake])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])

    class Ctx:
        job_id = 0

        def progress(self, *a):
            pass

    job_check_db(Ctx(), [t.id])
    session.expire_all()
    t = session.get(Track, t.id)
    assert searched[0] == ("GAME OVER", "Konran-P")  # the video's names, not the old match
    assert (t.title, t.artist, t.db_status, t.data_status) == ("GAME OVER", "Konran-P", "matched", "confident")
    log = list(session.exec(select(ChangeLog).where(ChangeLog.track_id == t.id, ChangeLog.kind == "field")))
    assert sorted((c.field, c.old_value, c.new_value) for c in log) == [
        ("artist", "Amk", "Konran-P"), ("title", "Music mode", "GAME OVER")]  # one entry per field


# ---------- song states: what each action does to the other states (docs/actions.md) ----------

class _Ctx:
    job_id = 0

    def progress(self, *a):
        pass


@pytest.fixture
def matched_song(env, session, monkeypatch):
    """A song a database matched: the entry's names and cover, one hint, one lock, one entry marked as wrong."""
    from music_organizer.db.models import Source
    from music_organizer.services import matching
    monkeypatch.setattr(matching, "apply_cover",
                        lambda tr, urls, source: setattr(tr, "cover_source", source) or True)
    from music_organizer import app as app_module
    monkeypatch.setattr(app_module, "request_export", lambda: None)  # no background job outliving the test
    t = Track(title="Gurenge", artist="LiSA", series="Demon Slayer", db_status="matched", db_source="Deezer",
              db_id="deezer:1", db_url="u", db_cover_url="c", data_status="confident", cover_source="database",
              cover_path="covers/1.jpg", hinted_fields=["series"], locked_fields=["year"], year="2019",
              db_rejected=["deezer:7"])
    session.add(t)
    session.commit()
    src = Source(track_id=t.id, external_id="abc", url="u", title="lisa - gurenge (Official Video)", uploader="x")
    session.add(src)
    session.commit()
    t.preferred_source_id = src.id
    session.add(t)
    session.commit()
    return t


def _state(session, track_id):
    session.expire_all()
    t = session.get(Track, track_id)
    return t, (t.db_status, t.db_id, t.user_approved, t.data_status, t.data_approved, t.cover_source)


def test_remove_db_entry_resets_names_and_cover_without_a_wrong_mark(matched_song, session):
    with TestClient(app) as client:
        row = client.post(f"/tracks/{matched_song.id}/act/db_remove").text
        assert step("Search DB") in row and step("Unsure Data") in row and step("Thumbnail") in row
        assert not has_action(row, "db_remove") and not has_action(row, "db_wrong")  # nothing left to remove
    t, state = _state(session, matched_song.id)
    assert state == ("", "", False, "", False, "youtube")
    assert (t.title, t.artist, t.series) == ("gurenge", "lisa", "Demon Slayer")  # the video's names; the hint stays
    assert t.db_rejected == ["deezer:7"] and t.hinted_fields == ["series"]
    assert t.year == "2019"  # locked by you; a year the entry gave would have left with it


def test_an_action_does_the_same_from_the_row_the_song_page_and_the_selection_bar(matched_song, session):
    """One table (app.SONG_ACTIONS): the same guard everywhere, an unknown key is no page."""
    from music_organizer.db.models import Job
    from music_organizer.services import jobs
    with TestClient(app) as client:
        assert client.post(f"/tracks/{matched_song.id}/act/nonsense").status_code == 404
        assert client.post(f"/tracks/{matched_song.id}/do/nonsense", follow_redirects=False).status_code == 404
        client.post(f"/tracks/{matched_song.id}/act/db_accept")  # its entry is sure: nothing to use
        client.post(f"/tracks/{matched_song.id}/do/db_accept")
        client.post("/tracks/bulk", data={"action": "db_accept", "ids": [matched_song.id]})
        client.post(f"/tracks/{matched_song.id}/act/data_unapprove")  # not approved: no History entry
        jobs.wait_idle()
    session.expire_all()
    assert not list(session.exec(select(Job)))
    from music_organizer.services import history
    assert not history.entries(session, matched_song.id)


def test_bulk_mark_wrong_db_entry_runs_in_the_jobs_panel(matched_song, session):
    """Many songs can take long (their names may need the anime databases): a job, the page doesn't wait."""
    from music_organizer.db.models import Job
    from music_organizer.services import jobs
    with TestClient(app) as client:
        r = client.post("/tracks/bulk", data={"action": "db_wrong", "ids": [matched_song.id]}, follow_redirects=False)
        assert r.status_code == 303
        jobs.wait_idle()
    session.expire_all()
    assert any(j.label == "Mark the DB entries of 1 song as wrong" for j in session.exec(select(Job)))
    t, state = _state(session, matched_song.id)
    assert "deezer:1" in t.db_rejected and t.title == "gurenge"


def test_mark_wrong_db_entry_is_the_same_plus_the_mark(matched_song, session):
    with TestClient(app) as client:
        row = client.post(f"/tracks/{matched_song.id}/act/db_wrong").text
        assert step("Search DB") in row and has_action(row, "db_wrong_show")  # the next search may find another
        assert f'href="/tracks/{matched_song.id}#wrong-entries"' in row and not has_action(row, "db_forget")
        page = client.get(f"/tracks/{matched_song.id}").text
        assert "Wrong DB entries" in page and "https://www.deezer.com/track/1" in page and "deezer:7" in page
        assert 'id="wrong-entries"' in page and 'href="#wrong-entries"' in page
        row = client.post(f"/tracks/{matched_song.id}/act/db_forget").text
        assert step("Search DB") in row and not has_action(row, "db_wrong_show")
    t, state = _state(session, matched_song.id)
    assert state == ("not_found", "", False, "unverified", False, "youtube")
    assert t.title == "gurenge" and t.db_rejected == [] and t.db_dirty


def test_automatic_data_overwrites_hints_and_keeps_locks(matched_song, session, env):
    """The names of the last search come back, without asking anything (tests raise when something goes online)."""
    from music_organizer.app import run_song_action
    from music_organizer.services.edits import set_field
    set_field(session, matched_song, "artist", "Aimer", origin="manual", lock=False)  # a hint
    set_field(session, matched_song, "title", "Red Lotus", origin="manual", lock=True)  # locked
    session.commit()
    run_song_action("data_auto", matched_song)
    t, state = _state(session, matched_song.id)
    assert state[:2] == ("matched", "deezer:1") and state[5] == "database"
    assert (t.title, t.artist, t.locked_fields, t.hinted_fields) == ("Red Lotus", "LiSA", ["year", "title"], [])
    assert t.db_dirty and t.db_edited  # the lock is still to be searched with
    with TestClient(app) as client:  # the lock gone too: as the search left it
        row = client.post(f"/tracks/{t.id}/field/title", data={"value": "x", "mark": "reset"}).text
    t, state = _state(session, t.id)
    assert (t.title, t.db_dirty, t.db_edited) == ("Gurenge", False, False) and step("Database") in row
    # without an entry: what the video says; a year you gave stays (only an entry has one)
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/act/db_remove")
    t, _s = _state(session, t.id)
    t.locked_fields = []
    set_field(session, t, "artist", "Aimer", origin="manual", lock=False)
    set_field(session, t, "year", "2019", origin="manual", lock=False)
    session.commit()
    run_song_action("data_auto", t)
    t, state = _state(session, t.id)
    assert (t.title, t.artist, t.hinted_fields, t.year, state[0]) == ("gurenge", "lisa", ["year"], "2019", "")
    # "Not in DB" + a hint is "Search DB"; with the hint overwritten it is "Not in DB" again
    t.db_status, t.db_dirty = "not_found", False
    session.commit()
    set_field(session, t, "artist", "Aimer", origin="manual", lock=False)
    session.commit()
    assert t.db_dirty
    run_song_action("data_auto", t)
    t, state = _state(session, t.id)
    assert (t.artist, t.hinted_fields, t.db_dirty) == ("lisa", ["year"], False)


def test_reset_song_is_like_a_fresh_import(matched_song, session):
    from music_organizer.app import job_reset
    matched_song.cover_source, matched_song.locked_fields, matched_song.user_approved = "manual", ["year"], True
    session.add(matched_song)
    session.commit()
    job_reset(_Ctx(), [matched_song.id])
    t, state = _state(session, matched_song.id)
    assert state == ("", "", False, "", False, "youtube")
    assert (t.title, t.artist, t.series) == ("gurenge", "lisa", "")
    assert (t.db_rejected, t.hinted_fields, t.locked_fields, t.year) == ([], [], [], "")
    with TestClient(app) as client:
        html = client.get("/").text
        for key in ("reset_song", "db_own", "db_wrong_show", "data_unapprove", "data_auto", "db_unapprove"):
            assert has_action(html, key), key
        box = html[html.index("<legend>Actions</legend>"):html.index("<legend>Edit data</legend>")]
        assert not has_action(html, "db_remove") and not has_action(html, "db_forget")  # only on the song page
        order = [action_at(box, key) for key in ("db_accept", "db_search", "db_own", "db_approve", "db_unapprove",
                                                 "db_wrong", "db_wrong_show", "data_auto", "data_approve",
                                                 "data_unapprove", "cover_auto", "cover_upload",
                                                 "cover_none", "download", "song_delete")]
        assert order == sorted(order)


def test_actions_box_offers_what_applies(env, session, monkeypatch):
    """The conditional buttons count the songs they are for (data-acts), and run on exactly those."""
    from music_organizer import app as app_module
    lib = env.library_path
    lib.mkdir(parents=True, exist_ok=True)
    (lib / "have.mp3").write_bytes(b"x")
    new, have, gone, bare = (Track(title=x, data_approved=x == "have") for x in ("new", "have", "gone", "bare"))
    session.add_all([new, have, gone, bare])
    session.commit()
    for t in (new, have, gone):
        session.add(Source(track_id=t.id, external_id=t.title, url=f"https://youtu.be/{t.title}", alive=t is not gone))
    session.add(AudioFile(track_id=have.id, path="have.mp3"))
    session.commit()
    ids = [t.id for t in (new, have, gone, bare)]
    acts = {i: set(app_module.bulk_actions(app_module.track_view(session, env, session.get(Track, i)))) for i in ids}

    def offered(key):
        return [i for i in ids if key in acts[i]]
    assert offered("download") == [new.id]
    assert offered("video_check") == [new.id, have.id, gone.id] and offered("video_find") == [gone.id, bare.id]
    assert offered("local_only") == [have.id] == offered("data_unapprove")
    assert offered("db_search") == ids and not offered("db_remove") and not offered("db_accept")
    queued = []
    monkeypatch.setattr(app_module.jobs, "submit_tracks", lambda kind, label, fn, ids, *a: queued.append(ids) or 1)
    with TestClient(app_module.app) as client:
        queued.clear()
        for key in ("download", "video_check", "video_find"):
            client.post("/tracks/bulk", data={"ids": ids, "action": key})
    assert queued == [offered("download"), offered("video_check"), offered("video_find")]


def test_automatic_data_and_cover_only_where_they_change_something(matched_song, session, env):
    from music_organizer import app as app_module
    from music_organizer.services.edits import set_field

    def offered(key):
        session.expire_all()
        return key in app_module.bulk_actions(app_module.track_view(session, env, session.get(Track, matched_song.id)))
    t = matched_song
    t.hinted_fields = []
    session.commit()
    assert not offered("data_auto")
    set_field(session, t, "artist", "Aimer", origin="manual", lock=True)
    session.commit()
    assert not offered("data_auto")  # locks stay
    set_field(session, t, "artist", "Aimer", origin="manual", lock=False)
    session.commit()
    assert offered("data_auto")
    app_module.run_song_action("data_auto", t)
    assert not offered("data_auto")
    t = session.get(Track, t.id)
    t.db_id, t.db_status, t.db_cover_url, t.cover_path, t.cover_source = "", "", "", "x.jpg", "youtube"
    t.locked_fields, t.hinted_fields = [], ["year"]  # stays without an entry: nothing to do
    session.commit()
    assert not offered("data_auto") and not offered("cover_auto") and offered("cover_none")
    for source, there in (("manual", True), ("none", True), ("database", True), ("youtube", False)):
        session.get(Track, t.id).cover_source = source
        session.commit()
        assert offered("cover_auto") == there, source


def test_an_approved_db_is_left_alone_by_searches(matched_song, session, env, monkeypatch):
    from dataclasses import replace

    from music_organizer.app import job_check_db
    from music_organizer.config import save_config
    from music_organizer.metadata import musicdb
    save_config(replace(env, music_db_lookup=True))
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(musicdb, "PROVIDERS",
                        [lambda t, a: [musicdb.DbCandidate("Deezer", "deezer:2", "u", "Gurenge", "LiSA", cover_url="c")]])
    with TestClient(app) as client:
        client.post(f"/tracks/{matched_song.id}/act/db_remove")
        row = client.post(f"/tracks/{matched_song.id}/act/db_approve").text
        assert step("DB approved") in row and has_action(row, "db_unapprove") and not has_action(row, "db_search")
        assert has_action(row, "data_approve")  # the names have their own approval
        assert "1 skipped (DB approved)" in job_check_db(_Ctx(), [matched_song.id])
        t, state = _state(session, matched_song.id)
        assert state == ("", "", True, "", False, "youtube") and t.title == "gurenge"
        client.post(f"/tracks/{matched_song.id}/act/db_unapprove")
        assert "1 found" in job_check_db(_Ctx(), [matched_song.id])
        assert step("Cover") in client.post(f"/tracks/{matched_song.id}/act/cover_auto").text
        client.post(f"/tracks/{matched_song.id}/act/db_remove")
        assert _state(session, matched_song.id)[1][5] == "youtube"  # automatic: it left with the entry


def test_not_in_db_goes_back_to_check_db_when_it_might_be_found(matched_song, session, env):
    from music_organizer.app import fill_data
    from music_organizer.services.edits import set_field
    from music_organizer.services.matching import forget_wrong_entries, might_be_found_now
    t = matched_song
    assert not might_be_found_now(session, t) and not t.db_dirty  # it has an entry: nothing to find
    t.db_status, t.db_id = "not_found", ""
    session.commit()
    with TestClient(app) as client:
        assert step("Not in DB") in client.get(f"/tracks/{t.id}/row").text
        assert might_be_found_now(session, t)  # e.g. it was downloaded: the audio can be listened to
        session.commit()
        row = client.get(f"/tracks/{t.id}/row").text
        assert step("Search DB") in row and "may be found now" in row
    # your hint is overwritten: still "Search DB", the other reason stands
    set_field(session, t, "artist", "Aimer", origin="manual", lock=False)
    fill_data(session, t)
    assert t.db_dirty and t.db_stale
    t.db_dirty = t.db_stale = False
    forget_wrong_entries(session, t)
    assert t.db_dirty and t.db_stale
    t.db_dirty = t.db_stale = False
    t.user_approved = True
    assert not might_be_found_now(session, t)  # approved without DB entry: left alone


def test_playlist_page_shows_states_and_saves_a_dragged_order(env, session):
    from music_organizer.db.models import Playlist, PlaylistEntry
    pl = Playlist(name="Mix")
    session.add(pl)
    tracks = [Track(title=n, artist="X") for n in ("One", "Two", "Three")]
    session.add_all(tracks)
    session.flush()
    for i, t in enumerate(tracks, start=1):
        session.add(PlaylistEntry(playlist_id=pl.id, track_id=t.id, position=i))
    session.commit()
    one, two, three = (t.id for t in tracks)

    def order() -> list[int]:
        session.expire_all()
        return [e.track_id for e in session.exec(
            select(PlaylistEntry).where(PlaylistEntry.playlist_id == pl.id).order_by(PlaylistEntry.position))]

    with TestClient(app) as client:
        page = client.get(f"/playlists/{pl.id}").text
        for label in ("No Video", "Search DB", "Unsure Data", "Missing Cover", "Audio File"):  # all five states of a new song
            assert f">{label}</span>" in page, label
        assert 'class="grip"' in page and "Move up" not in page
        assert client.post(f"/playlists/{pl.id}/order", data={"ids": [three, one, two]}).status_code == 200
        assert order() == [three, one, two]
        # a song the page didn't know yet stays at the end; unknown ids are ignored
        assert client.post(f"/playlists/{pl.id}/order", data={"ids": [two, 9999, three]}).status_code == 200
        assert order() == [two, three, one]
        assert client.post("/playlists/9999/order", data={"ids": [one]}).status_code == 404


def test_settings_page_keeps_what_it_does_not_show_and_edits_noise_words(env, session):
    from music_organizer.config import load_config, save_config
    c = load_config()
    c.folder_template, c.music_db_lookup, c.anime_lookup, c.use_descriptions = "{category}", False, False, False
    save_config(c)
    with TestClient(app) as client:
        page = client.get("/settings").text
        for gone in ("Folder template", "Replacements", 'type="checkbox"', "Most common", "Categories",
                     "filename_template__Music"):
            assert gone not in page, gone
        assert "Same language as the video title" in page and "official (music) video / audio" in page  # built-in words listed
        assert "filename_template__Anime" in page and "filename_template__Game" in page
        assert page.index("Playlist subfolder") < page.index("Preferred file type")  # right below the library folder
        assert "MyTag" in client.post("/settings/noise", data={"add": "  MyTag "}).text
        client.post("/settings/noise", data={"add": "mytag"})  # already there
        client.post("/settings/noise", data={"add": "Other Tag"})
        assert load_config().noise_words == ["MyTag", "Other Tag"]
        r = client.post("/settings", data={"library_root": c.library_root, "audio_format": "mp3", "playlist_dir": "pl",
                                           "filename_template": c.filename_template,
                                           "filename_template__Game": c.filename_templates["Game"],
                                           "anime_name_language": "english"})
        assert r.json() == {"ok": True, "renaming": False, "country": ""} and "Save</button>" not in page
        bad = client.post("/settings", data={"library_root": c.library_root, "cookies_file": "Z:/nope/cookies.txt"})
        assert bad.status_code == 400 and "cookies_file not found" in bad.json()["error"]
        new = load_config()
        # not on the page any more: unchanged by saving it
        assert (new.folder_template, new.music_db_lookup, new.anime_lookup, new.use_descriptions) == ("{category}", False, False, False)
        assert (new.playlist_dir, new.anime_name_language, new.noise_words) == ("pl", "english", ["MyTag", "Other Tag"])
        assert "MyTag" not in client.post("/settings/noise", data={"remove": "MyTag"}).text
        assert load_config().noise_words == ["Other Tag"]


def test_services_page_status_and_check_now(env, session, monkeypatch):
    import urllib.error

    from music_organizer.metadata import http
    http.reset()
    asked = []

    def fake_open(request, timeout, provider=""):
        asked.append(request.full_url)
        if "deezer" in request.full_url:
            raise urllib.error.URLError("offline")
        if "acoustid" in request.full_url:  # 'bad request' is an answer: the service is there
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", None, None)
        if "anilist" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 503, "Service Unavailable", None, None)
        return b""

    monkeypatch.setattr(http, "_open", fake_open)
    monkeypatch.setattr(http.time, "sleep", lambda _s: None)
    with TestClient(app) as client:
        page = client.get("/services").text
        assert page.count("hollow\"></span>Unknown") == len(http.SERVICES) and "calls in all" in page and "<progress" in page
        assert 'href="/services"' in page and "usage and limits" not in client.get("/settings").text
        part = client.post("/services/check").text
    assert len(set(asked)) == len(http.SERVICES)
    assert sum("anilist" in url for url in asked) == 3  # 'busy' (503) is asked again twice before it counts as down
    state = {s["provider"]: s for s in http.status_report()}
    assert (state["deezer"]["state"], state["deezer"]["note"]) == ("paused", "no connection")
    assert (state["anilist"]["state"], state["anilist"]["note"]) == ("paused", "busy or in maintenance (HTTP 503)")
    assert state["acoustid"]["state"] == "up" and state["musicbrainz"]["state"] == "up"
    assert state["musicbrainz"]["today"] == 1  # the question is counted like any call
    assert http.is_down("deezer") and not http.is_down("musicbrainz")
    assert part.count("dot\"></span>Up") == len(http.SERVICES) - 2 and part.count("dot\"></span>Down") == 2
    # the next check finds deezer answering again: its pause ends
    monkeypatch.setattr(http, "_open", lambda request, timeout, provider="": b"")
    assert http.check("deezer") is True and not http.is_down("deezer")
    http.reset()


def test_song_page_forgets_one_wrong_entry(env, session):
    t = Track(title="Lemon", artist="Kenshi Yonezu", db_status="not_found", db_rejected=["deezer:1", "deezer:2"])
    session.add(t)
    session.commit()
    with TestClient(app) as client:
        page = client.get(f"/tracks/{t.id}").text
        assert actions_in(page, "source_forget") == 2 and 'controlslist="nodownload noplaybackrate"' not in page  # no file
        client.post(f"/tracks/{t.id}/forget-entry", data={"entry": "deezer:1"})
        client.post(f"/tracks/{t.id}/forget-entry", data={"entry": "not on the list"})
    session.expire_all()
    t = session.get(Track, t.id)
    assert t.db_rejected == ["deezer:2"] and t.db_dirty and t.db_stale  # "Search DB": it may be found now


def test_song_page_shows_the_state_with_the_menus_of_the_library(env, session):
    t = Track(title="Lemon", artist="Kenshi Yonezu", db_status="not_found", db_rejected=["deezer:1"])
    session.add(t)
    session.commit()
    with TestClient(app) as client:
        page = client.get(f"/tracks/{t.id}").text
        box = page.split('id="state"')[1].split("<h3>Database</h3>")[0]
        row = client.get(f"/tracks/{t.id}/row").text
    # the same five states and the same actions as the row of the library
    for part in (box, row):
        assert part.count('<details class="menu">') == 4 and "No Audio File" not in part  # Video, Database, Data, Cover
        assert f'hx-post="/tracks/{t.id}/act/db_search"' in part and f'hx-post="/tracks/{t.id}/act/cover_none"' in part
    assert box.index("No Video") < box.index("Not in DB") < box.index("Unsure Data") < box.index("No Cover") < box.index(">Audio File</span>")
    # a row replaces itself; on the song page nothing is swapped (the page reloads) and a cover upload returns there
    assert 'hx-target="closest tr"' in row and 'name="back"' in row
    assert "closest tr" not in box and 'name="back"' not in box and box.count('hx-swap="none"') >= 6
    assert "closeMenus" in page and "location.reload()" in page


def test_song_page_has_every_action(env, session, monkeypatch):
    """Outside the State box too; what can't be used now is greyed out, with the reason."""
    from music_organizer import app as app_module
    t = Track(title="Lemon", artist="Kenshi Yonezu")
    session.add(t)
    session.commit()
    keys = ("cover_auto", "cover_upload", "cover_none", "download", "reset_song", "song_delete", "db_search", "db_own", "db_approve",
            "data_auto", "data_approve", "video_find", "video_check", "video_youtube", "local_only", "video_search", "video_add")
    queued = []
    with TestClient(app) as client:
        def page() -> str:
            html = client.get(f"/tracks/{t.id}").text
            state = html.index('id="state"')
            return html[:state] + html[html.index("<h3>Database</h3>", state):]
        html = page()
        for key in keys:
            assert has_action(html, key), key
        for why in ("the song has no video", "the song has no audio file", "none of its YouTube playlists"):
            assert f"Not possible now: {why}" in html, why
        # with a file: Re-download really downloads again
        env.library_path.mkdir(parents=True, exist_ok=True)
        (env.library_path / "a.mp3").write_bytes(b"x")
        session.add(AudioFile(track_id=t.id, path="a.mp3"))
        session.add(Source(track_id=t.id, external_id="a", url="https://youtu.be/a"))
        session.commit()
        assert "Re-download" in page() and "the song has no" not in page()
        monkeypatch.setattr(app_module, "fetch_song", lambda s, track, c, force=False: queued.append(force))
        client.post(f"/tracks/{t.id}/download")
        app_module.jobs.wait_idle()
        assert queued == [True]


def test_song_page_says_what_the_database_entries_are(env, session, monkeypatch):
    from dataclasses import replace

    from music_organizer.config import save_config
    from music_organizer.metadata import musicdb
    from music_organizer.services import matching

    t = Track(title="Lemon", artist="Kenshi Yonezu", db_status="matched", db_source="Deezer", db_id="deezer:5",
              db_rejected=["deezer:1", "deezer:2"])
    found = musicdb.DbCandidate("Deezer", "deezer:5", "https://d/5", "Lemon", "Kenshi Yonezu", 255.0, "BOOTLEG", "2017")
    matching.remember_entry(t, found)
    t.db_previews = {**t.db_previews, "deezer:1": "Lemon (Live) · Someone · 5:01", "gone": "no longer an entry"}
    matching.remember_entry(t, found)  # only the found entry and the wrong ones are kept
    assert set(t.db_previews) == {"deezer:5", "deezer:1"}
    session.add(t)
    session.commit()
    asked = []
    monkeypatch.setattr(musicdb, "fetch_entry", lambda entry: asked.append(entry) or musicdb.DbCandidate(
        "Deezer", entry, "", "Lemon <Remix>", "DJ", 61.0))
    with TestClient(app) as client:
        page = client.get(f"/tracks/{t.id}").text
        assert "Lemon · Kenshi Yonezu · BOOTLEG (2017) · 4:15" in page and "Lemon (Live) · Someone · 5:01" in page
        assert "Freeze" not in page
        # an entry from before previews were kept is read from its database as the page opens, once
        url = f"/tracks/{t.id}/entry-preview?entry=deezer%3A2"
        assert f'hx-get="{url}"' in page and page.count("entry-preview?") == 1
        assert client.get(url).text == "" and not asked  # tests are offline (music_db_lookup off)
        save_config(replace(env, music_db_lookup=True))  # the database is faked: no network
        assert client.get(url).text == "Lemon &lt;Remix&gt; · DJ · 1:01"
        assert client.get(url).text == "Lemon &lt;Remix&gt; · DJ · 1:01" and asked == ["deezer:2"]
        assert client.get(f"/tracks/{t.id}/entry-preview?entry=deezer%3A99").text == ""  # not an entry of this song


def test_show_in_explorer_quotes_only_the_path(monkeypatch):
    """A path with spaces or commas: Explorer wants /select,"path"; else it opens Documents."""
    from pathlib import PureWindowsPath
    from music_organizer import app as app_module
    started = []
    monkeypatch.setattr(app_module.sys, "platform", "win32")
    monkeypatch.setattr(app_module.procs, "popen", started.append)
    app_module.reveal_in_explorer(PureWindowsPath(r"C:\My Music\supercell, Miku - World is Mine.mp3"))
    assert started == [r'explorer /select,"C:\My Music\supercell, Miku - World is Mine.mp3"']


def test_song_jobs_skip_a_song_deleted_while_they_waited(env, session):
    """Review 2026-12-21: Download crashed on a song deleted while the job was queued."""
    from music_organizer import app as app_module
    from music_organizer.db.models import Job
    from music_organizer.services import jobs
    job_id = jobs.submit_tracks("download", "Download", app_module.job_download, [12345])
    jobs.wait_idle()
    assert session.get(Job, job_id).status == "done"


def test_reset_name_is_no_longer_yours(matched_song, session, env):
    """The row says "name from your lock / hint" only while the title or artist is one."""
    with TestClient(app) as client:
        t = session.get(Track, matched_song.id)
        session.add(Source(track_id=t.id, external_id="n", url="https://youtu.be/n", title="lisa - gurenge"))
        session.commit()

        def edit(field, mark):
            client.post(f"/tracks/{t.id}/field/{field}", data={"value": "Uwu", "mark": mark})
            session.expire_all()
            return client.get(f"/tracks/{t.id}/row").text
        assert "name from your lock" in edit("title", "lock")
        assert "name from your hint" in edit("artist", "hint")
        assert "name from your lock" in edit("artist", "reset")  # the title still is
        assert "name from your" not in edit("title", "reset") and t.name_source != "manual"


def test_bulk_edit_says_why_it_did_nothing(matched_song, session):
    with TestClient(app) as client:
        r = client.post("/tracks/bulk", data={"ids": [matched_song.id], "action": "set:variant",
                                              "value_variant": "no such variant", "back": "q=gur"})
        assert r.status_code == 200 and "Unknown version" in r.text and "?q=gur&amp;error=" not in r.text
    session.expire_all()
    assert session.get(Track, matched_song.id).variant == "original"
