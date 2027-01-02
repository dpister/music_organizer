"""Work beside a job (services/beside.py) and the downloads that use it (app.job_download). No network, no ffmpeg."""
import sys
import threading
import time

import pytest
from sqlalchemy import event
from sqlmodel import select

from conftest import make_mp3
from music_organizer import app as app_module
from music_organizer import procs
from music_organizer.config import local_dir
from music_organizer.db import session as db_session
from music_organizer.db.models import AudioFile, Job, Source, Track
from music_organizer.services import beside, file_types, history, jobs, outages
from music_organizer.sources import download, ytdlp


def _until(condition, seconds=5):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "it took too long"
        time.sleep(0.01)


class Ctx:
    def __init__(self):
        self.job_id, self.status, self.note, self.shown = 1, "done", "", []

    def progress(self, done, total, message=""):
        self.shown.append(done)


# ---------------- the helper ----------------

def _run(ctx, keys, work, finish, dropped, **more):
    with beside.Work(ctx, work, finish, dropped.append, **more) as at_work:
        for i, key in enumerate(keys):
            at_work.at(i, len(keys), str(key))
            with at_work.opening("download", key) as song:
                song.give(key)
            yield at_work


def test_songs_are_finished_by_the_job_and_never_more_than_ahead_are_open():
    ctx, seen, dropped, me = Ctx(), {}, [], threading.current_thread()

    def finish(key, prepared, outcome):
        assert threading.current_thread() is me and prepared == key
        seen[key] = outcome()
    def work(key):
        assert threading.current_thread() is not me
        time.sleep(0.02 if key % 2 else 0.001)  # they end in any order
        return key * 10
    for at_work in _run(ctx, range(1, 13), work, finish, dropped, ahead=3):
        assert len(at_work.open) < 3
    assert seen == {k: k * 10 for k in range(1, 13)} and sorted(dropped) == list(range(1, 13))
    assert ctx.shown == sorted(ctx.shown) and ctx.shown[-1] == 12 and not jobs._songs_at_work


def test_ahead_works_on_the_next_ones_once_and_stop_ends_it():
    started, go = [], threading.Event()

    def work(key):
        started.append(key)
        if key == "b":
            raise ValueError("broken")
        if key == "d":
            while not go.wait(0.01):
                jobs.check_stop()
        return key.upper()
    with beside.Ahead(work, ["a", "b", "c", "d", "e"], at_once=1, ahead=3) as ahead:
        assert ahead.result("a") == "A" and "d" not in started and "e" not in started
        for _again in range(2):
            with pytest.raises(ValueError):
                ahead.result("b")
    assert sorted(started) == sorted(set(started)) and "e" not in started  # (d was stopped, or never started)


def test_a_song_that_fails_does_not_stop_the_others():
    ctx, good, bad, dropped = Ctx(), [], [], []

    def work(key):
        if key == 2:
            raise ValueError("broken")

    def finish(key, _prepared, outcome):
        try:
            outcome()
            good.append(key)
        except ValueError:
            bad.append(key)
    list(_run(ctx, [1, 2, 3, 4], work, finish, dropped))
    assert sorted(good) == [1, 3, 4] and bad == [2] and sorted(dropped) == [1, 2, 3, 4]


def test_stop_ends_the_programs_and_drops_the_open_songs(env):
    """A real program that would run for a minute."""
    finished, dropped = [], []

    def job(ctx, ids):
        for _ in _run(ctx, ids, lambda key: procs.run_stoppable([sys.executable, "-c", "import time; time.sleep(60)"], 90),
                      lambda key, _p, outcome: finished.append((key, outcome())), dropped):
            pass
    start = time.monotonic()
    job_id = jobs.submit_tracks("download", "Download", job, [1, 2, 3, 4])
    _until(lambda: 2 in jobs._songs_at_work)
    jobs.cancel(job_id)
    jobs.wait_idle(10)
    assert time.monotonic() - start < 10 and finished == [] and not jobs._songs_at_work
    assert sorted(dropped) == sorted(set(dropped)) and dropped
    with db_session.Session(db_session.get_engine()) as s:
        assert s.get(Job, job_id).status == "cancelled" and s.get(Job, job_id).message == "Stopped after 0 of 4."


def test_a_program_that_takes_too_long_is_ended():
    with pytest.raises(procs.subprocess.TimeoutExpired):
        procs.run_stoppable([sys.executable, "-c", "import time; time.sleep(60)"], 0.3)
    done = procs.run_stoppable([sys.executable, "-c", "import sys; sys.stderr.write('no'); sys.exit(3)"], 30)
    assert done.returncode == 3 and done.stderr == b"no"


def test_two_jobs_that_hold_each_others_next_song_both_end(env):
    both, seen = threading.Barrier(2), []

    def job(ctx, ids):
        for i, at_work in enumerate(_run(ctx, ids, lambda key: key, lambda key, _p, outcome: seen.append(key), [], ahead=5)):
            if i == 0:
                both.wait(5)  # each has its first song open
    jobs.submit_tracks("check", "One", job, [1, 2])
    jobs.submit_tracks("download", "Other", job, [2, 1])
    jobs.wait_idle(10)
    assert sorted(seen) == [1, 1, 2, 2]


# ---------------- downloads ----------------

@pytest.fixture
def songs(env, session, monkeypatch):
    """Four songs; YouTube and ffmpeg are faked. .hold: ffmpeg waits; .bad: video ids ffmpeg fails at."""
    class Fake:
        def __init__(self):
            self.fetched, self.converted, self.bad, self.hold, self.ids = [], [], set(), threading.Event(), []
    fake = Fake()
    fake.hold.set()
    for n in range(4):
        t = Track(title=f"Song {n}", artist="A")
        session.add(t)
        session.flush()
        session.add(Source(track_id=t.id, external_id=f"v{n}", url=f"https://youtu.be/v{n}", title=f"Song {n}"))
        fake.ids.append(t.id)
    session.commit()

    def fetch(url, cfg, cookies=False, outtmpl="", **kw):
        assert "postprocessors" not in kw
        vid = url.rsplit("/", 1)[1]
        open(outtmpl % {"id": vid, "ext": "webm"}, "wb").write(b"opus audio")
        fake.fetched.append(vid)
        return {"id": vid, "title": "x", "acodec": "opus", "abr": 130}

    def ffmpeg(args, timeout):
        vid = args[args.index("-i") + 1].replace("\\", "/").rsplit("/", 1)[1].removesuffix(".webm")
        while not fake.hold.wait(0.02):
            jobs.check_stop()
        fake.converted.append((vid, args))
        if vid in fake.bad:
            return procs.subprocess.CompletedProcess(args, 1, None, b"Invalid data")
        make_mp3(download.Path(args[-1]))
        return procs.subprocess.CompletedProcess(args, 0, None, b"")
    monkeypatch.setattr(download, "download", fetch)
    monkeypatch.setattr(file_types.procs, "run_stoppable", ffmpeg)
    monkeypatch.setattr(download, "ffmpeg_available", lambda cfg: True)
    monkeypatch.setattr(download, "fetch_image", lambda urls: None)

    def no_database(*_a):  # ffmpeg's threads touch no database
        assert not threading.current_thread().name.startswith("beside"), "the database, beside the job"
    engine = db_session.get_engine()
    event.listen(engine, "before_cursor_execute", no_database)
    yield fake
    fake.hold.set()
    event.remove(engine, "before_cursor_execute", no_database)


def _message(session, job_id):
    session.expire_all()
    return session.get(Job, job_id).message


def _files(session):
    session.expire_all()
    return {f.track_id: f for f in session.exec(select(AudioFile))}


def _staging():
    folder = local_dir() / "staging"
    return [p for p in folder.iterdir()] if folder.is_dir() else []


def _download(ids, again=False):
    return jobs.submit_tracks("download", "Download", app_module.job_download, ids, again)


def test_the_next_songs_are_downloaded_while_one_is_converted(songs, session, env):
    songs.hold.clear()
    job = _download(songs.ids)
    _until(lambda: len(songs.fetched) == 3)
    time.sleep(0.1)
    assert songs.fetched == ["v0", "v1", "v2"] and not _files(session)  # (3 open at most)
    assert session.get(Job, job).progress == 0
    songs.hold.set()
    jobs.wait_idle()
    files = _files(session)
    assert _message(session, job).startswith("Downloaded 4/4.") and files.keys() == set(songs.ids)
    assert all((env.library_path / f.path).is_file() and f.bitrate == 130 and f.format == "mp3" for f in files.values())
    assert _staging() == []


def test_one_that_cannot_be_converted(songs, session):
    songs.bad.add("v1")
    job = _download(songs.ids)
    jobs.wait_idle()
    assert "Downloaded 3/4. Failed: Song 1: ffmpeg couldn't convert the audio: Invalid data" in _message(session, job)
    assert _files(session).keys() == set(songs.ids) - {songs.ids[1]} and _staging() == []


def test_stop_leaves_the_open_songs_as_they_were(songs, session):
    songs.hold.clear()
    job = _download(songs.ids)
    _until(lambda: len(songs.fetched) == 3)
    jobs.cancel(job)
    jobs.wait_idle(10)
    assert _message(session, job) == "Stopped after 0 of 4." and not _files(session) and _staging() == []


@pytest.mark.parametrize("change, said", [("deleted", ""), ("video", "it got another video meanwhile"), ("file", "it got a file meanwhile")])
def test_a_song_changed_during_the_conversion(songs, session, env, change, said):
    songs.hold.clear()
    job = _download(songs.ids[:2])
    _until(lambda: len(songs.fetched) == 2)
    t = session.get(Track, songs.ids[0])
    if change == "deleted":
        for src in session.exec(select(Source).where(Source.track_id == t.id)):
            session.delete(src)
        session.flush()
        session.delete(t)
    elif change == "video":
        new = Source(track_id=t.id, external_id="other", url="https://youtu.be/other", title="Other")
        session.add(new)
        session.flush()
        t.preferred_source_id = new.id
    else:
        make_mp3(env.library_path / "mine.mp3")
        session.add(AudioFile(track_id=t.id, path="mine.mp3"))
    session.commit()
    songs.hold.set()
    jobs.wait_idle()
    message = _message(session, job)
    assert message.startswith("Downloaded 1/2.") and "Failed" not in message and (f"Skipped: Song 0: {said}" in message) == bool(said)
    assert songs.ids[1] in _files(session) and _staging() == []
    if change == "file":
        assert _files(session)[songs.ids[0]].path == "mine.mp3"


def test_undo_of_a_download_again(songs, session, env):
    tid = songs.ids[0]
    make_mp3(env.library_path / "old.mp3", 99)
    session.add(AudioFile(track_id=tid, path="old.mp3", format="mp3"))
    session.commit()
    _download([tid], again=True)
    jobs.wait_idle()
    new = env.library_path / _files(session)[tid].path
    assert new.stat().st_size < 60 * 417
    act = session.exec(select(history.Action).where(history.Action.key == "download")).one()
    history.undo(session, act)
    session.commit()
    assert (env.library_path / _files(session)[tid].path).stat().st_size >= 99 * 417


def test_open_songs_are_finished_before_the_job_waits(songs, session, monkeypatch):
    """YouTube stops responding at the third song: the two before are in the library when the window opens."""
    fetch, files_then = download.download, []

    def fails(url, *a, **k):
        if url.endswith(("v2", "v3")):
            with ytdlp._asking_youtube():
                raise download.yt_dlp.utils.DownloadError("ERROR: [youtube] x: Sign in to confirm you're not a bot")
        return fetch(url, *a, **k)

    def ask(self):
        files_then.append(set(_files(session)))
        return "stop"
    monkeypatch.setattr(download, "download", fails)
    monkeypatch.setattr(outages, "IN_A_ROW", 2)
    monkeypatch.setattr(outages.Watch, "ask", ask)
    job = _download(songs.ids)
    jobs.wait_idle()
    assert files_then == [set(songs.ids[:2])], _message(session, job)


@pytest.mark.parametrize("wanted, codec, suffix, tried", [
    ("mp3", "opus", ".webm", ["libmp3lame"]), ("opus", "opus", ".webm", ["copy", "libopus"]), ("opus", "mp4a.40.2", ".m4a", ["libopus"]), ("opus", "", ".webm", ["copy", "libopus"])])
def test_a_stream_in_the_librarys_format_is_copied(tmp_path, monkeypatch, wanted, codec, suffix, tried):
    """Else encoded, also when copying doesn't work."""
    asked = []

    def ffmpeg(args, timeout):
        asked.append(args[args.index("-codec:a") + 1])
        return procs.subprocess.CompletedProcess(args, 1, None, b"no")
    monkeypatch.setattr(file_types.procs, "run_stoppable", ffmpeg)
    fetched = download.Fetched(1, 1, tmp_path / f"a{suffix}", tmp_path, wanted, "ffmpeg", {"acodec": codec} if codec else None, False, None)
    with pytest.raises(download.DownloadError):
        download.convert(fetched)
    assert asked == tried
