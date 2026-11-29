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
        r = client.post(f"/tracks/{t.id}/field/title", data={"value": "Lemon (Remastered)"})
        assert r.status_code == 200 and "Lemon (Remastered)" in r.text and "🔒" in r.text
        r = client.post(f"/tracks/{t.id}/field/title", data={"value": ""})
        assert "can&#39;t be empty" in r.text or "can't be empty" in r.text
        r = client.post("/playlists", data={"name": "Anime"}, follow_redirects=False)
        assert r.status_code == 303
        # Pipeline buttons + selection-bar buttons
        assert "Review" in client.post(f"/tracks/{t.id}/checked").text  # toggles: was approved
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
    assert tuple(row) == ("Old song", "", 0)
