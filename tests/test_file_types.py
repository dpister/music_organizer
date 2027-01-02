"""The types of audio files (services/file_types.py): imports of other types, the label Format and its actions. No network, no ffmpeg."""
import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from conftest import make_mp3
from music_organizer import app as app_module
from music_organizer import config
from music_organizer.config import load_config, local_dir, save_config
from music_organizer.db.models import Action, AudioFile, Job, Source, Track, Untracked
from music_organizer.metadata.tagger import read_tags
from music_organizer.services import file_types, history, jobs, untracked
from music_organizer.sources import download

DATA = Path(__file__).parent / "audio"
BATCH = "0123456789abcdef"


@pytest.fixture
def ffmpeg(monkeypatch):
    """ffmpeg and YouTube, faked. made: (the source's type, the new one's); .refuses: types it can't read."""
    class Fake:
        made, refuses, downloads, stream = [], set(), [], ("webm", "opus")
    fake = Fake()
    fake.made, fake.refuses, fake.downloads = [], set(), []

    def run(args, timeout):
        source, target = Path(args[args.index("-i") + 1]), Path(args[-1])
        if source.suffix in fake.refuses:
            return file_types.procs.subprocess.CompletedProcess(args, 1, None, b"Invalid data found")
        assert source.is_file()
        fake.made.append((source.suffix, target.suffix))
        _file(target)
        return file_types.procs.subprocess.CompletedProcess(args, 0, None, b"")

    def fetch(url, cfg, outtmpl="", **kw):
        ext, codec = fake.stream
        vid = url.rsplit("/", 1)[1]
        Path(outtmpl % {"id": vid, "ext": ext}).write_bytes(b"x")
        fake.downloads.append(vid)
        return {"id": vid, "title": vid, "acodec": codec, "duration": 1}
    monkeypatch.setattr(file_types.procs, "run_stoppable", run)
    monkeypatch.setattr(file_types, "ffmpeg_dir", lambda cfg: "C:/ffmpeg")
    monkeypatch.setattr(download, "download", fetch)
    for module in (download, app_module):
        monkeypatch.setattr(module, "ffmpeg_available", lambda cfg: True)
    monkeypatch.setattr(download, "fetch_image", lambda urls: None)
    return fake


def _file(path, mp3_frames=40):
    path.parent.mkdir(parents=True, exist_ok=True)
    return make_mp3(path, mp3_frames) if path.suffix == ".mp3" else Path(shutil.copy(DATA / f"silence{path.suffix}", path))


def _library(env, type):
    env.audio_format = type
    save_config(env)


def _song(session, env, type, video="v1", from_video=True, **source):
    """A song with a file of that type. video "": none."""
    n = len(session.exec(select(Track)).all()) + 1
    t = Track(title=f"Song {n}", artist="A", user_approved=True, data_approved=True, cover_source="none")
    session.add(t)
    session.flush()
    src = None
    if video:
        src = Source(**{"track_id": t.id, "external_id": video, "url": f"https://youtu.be/{video}", "duration": 1, "last_checked": history.utcnow()} | source)
        session.add(src)
        session.flush()
        t.preferred_source_id = src.id
    _file(env.library_path / f"{n}.{type}")
    session.add(AudioFile(track_id=t.id, path=f"{n}.{type}", format=type, source_id=src.id if src and from_video else None, fingerprint="1:x"))
    session.commit()
    return t


def _view(session, t):
    session.expire_all()
    return app_module.track_view(session, load_config(), t)


def _file_of(session, t):
    session.expire_all()
    f = session.exec(select(AudioFile).where(AudioFile.track_id == t.id)).one()
    assert (load_config().library_path / f.path).is_file() and f.path.endswith(f".{f.format}")
    return f


def _message(session):
    return session.exec(select(Job.message).where(Job.kind != "duplicates", Job.kind != "export").order_by(Job.id.desc())).first()


def _act(key, *tracks, bulk=False):
    with TestClient(app_module.app) as client:
        if bulk:
            assert client.post("/tracks/bulk", data={"action": key, "ids": [t.id for t in tracks]}, headers={"X-LibSync-Quiet": "1"}).status_code == 204
        else:
            assert client.post(f"/tracks/{tracks[0].id}/act/{key}").status_code == 200
        jobs.wait_idle()


def _in_staging():
    return [p for p in (local_dir() / "staging").rglob("*") if p.is_file()] if (local_dir() / "staging").exists() else []


# ---------------- imports ----------------

@pytest.mark.parametrize("type", ["mp3", "opus"])
def test_picked_files(env, session, ffmpeg, type):
    """mp3 and opus stay what they are, everything else becomes the library's type, with the names that were in the file."""
    _library(env, type)
    names = ["silence.opus", "silence.m4a", "silence-alac.m4a", "silence.flac", "silence.wav", "silence.aiff", "silence.ogg", "silence.wma", "silence.aac"]
    with TestClient(app_module.app) as client:
        for n, name in enumerate(names):
            assert client.post("/import/upload", params={"batch": BATCH, "n": n, "name": name}, content=(DATA / name).read_bytes()).status_code == 200
        client.post("/import/upload", params={"batch": BATCH, "n": 20, "name": "mine.mp3"}, content=make_mp3(local_dir() / "x.mp3").read_bytes())
        client.post("/import/files", data={"batch": BATCH})
        jobs.wait_idle()
    assert "Imported 10 of 10" in _message(session)
    assert sorted(ffmpeg.made) == sorted((Path(n).suffix, f".{type}") for n in names if n != "silence.opus")
    files = {session.get(Track, f.track_id).title: f.format for f in session.exec(select(AudioFile))}
    assert files["mine"] == "mp3" and files["silence"] in ("opus", type)
    formats = sorted(f.format for f in session.exec(select(AudioFile)))
    assert formats == sorted(["mp3", "opus", *[type] * 8])
    of_lisa = [t for t in session.exec(select(Track)) if t.title == "紅蓮華"]
    assert len(of_lisa) == 6 and all((t.artist, t.year) == ("LiSA", "2019") for t in of_lisa)
    assert read_tags(env.library_path / _file_of(session, of_lisa[0]).path).title == "紅蓮華"  # written into the new file
    assert not _in_staging()


def test_files_in_the_library_folder(env, session, ffmpeg, monkeypatch):
    """They are listed, and go to the Recycle Bin once their song is saved; one that can't be converted stays."""
    binned = []
    monkeypatch.setattr(app_module.recycle, "recycle", lambda p: (binned.append(p.name), p.unlink()))
    for name in ("silence.flac", "silence.ogg"):
        _file(env.library_path / "in" / name)
    _file(env.library_path / "in" / "own.mp3")
    untracked.check_files(session, env)
    items = {i.row.key: i for i in untracked.listed(session, env)}
    assert {k: i.converted for k, i in items.items()} == {"in/silence.flac": True, "in/silence.ogg": True, "in/own.mp3": False}
    ffmpeg.refuses = {".ogg"}
    with TestClient(app_module.app) as client:
        page = client.get("/import").text
        assert page.count('data-convert="in/silence.') == page.count('data-convert="') == 2
        client.post("/import/untracked", data={"ids": [i.row.id for i in items.values()]})
        jobs.wait_idle()
    session.expire_all()
    assert "Imported 2 of 3" in _message(session) and "Invalid data found" in _message(session)
    assert binned == ["silence.flac"] and (env.library_path / "in" / "silence.ogg").is_file()
    assert [r.key for r in session.exec(select(Untracked))] == ["in/silence.ogg"] and len(session.exec(select(Track)).all()) == 2
    assert ffmpeg.made == [(".flac", ".mp3")] and not _in_staging()


def test_a_song_that_is_not_saved_keeps_the_given_file(env, session, ffmpeg, monkeypatch):
    _file(env.library_path / "silence.flac")
    untracked.check_files(session, env)
    monkeypatch.setattr(app_module, "add_to_playlist", lambda *a: 1 / 0)
    with TestClient(app_module.app) as client:
        client.post("/import/untracked", data={"ids": [r.id for r in session.exec(select(Untracked))], "new_playlist": "P"})
        jobs.wait_idle()
    session.expire_all()
    assert (env.library_path / "silence.flac").is_file() and not session.exec(select(Track)).all()


def test_a_damaged_file_is_not_replaced_by_half_of_it(env, session, ffmpeg, monkeypatch):
    """ffmpeg says that all is well, but the new file is shorter."""
    _file(env.library_path / "silence.flac")
    untracked.check_files(session, env)
    t = _song(session, env, "opus")
    lengths = {".flac": 200.0, ".opus": 200.0, ".mp3": 90.0}
    monkeypatch.setattr(file_types, "read_tags", lambda p: type("Tags", (), {"duration": lengths[p.suffix]}))
    with TestClient(app_module.app) as client:
        client.post("/import/untracked", data={"ids": [r.id for r in session.exec(select(Untracked))]})
        jobs.wait_idle()
    assert "only 90 of its 200 seconds" in _message(session) and (env.library_path / "silence.flac").is_file()
    _act("convert", t)
    assert "only 90 of its 200 seconds" in _message(session) and _file_of(session, t).format == "opus"


def test_without_ffmpeg(env, session, ffmpeg, monkeypatch):
    monkeypatch.setattr(file_types, "ffmpeg_dir", lambda cfg: None)
    _file(env.library_path / "silence.flac")
    untracked.check_files(session, env)
    with TestClient(app_module.app) as client:
        client.post("/import/untracked", data={"ids": [r.id for r in session.exec(select(Untracked))]})
        jobs.wait_idle()
    assert "ffmpeg not found" in _message(session) and (env.library_path / "silence.flac").is_file()


# ---------------- the setting ----------------

def test_a_library_set_to_m4a_becomes_opus(env, session):
    import json
    path = config.library_settings_path()
    path.write_text(json.dumps(json.loads(path.read_text("utf-8")) | {"audio_format": "m4a"}), "utf-8")
    before = path.read_bytes()
    assert load_config().audio_format == "opus" and path.read_bytes() == before  # (nothing is written)
    env.audio_format = "m4a"
    assert env.validate()


def test_changing_the_setting_converts_nothing(env, session):
    _song(session, env, "mp3")
    _song(session, env, "opus", "v2")
    with TestClient(app_module.app) as client:
        client.post("/settings", data={"audio_format": "opus"})
        jobs.wait_idle()  # (the files are renamed)
        rows = client.get("/library-rows?status=format").text
        assert 'id="track-1"' in rows and 'id="track-2"' not in rows
    assert {f.format for f in session.exec(select(AudioFile))} == {"mp3", "opus"}  # nothing is converted


# ---------------- the label ----------------

@pytest.mark.parametrize("library, file, video, offered, stuck", [
    ("mp3", "mp3", "works", set(), False),
    ("mp3", "opus", "works", {"convert", "redownload"}, False),
    ("mp3", "opus", "gone", {"convert"}, False),
    ("mp3", "opus", "none", {"convert"}, False),
    ("opus", "opus", "gone", set(), False),
    ("opus", "mp3", "works", {"redownload"}, False),
    ("opus", "mp3", "gone", set(), True),
    ("opus", "mp3", "none", set(), True),
    ("opus", "m4a", "gone", {"convert"}, False),  # (from when LibSync made them)
])
def test_the_label(env, session, library, file, video, offered, stuck):
    _library(env, library)
    t = _song(session, env, file, video="" if video == "none" else "v1", alive=video != "gone", video_state="gone" if video == "gone" else "")
    t.local_only = True  # (its video is no matter: only the file counts here)
    session.commit()
    r = _view(session, t)
    assert ("format" in r["labels"]) == (library != file) == bool(r["other_type"])
    assert {k for k in app_module.bulk_actions(r) if k in ("convert", "redownload", "file_restore")} == offered
    assert r["stuck"] == stuck and r["unresolved"] == (library != file and not stuck)
    with TestClient(app_module.app) as client:
        row = client.get("/").text
        page = client.get(f"/tracks/{t.id}").text
    for html in (row, page):
        assert ("Nothing can be done about it" in html) == stuck
        assert (f"Convert to {library}?" in html) or "convert" not in offered
    assert app_module.FILTER_NAMES["format"] == "Format"


# ---------------- the actions ----------------

def test_convert_and_back_with_a_working_video(env, session, ffmpeg):
    """Converted offline; the old file isn't kept (YouTube has it), Undo downloads it."""
    t = _song(session, env, "opus")
    with_names = (t.title, t.artist, t.preferred_source_id)
    _act("convert", t)
    f = _file_of(session, t)
    assert f.format == "mp3" and f.source_id == t.preferred_source_id and ffmpeg.made == [(".opus", ".mp3")] and not ffmpeg.downloads
    assert (t.title, t.artist, t.preferred_source_id) == with_names and f.fingerprint is None
    act = session.exec(select(Action).order_by(Action.id.desc())).first()
    row = next(r for r in history.rows_of(session, act) if r.field == "file")
    assert history.label_of(act) == "Convert to mp3" and history.describe(session, row) == ("Audio File", "downloaded (opus)", "mp3, converted from opus")
    assert not _view(session, t)["other_type"] and not list((local_dir() / "history" / "files").glob("*")) and not _in_staging()
    _library(env, "opus")
    assert _view(session, t)["restore"] is None
    _act("redownload", t)
    assert _file_of(session, t).format == "opus" and ffmpeg.downloads == ["v1"]


def test_restore_while_the_old_file_is_kept(env, session, ffmpeg):
    """An import, or a video that is gone. The very same file comes back."""
    t = _song(session, env, "opus", video="")
    _act("convert", t)
    assert _file_of(session, t).format == "mp3" and _view(session, t)["restore"] is None  # (an mp3 library)
    _library(env, "opus")
    r = _view(session, t)
    assert app_module._applies(app_module.SONG_ACTIONS["file_restore"], r) and not r["stuck"] and r["unresolved"]
    _act("file_restore", t)
    assert _file_of(session, t).format == "opus" and not ffmpeg.downloads and ffmpeg.made == [(".opus", ".mp3")]
    assert not _view(session, t)["other_type"]
    _library(env, "mp3")  # and the mp3 is kept too: no second conversion
    assert _view(session, t)["restore"]
    _library(env, "opus")
    _act("convert", t)  # (an opus file in an opus library: nothing to do)
    assert ffmpeg.made == [(".opus", ".mp3")]


def test_no_restore_once_the_file_is_gone(env, session, ffmpeg):
    t = _song(session, env, "opus", video="")
    _act("convert", t)
    _library(env, "opus")
    for p in (local_dir() / "history" / "files").iterdir():
        p.unlink()
    t.local_only = True
    session.commit()
    r = _view(session, t)
    assert r["restore"] is None and r["stuck"] and not r["unresolved"]


def test_an_mp3_is_never_converted(env, session, ffmpeg):
    _library(env, "opus")
    t = _song(session, env, "mp3")
    _act("convert", t)
    _act("convert", t, bulk=True)
    assert _file_of(session, t).format == "mp3" and not ffmpeg.made


def test_many_songs_and_undo_for_all(env, session, ffmpeg):
    songs = [_song(session, env, "opus", video=f"v{i}" if i % 2 else "") for i in range(4)]
    mp3 = _song(session, env, "mp3", "v9")
    _act("convert", *songs, mp3, bulk=True)
    assert "Converted 4/4 to mp3." in _message(session) and {_file_of(session, t).format for t in songs} == {"mp3"}
    assert len(ffmpeg.made) == 4
    act = session.exec(select(Action).where(Action.track_id == songs[0].id).order_by(Action.id.desc())).first()
    with TestClient(app_module.app) as client:
        client.post(f"/tracks/{songs[0].id}/history/{act.id}/undo", data={"every": "true"})
        jobs.wait_idle()
    assert {_file_of(session, t).format for t in songs} == {"opus"} and sorted(ffmpeg.downloads) == ["v1", "v3"]


def test_one_that_fails_keeps_its_file(env, session, ffmpeg):
    bad, good = _song(session, env, "opus"), _song(session, env, "m4a", "v2")
    ffmpeg.refuses = {".opus"}
    _act("convert", bad, good, bulk=True)
    assert "Converted 1/2 to mp3. Failed: Song 1: ffmpeg couldn't convert the audio" in _message(session)
    assert _file_of(session, bad).format == "opus" and _file_of(session, good).format == "mp3" and not _in_staging()


def test_a_song_being_played_is_not_converted(env, session, ffmpeg):
    t = _song(session, env, "opus")
    with open(env.library_path / "1.opus", "rb"):
        _act("convert", t)
    assert download.IN_USE in _message(session) and _file_of(session, t).format == "opus" and not ffmpeg.made


def test_a_file_replaced_during_the_conversion_stays(env, session, ffmpeg, monkeypatch):
    t = _song(session, env, "opus")
    encode = file_types.encode

    def meanwhile(*a, **k):
        from music_organizer.app import _session
        with _session() as s:
            f = s.exec(select(AudioFile)).one()
            f.source_id = None
            s.add(f)
            s.commit()
        return encode(*a, **k)
    monkeypatch.setattr(file_types, "encode", meanwhile)
    _act("convert", t)
    assert "replaced meanwhile" in _message(session) and _file_of(session, t).format == "opus"


def test_an_opus_library_and_a_video_without_opus(env, session, ffmpeg):
    _library(env, "opus")
    t = _song(session, env, "mp3")
    ffmpeg.stream = ("m4a", "mp4a.40.2")
    _act("redownload", t)
    act = session.exec(select(Action).order_by(Action.id.desc())).first()
    row = next(r for r in history.rows_of(session, act) if r.field == "file")
    assert _file_of(session, t).format == "opus" and row.new_value == "opus, converted from m4a, as the video has no opus"


def test_a_stream_that_is_not_opus_is_not_copied_into_an_opus_file(tmp_path, monkeypatch):
    def run(args, timeout):
        shutil.copy(DATA / ("silence.ogg" if "copy" in args else "silence.opus"), args[-1])  # (Vorbis)
        return file_types.procs.subprocess.CompletedProcess(args, 0, None, b"")
    monkeypatch.setattr(file_types.procs, "run_stoppable", run)
    assert file_types.encode("ffmpeg", tmp_path / "a.webm", tmp_path / "b.opus", copy=True) is False
    assert read_tags(tmp_path / "b.opus").duration


def test_what_the_questions_say(env, session):
    """The sound may change only where the file isn't the video's."""
    def text(key, t):
        return str(app_module.ask_file_type(key, _view(session, t) if t else None))
    own, other = _song(session, env, "opus"), _song(session, env, "opus", "v2", from_video=False)
    assert "sound different" not in text("redownload", own) and "sound different" in text("redownload", other)
    assert "The song may lose quality." in text("convert", own) and "The songs may lose quality." in text("convert", None)
    assert "sound different" in text("redownload", None)


def test_the_buttons_of_the_song_page(env, session):
    """Beside Re-download, greyed out for a file of the right type; the library's menu of such a song has none."""
    right, wrong = _song(session, env, "mp3"), _song(session, env, "opus", "v2")
    with TestClient(app_module.app) as client:
        pages = [client.get(f"/tracks/{t.id}").text for t in (right, wrong)]
        rows = client.get("/library-rows").text
    button = re.compile(r'/do/convert"><button (disabled)?')
    assert [button.search(p)[1] for p in pages] == ["disabled", None]
    assert ["/do/redownload" in p for p in pages] == [False, True]
    assert f"/tracks/{right.id}/act/convert" not in rows and f"/tracks/{wrong.id}/act/convert" in rows
