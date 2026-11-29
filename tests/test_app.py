from fastapi.testclient import TestClient
from sqlmodel import select

from music_organizer.app import app
from music_organizer.db.models import Track


def test_pages_render_and_inline_edit(env, session):
    t = Track(title="Lemon", artist="Kenshi Yonezu")
    session.add(t)
    session.commit()
    with TestClient(app) as client:
        for url in ["/", "/?status=review", "/playlists", "/import", "/settings", f"/tracks/{t.id}", "/jobs"]:
            assert client.get(url).status_code == 200, url
        assert "<input" in client.get(f"/tracks/{t.id}/edit/title").text
        r = client.post(f"/tracks/{t.id}/field/title", data={"value": "Lemon (Remastered)"})  # ✓ = guess
        assert r.status_code == 200 and "Lemon (Remastered)" in r.text and "🔒" not in r.text
        r = client.post(f"/tracks/{t.id}/field/title", data={"value": "Lemon (Remastered)", "lock": "true"})
        assert "🔒" in r.text
        r = client.post(f"/tracks/{t.id}/field/title", data={"value": ""})
        assert "can&#39;t be empty" in r.text or "can't be empty" in r.text
        r = client.post("/playlists", data={"name": "Anime"}, follow_redirects=False)
        assert r.status_code == 303
        # Pipeline buttons + selection-bar buttons
        assert client.post(f"/tracks/{t.id}/act/approve").status_code == 200
        assert client.post(f"/tracks/{t.id}/act/unapprove").status_code == 200
        r = client.get("/?status=review&q=Lemon")
        assert r.status_code == 200 and '<datalist id="labels-artist"><option value="Kenshi Yonezu">' in r.text
        assert "Cover missing" in r.text and 'href="/?status=review"' not in client.get("/settings").text
        # Each line has its own box + Apply button; only the clicked line is applied.
        client.post("/tracks/bulk", data={"ids": [t.id], "action": "set:variant", "value_variant": "Nightcore",
                                          "value_artist": "ignored", "back": "status=review"})
        client.post("/tracks/bulk", data={"ids": [t.id], "action": "set:artist", "value_artist": "Yonezu"})
        client.post("/tracks/bulk", data={"ids": [t.id], "action": "add-playlist", "playlist_id": 1})
        client.post("/tracks/bulk", data={"ids": [t.id], "action": "approve"})
        client.post("/tracks/bulk", data={"action": "download"})  # nothing selected: no-op
    session.expire_all()
    t = session.exec(select(Track)).one()
    assert (t.title, t.artist, t.variant, t.needs_review) == ("Lemon (Remastered)", "Yonezu", "nightcore", False)
    assert "Anime" in client.get("/").text


def test_migration_adds_new_columns_to_old_database(tmp_path, monkeypatch):
    import sqlite3

    from music_organizer.db import session as db_session
    monkeypatch.setenv("MUSIC_ORGANIZER_DATA", str(tmp_path))
    con = sqlite3.connect(tmp_path / "library.db")  # an "old" database without name_source
    con.execute("CREATE TABLE track (id INTEGER PRIMARY KEY, title VARCHAR NOT NULL)")
    con.execute("INSERT INTO track (id, title) VALUES (1, 'Old song')")
    con.commit()
    con.close()
    db_session.reset_engine()
    with db_session.get_engine().connect() as conn:
        row = conn.exec_driver_sql("SELECT title, name_source, needs_review FROM track").one()
    db_session.reset_engine()
    assert tuple(row) == ("Old song", "", 1)  # unconfirmed old songs go back to Review


def test_step_menus_order_and_options(env, session):
    t = Track(title="Song", needs_review=True, db_status="not_found", cover_source="none")
    session.add(t)
    session.commit()
    from music_organizer.app import app as the_app
    with TestClient(the_app) as client:
        html = client.get("/").text
        row = html[html.index(f'id="track-{t.id}"'):]
        order = [row.index(x) for x in ("Not in DB ▾", "No cover ▾", "Download</button>")]
        assert order == sorted(order)  # Database -> Cover -> Download
        assert "Song approved" not in row and "Review ▾" not in row
        for option in ("Search database", "DB approved (no entry needed)", "✕ Not in DB",
                       "Find official cover", "Use YouTube thumbnail", "Upload my own", "✕ No cover"):
            assert option in row
        assert "menu-note" not in row
        assert "Not in database <span class=\"count\">1</span>" in html
        assert "Needs fixing <span class=\"count\">1</span>" in html
        client.post(f"/tracks/{t.id}/act/approve")
        html = client.get("/").text
        assert "Not in database <span class=\"count\">0</span>" in html
        assert "Needs fixing <span class=\"count\">1</span>" in html  # still has no video


def test_rows_refresh_themselves_while_work_is_pending(env, session):
    import threading

    from music_organizer import app as app_module
    t = Track(title="Song", needs_review=True)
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
        assert "Checking…" in row and 'hx-trigger="every 1500ms"' in row  # polls while pending
        gate.set()
        for _ in range(50):
            row = client.get(f"/tracks/{t.id}/row").text
            if "Checking…" not in row:
                break
            threading.Event().wait(0.1)
        assert "Checking…" not in row and "hx-trigger" not in row.split(">")[0]  # done: stops polling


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
        assert 'href="/?sort=title&dir=desc"' in html and "Title ▲" in html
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


def test_sort_cycles_back_and_recheck_count_is_live(env, session):
    t = Track(title="Song")
    session.add(t)
    session.commit()
    from music_organizer.app import app as the_app
    with TestClient(the_app) as client:
        assert 'href="/?sort=title&dir=asc"' in client.get("/").text
        assert 'href="/?sort=title&dir=desc"' in client.get("/?sort=title&dir=asc").text
        html = client.get("/?sort=title&dir=desc").text
        assert '<a href="/?">Title' in html  # third click: normal order again
        assert "<button>Search</button>" not in html and "search-icon" in html
        assert "Recheck changed songs (1)" in client.get("/recheck-button").text
        t.db_status = "matched"
        session.add(t)
        session.commit()
        assert "Recheck changed songs (0)" in client.get("/recheck-button").text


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
        assert "Refresh playlists" in html and "Export now" not in html and "delete-dialog" in html
        assert "apply to all songs now" not in html
    session.expire_all()
    assert [session.get(Track, t.id).category for t in (guess, detected, mine)] == ["Anime", "Game", "Music"]
