import os
import tempfile
from pathlib import Path

import pytest
from sqlmodel import Session

from music_organizer.config import Config, save_config
from music_organizer.db import session as db_session
from music_organizer.services import jobs

# This computer's folder for the whole run, under the per-test one (_local_dir): a test that undoes its monkeypatches
# (monkeypatch.undo()) falls back to this, never to the real %LOCALAPPDATA%\LibSync (its settings, the YouTube sign-in).
os.environ["LIBSYNC_LOCAL"] = tempfile.mkdtemp(prefix="libsync-tests-")

# A valid MPEG-1 Layer III frame (128 kbps, 44.1 kHz): 4-byte header + padding to 417 bytes.
_FRAME = bytes([0xFF, 0xFB, 0x90, 0x64]) + bytes(413)


def make_mp3(path: Path, frames: int = 40) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_FRAME * frames)
    return path


@pytest.fixture(autouse=True)
def _local_dir(tmp_path, monkeypatch):
    """This computer's folder (%LOCALAPPDATA%/LibSync) is a temp folder in every test."""
    monkeypatch.setenv("LIBSYNC_LOCAL", str(tmp_path / "local"))
    monkeypatch.delenv("MUSIC_ORGANIZER_DATA", raising=False)
    # without settings the library would be the real Music\LibSync Library: a temp folder instead
    from music_organizer import config
    from music_organizer.services import library_dir
    monkeypatch.setattr(config, "DEFAULT_LIBRARY", tmp_path / "DefaultLibrary")
    monkeypatch.setattr(library_dir, "DEFAULT_LIBRARY", tmp_path / "DefaultLibrary")
    monkeypatch.setattr(library_dir, "LEGACY_DATA_DIR", tmp_path / "no-legacy-data")
    monkeypatch.setattr(library_dir, "in_use_warning", None)


@pytest.fixture
def env(tmp_path, monkeypatch):
    lib = tmp_path / "Library"  # its data: Library/.libsync, as in the app
    db_session.reset_engine()
    # tests never hit the network
    cfg = Config(library_root=str(lib), anime_lookup=False, music_db_lookup=False, use_descriptions=False)
    save_config(cfg)
    yield cfg
    # Background jobs a test started (an export after an edit) finish here, in this test's database: otherwise
    # they run during the next test, while its database is being created ("no such table").
    jobs.wait_idle()
    # songs marked as worked on by jobs a test faked (jobs.submit monkeypatched: they never run): the next test's
    # songs have the same ids
    with jobs._pending_lock:
        jobs._pending.clear()
    db_session.reset_engine()


@pytest.fixture
def session(env):
    with Session(db_session.get_engine()) as s:
        yield s


@pytest.fixture(autouse=True)
def _no_auto_check(monkeypatch):
    """The automatic check of files and playlists (app start, Import page) runs only in the test about it."""
    from music_organizer import app
    monkeypatch.setattr(app, "auto_check", lambda: None)


@pytest.fixture(autouse=True)
def _no_recycle_bin(monkeypatch):
    """Deleted test files never land in the real Recycle Bin."""
    from music_organizer import recycle
    monkeypatch.setattr(recycle, "recycle", lambda path: path.unlink())


@pytest.fixture(autouse=True)
def _no_artist_lookups(monkeypatch):
    """Channel-as-artist confirmation asks Deezer: never in tests (a test can patch it back)."""
    from music_organizer.metadata import musicdb, vocadb
    monkeypatch.setattr(musicdb, "deezer_artist_known", lambda name, min_fans=1000: False)
    monkeypatch.setattr(vocadb, "producers", lambda title, sung_by, length=None: [])
    monkeypatch.setattr(musicdb, "fetch_entry", lambda entry_id, country="US": None)  # an entry read by its id
    from music_organizer.services import anime_info
    monkeypatch.setattr(anime_info, "STORE_SEARCHES", lambda title: [])
    from music_organizer.services import matching
    monkeypatch.setattr(matching, "SERIES_SONG", lambda *a: None)


@pytest.fixture(autouse=True)
def _no_online_while_writing(monkeypatch):
    """Going online while holding the database write lock is an error in tests (services/replay.py)."""
    from music_organizer.services import replay
    monkeypatch.setattr(replay, "GUARD", "raise")
