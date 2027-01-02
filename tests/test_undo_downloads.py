"""Undo gets back what can be had again instead of keeping it (docs/history.md, Kept covers and files)."""
import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import select

from conftest import make_mp3
from music_organizer import app as app_module
from music_organizer.config import get_data_dir, local_dir, save_config
from music_organizer.db.models import Action, AudioFile, Job, Source, Track
from music_organizer.metadata import covers
from music_organizer.services import connection, file_types, history, jobs, library, videos
from music_organizer.sources import download

LONG, SHORT = 400, 200  # frames of 26 ms: 10.4 s, 5.2 s


@pytest.fixture
def net(env, session, monkeypatch):
    """YouTube and ffmpeg, faked: a video's audio is as long as its source says."""
    class Net:
        fetched, formats, gone, broken = [], [], set(), False
    net = Net()
    net.fetched, net.formats, net.gone = [], [], set()

    def fetch(url, cfg, cookies=False, outtmpl="", **kw):
        vid = url.rsplit("/", 1)[1]
        if vid in net.gone:
            raise download.yt_dlp.utils.DownloadError(f"ERROR: [youtube] {vid}: Video unavailable. This video has been removed by the uploader")
        open(outtmpl % {"id": vid, "ext": "webm"}, "wb").write(vid.encode())
        net.fetched.append(vid)
        return {"id": vid, "title": vid, "acodec": "opus", "abr": 130, "duration": 11 if vid.startswith("long") else 6}

    def ffmpeg(args, timeout):
        source, target = download.Path(args[args.index("-i") + 1]), download.Path(args[-1])
        if net.broken:
            return file_types.procs.subprocess.CompletedProcess(args, 1, None, b"Invalid data")
        net.formats.append(target.suffix)
        make_mp3(target, LONG if source.read_bytes().startswith(b"long") else SHORT)
        return file_types.procs.subprocess.CompletedProcess(args, 0, None, b"")
    monkeypatch.setattr(download, "download", fetch)
    monkeypatch.setattr(file_types.procs, "run_stoppable", ffmpeg)
    monkeypatch.setattr(download, "ffmpeg_available", lambda cfg: True)
    monkeypatch.setattr(download, "fetch_image", lambda urls: None)
    return net


def _song(session, env, vid="long1", frames=LONG, name="old.mp3", **source):
    t = Track(title=vid, artist="A")
    session.add(t)
    session.flush()
    src = _source(session, t, vid, **source)
    t.preferred_source_id = src.id
    make_mp3(env.library_path / name, frames)
    session.add(AudioFile(track_id=t.id, path=name, format="mp3", source_id=src.id, fingerprint="1:x"))
    session.commit()
    return t


def _source(session, t, vid, **more):
    src = Source(**{"track_id": t.id, "external_id": vid, "url": f"https://youtu.be/{vid}", "title": vid,
                    "duration": 11 if vid.startswith("long") else 6} | more)
    session.add(src)
    session.flush()
    return src


def _replace(session, t, vid="short1", env=None):
    """Another video, and its audio (as in the source window with Overwrite)."""
    src = _source(session, t, vid)
    with history.action(session, t, "video_local"):
        videos.use_source(session, t, src)
        download.download_track(session, t, app_module.cfg(), force=True)
    session.commit()
    return session.exec(select(Action).order_by(Action.id.desc())).first()


def _undo(session, act, every=False):
    with TestClient(app_module.app) as client:
        r = client.post(f"/tracks/{act.track_id}/history/{act.id}/undo", data={"every": "true"} if every else {}, follow_redirects=False)
        jobs.wait_idle()
    session.expire_all()
    job = session.exec(select(Job).where(Job.kind == "download").order_by(Job.id.desc())).first()
    return r, job


def _kept():
    folder = history.kept_dir("files")
    return list(folder.iterdir()) if folder.is_dir() else []


def _file(session, env, t):
    f = library.audio_file_for(session, t.id)
    return f, (env.library_path / f.path).stat().st_size // 417 if f else 0


def _clean(env):
    left = [p.name for p in env.library_path.rglob(".incoming*")] + [p.name for p in (local_dir() / "staging").glob("*")]
    return left == [] or left


def test_from_a_working_video_is_not_kept_undo_and_redo_download_it(net, env, session):
    t = _song(session, env)
    own = t.preferred_source_id
    act = _replace(session, t)
    assert _kept() == [] and _file(session, env, t)[1] < LONG and net.fetched == ["short1"]
    with TestClient(app_module.app) as client:
        assert "downloads the audio again" in client.get(f"/tracks/{t.id}").text
    with pytest.raises(history.UndoError):  # never without it
        history.undo(session, act)
    session.rollback()
    _r, job = _undo(session, act)
    f, frames = _file(session, env, t)
    assert job.status == "done" and job.message == "Undone for 1 song." and job.label.startswith("Undo: ")
    assert net.fetched == ["short1", "long1"] and frames >= LONG and (f.source_id, f.fingerprint) == (own, "1:x")
    assert session.get(Track, t.id).preferred_source_id == own and _kept() == [] and _clean(env) is True
    redo = session.exec(select(Action).where(Action.undo_of == act.id)).one()
    _r, job = _undo(session, redo)
    assert job.label.startswith("Redo: ") and net.fetched[-1] == "short1" and _file(session, env, t)[1] < LONG and _kept() == []


@pytest.mark.parametrize("what", ["cut", "gone", "18+", "length unknown", "no video"])
def test_what_cannot_be_had_again_is_kept(net, env, session, what):
    source = {"gone": {"alive": False, "video_state": "gone"}, "18+": {"video_state": "age"}, "length unknown": {"duration": None}}
    t = _song(session, env, frames=LONG - 60 if what == "cut" else LONG, **source.get(what, {}))
    if what == "no video":
        library.audio_file_for(session, t.id).source_id = None
        session.commit()
    act = _replace(session, t)
    assert len(_kept()) == 1
    _undo(session, act)
    assert net.fetched == ["short1"] and _file(session, env, t)[1] >= LONG - 60 and _kept() == []  # (the new one can be had again)


def test_the_same_video_again_has_nothing_to_undo(net, env, session):
    t = _song(session, env)
    jobs.submit_tracks("download", "Download", app_module.job_download, [t.id], True)
    jobs.wait_idle()
    session.expire_all()
    act = session.exec(select(Action)).one()
    assert _kept() == [] and history.undo_problem(session, act) == "The same video was downloaded again: there is nothing to put back"
    assert any(new == "the same video's, downloaded again" for _what, _old, new in history.page(session, t, False)[0]["rows"])


def test_the_type_it_had(net, env, session):
    """The library is opus now: the mp3 from before comes back as an mp3."""
    t = _song(session, env)
    env.audio_format = "m4a"
    save_config(env)
    f = library.audio_file_for(session, t.id)
    with history.action(session, t, "download"):
        assert history.keep_file(t.id, env.library_path / f.path)
        f.format, f.path = "m4a", make_mp3(env.library_path / "new.m4a").name
        session.add(f)
    session.commit()
    act = session.exec(select(Action)).one()
    assert _kept() == [] and history.undo_problem(session, act) == ""  # the same video, but another type
    f.source_id = None  # (no real m4a: it can't be tagged, so it only leaves)
    session.commit()
    row, = [r for r in history.rows_of(session, act) if r.kind == "file"]
    row.new_data = row.new_data | {"source_id": None}
    session.add(row)
    session.commit()
    _undo(session, act)
    f, frames = _file(session, env, t)
    assert net.formats == [".mp3"] and f.format == "mp3" and f.path.endswith(".mp3") and frames >= LONG


def test_gone_by_then(net, env, session):
    """LibSync finds out while it downloads: nothing is undone, and the button says why from then on."""
    t = _song(session, env)
    act = _replace(session, t)
    now = library.audio_file_for(session, t.id).path
    net.gone.add("long1")
    _r, job = _undo(session, act)
    assert job.status == "failed" and "Nothing changed for “long1”" in job.message and "removed" in job.message
    assert session.get(Action, act.id).undone_by is None and library.audio_file_for(session, t.id).path == now and _clean(env) is True
    assert history.undo_problem(session, act).startswith("The audio file from before can't be downloaded again: ")
    r, _job = _undo(session, act)
    assert "downloaded" in r.headers["location"]


def test_no_connection_or_a_broken_download_changes_nothing(net, env, session, monkeypatch):
    t = _song(session, env)
    act = _replace(session, t)
    net.broken = True
    _r, job = _undo(session, act)
    assert job.status == "failed" and "Invalid data" in job.message
    net.broken = False
    monkeypatch.setattr(connection, "offline", lambda sure=False: True)
    _r, job = _undo(session, act)
    assert job.status != "done" and net.fetched == ["short1", "long1"]
    assert session.get(Action, act.id).undone_by is None and (env.library_path / _file(session, env, t)[0].path).is_file() and _clean(env) is True


def test_undo_for_all_goes_on_after_one_that_is_gone(net, env, session):
    songs = [_song(session, env, f"long{n}", name=f"{n}.mp3") for n in range(3)]
    for n, t in enumerate(songs):
        src = _source(session, t, f"short{n}")
        with history.action(session, t, "video_local", batch="b"):
            videos.use_source(session, t, src)
            download.download_track(session, t, env, force=True)
        session.commit()
    act = session.exec(select(Action)).first()
    with TestClient(app_module.app) as client:
        assert "The songs need to be downloaded again." in client.get(f"/tracks/{act.track_id}").text
    net.gone.add("long1")
    _r, job = _undo(session, act, every=True)
    assert "Undone for 2 songs." in job.message and "“long1”" in job.message
    assert [_file(session, env, t)[1] >= LONG for t in songs] == [True, False, True] and _kept() == []


def test_the_new_file_fails_the_old_one_is_still_there(net, env, session, monkeypatch):
    t = _song(session, env)
    monkeypatch.setattr(download, "sync_track_file", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError), history.action(session, t, "download"):
        download.download_track(session, t, env, force=True)
    session.rollback()
    f, frames = _file(session, env, t)
    assert f.path == "old.mp3" and frames == LONG and _kept() == [] and _clean(env) is True
    session.commit()  # (what was to happen after saving finds it in its place)
    assert (env.library_path / "old.mp3").is_file()


def test_an_action_that_is_not_saved_keeps_the_old_file(net, env, session):
    t = _song(session, env)
    with history.action(session, t, "download"):
        history.keep_file(t.id, env.library_path / "old.mp3")
    session.rollback()
    session.get(Track, t.id).title = "Other"
    session.commit()
    assert len(_kept()) == 1


# ---------------- covers ----------------

def _jpeg(color):
    out = io.BytesIO()
    Image.effect_noise((300, 300), 80).convert("RGB").save(out, "JPEG")
    Image.new("RGB", (300, 300), color)
    return out.getvalue()


def _with_cover(session, origin):
    t = Track(title="Cover", artist="A")
    session.add(t)
    session.flush()
    t.cover_path = covers.save_cover(get_data_dir(), t.id, covers.normalize_cover(_jpeg("red")), origin)
    t.cover_source = "database" if origin else "manual"
    session.commit()
    return t


def _forget(t):
    for p in history.kept_dir("covers").iterdir():
        p.unlink()
    covers.forget_kept(get_data_dir(), t.id)


@pytest.mark.parametrize("there", [True, False])
def test_an_automatic_cover_is_loaded_again(env, session, monkeypatch, there):
    asked = []
    monkeypatch.setattr(covers, "fetch_image", lambda urls: asked.append(urls) or (_jpeg("red") if there else None))
    t = _with_cover(session, "database https://img.example/a.jpg")
    with history.action(session, t, "cover_upload"):
        t.cover_path, t.cover_source = covers.save_cover(get_data_dir(), t.id, covers.normalize_cover(_jpeg("blue"))), "manual"
    session.commit()
    _forget(t)
    act = session.exec(select(Action)).one()
    _r, job = _undo(session, act)
    session.expire_all()
    assert asked == [["https://img.example/a.jpg"]]
    if there:
        assert t.cover_source == "database" and act.undone_by
        assert covers.origin_of((get_data_dir() / t.cover_path).read_bytes()) == "database https://img.example/a.jpg"
    else:  # the entry is only about the cover: not undone
        assert job.status == "failed" and "couldn't be loaded again" in job.message and not act.undone_by and t.cover_source == "manual"


@pytest.mark.parametrize("more", [True, False])
def test_your_own_cover_is_gone_the_rest_is_undone(env, session, more):
    t = _with_cover(session, "")
    with history.action(session, t, "db_search"):
        t.cover_path, t.cover_source = covers.save_cover(get_data_dir(), t.id, covers.normalize_cover(_jpeg("blue")), "database x"), "database"
        t.title = "New" if more else t.title
    session.commit()
    _forget(t)
    act = session.exec(select(Action)).one()
    r, _job = _undo(session, act)
    session.expire_all()
    if more:
        assert t.title == "Cover" and t.cover_source == "database" and act.undone_by and "no+longer+kept" in r.headers["location"].replace("%20", "+")
    else:
        assert not act.undone_by and "no+longer+kept" in r.headers["location"].replace("%20", "+")


def test_a_thumbnail_is_loaded_in_the_sizes_it_has(monkeypatch):
    asked = []
    monkeypatch.setattr(covers, "fetch_image", lambda urls: asked.append(urls))
    covers.load_origin(covers.cover_origin("youtube", covers.youtube_thumbnail_urls("abcdefghijk")))
    assert asked == [covers.youtube_thumbnail_urls("abcdefghijk")]


# ---------------- all or nothing ----------------

def _everything(session, env):
    """Every file of the library and its data, which files are kept, and the song as the database has it."""
    session.expire_all()
    files = {p.relative_to(env.library_path).as_posix(): p.read_bytes() for p in env.library_path.rglob("*")
             if p.is_file() and ".db" not in p.name and ".m3u" not in p.name}
    return files, [p.name for p in _kept()], [f.model_dump() for f in session.exec(select(AudioFile))], [
        (t.title, t.preferred_source_id, t.cover_path, t.cover_source) for t in session.exec(select(Track))]


@pytest.mark.parametrize("kept", [True, False])
@pytest.mark.parametrize("how", ["played", "tags", "saving", "disk"])
def test_an_undo_that_fails_changes_nothing(net, env, session, monkeypatch, kept, how):
    """kept: the file from before is a cut one."""
    t = _song(session, env, frames=LONG - 60 if kept else LONG)
    src = _source(session, t, "short1")
    with history.action(session, t, "video_local"):
        videos.use_source(session, t, src)
        download.download_track(session, t, env, force=True)
        t.cover_path, t.cover_source = covers.save_cover(get_data_dir(), t.id, covers.normalize_cover(_jpeg("red"))), "manual"
        t.title = "Another name"
    session.commit()
    library.sync_track_file(session, t, env)
    session.commit()
    act = session.exec(select(Action)).one()
    jobs.wait_idle()
    before = _everything(session, env)
    now = env.library_path / library.audio_file_for(session, t.id).path
    with monkeypatch.context() as m:
        opened = open(now, "rb") if how == "played" else None
        if how == "tags":
            m.setattr(library, "write_tags", lambda *a: 1 / 0)
        elif how == "saving":  # the last moment: everything is in its place already
            m.setattr(app_module, "sync_track_file", lambda s, t, c: (library.sync_track_file(s, t, c), 1 / 0))
        elif how == "disk":
            real, moves = app_module.safe_files._move, []

            def full(a, b):  # the third move: the old file is in the library, the new one has left
                moves.append(b)
                if len(moves) == 3:
                    raise OSError(28, "No space left on device")
                real(a, b)
            m.setattr(app_module.safe_files, "_move", full)
        try:
            r, job = _undo(session, act)
        finally:
            if opened:
                opened.close()
    said = r.headers["location"].replace("+", "%20") if kept else job.message
    assert {"played": "open", "tags": "division", "saving": "division", "disk": "space"}[how] in said
    assert _everything(session, env) == before and session.get(Action, act.id).undone_by is None and _clean(env) is True
    if how == "played" and not kept:
        assert net.fetched == ["short1"]  # found out before the download
    _undo(session, act)  # and now it works
    assert session.get(Action, act.id).undone_by and _file(session, env, t)[1] >= LONG - 60 and session.get(Track, t.id).title == "long1"


def test_a_song_being_played_keeps_its_file(net, env, session):
    t = _song(session, env)
    before = _everything(session, env)
    with open(env.library_path / "old.mp3", "rb"):
        job = jobs.submit_tracks("download", "Download", app_module.job_download, [t.id], True)
        jobs.wait_idle()
        session.expire_all()
        assert "open in another program" in session.get(Job, job).message
    assert _everything(session, env) == before and _clean(env) is True and session.exec(select(Action)).all() == []


def test_tags_that_fail_leave_the_old_name(env, session, monkeypatch):
    t = _song(session, env)
    monkeypatch.setattr(library, "write_tags", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        library.sync_track_file(session, t, env)
    assert (env.library_path / library.audio_file_for(session, t.id).path).is_file() and (env.library_path / "old.mp3").is_file()


def test_youtube_is_not_asked_while_the_song_is_played(net, env, session, monkeypatch):
    t = _song(session, env)
    act = _replace(session, t)
    monkeypatch.setattr(app_module.YouTubeFirst, "song", lambda *a, **k: pytest.fail("YouTube was changed"))
    with open(env.library_path / library.audio_file_for(session, t.id).path, "rb"):
        job = jobs.submit_tracks("youtube", "Undo", app_module.job_undo, [t.id], {t.id: act.id}, "", True)
        jobs.wait_idle()
    session.expire_all()
    assert session.get(Job, job).status == "failed" and "open in another program" in session.get(Job, job).message


def test_a_cover_that_may_be_there_later_is_waited_for(env, session, monkeypatch):
    """The image service is down: nothing is undone, instead of everything but the cover."""
    t = _with_cover(session, "database https://img.example/a.jpg")
    with history.action(session, t, "cover_upload"):
        t.cover_path, t.cover_source = covers.save_cover(get_data_dir(), t.id, covers.normalize_cover(_jpeg("blue"))), "manual"
        t.title = "New"
    session.commit()
    _forget(t)

    def down(urls):
        app_module.http._asking.log.note("images", "timed out")
    monkeypatch.setattr(covers, "fetch_image", down)
    act = session.exec(select(Action)).one()
    _r, job = _undo(session, act)
    assert "Try again later" in job.message and not act.undone_by and t.title == "New"
    monkeypatch.setattr(covers, "fetch_image", lambda urls: None)  # it answers: the picture is gone
    _r, job = _undo(session, act)
    assert "no longer kept" in job.message and act.undone_by and t.title == "Cover"


def test_the_page_says_before_that_the_cover_is_lost(env, session):
    t = _with_cover(session, "")
    with history.action(session, t, "db_search"):
        t.cover_path, t.cover_source, t.title = covers.save_cover(get_data_dir(), t.id, covers.normalize_cover(_jpeg("blue"))), "manual", "New"
    session.commit()
    with TestClient(app_module.app) as client:
        assert "without the cover" not in client.get(f"/tracks/{t.id}").text
        _forget(t)
        assert "without the cover" in client.get(f"/tracks/{t.id}").text
