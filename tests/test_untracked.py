"""Untracked songs (services/untracked.py), importing files (importers/files.py) and the YouTube account."""
import io
import json
import urllib.error
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from mutagen.id3 import COMM, ID3, TALB, TIT2, TPE1, TXXX
from sqlmodel import select

from conftest import make_mp3
from music_organizer import app as app_module
from music_organizer.app import app
from music_organizer.metadata.covers import save_cover
from music_organizer.config import get_data_dir, load_config, local_dir, save_config
from music_organizer.db.models import AudioFile, ChangeLog, Playlist, PlaylistEntry, Source, Track, Untracked
from music_organizer.importers import files, youtube_playlist
from music_organizer.importers.youtube_playlist import ImportReport, import_entries
from music_organizer.services import jobs, untracked
from music_organizer.services.library import create_playlist, playlist_names_for
from music_organizer.sources import youtube_account

A, B, C = "aaaaaaaaaa1", "bbbbbbbbbb2", "cccccccccc3"


def entry(vid, title, channel="Some Channel"):
    return {"id": vid, "title": title, "channel": channel, "duration": 200}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """YouTube answers nothing, there are no thumbnails."""
    monkeypatch.setattr(files, "read_video", lambda url, cfg: (None, "", ""))
    monkeypatch.setattr(youtube_playlist, "fetch_image", lambda urls: None)


def song(session, env, vid=A, title="LiSA - Gurenge", with_file=True):
    pl = session.exec(select(Playlist)).first() or create_playlist(session, "Mine", "https://www.youtube.com/playlist?list=PL1")
    import_entries(session, env, [entry(vid, title)], pl, fetch_covers=False)
    t = session.exec(select(Track).join(Source, Source.track_id == Track.id).where(Source.external_id == vid)).one()
    if with_file:
        rel = f"incoming/{vid}.mp3"
        make_mp3(env.library_path / rel)
        session.add(AudioFile(track_id=t.id, path=rel, format="mp3"))
        session.flush()
        untracked.sync_track_file(session, t, env)
        session.commit()
    return t


def tagged(path, title="", artist="", album="", link="", comment=""):
    make_mp3(path)
    tags = ID3()
    for frame, text in ((TIT2, title), (TPE1, artist), (TALB, album)):
        if text:
            tags.add(frame(encoding=3, text=text))
    if link:
        tags.add(TXXX(encoding=3, desc="SOURCE_ID", text=link))
    if comment:
        tags.add(COMM(encoding=3, lang="eng", desc="", text=comment))
    tags.save(path)
    return path


def link_of(path):
    return [str(x) for x in ID3(path).getall("TXXX:SOURCE_ID")]


# ---------- the library folder ----------

def test_check_files_lists_unknown_files_and_corrects_links(env, session):
    t = song(session, env)
    f = session.exec(select(AudioFile)).one()
    mine = env.library_path / f.path
    tags = ID3(mine)
    tags["TXXX:SOURCE_ID"].text = [f"youtube:{B}"]  # another program wrote it, or an old copy was synced back
    tags.save(mine)
    tagged(env.library_path / "Other" / "x.mp3", "Lemon", "Kenshi Yonezu")
    tagged(env.library_path / ".stversions" / "old.mp3", "Old")
    (env.library_path / "broken.mp3").write_bytes(b"no audio")
    assert untracked.check_files(session, env) == (1, 1)
    assert link_of(env.library_path / session.exec(select(AudioFile)).one().path) == [f"youtube:{A}"]
    item, = untracked.listed(session, env)
    assert (item.row.key, item.row.title, item.row.artist, item.what) == ("Other/x.mp3", "Lemon", "Kenshi Yonezu", "")
    assert untracked.check_files(session, env) == (1, 0)
    (env.library_path / "Other" / "x.mp3").unlink()
    assert untracked.check_files(session, env) == (0, 0) and untracked.count(session, env) == 0
    assert t.id


def test_a_file_names_its_song(env, session):
    song(session, env)
    tagged(env.library_path / "copy.mp3", "Gurenge", "LiSA", link=f"youtube:{A}")
    moved = song(session, env, B, "Aimer - Brave Shine", with_file=False)
    tagged(env.library_path / "moved.mp3", "Brave Shine", comment=f"https://www.youtube.com/watch?v={B}")
    tagged(env.library_path / "again.mp3", "Gurenge", "LiSA")
    untracked.check_files(session, env)
    what = {i.row.key: (i.what, i.song.title) for i in untracked.listed(session, env)}
    assert what == {"copy.mp3": ("double", "Gurenge"), "moved.mp3": ("fileless", "Brave Shine"),
                    "again.mp3": ("maybe", "Gurenge")}
    assert untracked.count(session, env) == 2  # the double can't be imported
    report = ImportReport()
    t = files.import_file(session, env, env.library_path / "moved.mp3", report, rel="moved.mp3")
    assert t.id == moved.id and not report.new_track_ids
    with pytest.raises(files.AlreadyThere):
        files.import_file(session, env, env.library_path / "copy.mp3", report, rel="copy.mp3")
    assert (env.library_path / "copy.mp3").exists()


def test_an_unknown_file_is_never_overwritten(env, session):
    theirs = tagged(env.library_path / "Music" / "LiSA" / "LiSA - Gurenge.mp3", "Mine")
    before = theirs.read_bytes()
    song(session, env)
    assert theirs.read_bytes() == before
    f = session.exec(select(AudioFile)).one()
    assert f.path != "Music/LiSA/LiSA - Gurenge.mp3" and (env.library_path / f.path).exists()


# ---------- importing files ----------

def test_import_file_names_from_tags_or_file_name(env, session, tmp_path):
    a = files.import_file(session, env, tagged(tmp_path / "1.mp3", "Lemon", "Kenshi Yonezu", "Stray Sheep"), ImportReport())
    assert (a.title, a.artist, a.series) == ("Lemon", "Kenshi Yonezu", "Stray Sheep")
    b = files.import_file(session, env, make_mp3(tmp_path / "Aimer - Brave Shine.mp3"), ImportReport())
    assert (b.title, b.artist) == ("Brave Shine", "Aimer") and b.file_tags["duration"]
    assert not (tmp_path / "Aimer - Brave Shine.mp3").exists()  # (the copy; the original never was here)
    session.commit()
    # names go back to what the file said, like a video's
    from music_organizer.services.naming import start_from_video
    b.title = "Wrong"
    start_from_video(session, b, env)
    assert b.title == "Brave Shine"


def test_import_file_with_a_link_is_the_song_of_the_video(env, session, tmp_path, monkeypatch):
    asked = []

    def read_video(url, cfg):
        asked.append(url)
        return (entry(C, "Aimer - Brave Shine"), "", "") if C in url else (None, "gone", "Video unavailable")
    monkeypatch.setattr(files, "read_video", read_video)
    t = files.import_file(session, env, make_mp3(tmp_path / f"whatever [{C}].mp3"), ImportReport())
    src = session.get(Source, t.preferred_source_id)
    assert (t.title, src.external_id, src.title) == ("Brave Shine", C, "Aimer - Brave Shine")
    # the video is gone: the link stays, the names come from the tags
    t = files.import_file(session, env, tagged(tmp_path / "2.mp3", "Lemon", "Kenshi Yonezu", link=f"youtube:{B}"), ImportReport())
    src = session.get(Source, t.preferred_source_id)
    assert (t.title, src.external_id, src.video_state, src.alive) == ("Lemon", B, "gone", False)
    # "[Remastered2]" only looks like a video id: YouTube doesn't know it, so it is no link
    t = files.import_file(session, env, make_mp3(tmp_path / "LiSA - Gurenge [Remastered2].mp3"), ImportReport())
    assert t.preferred_source_id is None and len(asked) == 3


def test_import_files_page(env, session):
    song(session, env)
    batch = "0123456789abcdef"
    with TestClient(app) as client:
        data = make_mp3(local_dir() / "x.mp3").read_bytes()
        for n, name in enumerate(["LiSA - Crossing Field.mp3", "Aimer - Ref:rain.mp3"]):
            assert client.post("/import/upload", params={"batch": batch, "n": n, "name": name}, content=data).status_code == 200
        dup = tagged(local_dir() / "dup.mp3", "Gurenge", link=f"youtube:{A}").read_bytes()
        client.post("/import/upload", params={"batch": batch, "n": 2, "name": "dup.mp3"}, content=dup)
        assert client.post("/import/upload", params={"batch": batch, "n": 3, "name": "x.exe"}, content=data).status_code == 400
        assert client.post("/import/upload", params={"batch": "../../x", "n": 3, "name": "x.mp3"}, content=data).status_code == 400
        client.post("/import/files", data={"batch": batch, "new_playlist": "Folder"})
        jobs.wait_idle()
        panel = client.get("/jobs").text
    assert "Imported 2 of 3" in panel and "1 already in the library" in panel
    pl = session.exec(select(Playlist).where(Playlist.name == "Folder")).one()
    in_it = session.exec(select(Track.title).join(PlaylistEntry, PlaylistEntry.track_id == Track.id)
                         .where(PlaylistEntry.playlist_id == pl.id).order_by(PlaylistEntry.position)).all()
    assert in_it[0] == "Crossing Field" and in_it[2] == "Gurenge" and len(in_it) == 3
    assert not (local_dir() / "staging" / "import" / batch).exists()
    with TestClient(app) as client:  # the same file again, without a link: imported, and said
        client.post("/import/upload", params={"batch": batch, "n": 0, "name": "LiSA - Crossing Field.mp3"}, content=data)
        client.post("/import/files", data={"batch": batch})
        jobs.wait_idle()
        assert "1 may be in the library twice now (the same names): LiSA - Crossing Field" in client.get("/jobs").text


def test_import_untracked_files(env, session):
    """In the library folder already: renamed and tagged in place, gone from the list. A failed one stays listed."""
    tagged(env.library_path / "Downloads" / "x.mp3", "Lemon", "Kenshi Yonezu")
    tagged(env.library_path / "gone.mp3", "Gone", "Someone")
    untracked.check_files(session, env)
    rows = [r.id for r in session.exec(select(Untracked))]
    (env.library_path / "gone.mp3").unlink()
    with TestClient(app) as client:
        client.post("/import/untracked", data={"ids": rows, "new_playlist": "P"})
        jobs.wait_idle()
        panel, left = client.get("/jobs").text, client.get("/import/untracked").text
    assert "Imported 1 of 2" in panel and "the file is gone" in panel and 'name="only"' not in left
    f = session.exec(select(AudioFile)).one()
    assert f.path == "Music/Kenshi Yonezu/Kenshi Yonezu - Lemon.mp3" and (env.library_path / f.path).exists()
    assert not (env.library_path / "Downloads").exists() and playlist_names_for(session, f.track_id) == ["P"]


# ---------- the YouTube playlists ----------

def test_check_playlists_lists_new_videos_and_imports_them(env, session, monkeypatch):
    t = song(session, env, with_file=False)
    listing = [{"id": A, "title": "[Deleted video]"}, entry(B, "Aimer - Brave Shine"), {"id": C, "title": "[Private video]"}]
    monkeypatch.setattr(untracked, "fetch_playlist", lambda url, cfg: {"entries": listing})
    with TestClient(app) as client:
        assert 'class="navcount" hidden' in client.get("/import").text
        assert "every 1s" in client.post("/import/check").text.split("</section>")[0]
        jobs.wait_idle()
        page = client.get("/import").text
        assert 'title="2 untracked songs to import">2</span>' in page and "Aimer - Brave Shine" in page
        assert page.count("· checked just now") == 2 and 'hx-swap-oob="true"' in client.get("/jobs").text
        session.expire_all()
        assert session.exec(select(Source).where(Source.external_id == A)).one().video_state == "gone"
        assert len(session.exec(select(Track)).all()) == 1  # nothing was imported
        rows = {r.key: r.id for r in session.exec(select(Untracked))}
        client.post("/import/untracked", data={"only": rows[B], "ids": [rows[C]], "new_playlist": "Second"})
        jobs.wait_idle()
        assert client.get("/import/untracked").text.count('name="only"') == 2  # Import, Delete
    session.expire_all()
    new = session.exec(select(Track).where(Track.title == "Brave Shine")).one()
    assert playlist_names_for(session, new.id) == ["Mine", "Second"]
    listing[:] = [entry(A, "LiSA - Gurenge"), entry(B, "Aimer - Brave Shine")]  # C left the playlist, A is back
    r = untracked.check_playlists(session, env)
    assert r.playlists == 1 and untracked.listed(session, env) == []
    session.refresh(t)
    assert session.exec(select(Source).where(Source.external_id == A)).one().alive


AUTO_CHECK = app_module.auto_check  # (conftest switches it off)


def test_automatic_check(env, session, monkeypatch):
    """At app start and when the Import page opens: always the files, a playlist only after 6 hours. Not in the jobs panel."""
    song(session, env, with_file=False)
    read = []
    monkeypatch.setattr(untracked, "fetch_playlist", lambda url, cfg: read.append(url) or {"entries": [entry(B, "X - Y")]})
    monkeypatch.setattr(app_module, "auto_check", AUTO_CHECK)
    with TestClient(app) as client:
        jobs.wait_idle()
        assert len(read) == 1 and "Check files" not in client.get("/jobs").text
        tagged(env.library_path / "new.mp3", "New", "Someone")
        client.get("/import")
        jobs.wait_idle()
        page = client.get("/import/untracked").text
        assert len(read) == 1 and "new.mp3" in page and "X - Y" in page
        assert page.index("X - Y") < page.index("<h4>Files") < page.index("new.mp3")
        pl = session.exec(select(Playlist)).one()
        session.refresh(pl)
        pl.checked_at -= timedelta(hours=7)
        session.commit()
        client.get("/import")
        jobs.wait_idle()
        assert len(read) == 2
        assert "Re-sync" not in client.get("/playlists").text + client.get(f"/playlists/{pl.id}").text


def test_a_song_removed_from_its_playlist_is_listed(env, session, monkeypatch):
    """At once, without reading YouTube again; "Add back" only puts it back into the playlist."""
    monkeypatch.setattr(youtube_playlist, "fetch_playlist", lambda url, cfg: {
        "title": "Mine", "entries": [entry(A, "LiSA - Gurenge"), entry(B, "Aimer - Brave Shine")]})
    youtube_playlist.import_playlist(session, env, "https://www.youtube.com/playlist?list=PL1")
    pl = session.exec(select(Playlist)).one()
    assert pl.video_count == 2 and not untracked.due(pl) and untracked.listed(session, env) == []
    t = session.exec(select(Track).where(Track.title == "Gurenge")).one()
    t.title = "My name"
    src = session.get(Source, t.preferred_source_id)
    src.alive, src.video_state = False, "gone"  # found out after the playlist was read
    session.commit()
    with TestClient(app) as client:
        page = client.get(f"/playlists/{pl.id}").text
        assert page.count('data-confirm="Remove from playlist?"') == 2
        client.post(f"/playlists/{pl.id}/tracks/{t.id}/remove")
        page = client.get("/import").text
        assert "In your library, but not in this playlist:" in page and "Add back" in page
        assert 'title="1 untracked song to import">1</span>' in page
        item, = untracked.listed(session, env)
        client.post("/import/untracked", data={"only": item.row.id})
        jobs.wait_idle()
        assert "Add back" not in client.get("/import").text
        session.expire_all()
        assert playlist_names_for(session, t.id) == ["Mine"] and t.title == "My name" and not src.alive
        client.post(f"/playlists/{pl.id}/tracks/{t.id}/remove")  # again: its video is still known
        assert untracked.count(session, env) == 1
        client.post(f"/playlists/{pl.id}/delete")
    session.expire_all()
    assert session.exec(select(Untracked)).all() == []  # (the next playlist may get the same id)


def test_delete_song(env, session, monkeypatch):
    """Out of the database with everything about it; the file stays and is untracked, like the video."""
    t, other = song(session, env), song(session, env, B, "Aimer - Brave Shine")
    pl = session.exec(select(Playlist)).one()
    untracked.compare(session, pl, [entry(A, "LiSA - Gurenge"), entry(B, "Aimer - Brave Shine")])
    path = env.library_path / session.exec(select(AudioFile.path).where(AudioFile.track_id == t.id)).one()
    session.add(ChangeLog(track_id=t.id, field="title", new_value="x"))
    session.add(Source(track_id=t.id, external_id=C, url="u", suggested=True, origin="search"))
    session.commit()
    cover = get_data_dir() / save_cover(get_data_dir(), t.id, b"jpeg")
    gone, kept = t.id, other.id
    with TestClient(app) as client:
        assert 'value="delete-song"' in client.get("/").text
        client.post("/tracks/bulk", data={"action": "delete-song", "ids": [gone]})
        jobs.wait_idle()
        monkeypatch.setattr(jobs, "pending_for", lambda tid: {"check"})  # a job works on it: deleted after that
        session.expire_all()
        assert session.exec(select(Track.id)).all() == [kept] and path.exists() and not cover.exists()
        for model in (AudioFile, Source, PlaylistEntry):
            assert [r.track_id for r in session.exec(select(model))] == [kept]
        untracked.check_files(session, env)
        assert [(i.row.kind, i.what) for i in untracked.listed(session, env)] == [("video", ""), ("file", "")]
        assert 'data-confirm="Delete this song?"' in client.get(f"/tracks/{kept}").text
        r = client.post(f"/tracks/{kept}/delete", data={"back": "sort=title"}, follow_redirects=False)
        assert r.headers["location"] == "/?sort=title"
        jobs.wait_idle()
        assert "Deleted 1 song from" in client.get("/jobs").text
    session.expire_all()
    assert session.exec(select(Track)).all() == []


def test_a_playlist_read_by_an_older_version_is_due(env, session):
    song(session, env, with_file=False)
    pl = session.exec(select(Playlist)).one()
    pl.checked_at = untracked.utcnow()
    assert untracked.due(pl)
    untracked.compare(session, pl, [])
    assert pl.video_count == 0 and not untracked.due(pl)


def test_unreadable_playlist_keeps_what_was_found(env, session, monkeypatch):
    song(session, env, with_file=False)
    monkeypatch.setattr(untracked, "fetch_playlist", lambda url, cfg: {"entries": [entry(B, "X - Y")]})
    untracked.check_playlists(session, env)

    def offline(url, cfg):
        raise OSError("offline")
    monkeypatch.setattr(untracked, "fetch_playlist", offline)
    assert untracked.check_playlists(session, env).unread == ["Mine: offline"]
    assert untracked.count(session, env) == 1


def test_found_uploads_in_a_playlist(env, session):
    """A suggestion becomes its song's video; one you said is another song becomes a song of its own."""
    t = song(session, env, with_file=False)
    own = session.get(Source, t.preferred_source_id)
    own.alive, own.video_state = False, "gone"
    for vid, rejected in ((B, False), (C, True)):
        session.add(Source(track_id=t.id, external_id=vid, url="u", title="LiSA - Gurenge", suggested=True,
                           rejected=rejected, origin="search"))
    session.commit()
    pl = session.exec(select(Playlist)).one()
    untracked.compare(session, pl, [entry(B, "LiSA - Gurenge MV"), entry(C, "LiSA - Rising Hope")])
    session.commit()
    assert [(i.row.key, i.what) for i in untracked.listed(session, env)] == [(B, "upload"), (C, "")]
    r = import_entries(session, env, [entry(C, "LiSA - Rising Hope"), entry(B, "LiSA - Gurenge MV")], pl, fetch_covers=False)
    session.refresh(t)
    assert session.get(Source, t.preferred_source_id).external_id == B and r.new_video_ids == [t.id] and r.new_tracks == 1
    other = session.exec(select(Source).where(Source.external_id == C)).one()
    assert other.track_id != t.id and not other.rejected and session.get(Track, other.track_id).title == "Rising Hope"
    assert untracked.listed(session, env) == []


# ---------- "Delete" ----------

def test_delete_untracked_files(env, session):
    song(session, env)
    tagged(env.library_path / "Downloads" / "x.mp3", "Lemon", "Kenshi Yonezu")
    tagged(env.library_path / "copy.mp3", "Gurenge", "LiSA", link=f"youtube:{A}")  # can't be imported, but deleted
    changed = tagged(env.library_path / "changed.mp3", "Changed")
    stays = tagged(env.library_path / "stays.mp3", "Stays")
    untracked.check_files(session, env)
    rows = {r.key: r.id for r in session.exec(select(Untracked))}
    make_mp3(changed, 60)
    mine = env.library_path / session.exec(select(AudioFile.path)).one()
    with TestClient(app) as client:
        assert client.get("/import").text.count('formaction="/import/untracked/delete"') == 5  # 4 rows + selected
        client.post("/import/untracked", data={"only": rows["copy.mp3"]})  # nothing: the song has a file
        client.post("/import/untracked/delete", data={"ids": [rows["Downloads/x.mp3"], rows["copy.mp3"], rows["changed.mp3"]]})
        jobs.wait_idle()
        panel = client.get("/jobs").text
    assert "2 files deleted." in panel and "Not deleted (1): Changed: the file was changed since" in panel
    assert "Import 1 untracked" not in panel
    assert not (env.library_path / "Downloads").exists() and not (env.library_path / "copy.mp3").exists()
    assert changed.exists() and stays.exists() and mine.exists()
    session.expire_all()
    assert {r.key for r in session.exec(select(Untracked))} == {"changed.mp3", "stays.mp3"}
    row = session.exec(select(Untracked).where(Untracked.key == "stays.mp3")).one()
    t = Track(title="T", artist="A")
    session.add(t)
    session.flush()
    session.add(AudioFile(track_id=t.id, path="Stays.mp3"))
    with pytest.raises(ValueError):  # a song's file by now
        untracked.delete_file(session, env, row)
    assert stays.exists()


def test_delete_untracked_videos(env, session, monkeypatch):
    t = song(session, env, with_file=False)
    mine = session.exec(select(Playlist)).one()
    other = create_playlist(session, "Other", "https://www.youtube.com/playlist?list=PL2")
    untracked.compare(session, mine, [entry(A, "LiSA - Gurenge"), entry(B, "X - Y"), entry(C, "V - W")])
    untracked.compare(session, other, [entry(A, "LiSA - Gurenge")])  # the song isn't in this one
    session.commit()
    places = {"PL1": [("i1", A), ("i2", B), ("i3", C), ("i4", B)], "PL2": [("j1", A)]}
    sent, refuse = [], [""]

    def get_bytes(url, provider, *a, method=None, **kw):
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        sent.append((method, q.get("id") or q["playlistId"]))
        if method == "DELETE":
            if q["id"] == "i4":
                refuse[0] = "playlistItemNotFound"
            if refuse[0]:
                reason, refuse[0] = refuse[0], "" if refuse[0] == "playlistItemNotFound" else refuse[0]
                raise urllib.error.HTTPError(url, 403, "no", None, io.BytesIO(json.dumps(
                    {"error": {"message": "Forbidden", "errors": [{"reason": reason}]}}).encode()))
            return b""
        start = int(q.get("pageToken") or 0)  # a page: two entries
        page = places[q["playlistId"]][start:start + 2]
        return json.dumps({"items": [{"id": i, "contentDetails": {"videoId": v}} for i, v in page]}
                          | ({"nextPageToken": str(start + 2)} if len(places[q["playlistId"]]) > start + 2 else {})).encode()
    monkeypatch.setattr(youtube_account.http, "get_bytes", get_bytes)
    rows = {r.key: r.id for r in session.exec(select(Untracked))}
    with TestClient(app) as client:
        assert "data-signedin" not in client.get("/import/untracked").text
        client.post("/import/untracked/delete", data={"only": rows[B]})
        jobs.wait_idle()
        assert "X - Y: Not signed in" in client.get("/jobs").text and not sent
        env.google_client_id = env.google_client_secret = "one"
        save_config(env)
        youtube_account._save({"client_id": "one", "refresh_token": "RT"})
        monkeypatch.setattr(youtube_account, "_access", ("AT", 9e12))
        assert "data-signedin" in client.get("/import/untracked").text
        client.post("/import/untracked/delete", data={"ids": [rows[B], rows[A]]})
        jobs.wait_idle()
        assert "2 videos removed from YouTube playlists." in client.get("/jobs").text
        assert [x for m, x in sent if m == "DELETE"] == ["i2", "i4", "j1"]  # twice in it; not where its song is
        session.expire_all()
        assert {r.key: r.playlist_ids for r in session.exec(select(Untracked))} == {A: [mine.id], C: [mine.id]}
        assert session.get(Track, t.id) and playlist_names_for(session, t.id) == ["Mine"]
        sent.clear()
        untracked.compare(session, mine, [entry(A, "LiSA - Gurenge"), entry(B, "X - Y"), entry(C, "V - W")])
        session.commit()
        ids = [r.id for r in session.exec(select(Untracked).where(Untracked.key != A))]
        refuse[0] = "forbidden"
        client.post("/import/untracked/delete", data={"ids": ids})
        jobs.wait_idle()
        assert "Not deleted (2)" in client.get("/jobs").text and [m for m, _ in sent].count("DELETE") == 1
    session.expire_all()
    assert len(untracked.listed(session, env)) == 2


# ---------- your YouTube account ----------

def test_youtube_sign_in(env, session, monkeypatch):
    song(session, env, with_file=False)
    create_playlist(session, "Theirs", "https://www.youtube.com/playlist?list=PL2")
    session.commit()
    sent, enabled = [], [False]

    def get_bytes(url, provider, *a, data=None, headers=None, **kw):
        assert provider == "youtube_api"
        sent.append((url, parse_qs((data or b"").decode()), headers))
        if url == youtube_account.TOKEN:
            return json.dumps({"access_token": "AT", "expires_in": 3600, "refresh_token": "RT",
                               "scope": youtube_account.SCOPE}).encode()
        if url == youtube_account.REVOKE:
            return b"{}"
        assert headers == {"Authorization": "Bearer AT"}
        if not enabled[0]:
            raise urllib.error.HTTPError(url, 403, "Forbidden", None, io.BytesIO(json.dumps(
                {"error": {"message": "off", "errors": [{"reason": "accessNotConfigured"}]}}).encode()))
        if "/channels?" in url:
            return json.dumps({"items": [{"id": "UC1", "snippet": {"title": "My channel"}}]}).encode()
        return json.dumps({"items": [{"id": "PL1", "snippet": {"channelId": "UC1"}},
                                     {"id": "PL2", "snippet": {"channelId": "UC9"}}]}).encode()
    monkeypatch.setattr(youtube_account.http, "get_bytes", get_bytes)
    with TestClient(app) as client:
        assert "Fill in the client ID" in client.get("/app/youtube/connect").text
        client.post("/settings", data={"google_client_id": "ID", "google_client_secret": "SECRET"})
        library_settings = (env.library_path / ".libsync" / "settings.json").read_text(encoding="utf-8")
        assert "SECRET" not in library_settings and load_config().google_client_secret == "SECRET"
        to = client.get("/app/youtube/connect", follow_redirects=False).headers["location"]
        asked = {k: v[0] for k, v in parse_qs(urlsplit(to).query).items()}
        assert asked["client_id"] == "ID" and asked["redirect_uri"] == youtube_account.REDIRECT and "SECRET" not in to
        assert "wasn&#39;t started here" in client.get("/app/youtube/callback", params={"code": "c", "state": "x"}).text
        assert not sent
        page = client.get("/app/youtube/callback", params={"code": "c", "state": asked["state"]}).text
        assert "still switched off" in page and sent[0][1]["code_verifier"]
        enabled[0] = True
        status = client.post("/app/youtube/test").text
        assert "My channel" in status and "Can change: Mine" in status and "Not a playlist of this channel: Theirs" in status
        assert "My channel" in client.get("/settings?tab=computer").text
        client.post("/app/youtube/disconnect")
        assert sent[-1][0] == youtube_account.REVOKE and "Not signed in" in client.get("/app/youtube/status").text
    assert not (local_dir() / "youtube-account.json").exists()


def test_the_sign_in_belongs_to_one_google_app(env):
    env.google_client_id = env.google_client_secret = "one"
    save_config(env)
    youtube_account._save({"client_id": "one", "refresh_token": "RT"})
    assert youtube_account.account(load_config())
    env.google_client_id = "two"
    assert youtube_account.account(env) is None
