import os
import re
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


# ---------- what a page shows, by the app's own names (app.ACTIONS, app.icon): tests don't spell out markup ----------

def _label(key: str) -> str:
    from music_organizer.app import ACTION_LABELS
    return str(ACTION_LABELS[key])


def _whole(text: str) -> str:
    """text, not the start of a longer name ('Forget' isn't found in 'Forget wrong sources')."""
    return re.escape(text) + r"(?!\s?\w)"


def has_action(html: str, key: str) -> bool:
    """The button or menu entry of app.ACTIONS[key] (its icon and name) is in the page."""
    return re.search(_whole(_label(key)), html) is not None


def actions_in(html: str, key: str) -> int:
    """How many buttons of app.ACTIONS[key] the page has."""
    return len(re.findall(_whole(_label(key)), html))


def action_at(html: str, key: str) -> int:
    """Where the button of app.ACTIONS[key] is in the page (to compare the order of buttons)."""
    found = re.search(_whole(_label(key)), html)
    assert found, f"no {key} button"
    return found.start()


def step(text: str) -> str:
    """A State menu as the row shows it: its text and the caret ('Not in DB', 'Unsure Data')."""
    from music_organizer.app import icon
    return f"{text} {icon('chevron-down', 'caret')}"


def has_mark(html: str, icon_name: str) -> bool:
    """A field carries the mark (`lightbulb`: your hint, `lock`: locked)."""
    from music_organizer.app import icon
    return re.search(r'<span class="lock"[^>]*>' + re.escape(str(icon(icon_name))), html) is not None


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
    from music_organizer.metadata import http
    from music_organizer.services import collector, follow_up
    follow_up.drop()
    collector.clear()
    http._song_search_off_until = 0.0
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
    monkeypatch.setattr(app, "watch_sign_in", lambda _closing: None)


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
def _services_respond(monkeypatch):
    """The small question a job of several songs asks each service (services/outages.py): all respond, nothing is
    asked. tests/test_outage_window.py says otherwise."""
    from music_organizer.services import outages
    monkeypatch.setattr(outages, "responds", lambda service: True)


@pytest.fixture(autouse=True)
def _no_saved_thumbnails(monkeypatch):
    """The thumbnails of found sources aren't loaded (tests/test_covers_offline.py does, from a fake)."""
    from music_organizer.services import videos
    monkeypatch.setattr(videos, "save_thumbnails", lambda session, sources: None)
    monkeypatch.setattr(videos, "thumbnails_wanted", lambda sources: False)


@pytest.fixture(autouse=True)
def _connected(monkeypatch):
    """There is an internet connection, and nothing is asked to find out. tests/test_connection.py says otherwise."""
    from music_organizer.services import connection
    monkeypatch.setattr(connection, "windows", lambda: connection.INTERNET)
    monkeypatch.setattr(connection, "_reached", lambda: True)
    monkeypatch.setattr(connection, "_offline", False)
    monkeypatch.setattr(connection, "_tested", -1e9)
    monkeypatch.setattr(connection, "_tested_level", connection.INTERNET)


@pytest.fixture(autouse=True)
def _no_online_while_writing(monkeypatch):
    """Going online while holding the database write lock is an error in tests (services/replay.py)."""
    from music_organizer.services import replay
    monkeypatch.setattr(replay, "GUARD", "raise")
