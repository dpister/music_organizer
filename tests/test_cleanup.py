"""The daily clean-up (services/cleanup.py): what goes when, and what stays."""
import os
import threading
import time
from datetime import timedelta

import pytest
from sqlmodel import select

from conftest import make_mp3
from music_organizer import app as app_module
from music_organizer.config import local_dir
from music_organizer.db.models import AudioFile, Job, Source, Track, utcnow
from music_organizer.metadata import covers
from music_organizer.services import cleanup, history, jobs, videos


def _song(session, vid, state="", alive=True, **track):
    t = Track(title=vid, artist="A", **track)
    session.add(t)
    session.flush()
    src = Source(track_id=t.id, external_id=vid, url=f"https://youtu.be/{vid}", video_state=state, alive=alive)
    session.add(src)
    session.flush()
    t.preferred_source_id = src.id
    session.commit()
    return t


def _suggest(session, track, vid, days, **more):
    src = Source(**{"track_id": track.id, "external_id": vid, "url": f"https://youtu.be/{vid}", "suggested": True, "origin": "search",
                    "created_at": utcnow() - timedelta(days=days), "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/x.jpg"} | more)
    session.add(src)
    session.commit()
    _preview(vid, 3)


def _preview(vid, days):
    videos.preview_dir().mkdir(parents=True, exist_ok=True)
    path = videos.preview_dir() / f"{vid}.webm"
    path.write_bytes(b"sound")
    return _aged(path, days)


def _aged(path, days):
    at = time.time() - days * 86400
    for p in [*path.rglob("*"), path] if path.is_dir() else [path]:
        os.utime(p, (at, at))
    return path


def _clean(session):
    job = jobs.submit("storage", "Daily clean-up", cleanup.run, quiet=True)
    jobs.wait_idle()
    session.expire_all()
    done = session.get(Job, job)
    assert done.status == "done"
    return done.message


def _left(session):
    return ({s.external_id for s in session.exec(select(Source).where(Source.suggested == True))},  # noqa: E712
            {p.stem for p in videos.preview_dir().iterdir()})


def test_suggestions_and_previews(env, session):
    works, gone = _song(session, "works"), _song(session, "gone", "gone", alive=False)
    _suggest(session, works, "old", 8)
    _suggest(session, works, "new", 6)
    _suggest(session, works, "link", 30, origin="link")     # you added it
    _suggest(session, works, "wrong", 30, rejected=True)    # stays known as wrong, its preview isn't needed
    _suggest(session, gone, "wanted", 60)                   # still waits for another video
    _suggest(session, _song(session, "adult", "age"), "also wanted", 60)
    _suggest(session, _song(session, "enough", "gone", alive=False, local_only=True), "not wanted", 60)
    _preview("nobody's", 2)
    _preview("just used", 0)
    assert _clean(session).startswith("Deleted: 2 suggestions, 4 previews")
    assert _left(session) == ({"new", "link", "wrong", "wanted", "also wanted"}, {"new", "link", "wanted", "also wanted", "just used"})
    assert _clean(session) == "Nothing to delete."


def test_a_song_a_job_has_is_left_for_tomorrow(env, session):
    t = _song(session, "works")
    _suggest(session, t, "old", 8)
    with jobs._pending_lock:
        jobs._pending[t.id] = {"check": 1}
    assert _clean(session) == "Nothing to delete." and _left(session) == ({"old"}, {"old"})


def test_a_replaced_video_keeps_the_previews_one_more_day(env, session):
    t = _song(session, "gone", "gone", alive=False)
    for vid in ("one", "two"):
        _suggest(session, t, vid, 9)
    with history.action(session, t, "video_local"):
        videos.use_source(session, t, session.exec(select(Source).where(Source.external_id == "one")).one())
    session.commit()
    assert _clean(session) == "Nothing to delete." and _left(session) == (set(), {"one", "two"})
    for p in videos.preview_dir().iterdir():
        _aged(p, 1.1)
    assert _clean(session) == "Deleted: 2 previews."
    # Undo brings the suggestion back. Deleted later, it doesn't stand in the way of the redo
    act = session.exec(select(history.Action).where(history.Action.key == "video_local")).one()
    undone = history.undo(session, act)
    session.commit()
    assert _left(session)[0] == {"one", "two"}
    session.delete(session.exec(select(Source).where(Source.external_id == "two")).one())
    session.commit()
    assert history.undo_problem(session, undone) == ""


def test_kept_for_undo_from_the_day_it_was_replaced(env, session):
    """However old the file itself is."""
    t = _song(session, "works")
    old = _aged(make_mp3(env.library_path / "a.mp3"), 400)
    session.add(AudioFile(track_id=t.id, path="a.mp3"))
    session.commit()
    with history.action(session, t, "download"):
        assert history.keep_file(t.id, old)
    session.commit()
    kept, = history.kept_dir("files").iterdir()
    assert _clean(session) == "Nothing to delete." and kept.is_file()
    _aged(kept, history.KEEP_DAYS + 1)
    assert _clean(session) == "Deleted: 1 files for Undo." and not kept.exists()


def test_unfinished_downloads_imports_and_left_overs(env, session):
    staging = local_dir() / "staging"
    for name, days in (("12", 2), ("13", 0), ("preview-x", 2), ("import/aaa", 2), ("import/bbb", 0)):
        make_mp3(staging / name / "a.mp3")
        _aged(staging / name, days)
    for name in cleanup.LEFT_OVER:
        (local_dir() / name).write_bytes(b"x")
        _aged(local_dir() / name, 2)
    thumb = covers._saved_path(["https://i.ytimg.com/vi/forgotten/x.jpg"])
    make_mp3(thumb)
    _aged(thumb, 2)
    waiting = Job(kind="import", label="Import 1 file", status="queued")  # the picked files wait for it
    session.add(waiting)
    session.commit()
    assert _clean(session) == "Deleted: 1 thumbnails, 2 unfinished downloads and imports, 2 left over files."
    assert (staging / "import" / "aaa").is_dir() and not thumb.exists()
    waiting.status = "done"
    session.add(waiting)
    session.commit()
    assert _clean(session) == "Deleted: 1 unfinished downloads and imports."
    assert {p.name for p in staging.iterdir() if p.name != "previews"} == {"13", "import"} and (staging / "import" / "bbb").is_dir()


def test_one_part_that_fails_does_not_stop_the_others(env, session, monkeypatch):
    monkeypatch.setattr(cleanup, "old_suggestions", lambda: 1 / 0)
    _preview("nobody's", 2)
    assert _clean(session) == "Deleted: 1 previews." and not cleanup.due()


@pytest.mark.parametrize("due", [True, False])
def test_once_a_day_and_not_at_the_start(env, session, monkeypatch, due):
    monkeypatch.setattr(app_module, "CLEANUP_AFTER", 0.2)
    monkeypatch.setattr(app_module, "CLEANUP_LOOK", 0.05)
    started, closing = [], threading.Event()
    monkeypatch.setattr(app_module.jobs, "submit", lambda kind, *a, **k: started.append(kind))
    monkeypatch.setattr(cleanup, "due", lambda: due and not started)
    thread = threading.Thread(target=app_module.watch_cleanup, args=(closing,))
    thread.start()
    time.sleep(0.1)
    assert started == []
    time.sleep(0.4)
    closing.set()
    thread.join(5)
    assert started == (["storage"] if due else [])
