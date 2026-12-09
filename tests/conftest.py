from pathlib import Path

import pytest
from sqlmodel import Session

from music_organizer.config import Config, save_config
from music_organizer.db import session as db_session
from music_organizer.services import jobs

# A valid MPEG-1 Layer III frame (128 kbps, 44.1 kHz): 4-byte header + padding to 417 bytes.
_FRAME = bytes([0xFF, 0xFB, 0x90, 0x64]) + bytes(413)


def make_mp3(path: Path, frames: int = 40) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_FRAME * frames)
    return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    lib = tmp_path / "Library"
    monkeypatch.setenv("MUSIC_ORGANIZER_DATA", str(data))
    db_session.reset_engine()
    # tests never hit the network
    cfg = Config(library_root=str(lib), anime_lookup=False, music_db_lookup=False, use_descriptions=False)
    save_config(cfg)
    yield cfg
    # Background jobs a test started (an export after an edit) finish here, in this test's database: otherwise
    # they run during the next test, while its database is being created ("no such table").
    jobs.wait_idle()
    db_session.reset_engine()


@pytest.fixture
def session(env):
    with Session(db_session.get_engine()) as s:
        yield s


@pytest.fixture(autouse=True)
def _no_artist_lookups(monkeypatch):
    """Channel-as-artist confirmation asks Deezer: never in tests (a test can patch it back)."""
    from music_organizer.metadata import musicdb
    monkeypatch.setattr(musicdb, "deezer_artist_known", lambda name, min_fans=1000: False)
    monkeypatch.setattr(musicdb, "fetch_entry", lambda entry_id, country="US": None)  # an entry read by its id
    from music_organizer.services import anime_info
    monkeypatch.setattr(anime_info, "STORE_SEARCHES", lambda title: [])
    from music_organizer.services import matching
    monkeypatch.setattr(matching, "SERIES_SONG", lambda *a: None)
