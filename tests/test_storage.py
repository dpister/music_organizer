"""Settings, Storage: the sizes of this computer's folder and what may be cleared (services/storage.py)."""
import logging
from logging.handlers import RotatingFileHandler

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from conftest import make_mp3
from music_organizer import app as app_module
from music_organizer.config import get_data_dir, local_dir
from music_organizer.db.models import ChangeLog, Source, Track
from music_organizer.metadata import answers, covers
from music_organizer.services import history, jobs, storage, videos
from test_undo_downloads import _jpeg, _with_cover


def _put(rel, size):
    p = local_dir() / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size)
    return p


def _line(key):
    return next(x for x in storage.lines()[0] if x.key == key)


def test_every_byte_is_in_one_line(env, session):
    _put("tools/deno/deno.exe", 3_000_000)
    _put("webview/EBWebView/Default/Cache/Cache_Data/f_1", 2_000_000)
    _put("webview/EBWebView/Default/Local Storage/leveldb/1.log", 400_000)
    _put("staging/12/x.webm", 100_000)
    _put("history/files/a.mp3", 500_000)
    _put("cache/thumbnails/a.jpg", 50_000)
    lines, total = storage.lines()
    got = {x.key: (x.size, x.clears) for x in lines}
    assert got["programs"] == (3_000_000, 0) and got["window"] == (2_400_000, 2_000_000) and got["undo"] == (500_000, 0)
    assert got["rest"][0] >= 150_000 and sum(x.size for x in lines) == total
    with TestClient(app_module.app) as client:
        assert "/settings/storage" in client.get("/settings?tab=computer").text  # (not counted with the page)
        box = client.get("/settings/storage").text
        assert "3.0 MB" in box and "2.4 MB" in box and "Clear 2.0 MB?" in box and "can&#39;t be downloaded again" in box


@pytest.mark.parametrize("n, text", [(0, "0 MB"), (9, "under 0.1 MB"), (1_240_000, "1.2 MB"), (156_400_000, "156 MB"), (1_480_000_000, "1.5 GB")])
def test_size_text(n, text):
    assert storage.size_text(n) == text


def test_the_windows_cache_goes_at_the_next_start(env):
    cache, kept = _put("webview/EBWebView/Default/Cache/f", 10), _put("webview/EBWebView/Default/Local Storage/l", 10)
    storage.clear_window_cache()
    assert cache.is_file()  # nobody asked
    with TestClient(app_module.app) as client:
        assert "next time LibSync starts" in client.post("/settings/storage/clear", data={"what": "window"}).text
        assert "Will be cleared the next time" in client.get("/settings/storage").text
        assert client.post("/settings/storage/clear", data={"what": "programs"}).status_code == 404
    assert cache.is_file()
    with open(cache, "rb"):  # an older window still has it open
        storage.clear_window_cache()
    assert (local_dir() / storage.CLEAR_WINDOW).is_file()
    storage.clear_window_cache()
    assert not cache.exists() and kept.is_file() and not (local_dir() / storage.CLEAR_WINDOW).exists()


def test_previews_but_not_those_a_job_uses(env, session):
    for vid in ("free", "busy"):
        t = Track(title=vid, artist="A")
        session.add(t)
        session.flush()
        session.add(Source(track_id=t.id, external_id=vid, url=vid))
        _put(f"staging/previews/{vid}.webm", 100_000)
    session.commit()
    with jobs._pending_lock:
        jobs._pending[t.id] = {"check": 1}
    assert storage.clear("previews") == "Cleared 0.1 MB." and [p.stem for p in videos.preview_dir().iterdir()] == ["busy"]
    assert _line("previews").clears == 0 and _line("previews").why_not


def test_undo_keeps_what_cannot_be_had_again(env, session, monkeypatch):
    """An automatic cover goes, also one of an entry that doesn't say where it came from: its Undo loads it again."""
    origin = "database https://img.example/a.jpg"
    t = _with_cover(session, origin)
    with history.action(session, t, "cover_upload"):
        t.cover_path, t.cover_source = covers.save_cover(get_data_dir(), t.id, covers.normalize_cover(_jpeg("blue"))), "manual"
    session.commit()
    row = session.exec(select(ChangeLog).where(ChangeLog.kind == "cover")).one()
    row.old_data = {k: v for k, v in row.old_data.items() if k != "origin"}  # as before 2027-01-01
    session.add(row)
    session.commit()
    own, audio = row.new_data["hash"], make_mp3(history.kept_dir("files") / "a.mp3")
    other = history.kept_dir("covers") / "another library.jpg"
    other.write_bytes(covers.save_cover(get_data_dir(), 99, covers.normalize_cover(_jpeg("red")), origin) and (get_data_dir() / "covers/99.jpg").read_bytes())
    with jobs._pending_lock:
        jobs._pending[t.id] = {"check": 1}
    assert _line("undo").clears == 0
    with jobs._pending_lock:
        jobs._pending.clear()
    storage.clear("undo")
    session.expire_all()
    assert {p.stem for p in history.kept_dir("covers").iterdir()} == {own, other.stem} and audio.is_file()
    covers.forget_kept(get_data_dir(), t.id)
    act = session.get(history.Action, row.action_id)
    assert history.undo_problem(session, act) == "" and history.to_load(session, act)["cover"]["origin"] == origin
    assert _line("undo").clears == 0


def test_logs_in_use_are_emptied_and_go_on(env):
    path = _put("logs/libsync.log", 1000)
    old = _put("logs/libsync.log.1", 1000)
    handler = RotatingFileHandler(path, maxBytes=10_000, backupCount=4, encoding="utf-8")
    try:
        handler.emit(logging.makeLogRecord({"msg": "before"}))
        storage.clear("logs")
        handler.emit(logging.makeLogRecord({"msg": "after"}))
    finally:
        handler.close()
    assert not old.exists() and path.read_text("utf-8") == "after\n"


def test_answers(env):
    for n in range(5):
        answers.keep("deezer", (n,), b"x" * 300_000)
    assert _line("answers").clears > 1_500_000
    storage.clear("answers")
    assert _line("answers").size < 50_000
    assert answers.size()[0] == 0 and _line("answers").clears == 0
