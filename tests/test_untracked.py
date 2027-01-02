"""Untracked songs (services/untracked.py), importing files (importers/files.py) and the YouTube account."""
import shutil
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
from music_organizer.db.models import Action, AudioFile, ChangeLog, Playlist, PlaylistEntry, Source, Track, Untracked, utcnow
from music_organizer.services import history
from music_organizer.importers import files, youtube_playlist
from music_organizer.importers.youtube_playlist import ImportReport, import_entries
from music_organizer.metadata.tagger import read_tags
from music_organizer.services import file_info, file_types, jobs, untracked, videos
from music_organizer.services.library import audio_file_for, create_playlist, delete_song, names_source, playlist_names_for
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


def test_an_id_in_the_file_name_waits_for_youtube(env, session, tmp_path, monkeypatch):
    """YouTube doesn't respond: the song isn't imported without its video. A link in the tags is sure: it is kept."""
    batch, folder = "0123456789abcdef", local_dir() / "staging" / "import" / "0123456789abcdef"
    make_mp3(folder / "0" / f"Aimer - Brave Shine [{C}].mp3")
    monkeypatch.setattr(files, "read_video", lambda url, cfg: (None, "", ""))
    message = app_module.job_import_files(type("Ctx", (), {"progress": lambda *a: None, "job_id": 0})(), batch, [])
    assert "Imported 0 of 1" in message and "YouTube did not respond" in message
    assert not session.exec(select(Track)).all()
    # "[Remastered2]": YouTube responds that there is no such video, without saying why
    monkeypatch.setattr(files, "read_video", lambda url, cfg: (None, "gone", "This video is unavailable"))
    t = files.import_file(session, env, make_mp3(tmp_path / "LiSA - Gurenge [Remastered2].mp3"), ImportReport())
    assert (t.title, t.preferred_source_id) == ("Gurenge", None)
    monkeypatch.setattr(files, "read_video", lambda url, cfg: (None, "", ""))
    in_library = make_mp3(env.library_path / f"Aimer - Brave Shine [{C}].mp3")
    with pytest.raises(files.VideoNotChecked):
        files.import_file(session, env, in_library, ImportReport(), rel=in_library.name)
    assert in_library.exists()  # (it stays where it is)
    t = files.import_file(session, env, tagged(tmp_path / "2.mp3", "Lemon", "Kenshi Yonezu", link=f"youtube:{B}"), ImportReport())
    assert session.get(Source, t.preferred_source_id).external_id == B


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
        assert 'id="untracked-badge" class="navcount" hidden' in client.get("/import").text
        assert "every 1s" in client.post("/import/check").text.split("</section>")[0]
        jobs.wait_idle()
        page = client.get("/import").text
        assert 'title="2 untracked songs to import or remove from YouTube">2</span>' in page and "Aimer - Brave Shine" in page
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
    assert untracked.listed(session, env) == []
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
        assert page.index("X - Y") < page.index("<h4>Audio files") < page.index("new.mp3")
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
        assert 'title="1 untracked song to import or remove from YouTube">1</span>' in page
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
        assert 'value="song_delete"' in client.get("/").text
        client.post("/tracks/bulk", data={"action": "song_delete", "ids": [gone]})
        jobs.wait_idle()
        monkeypatch.setattr(jobs, "pending_for", lambda tid: {"check"})  # a job works on it: deleted after that
        session.expire_all()
        assert session.exec(select(Track.id)).all() == [kept] and path.exists() and not cover.exists()
        for model in (AudioFile, Source, PlaylistEntry):
            assert [r.track_id for r in session.exec(select(model))] == [kept]
        untracked.check_files(session, env)
        assert [(i.row.kind, i.what) for i in untracked.listed(session, env)] == [("video", ""), ("file", "")]
        assert untracked.count(session, env) == 1  # one song: its video and its file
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


def test_found_sources_in_a_playlist(env, session):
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
    assert [(i.row.key, i.what) for i in untracked.listed(session, env)] == [(B, "source"), (C, "")]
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
    assert "2 audio files deleted." in panel and "Not deleted (1): Changed: the audio file was changed since" in panel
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


# ---------- "Replace Video on YouTube" / "Replace source link locally" ----------

class FakeYouTube:
    """The playlist items of the YouTube Data API: {playlist id: [(item id, video id)]}. The daily check of every
    video (videos.list) is refused, so it changes nothing in these tests. Every playlist is the channel's own, but those
    the sign-in's file has as foreign. ended: Google ended the sign-in."""

    def __init__(self, **playlists):
        self.playlists, self.calls, self.refuse = playlists, [], {}
        self.tokens, self.ended = 0, False

    def get_bytes(self, url, provider, *a, method=None, data=None, **kw):
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        if "/youtube/v3/videos?" in url:
            raise urllib.error.HTTPError(url, 403, "no", None, io.BytesIO(json.dumps(
                {"error": {"message": "not in this test", "errors": [{"reason": "forbidden"}]}}).encode()))
        if url == youtube_account.TOKEN:
            self.tokens += 1
            if self.ended:
                raise urllib.error.HTTPError(url, 400, "no", None, io.BytesIO(b'{"error": "invalid_grant"}'))
            return json.dumps({"access_token": "AT", "expires_in": 3600}).encode()
        if "/channels?" in url:
            return json.dumps({"items": [{"id": "UC1", "snippet": {"title": "Me"}}]}).encode()
        if "/playlists?" in url:
            foreign = json.loads(youtube_account._file().read_text(encoding="utf-8")).get("foreign") or []
            return json.dumps({"items": [{"id": i, "snippet": {"channelId": "UC2" if i in foreign else "UC1"}}
                                         for i in q["id"].split(",")]}).encode()
        snippet = json.loads(data)["snippet"] if data else {}
        self.calls.append(method)
        reason = self.refuse.get("SORTED" if method == "POST" and "position" in snippet and "SORTED" in self.refuse else method)
        if reason:
            raise urllib.error.HTTPError(url, 403, "no", None, io.BytesIO(json.dumps(
                {"error": {"message": reason, "errors": [{"reason": reason}]}}).encode()))
        if method == "POST":
            items = self.playlists[snippet["playlistId"]]
            items.insert(snippet.get("position", len(items)), (f"new {snippet['playlistId']} {snippet['resourceId']['videoId']}",
                                                                 snippet["resourceId"]["videoId"]))
        elif method == "DELETE":
            for items in self.playlists.values():
                items[:] = [i for i in items if i[0] != q["id"]]
            return b""
        else:
            return json.dumps({"items": [{"id": i, "snippet": {"position": n}, "contentDetails": {"videoId": v}}
                                         for n, (i, v) in enumerate(self.playlists[q["playlistId"]])]}).encode()
        return b"{}"

    def videos(self, playlist="PL1"):
        return [v for _i, v in self.playlists[playlist]]


@pytest.fixture
def gone(session, env, monkeypatch):
    """A song whose video is gone but still in the YouTube playlist (between two others), and a source found for it."""
    from music_organizer.services import matching
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    t = song(session, env, with_file=False)
    own = session.get(Source, t.preferred_source_id)
    own.alive, own.video_state = False, "gone"
    found = Source(track_id=t.id, external_id=B, url="https://www.youtube.com/watch?v=" + B, title="LiSA - Gurenge (Audio)",
                   suggested=True, origin="search", last_checked=utcnow())
    session.add(found)
    for vid, title in (("x1", "One - Uno"), ("x2", "Two - Dos")):
        import_entries(session, env, [entry(vid, title)], session.exec(select(Playlist)).one(), fetch_covers=False)
    untracked.compare(session, session.exec(select(Playlist)).one(),
                      [entry("x1", "One - Uno"), entry(A, "[Deleted video]"), entry("x2", "Two - Dos")])
    session.commit()
    yt = FakeYouTube(PL1=[("i1", "x1"), ("i2", A), ("i3", "x2")])
    monkeypatch.setattr(youtube_account.http, "get_bytes", yt.get_bytes)
    return t, found, yt


def signed_in(env, monkeypatch):
    env.google_client_id = env.google_client_secret = "one"
    save_config(env)
    youtube_account._save({"client_id": "one", "refresh_token": "RT"})
    monkeypatch.setattr(youtube_account, "_access", ("AT", 9e12))


def test_youtube_options_are_greyed_out_without_a_working_sign_in(env, session, gone, monkeypatch):
    """Every option to act on YouTube is shown; it can only be used with a sign-in that works, and only for a
    playlist of the channel signed in."""
    t, found, yt = gone
    pl = session.exec(select(Playlist)).one()
    c = load_config()
    assert app_module.youtube_access(c).why == app_module.SIGN_IN_FIRST
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/picker/{found.id}/local")
        jobs.wait_idle()
        row = client.get(f"/tracks/{t.id}/row").text
        assert 'title="Not possible now: sign in to YouTube first' in row  # the Video menu's Replace Video on YouTube
    signed_in(env, monkeypatch)
    c = load_config()
    access = app_module.youtube_access(c)
    assert access.why == "" and access.for_playlist(pl) == ""
    youtube_account._save({"client_id": "one", "refresh_token": "RT", "problem": "Google said no", "foreign": []})
    assert "doesn't work" in app_module.youtube_access(c).why
    youtube_account._save({"client_id": "one", "refresh_token": "RT", "problem": "",
                           "foreign": [youtube_account.playlist_id(pl.origin_url)]})
    access = app_module.youtube_access(c)
    assert access.why == "" and "isn't a playlist of the channel" in access.for_playlist(pl)
    question = app_module.playlist_question(pl, "It", False, access, app_module.track_view(session, c, t))
    assert question is None or all(o["why_not"] for o in question[4])


def test_replace_song_locally_then_on_youtube(env, session, gone, monkeypatch):
    """Locally: the song says that its video isn't in the playlist, the old one is untracked. The Video menu can
    still swap it on YouTube later."""
    t, found, yt = gone
    assert untracked.listed(session, env) == []
    with TestClient(app) as client:
        window = client.post(f"/tracks/{t.id}/picker").text
        assert "Replace source link locally" in window and "isn't possible: sign in to YouTube first" in window
        assert client.post(f"/tracks/{t.id}/picker/{found.id}/local").headers["HX-Refresh"] == "true"
        jobs.wait_idle()
        session.expire_all()
        assert t.preferred_source_id == found.id and not yt.calls
        row = client.get(f"/tracks/{t.id}/row").text
        assert "Not in playlist" in row and "Replace Video on YouTube" in row
        item, = untracked.listed(session, env)
        assert (item.row.key, item.what, item.song.id, item.can_import) == (A, "replaced", t.id, False)
        assert "this song has another video now:" in client.get("/import").text and untracked.count(session, env) == 0
        # not signed in: a message, nothing changes
        assert "Not signed in" in client.post(f"/tracks/{t.id}/act/video_youtube").headers["HX-Trigger"]
        signed_in(env, monkeypatch)
        r = client.post(f"/tracks/{t.id}/act/video_youtube")
        assert "HX-Trigger" not in r.headers and "Not in playlist" not in r.text
    assert yt.videos() == ["x1", B, "x2"]
    session.expire_all()
    assert untracked.listed(session, env) == []


def test_replace_on_youtube_from_the_actions_box(env, session, gone, monkeypatch):
    """Offered (counted) only while the song's old video is still in the playlist; a job, noted in the History."""
    t, found, yt = gone
    signed_in(env, monkeypatch)

    def offered():
        session.expire_all()
        return "video_youtube" in app_module.bulk_actions(app_module.track_view(session, env, session.get(Track, t.id)))
    assert not offered()
    others = [x.id for x in session.exec(select(Track)) if x.id != t.id]
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/picker/{found.id}/local")
        jobs.wait_idle()
        assert offered()
        client.post("/tracks/bulk", data={"action": "video_youtube", "ids": [*others, t.id]})
        jobs.wait_idle()
        assert yt.videos() == ["x1", B, "x2"] and not offered()
        assert "Replaced the videos of 1/1 songs" in client.get("/jobs").text


def test_replace_song_on_youtube(env, session, gone, monkeypatch):
    t, found, yt = gone
    signed_in(env, monkeypatch)
    pl = session.exec(select(Playlist)).one()
    with TestClient(app) as client:
        yt.refuse["POST"] = "playlistItemsNotAccessible"  # refused: nothing changes here either
        window = client.post(f"/tracks/{t.id}/picker/{found.id}/youtube").text
        assert "Mine: YouTube answered: playlistItemsNotAccessible" in window and f"/picker/{found.id}/audio" in window
        session.expire_all()
        assert t.preferred_source_id != found.id and yt.videos() == ["x1", A, "x2"]
        yt.refuse.clear()
        assert client.post(f"/tracks/{t.id}/picker/{found.id}/youtube").headers["HX-Refresh"] == "true"
        jobs.wait_idle()
        assert yt.videos() == ["x1", B, "x2"]  # at the old one's place
        session.expire_all()
        assert t.preferred_source_id == found.id and "Not in playlist" not in client.get(f"/tracks/{t.id}/row").text
        assert untracked.listed(session, env) == []
    untracked.compare(session, pl, [entry("x1", "One - Uno"), entry(B, "LiSA - Gurenge (Audio)"), entry("x2", "Two - Dos")])
    session.commit()
    assert untracked.listed(session, env) == []  # the next check finds what LibSync noted


def test_replace_on_youtube_half_done(env, session, gone, monkeypatch):
    """The new video is in, the old one can't be taken out: the song has its new video, the old one is untracked.
    A playlist YouTube sorts itself takes no position."""
    t, found, yt = gone
    signed_in(env, monkeypatch)
    yt.refuse |= {"DELETE": "forbidden", "SORTED": "manualSortRequired"}
    with TestClient(app) as client:
        to = client.post(f"/tracks/{t.id}/picker/{found.id}/youtube").headers["HX-Redirect"]
        assert to.startswith(f"/tracks/{t.id}?error=") and "couldn" in client.get(to).text
        jobs.wait_idle()
    assert yt.videos() == ["x1", A, "x2", B]
    session.expire_all()
    assert t.preferred_source_id == found.id
    assert [(i.row.key, i.what) for i in untracked.listed(session, env)] == [(A, "replaced")]


def test_own_link_in_the_source_window(env, session, gone, monkeypatch):
    """A pasted link: when YouTube refuses it, it waits in the window like a found source."""
    from music_organizer import app as app_module
    t, _found, yt = gone
    signed_in(env, monkeypatch)
    monkeypatch.setattr(app_module, "read_video", lambda url, cfg: (
        {"id": C, "title": "LiSA - Gurenge MV", "extractor_key": "Youtube", "webpage_url": url}, "", ""))
    with TestClient(app) as client:
        yt.refuse["POST"] = "forbidden"
        send = {"url": "https://www.youtube.com/watch?v=" + C, "where": "youtube"}
        assert "LiSA - Gurenge MV" in client.post(f"/tracks/{t.id}/picker-link", data=send).text
        session.expire_all()
        assert session.get(Source, t.preferred_source_id).external_id == A
        yt.refuse.clear()
        assert client.post(f"/tracks/{t.id}/picker-link", data=send).headers["HX-Refresh"] == "true"
        jobs.wait_idle()
    session.expire_all()
    assert session.get(Source, t.preferred_source_id).external_id == C and yt.videos() == ["x1", C, "x2"]


def test_a_video_you_took_out_on_youtube(env, session):
    """The song stays, its Video says that it isn't in the playlist; an unread or local playlist says nothing."""
    t = song(session, env, with_file=False)
    pl = session.exec(select(Playlist)).one()
    with TestClient(app) as client:
        assert "Not in playlist" not in client.get(f"/tracks/{t.id}/row").text
        untracked.compare(session, pl, [])
        session.commit()
        assert "Not in playlist" in client.get(f"/tracks/{t.id}/row").text
        assert "Not in playlist" in client.get(f"/playlists/{pl.id}").text
        pl.origin_url = ""
        session.commit()
        assert "Not in playlist" not in client.get(f"/tracks/{t.id}/row").text


# ---------- playlists: only in LibSync, or on YouTube too; Delete Song: what to keep ----------

@pytest.fixture
def linked(session, env, monkeypatch):
    """A song in the YouTube playlist "Mine" (checked), signed in."""
    t = song(session, env)
    pl = session.exec(select(Playlist)).one()
    untracked.compare(session, pl, [entry(A, "LiSA - Gurenge")])
    session.commit()
    yt = FakeYouTube(PL1=[("i1", "x1"), ("i2", A)])
    monkeypatch.setattr(youtube_account.http, "get_bytes", yt.get_bytes)
    signed_in(env, monkeypatch)
    return t, pl, yt


def test_playlist_changes_only_in_libsync(env, session, linked):
    """The mismatch shows in the Video state, in both directions."""
    t, pl, yt = linked
    with TestClient(app) as client:
        row = client.get(f"/tracks/{t.id}/row").text
        assert "Also remove it from the YouTube playlist" in row and "Still in playlist" not in row
        client.post(f"/tracks/{t.id}/playlist/{pl.id}", data={"youtube": "false"})
        jobs.wait_idle()
        row = client.get(f"/tracks/{t.id}/row").text
        assert "Still in playlist" in row and "still in your YouTube playlist Mine" in row
        session.expire_all()
        assert [i.what for i in untracked.listed(session, env)] == ["removed"] and not yt.calls
        # back: the video is there anyway, so there is nothing to ask
        assert "Also add it" not in row
        client.post(f"/tracks/{t.id}/playlists", data={"playlist_id": pl.id, "member": "true"})
        assert "Still in playlist" not in client.get(f"/tracks/{t.id}/row").text
        # a playlist of LibSync alone: YouTube is no question
        own = create_playlist(session, "Local")
        session.commit()
        assert client.get(f"/tracks/{t.id}/row").text.count("YouTube playlist&#34;") == 1
        client.post(f"/tracks/{t.id}/playlist/{own.id}", data={"member": "true", "youtube": "true"})
        jobs.wait_idle()
    assert not yt.calls


def test_playlist_changes_on_youtube_too(env, session, linked):
    t, pl, yt = linked
    with TestClient(app) as client:
        # the playlist page
        assert "Also remove it from the YouTube playlist" in client.get(f"/playlists/{pl.id}").text
        client.post(f"/playlists/{pl.id}/tracks/{t.id}/remove", data={"youtube": "true"})
        jobs.wait_idle()
        session.expire_all()
        assert yt.videos() == ["x1"] and untracked.listed(session, env) == []
        row = client.get(f"/tracks/{t.id}/row").text
        assert "Still in playlist" not in row and "Also add it to the YouTube playlist" in row
        # the song page
        assert "data-confirm-adds" in client.get(f"/tracks/{t.id}").text
        client.post(f"/tracks/{t.id}/playlists", data={"playlist_id": pl.id, "member": "true", "youtube": "true"})
        jobs.wait_idle()
        session.expire_all()
        assert yt.videos() == ["x1", A] and playlist_names_for(session, t.id) == ["Mine"]
        assert "Not in playlist" not in client.get(f"/tracks/{t.id}/row").text
        # several songs, the Actions box
        client.post("/tracks/bulk-playlist", data={"playlist_id": pl.id, "ids": [t.id], "youtube": "true"})
        jobs.wait_idle()
        assert yt.videos() == ["x1"]
        # refused: neither there nor here; the jobs panel says why
        yt.refuse["POST"] = "forbidden"
        client.post("/tracks/bulk-playlist", data={"playlist_id": pl.id, "ids": [t.id], "member": "true", "youtube": "true"})
        jobs.wait_idle()
        assert "Nothing changed for “LiSA - Gurenge”".replace("LiSA - ", "") in client.get("/jobs").text
        assert "Not in playlist" not in client.get(f"/tracks/{t.id}/row").text
    session.expire_all()
    assert playlist_names_for(session, t.id) == [] and yt.videos() == ["x1"]


def test_local_only_song_and_its_youtube_playlist(env, session, linked):
    """Marking asks whether the video leaves the YouTube playlist, removing the mark whether it goes in again. Left
    there, the Import page lists it with a note."""
    t, pl, yt = linked
    with TestClient(app) as client:
        row = client.get(f"/tracks/{t.id}/row").text
        assert "Also remove its video from your YouTube playlist " in row
        # only here: listed, but nothing to import; no mismatch
        row = client.post(f"/tracks/{t.id}/act/local_only", data={"youtube": "false"}).text
        jobs.wait_idle()
        assert "Local only" in row and "Still in playlist" not in row and "still in your YouTube playlist Mine" in row
        session.expire_all()
        item, = untracked.listed(session, env)
        assert (item.what, item.can_import, [p.name for p in item.playlists]) == ("local", False, ["Mine"])
        assert "marked as local only" in client.get("/import/untracked").text and untracked.count(session, env) == 1
        assert playlist_names_for(session, t.id) == ["Mine"] and not yt.calls
        # the mark removed: it is in the playlist, nothing to ask
        assert "Also add its video" not in row
        client.post(f"/tracks/{t.id}/act/local_only_off")
        session.expire_all()
        assert untracked.listed(session, env) == []
        # marked again, also on YouTube
        client.post(f"/tracks/{t.id}/act/local_only", data={"youtube": "true"})
        jobs.wait_idle()
        session.expire_all()
        assert yt.videos() == ["x1"] and untracked.listed(session, env) == []
        assert playlist_names_for(session, t.id) == ["Mine"]  # LibSync's playlist keeps the song
        act = session.exec(select(Action).where(Action.key == "local_only").order_by(Action.id.desc())).first()
        assert [s["op"] for s in history.youtube_steps(session, act)] == ["remove"]
        row = client.get(f"/tracks/{t.id}/row").text
        assert "Not in playlist" not in row and "Also add its video to your YouTube playlist " in row
        # the mark removed for selected songs, and added on YouTube again
        client.post("/tracks/bulk", data={"action": "local_only_off", "ids": [t.id], "youtube": "true"})
        jobs.wait_idle()
        assert yt.videos() == ["x1", A] and "Not in playlist" not in client.get(f"/tracks/{t.id}/row").text
        youtube_account._file().unlink()  # signed out: no question about YouTube
        assert "Also remove its video from" not in client.get(f"/tracks/{t.id}/row").text


@pytest.mark.parametrize("video, asks", [("none", False), ("soundcloud", False), ("plays", True), ("gone", True)])
def test_removing_the_local_only_mark_asks_only_with_a_youtube_video(env, session, linked, video, asks):
    """A song that never had a YouTube video, in a LibSync playlist that comes from YouTube: nothing is asked and
    nothing goes to YouTube. A video that is gone: the option is greyed out and says so."""
    t, pl, yt = linked
    src = session.get(Source, t.preferred_source_id)
    untracked.compare(session, pl, [])  # not in the YouTube playlist
    yt.playlists["PL1"] = [("i1", "x1")]
    t.local_only = True
    if video == "none":
        t.preferred_source_id = None
        session.delete(src)
    elif video == "soundcloud":
        src.platform = "soundcloud"
    elif video == "gone":
        src.alive, src.video_state = False, "gone"
    session.commit()
    with TestClient(app) as client:
        row = client.get(f"/tracks/{t.id}/row").text
        assert ("Also add its video to your YouTube playlist" in row) == asks
        assert ("its video is gone" in row) == (video == "gone") and ("data-ytadd" in row) == (video == "plays")
        client.post(f"/tracks/{t.id}/act/local_only_off", data={"youtube": "true"})
        jobs.wait_idle()
        assert yt.videos() == (["x1", A] if video == "plays" else ["x1"])
        session.expire_all()
        assert not session.get(Track, t.id).local_only


def test_changing_youtube_needs_the_sign_in(env, session, linked):
    t, pl, _yt = linked
    youtube_account._file().unlink()
    with TestClient(app) as client:
        for page in (f"/tracks/{t.id}/row", f"/playlists/{pl.id}", f"/tracks/{t.id}", "/"):
            assert "sign in to YouTube first" in client.get(page).text


@pytest.mark.parametrize("bulk", [False, True])
def test_delete_song_with_its_file_and_video(env, session, linked, monkeypatch, bulk):
    t, _pl, yt = linked
    binned = []
    monkeypatch.setattr(untracked.recycle, "recycle", lambda p: (binned.append(p), p.unlink()))
    path = env.library_path / audio_file_for(session, t.id).path
    assert path.exists()
    drop = {"keep_file": "false", "keep_video": "false"}
    with TestClient(app) as client:
        page = client.get(f"/tracks/{t.id}").text
        assert "Keep the audio file" in page and "Keep the video in your YouTube playlist" in page
        if bulk:
            assert "Keep the audio files" in client.get("/").text
            client.post("/tracks/bulk", data={"action": "song_delete", "ids": [t.id], **drop})
        else:
            client.post(f"/tracks/{t.id}/delete", data=drop)
        jobs.wait_idle()
    session.expire_all()
    assert session.exec(select(Track)).all() == [] and binned == [path.resolve()] and not path.exists()
    assert yt.videos() == ["x1"]
    untracked.check_files(session, env)
    assert untracked.listed(session, env) == []


def test_delete_song_keeps_what_you_keep(env, session, linked, monkeypatch):
    """Each on its own; a file that can't be deleted stays, and the jobs panel says so."""
    t, _pl, yt = linked
    path = env.library_path / audio_file_for(session, t.id).path

    def locked(_path):
        raise OSError("in use")
    monkeypatch.setattr(untracked.recycle, "recycle", locked)
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/delete", data={"keep_file": "false", "keep_video": "true"})
        jobs.wait_idle()
        assert "in use" in client.get("/jobs").text
    session.expire_all()
    assert path.exists() and not yt.calls and session.exec(select(Track)).all() == []
    assert [i.row.key for i in untracked.listed(session, env)] == [A]


@pytest.mark.parametrize("choose", ["video", "file", "both"])
def test_a_video_and_its_file_are_imported_together(env, session, linked, choose):
    """Deleted with both kept: one song, whichever of the two you import; the video goes into all its playlists."""
    t, pl, _yt = linked
    second = create_playlist(session, "Second", "https://www.youtube.com/playlist?list=PL2")
    untracked.compare(session, second, [entry(A, "LiSA - Gurenge")])
    session.commit()
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/delete")
        untracked.check_files(session, env)
        items = {i.row.kind: i for i in untracked.listed(session, env)}
        assert len(untracked.listed(session, env)) == 2 and untracked.count(session, env) == 1
        assert [p.name for p in items["video"].playlists] == ["Mine", "Second"]  # one video: listed once
        page = client.get("/import").text
        assert page.count("they are imported together") == 2 and "data-newfile" not in page.split("<script>")[0]
        ids = [i.row.id for kind, i in items.items() if choose in (kind, "both")]
        client.post("/import/untracked", data={"ids": ids})
        jobs.wait_idle()
        panel = client.get("/jobs").text
        assert "Import 1 untracked song" in panel and "Imported 1 of 1" in panel
    session.expire_all()
    new = session.exec(select(Track)).one()
    assert playlist_names_for(session, new.id) == ["Mine", "Second"]
    assert (env.library_path / audio_file_for(session, new.id).path).exists()
    assert untracked.listed(session, env) == [] and untracked.check_files(session, env) == (0, 0)


def test_a_gone_video_gets_its_names_from_the_file(env, session, linked):
    t, pl, _yt = linked
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/delete")
        untracked.compare(session, pl, [{"id": A, "title": "[Deleted video]"}])
        session.commit()
        untracked.check_files(session, env)
        video = next(i for i in untracked.listed(session, env) if i.row.kind == "video")
        client.post("/import/untracked", data={"only": video.row.id})
        jobs.wait_idle()
    session.expire_all()
    new = session.exec(select(Track)).one()
    assert (new.title, new.artist) == ("Gurenge", "LiSA") and playlist_names_for(session, new.id) == ["Mine"]
    assert untracked.listed(session, env) == []


def test_pairs_that_dont_fit(env, session, linked):
    """A damaged file stays listed, its video is imported. A missing file doesn't undo what you did to the playlist."""
    t, pl, _yt = linked
    path = env.library_path / audio_file_for(session, t.id).path
    data = path.read_bytes()
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/delete")
        untracked.check_files(session, env)
        path.write_bytes(b"x")
        file = next(i for i in untracked.listed(session, env) if i.row.kind == "file")
        client.post("/import/untracked", data={"only": file.row.id})
        jobs.wait_idle()
        session.expire_all()
        new = session.exec(select(Track)).one()
        assert playlist_names_for(session, new.id) == ["Mine"] and audio_file_for(session, new.id) is None
        item, = untracked.listed(session, env)
        assert (item.row.kind, item.what) == ("file", "fileless")
        path.write_bytes(data)
        client.post(f"/tracks/{new.id}/playlist/{pl.id}")
        client.post("/import/untracked", data={"only": item.row.id})
        jobs.wait_idle()
    session.expire_all()
    assert audio_file_for(session, new.id) is not None and playlist_names_for(session, new.id) == []
    assert [i.what for i in untracked.listed(session, env)] == ["removed"]


def test_a_mismatch_outlives_the_video(env, session, gone, monkeypatch):
    """Video gone comes first, its menu names the mismatch; a new video doesn't touch the playlist the song isn't in."""
    t, found, yt = gone
    signed_in(env, monkeypatch)
    mine = session.exec(select(Playlist)).one()
    second = create_playlist(session, "Second", "https://www.youtube.com/playlist?list=PL2")
    untracked.compare(session, second, [entry(A, "[Deleted video]")])
    session.commit()
    yt.playlists["PL2"] = [("j1", A)]
    with TestClient(app) as client:
        row = client.get(f"/tracks/{t.id}/row").text
        assert ">Video gone" in row and "still in your YouTube playlist Second" in row and "Still in playlist" not in row
        assert client.post(f"/tracks/{t.id}/picker/{found.id}/youtube").headers["HX-Refresh"] == "true"
        jobs.wait_idle()
        assert yt.videos() == ["x1", B, "x2"] and yt.videos("PL2") == [A]
        row = client.get(f"/tracks/{t.id}/row").text
        assert ">Still in playlist" in row and "Video gone" not in row
        session.expire_all()
        assert playlist_names_for(session, t.id) == [mine.name]


# ---------- nothing becomes a second song unnoticed ----------

def test_reset_song_keeps_the_source_in_your_playlist(env, session, gone, monkeypatch):
    """Replaced on YouTube, then Reset Song: the new video is still known as this song's, not listed as a new song."""
    t, found, yt = gone
    signed_in(env, monkeypatch)
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/picker/{found.id}/youtube")
        jobs.wait_idle()
        client.post(f"/tracks/{t.id}/do/reset_song")
        jobs.wait_idle()
    session.expire_all()
    assert session.get(Source, t.preferred_source_id).external_id == A
    item, = untracked.listed(session, env)
    assert (item.row.key, item.what, item.song.id) == (B, "replaced", t.id)


def test_new_entries_that_look_alike(env, session):
    """Two sources of one song, and a file that names a third video: each says so. Another song with that title doesn't."""
    pl = create_playlist(session, "Mine", "https://www.youtube.com/playlist?list=PL1")
    untracked.compare(session, pl, [entry(A, "LiSA - Gurenge"), entry(B, "LiSA - Gurenge (Official Video)"),
                                    entry("ddddddddddd", "Someone - Gurenge")])
    session.commit()
    tagged(env.library_path / "x.mp3", "Gurenge", "LiSA", link=f"youtube:{C}")
    untracked.check_files(session, env)
    twins = {i.row.key: i.twin for i in untracked.listed(session, env)}
    assert twins == {A: "LiSA - Gurenge (Official Video)", B: "LiSA - Gurenge", "ddddddddddd": "", "x.mp3": "LiSA - Gurenge"}
    with TestClient(app) as client:
        assert client.get("/import").text.count("Looks like the same song as") == 3


def test_a_song_without_a_video_in_a_youtube_playlist(env, session, tmp_path):
    """No Video stays the label; the menu says that the YouTube playlist doesn't have the song."""
    pl = create_playlist(session, "Mine", "https://www.youtube.com/playlist?list=PL1")
    t = files.import_file(session, env, tagged(tmp_path / "x.mp3", "Lemon", "Kenshi Yonezu"), ImportReport())
    session.add(PlaylistEntry(playlist_id=pl.id, track_id=t.id, position=1))
    untracked.compare(session, pl, [])
    session.commit()
    with TestClient(app) as client:
        row = client.get(f"/tracks/{t.id}/row").text
        assert ">No Video" in row and "Not in your YouTube playlist Mine" in row
        assert client.get(f"/playlists/{pl.id}").status_code == 200


# ---------- a playlist that is private or deleted; another link ----------

def test_a_gone_playlist_is_a_local_playlist(env, session, linked, monkeypatch):
    """Only YouTube's answer counts (test_unreadable_playlist…: offline changes nothing). Readable again: as before."""
    t, pl, _yt = linked
    said = ["ERROR: [youtube:tab] PL1: YouTube said: The playlist does not exist."]

    class Ydl:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass

        def extract_info(self, url, download):
            if said:
                raise youtube_playlist.yt_dlp.utils.DownloadError(said[0])
            return {"entries": [entry(A, "LiSA - Gurenge")]}
    monkeypatch.setattr(youtube_playlist.yt_dlp, "YoutubeDL", Ydl)
    with TestClient(app) as client:
        client.post("/import/check")
        jobs.wait_idle()
        assert "Invalid link (private or deleted), so a local playlist: Mine" in client.get("/jobs").text
        assert "Invalid link" in client.get("/playlists").text and "Local playlist" in client.get("/playlists").text
        assert "Also add it to the YouTube playlist" not in client.get(f"/tracks/{t.id}").text
        assert "this YouTube playlist is private or deleted" in client.get(f"/playlists/{pl.id}").text
        assert "Not in playlist" not in client.get(f"/tracks/{t.id}/row").text
        session.expire_all()
        assert app_module._playlist_steps(session, t, pl, True) == [] == app_module._playlist_steps(session, t, pl, False)
        assert playlist_names_for(session, t.id) == ["Mine"] and untracked.listed(session, env) == []
        said[0] = "ERROR: Unable to download API page: no connection"
        r = untracked.check_playlists(session, env)
        assert r.unread and not r.gone and pl.gone  # no answer: as it was
        said.clear()
        untracked.check_playlists(session, env)
        assert not pl.gone and "Not in playlist" not in client.get(f"/tracks/{t.id}/row").text
        assert "Invalid link" not in client.get("/playlists").text and "Local playlist" not in client.get("/playlists").text


@pytest.mark.parametrize("label", ["Video gone", "Blocked here", "Members only", "Couldn't verify", "No Video"])
def test_the_video_does_not_matter_in_local_playlists(env, session, label):
    """Same label, green and dashed, nothing to resolve; as before with one linked playlist, or without its file."""
    t = song(session, env)
    linked_pl, local = session.exec(select(Playlist)).one(), create_playlist(session, "Folder")
    src = session.get(Source, t.preferred_source_id)
    if label == "No Video":
        for f in session.exec(select(AudioFile)):
            f.source_id = None
        t.preferred_source_id = None
        session.flush()
        session.delete(src)
    elif label.startswith("Couldn"):
        src.last_checked = None
    else:
        src.alive, src.video_state = False, {"Video gone": "gone", "Blocked here": "blocked", "Members only": "members"}[label]
    session.add(PlaylistEntry(playlist_id=local.id, track_id=t.id))
    session.commit()

    def video():
        """(quiet?, does the Video part make it unresolved?)"""
        session.expire_all()
        r = app_module.track_view(session, env, session.get(Track, t.id))
        return r["quiet"], r["unresolved"]
    t.db_status, t.db_dirty, t.user_approved, t.data_approved, t.cover_source, t.data_status = "matched", False, True, True, "none", ""
    session.commit()
    assert video() == (False, True)  # also in "Mine", which has a link
    linked_pl.gone = True
    session.commit()
    assert video() == (True, False)
    with TestClient(app) as client:
        page = client.get(f"/tracks/{t.id}/row").text + client.get(f"/playlists/{local.id}").text
        assert label in page and page.count("Not needed: the song has its audio file") == 2
    linked_pl.gone = False
    session.commit()
    assert video() == (False, True)
    linked_pl.origin_url = ""
    session.commit()
    assert video() == (True, False)
    (env.library_path / audio_file_for(session, t.id).path).unlink()
    assert video() == (False, True)


def test_import_into_a_playlist_name_that_exists(env, session):
    """What the Import page asks: into the playlist of that name, or into a new one, "name (2)"."""
    pl = create_playlist(session, "Folder")
    create_playlist(session, "folder (2)")
    session.commit()
    assert app_module._chosen_playlists(session, [], " folder ", "add") == [pl.id]
    assert app_module._chosen_playlists(session, [], "Folder", "") == [pl.id]
    new, = app_module._chosen_playlists(session, [], "Folder", "new")
    assert session.get(Playlist, new).name == "Folder (3)"
    batch = "0123456789abcdef"
    with TestClient(app) as client:
        data = make_mp3(local_dir() / "x.mp3").read_bytes()
        client.post("/import/upload", params={"batch": batch, "n": 0, "name": "LiSA - Crossing Field.mp3"}, content=data)
        client.post("/import/files", data={"batch": batch, "new_playlist": "Folder", "same_name": "new"})
        jobs.wait_idle()
    session.expire_all()
    t = session.exec(select(Track)).one()
    assert playlist_names_for(session, t.id) == ["Folder (4)"]


def test_change_the_link_of_a_playlist(env, session, linked, monkeypatch):
    t, pl, _yt = linked
    create_playlist(session, "Other", "https://www.youtube.com/playlist?list=PL9")
    untracked.compare(session, pl, [entry(A, "LiSA - Gurenge"), entry(B, "Old - Entry")])
    session.commit()
    read = []
    monkeypatch.setattr(untracked, "fetch_playlist", lambda url, cfg: read.append(url) or {"entries": [entry(A, "LiSA - Gurenge"), entry(C, "X - Y")]})
    with TestClient(app) as client:
        post = lambda url: client.post(f"/playlists/{pl.id}/link", data={"url": url}).text  # noqa: E731
        assert "isn&#39;t the link of a YouTube playlist" in post("https://example.com/x")
        assert "already has that link" in post("https://music.youtube.com/playlist?list=PL9&si=x")
        post("https://www.youtube.com/playlist?list=PL1&si=abc")  # the same one
        session.expire_all()
        assert pl.origin_url.endswith("list=PL1") and pl.checked_at and not read
        post("https://youtube.com/watch?v=x&list=PLcopy")
        jobs.wait_idle()
        session.expire_all()
        assert pl.origin_url == "https://www.youtube.com/playlist?list=PLcopy" and pl.origin_url in read
        assert sorted(r.key for r in session.exec(select(Untracked).where(Untracked.kind == "video"))) == [A, C]
        assert "Not in playlist" not in client.get(f"/tracks/{t.id}/row").text
        post("")  # a local playlist
        jobs.wait_idle()
        session.expire_all()
        assert pl.origin_url == "" and playlist_names_for(session, t.id) == ["Mine"]
        assert "Not in playlist" not in client.get(f"/tracks/{t.id}/row").text


# ---------- what LibSync notes in the file ----------

def replaced_song(session, env):
    """A song that uses another video (B) now, with the file of its old one (A), a lock, a hint and a database entry."""
    t = song(session, env)
    own = session.get(Source, t.preferred_source_id)
    audio_file_for(session, t.id).source_id = own.id
    own.alive, own.video_state = False, "gone"
    new = Source(track_id=t.id, external_id=B, url="https://www.youtube.com/watch?v=" + B, title="Gurenge (Audio)",
                 uploader="Other", duration=201, origin="search", replacement=True)
    session.add(new)
    session.flush()
    t.preferred_source_id = new.id
    t.title, t.artist, t.series, t.theme, t.year = "Gurenge 紅蓮華", "LiSA", "Kimetsu no Yaiba", "OP1", "2019"
    t.locked_fields, t.hinted_fields, t.data_approved = ["title"], ["artist"], True
    t.db_status, t.db_source, t.db_id, t.db_url = "matched", "Deezer", "deezer:1", "https://www.deezer.com/track/1"
    t.db_rejected, t.data_status = ["itunes:9"], "confident"
    untracked.sync_track_file(session, t, env)
    session.commit()
    return t


def state(session, t):
    names = ("title", "artist", "series", "theme", "year", "category", "variant", *file_info.KEPT)
    f = audio_file_for(session, t.id)
    return ({n: getattr(t, n) for n in names},
            [(s.external_id, s.title, s.uploader, s.duration, s.origin, s.replacement, s.video_state, s.alive)
             for s in session.exec(select(Source).where(Source.track_id == t.id).order_by(Source.external_id))],
            session.get(Source, t.preferred_source_id).external_id, session.get(Source, f.source_id).external_id,
            names_source(session, t).external_id)


@pytest.mark.parametrize("youtube_answers", [True, False])
@pytest.mark.parametrize("choose", ["video", "file"])
def test_delete_and_import_again_is_the_same_song(env, session, monkeypatch, youtube_answers, choose):
    t = replaced_song(session, env)
    pl = session.exec(select(Playlist)).one()
    untracked.compare(session, pl, [entry(A, "[Deleted video]")])
    session.commit()
    monkeypatch.setattr(untracked, "fetch_playlist", lambda url, cfg: {"entries": [entry(A, "[Deleted video]")]})
    if youtube_answers:
        monkeypatch.setattr(files, "read_video", lambda url, cfg: (entry(B, "Gurenge (Audio)", "Other") | {"duration": 201}, "", ""))
    before, old_id = state(session, t), t.id
    searched = []
    monkeypatch.setattr(app_module, "job_check_db", lambda ctx, ids, *a: searched.extend(ids) or "")
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/delete", data={"keep_file": "true", "keep_video": "true"})
        jobs.wait_idle()
        session.expire_all()
        assert session.exec(select(Track)).all() == []
        client.post("/import/check")
        jobs.wait_idle()
        session.expire_all()
        items = {i.row.kind: i for i in untracked.listed(session, env)}
        # the file names B, the playlist has A: still one song
        assert set(items) == {"video", "file"} and untracked.count(session, env) == 1
        assert items["video"].other.id == items["file"].row.id and not items["video"].twin and not items["file"].twin
        cfg = load_config()
        cfg.music_db_lookup = True
        save_config(cfg)
        client.post("/import/untracked", data={"only": str(items[choose].row.id)})
        jobs.wait_idle()
    session.expire_all()
    again = session.exec(select(Track)).one()
    assert state(session, again) == before and playlist_names_for(session, again.id) == ["Mine"]
    assert searched == [] and (again.id, old_id)
    assert not [i for i in untracked.listed(session, env) if i.can_import]


def test_the_notes_follow_the_song(env, session):
    """A file from before gets them at the next check; so does every change that isn't written at once (a lock)."""
    t = song(session, env)
    path = env.library_path / audio_file_for(session, t.id).path
    tags = ID3(path)
    tags.delall("TXXX:LIBSYNC")
    tags.save(path, v2_version=3)
    assert untracked.check_files(session, env) == (0, 1) and untracked.check_files(session, env) == (0, 0)
    t.locked_fields = ["artist"]
    session.add(t)
    session.commit()
    assert untracked.check_files(session, env) == (0, 1) and untracked.check_files(session, env) == (0, 0)
    assert file_info.unpack(read_tags(path).info)["song"]["locked_fields"] == ["artist"]


def test_a_song_that_is_there_stays_as_it_is(env, session, tmp_path):
    """The file of a song the library has (its old video): it becomes its file, the database is right."""
    t = replaced_song(session, env)
    copy = tmp_path / "copy.mp3"
    copy.write_bytes((env.library_path / audio_file_for(session, t.id).path).read_bytes())
    delete_song(session, t)
    session.commit()
    mine = song(session, env, with_file=False)  # A, imported from the playlist
    report = ImportReport()
    assert files.import_file(session, env, copy, report).id == mine.id and not report.new_track_ids
    assert (mine.title, mine.locked_fields, mine.db_status) == ("Gurenge", [], "")
    assert session.get(Source, mine.preferred_source_id).external_id == A
    assert session.get(Source, audio_file_for(session, mine.id).source_id).external_id == A
    assert session.exec(select(Source).where(Source.external_id == B)).one().track_id == mine.id  # known now


@pytest.mark.parametrize("text", ["", "x", "[]", '{"v":1}', '{"v":1,"song":5,"sources":{"a":1},"audio":3}',
    '{"v":1,"song":{"locked_fields":["id","title",4],"db_url":"javascript:x","locked":"yes","series_id":"1","theme":7},'
    '"sources":[1,{"id":5},{"id":"web:1","url":"file:///c"},{"id":"youtube:ddddddddddd","length":"long","title":[]}]}'])
def test_notes_nobody_can_trust(env, session, tmp_path, text):
    path = tagged(tmp_path / "x.mp3", "Lemon", "Kenshi Yonezu")
    tags = ID3(path)
    tags.add(TXXX(encoding=3, desc="LIBSYNC", text=text))
    tags.save(path)
    t = files.import_file(session, env, path, ImportReport())
    session.commit()
    assert (t.title, t.artist, t.db_url, t.series_id, t.theme) == ("Lemon", "Kenshi Yonezu", "", None, "")
    assert t.locked_fields == (["title"] if "locked_fields" in text else [])
    assert [s.external_id for s in session.exec(select(Source))] == (["ddddddddddd"] if "ddd" in text else [])


# ---------- the source window: keep or overwrite the file ----------

@pytest.mark.parametrize("fails", [False, True])
def test_overwrite_the_file(env, session, gone, monkeypatch, fails):
    from music_organizer.sources import download
    t, found, _yt = gone
    own = t.preferred_source_id
    make_mp3(env.library_path / "old.mp3")
    session.add(AudioFile(track_id=t.id, path="old.mp3", format="mp3", source_id=own, fingerprint="1:x"))
    session.commit()
    binned = []
    monkeypatch.setattr(download.recycle, "recycle", lambda p: (binned.append(p.read_bytes()), p.unlink()))
    old_bytes = (env.library_path / "old.mp3").read_bytes()

    def fetch(url, cfg, cookies, outtmpl, **kw):
        if fails:
            raise download.yt_dlp.utils.DownloadError("no connection")
        make_mp3(outtmpl and type(env.library_path)(outtmpl % {"id": B, "ext": "mp3"}), 77)
        return {"id": B, "title": "LiSA - Gurenge (Audio)"}
    def ffmpeg(args, timeout):  # (converts nothing: a copy)
        shutil.copyfile(args[args.index("-i") + 1], args[-1])
        return file_types.procs.subprocess.CompletedProcess(args, 0, None, b"")
    monkeypatch.setattr(file_types.procs, "run_stoppable", ffmpeg)
    monkeypatch.setattr(download, "download", fetch)
    monkeypatch.setattr(download, "ffmpeg_available", lambda cfg: True)
    monkeypatch.setattr(download, "usable_preview", lambda src, cfg: None)
    monkeypatch.setattr(download, "fetch_image", lambda urls: None)
    with TestClient(app) as client:
        window = client.post(f"/tracks/{t.id}/picker").text
        assert f'src="/audio/{t.id}"' in window and "Keep my audio file" in window and "Overwrite it" in window
        client.post(f"/tracks/{t.id}/picker/{found.id}/local", data={"overwrite": "true"})
        jobs.wait_idle()
        assert ("the old one is still there" in client.get("/jobs").text) == fails
        page = client.get(f"/tracks/{t.id}").text
        assert page.count("Your file</span>") == 1
    session.expire_all()
    f = audio_file_for(session, t.id)
    assert t.preferred_source_id == found.id and (env.library_path / f.path).exists()
    if fails:
        assert f.source_id == own and binned == []
    else:  # the old file is kept for the Undo (on this computer), not in the Recycle Bin
        assert f.source_id == found.id and f.fingerprint is None and binned == []
        kept = list((history.kept_dir("files")).iterdir())
        assert len(kept) == 1 and len(kept[0].read_bytes()) >= len(old_bytes)  # (renamed and tagged before)
        assert (env.library_path / f.path).stat().st_size > 77 * 417 and "old.mp3" not in f.path
        # Undo: the old video and the old file again; the new file is kept in its turn (for a redo)
        act = session.exec(select(Action).where(Action.key == "video_local")).one()
        with TestClient(app) as client:
            client.post(f"/tracks/{t.id}/history/{act.id}/undo")
            jobs.wait_idle()
        session.expire_all()
        f = audio_file_for(session, t.id)
        assert session.get(Track, t.id).preferred_source_id == own and f.source_id == own and f.fingerprint == "1:x"
        assert (env.library_path / f.path).is_file() and len(list(history.kept_dir("files").iterdir())) == 1
        undo = session.exec(select(Action).where(Action.undo_of == act.id)).one()
        with TestClient(app) as client:  # redo: the new one again
            client.post(f"/tracks/{t.id}/history/{undo.id}/undo")
            jobs.wait_idle()
        session.expire_all()
        f = audio_file_for(session, t.id)
        assert f.source_id == found.id and (env.library_path / f.path).stat().st_size > 77 * 417


def test_keep_the_file_remembers_where_it_came_from(env, session, gone, monkeypatch):
    t, found, _yt = gone
    own = t.preferred_source_id
    make_mp3(env.library_path / "old.mp3")
    session.add(AudioFile(track_id=t.id, path="old.mp3", format="mp3", source_id=own))
    session.commit()
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/picker/{found.id}/local", data={"overwrite": "false"})
        jobs.wait_idle()
    session.expire_all()
    assert t.preferred_source_id == found.id and audio_file_for(session, t.id).source_id == own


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
        assert "My channel" in status and status.index("LibSync can change this playlist") < status.index("Mine") \
            < status.index("LibSync can't change this playlist") < status.index("Theirs")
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


def test_owners_are_read_for_a_new_playlist_and_kept_by_its_id(env, session, monkeypatch):
    """An imported playlist, or one with a new link: whose it is is asked once. A new name changes nothing."""
    pl = create_playlist(session, "Theirs", "https://www.youtube.com/playlist?list=PL2")
    session.commit()
    signed_in(env, monkeypatch)
    asked = []

    def call(cfg, what, params, **_kw):
        asked.append(what)
        if what == "channels":
            return {"items": [{"id": "UC1", "snippet": {"title": "Me"}}]}
        return {"items": [{"id": i, "snippet": {"channelId": "UC1" if i == "PL1" else "UC9"}} for i in params["id"].split(",")]}
    monkeypatch.setattr(youtube_account, "call", call)
    assert app_module.youtube_access(load_config()).for_playlist(pl) == ""  # not known yet
    app_module.read_owners(only_unknown=True)
    app_module.read_owners(only_unknown=True)
    assert asked == ["channels", "playlists"]  # known now
    pl.name = "Another name"
    session.add(pl)
    session.commit()
    assert "isn't a playlist of the channel" in app_module.youtube_access(load_config()).for_playlist(pl)
    assert app_module.account_view(youtube_account.account(load_config()))["foreign"] == ["Another name"]
    untracked.change_link(session, pl, "https://www.youtube.com/playlist?list=PL1")
    session.commit()
    assert app_module.youtube_access(load_config()).for_playlist(pl) == ""
    monkeypatch.setattr(untracked, "check_playlists", lambda *_a: untracked.PlaylistsReport())
    monkeypatch.setattr(app_module.videos, "account_check_due", lambda: False)
    app_module.job_check_untracked(NO_PANEL, True)  # what a new link starts
    assert youtube_account.account(load_config())["editable"] == ["PL1"]


def test_an_ended_sign_in_shows_on_every_page_until_closed(env, session, monkeypatch):
    """Signing in is optional: who never did, or signed out, never sees it."""
    with TestClient(app) as client:
        assert "sign-in has ended" not in client.get("/playlists").text + client.get("/app/youtube/notice").text
        signed_in(env, monkeypatch)
        assert "sign-in has ended" not in client.get("/playlists").text
        youtube_account._save({"client_id": "one", "refresh_token": "RT", "problem": "over", "ended": True})
        assert "sign-in has ended" in client.get("/playlists").text
        assert "sign-in has ended" in client.get("/app/youtube/notice").text
        assert "sign in again" in app_module.youtube_access(load_config()).why
        client.post("/app/youtube/notice/close")
        assert "sign-in has ended" not in client.get("/playlists").text
        assert "sign in again" in app_module.youtube_access(load_config()).why  # closed, still ended
        youtube_account._save({"client_id": "one", "refresh_token": "RT", "problem": "over", "ended": True})
        youtube_account._file().unlink()  # signed out
        assert "sign-in has ended" not in client.get("/playlists").text


# ---------- every video, through the YouTube account ----------

D, E, F = "dddddddddd4", "eeeeeeeeee5", "ffffffffff6"


def video_api(monkeypatch, answers, asked=None):
    """The YouTube Data API's videos.list: answers = {id: item fields}; an id not in it isn't returned (deleted).
    Whose playlists they are isn't answered."""
    def get_bytes(url, provider, **kw):
        if "/channels?" in url:
            raise OSError("offline")
        q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert "/youtube/v3/videos?" in url and q["part"] == "status,contentDetails"
        if asked is not None:
            asked.append(q["id"].split(","))
        return json.dumps({"items": [{"id": vid} | answers[vid] for vid in q["id"].split(",") if vid in answers]}).encode()
    monkeypatch.setattr(youtube_account.http, "get_bytes", get_bytes)


class _NoPanel:
    def progress(self, *_):
        pass


NO_PANEL = _NoPanel()  # a job context outside the job worker
FINE = {"status": {"uploadStatus": "processed", "privacyStatus": "public"}, "contentDetails": {}}


def test_check_with_account_sees_every_video(env, session, monkeypatch):
    from music_organizer.services import videos
    signed_in(env, monkeypatch)
    songs = {vid: song(session, env, vid, f"Artist {vid[0]} - Title {vid[0]}", with_file=False) for vid in (A, B, C, D, E)}
    src = {s.external_id: s for s in session.exec(select(Source))}
    src[C].alive, src[C].video_state = False, "members"   # the API can't see this: it stays
    src[E].alive, src[E].video_state = False, "gone"      # back again
    session.add(Source(track_id=songs[A].id, external_id=F, url="u", suggested=True, origin="search"))  # not asked
    session.commit()
    asked = []
    video_api(monkeypatch, {A: FINE, C: FINE, E: FINE,
                            D: {"status": FINE["status"], "contentDetails": {"contentRating": {"ytRating": "ytAgeRestricted"}}}},
              asked)
    assert videos.account_check_due()
    newly_dead = videos.check_with_account(session, env)
    session.commit()
    assert newly_dead == ["Artist b - Title b"] and asked == [[A, B, C, D, E]]
    session.expire_all()
    state = {s.external_id: (s.alive, s.video_state) for s in session.exec(select(Source)) if not s.suggested}
    assert state == {A: (True, ""), B: (False, "gone"), C: (False, "members"), D: (True, "age"), E: (True, "")}
    assert videos.dead_now(session, session.get(Track, songs[B].id)) and not videos.account_check_due()


def test_check_with_account_private_and_rejected(env, session, monkeypatch):
    from music_organizer.services import videos
    signed_in(env, monkeypatch)
    for vid in (A, B):
        song(session, env, vid, f"Artist {vid[0]} - Title {vid[0]}", with_file=False)
    video_api(monkeypatch, {A: {"status": {"uploadStatus": "processed", "privacyStatus": "private"}},
                            B: {"status": {"uploadStatus": "rejected", "rejectionReason": "copyright"}}})
    videos.check_with_account(session, env)
    session.commit()
    reasons = {s.external_id: (s.video_state, s.unavailable_reason) for s in session.exec(select(Source))}
    assert reasons == {A: ("gone", "YouTube: private video"), B: ("gone", "YouTube: rejected (copyright)")}


def test_untracked_check_asks_the_account_once_a_day(env, session, monkeypatch):
    t = song(session, env, A, with_file=False)
    monkeypatch.setattr(untracked, "fetch_playlist", lambda url, cfg: {"entries": [entry(A, "LiSA - Gurenge")]})
    asked = []
    video_api(monkeypatch, {}, asked)  # A is deleted, though the (stale) playlist listing still shows it
    app_module.job_check_untracked(NO_PANEL, True)
    assert asked == []  # not signed in: only the playlist
    signed_in(env, monkeypatch)
    msg = app_module.job_check_untracked(NO_PANEL, True)
    assert asked == [[A]] and "Newly unavailable: LiSA - Gurenge" in msg
    app_module.job_check_untracked(NO_PANEL, True)
    assert len(asked) == 1  # once a day
    app_module.job_check_untracked(NO_PANEL, False)  # "Check now": always
    assert len(asked) == 2
    session.expire_all()
    assert videos.dead_now(session, session.get(Track, t.id))


def test_untracked_check_account_refused_changes_nothing(env, session, monkeypatch):
    from music_organizer.services import videos
    song(session, env, A, with_file=False)
    signed_in(env, monkeypatch)
    monkeypatch.setattr(untracked, "fetch_playlist", lambda url, cfg: {"entries": [entry(A, "LiSA - Gurenge")]})

    def refuse(url, provider, **kw):
        raise urllib.error.HTTPError(url, 403, "no", None, io.BytesIO(json.dumps(
            {"error": {"message": "quota", "errors": [{"reason": "quotaExceeded"}]}}).encode()))
    monkeypatch.setattr(youtube_account.http, "get_bytes", refuse)
    msg = app_module.job_check_untracked(NO_PANEL, True)
    assert "couldn't be checked through your YouTube account: The YouTube Data API limit is used up" in msg
    assert session.exec(select(Source)).one().alive and videos.account_check_due()


def test_check_with_account_country_blocks(env, session, monkeypatch):
    """Blocked: judged for the country setting, else this computer's; with neither known, a block found before stays."""
    from music_organizer import config
    from music_organizer.services import videos
    signed_in(env, monkeypatch)
    for vid in (A, B, C, D):
        song(session, env, vid, f"Artist {vid[0]} - Title {vid[0]}", with_file=False)
    src = {s.external_id: s for s in session.exec(select(Source))}
    src[D].alive, src[D].video_state = False, "blocked"  # yt-dlp found it blocked
    session.commit()
    answers = {A: {"status": FINE["status"], "contentDetails": {"regionRestriction": {"allowed": ["US", "CA"]}}},
               B: {"status": FINE["status"], "contentDetails": {"regionRestriction": {"blocked": ["DE"]}}},
               C: {"status": FINE["status"], "contentDetails": {"regionRestriction": {"blocked": ["FR"]}}},
               D: FINE}
    video_api(monkeypatch, answers)
    monkeypatch.setattr(config, "windows_country", lambda: "")
    env.country = ""
    videos.check_with_account(session, env)  # no country known: no block is judged, D stays blocked
    state = lambda: {s.external_id: s.video_state for s in session.exec(select(Source))}  # noqa: E731
    assert state() == {A: "", B: "", C: "", D: "blocked"}
    monkeypatch.setattr(config, "windows_country", lambda: "DE")  # this computer's country
    assert videos.check_with_account(session, env) == ["Artist a - Title a", "Artist b - Title b"]
    assert state() == {A: "blocked", B: "blocked", C: "", D: ""}
    assert "your country (DE)" in src[A].unavailable_reason and src[D].alive
    env.country = "us"  # the setting wins
    src[A].alive = src[B].alive = True
    src[A].video_state = src[B].video_state = ""
    videos.check_with_account(session, env)
    assert state() == {A: "", B: "", C: "", D: ""}


def test_country_setting(env, monkeypatch):
    """Picked from the list by name, typed as a name or a code; stored as the code. Only real countries."""
    from music_organizer.services import videos
    with TestClient(app) as client:
        assert client.post("/settings", data={"country": "Germany"}).json()["country"] == "Germany (DE)"
        assert load_config().country == "DE"
        for wrong in ("Germanyy", "XX", "Fr (XX)"):
            r = client.post("/settings", data={"country": wrong})
            assert r.status_code == 400 and "no such country" in r.json()["error"]
        assert load_config().country == "DE"  # nothing saved
        (local_dir() / videos.ACCOUNT_CHECK_STAMP).write_text("2099-01-01", encoding="utf-8")
        assert client.post("/settings", data={"country": "France (FR)"}).json()["country"] == "France (FR)"
        assert load_config().country == "FR" and videos.account_check_due()  # another country: checked again
        assert client.post("/settings", data={"country": "us"}).json()["country"] == "United States (US)"
        page = client.get("/settings?tab=computer").text
        assert 'value="United States (US)"' in page and '<option value="Åland Islands (AX)">' in page
        assert client.post("/settings", data={"country": ""}).json()["country"] == ""  # this computer's again
        assert load_config().country == ""


def test_undo_a_playlist_change_on_youtube_too(env, session, linked):
    """The YouTube steps of an action are in its History entry. Undo asks (unticked) whether to undo them on YouTube
    too; ticked, the video goes back to its place. Undoing the undo does them again."""
    t, pl, yt = linked
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/playlists", data={"playlist_id": pl.id, "member": "false", "youtube": "true"})
        jobs.wait_idle()
        assert yt.videos() == ["x1"]
        act = session.exec(select(Action).where(Action.key == "playlist_remove")).one()
        steps = history.youtube_steps(session, act)
        assert [(s["op"], s["video_id"], s["position"]) for s in steps] == [("remove", A, 1)]
        page = client.get(f"/tracks/{t.id}").text
        assert "Also undo on YouTube" in page and "Remove from playlist" in page
        # unticked: only LibSync
        client.post(f"/tracks/{t.id}/history/{act.id}/undo", data={"youtube": "false"})
        jobs.wait_idle()
        session.expire_all()
        assert playlist_names_for(session, t.id) == ["Mine"] and yt.videos() == ["x1"]
        undo = session.exec(select(Action).where(Action.undo_of == act.id)).one()
        client.post(f"/tracks/{t.id}/history/{undo.id}/undo")  # redo: out again (it isn't there on YouTube anyway)
        session.expire_all()
        assert playlist_names_for(session, t.id) == []
        redo = session.exec(select(Action).where(Action.undo_of == undo.id)).one()
        # the redo has no YouTube steps of its own: undo the first entry's again, now ticked
        client.post(f"/tracks/{t.id}/history/{redo.id}/undo")
        jobs.wait_idle()
        session.expire_all()
        assert playlist_names_for(session, t.id) == ["Mine"]
        act2 = session.exec(select(Action).where(Action.key == "playlist_remove")).one()
        assert act2.id == act.id
    # ticked, on a fresh remove (the video is in the YouTube playlist again)
    yt.playlists["PL1"].append(("i3", A))
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/playlists", data={"playlist_id": pl.id, "member": "false", "youtube": "true"})
        jobs.wait_idle()
        session.expire_all()
        last = session.exec(select(Action).where(Action.key == "playlist_remove").order_by(Action.id.desc())).first()
        assert last.id != act.id and yt.videos() == ["x1"]
        client.post(f"/tracks/{t.id}/history/{last.id}/undo", data={"youtube": "true"})
        jobs.wait_idle()
        assert yt.videos() == ["x1", A]  # back at its place
        session.expire_all()
        undo = session.exec(select(Action).where(Action.undo_of == last.id)).one()
        assert [s["op"] for s in history.youtube_steps(session, undo)] == ["insert"]
        client.post(f"/tracks/{t.id}/history/{undo.id}/undo", data={"youtube": "true"})  # redo, on YouTube too
        jobs.wait_idle()
        assert yt.videos() == ["x1"]


def test_several_videos_into_one_youtube_playlist(env, session, linked):
    """Each song is changed in LibSync right after its video; the playlist is read once for all of them."""
    _t, pl, yt = linked
    import_entries(session, env, [entry("v1", "One - Uno"), entry("v2", "Two - Dos")],
                   create_playlist(session, "Here only"), fetch_covers=False)
    session.commit()
    ids = [session.exec(select(Source.track_id).where(Source.external_id == v)).one() for v in ("v1", "v2")]
    with TestClient(app) as client:
        client.post("/tracks/bulk-playlist", data={"playlist_id": pl.id, "ids": ids, "member": "true", "youtube": "true"})
        jobs.wait_idle()
        assert "2 songs added to “Mine”. 2 videos added to your YouTube playlists." in client.get("/jobs").text
    assert yt.videos() == ["x1", A, "v1", "v2"] and yt.calls.count("GET") == 1 and yt.tokens == 1


def test_changes_of_one_youtube_playlist_wait_for_each_other(env):
    import threading
    import time
    inside, seen = threading.Event(), []

    def first():
        with untracked.playlist_lock(1):
            inside.set()
            time.sleep(0.3)
            seen.append("first done")

    thread = threading.Thread(target=first)
    thread.start()
    assert inside.wait(5)
    start = time.perf_counter()
    with untracked.playlist_lock(2):  # another playlist: at once
        assert time.perf_counter() - start < 0.1
    with untracked.playlist_lock(2, 1):  # the same one: after the other change
        seen.append("second")
    thread.join()
    assert seen == ["first done", "second"]
