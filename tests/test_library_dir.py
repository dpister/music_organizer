"""Step 5: the data lives in the library (<library>/.libsync), this computer's settings in LIBSYNC_LOCAL."""
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest
from conftest import has_action
from fastapi.testclient import TestClient

from music_organizer import config, server
from music_organizer.config import Config, load_config, local_settings_path, save_config
from music_organizer.db import session as db_session
from music_organizer.services import jobs, library_dir


def make_db(path: Path, songs: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE track (id INTEGER PRIMARY KEY, title VARCHAR)")
    con.executemany("INSERT INTO track (title) VALUES (?)", [(f"Song {i}",) for i in range(songs)])
    con.commit()
    con.close()


def songs_in(path: Path) -> int:
    with sqlite3.connect(path) as con:
        n = con.execute("SELECT COUNT(*) FROM track").fetchone()[0]
    con.close()
    return n


# ---- settings in two places ----

def test_settings_are_split_between_this_computer_and_the_library(tmp_path):
    lib = tmp_path / "Lib"
    save_config(Config(library_root=str(lib), ffmpeg_location="C:/ffmpeg", audio_format="opus", noise_words=["x"]))
    computer = json.loads(local_settings_path().read_text(encoding="utf-8"))
    library = json.loads((lib / ".libsync" / "settings.json").read_text(encoding="utf-8"))
    assert computer["library_root"] == str(lib) and computer["ffmpeg_location"] == "C:/ffmpeg"
    assert "audio_format" not in computer and "library_root" not in library and "ffmpeg_location" not in library
    assert library["audio_format"] == "opus" and library["noise_words"] == ["x"]
    assert (lib / ".libsync" / ".nomedia").exists()
    c = load_config()
    assert (c.library_root, c.ffmpeg_location, c.audio_format, c.noise_words) == (str(lib), "C:/ffmpeg", "opus", ["x"])


def test_another_computer_opening_the_library_gets_its_settings_but_keeps_its_own_paths(tmp_path, monkeypatch):
    lib = tmp_path / "Lib"
    save_config(Config(library_root=str(lib), ffmpeg_location="C:/here", audio_format="opus"))
    monkeypatch.setenv("LIBSYNC_LOCAL", str(tmp_path / "other-computer"))
    library_dir.set_library_root(lib)
    c = load_config()
    assert (c.audio_format, c.ffmpeg_location) == ("opus", "")


def _old_client(lib, **library):
    """This computer's settings as they were when the Google client was in them."""
    library_dir.set_library_root(lib)
    local = json.loads(local_settings_path().read_text("utf-8")) | {"google_client_id": "ID", "google_client_secret": "SECRET"}
    local_settings_path().write_text(json.dumps(local), "utf-8")
    config.write_settings(lib / ".libsync" / "settings.json", library)


def test_the_google_client_moves_from_this_computer_into_the_library(tmp_path):
    lib = tmp_path / "Lib"
    _old_client(lib, audio_format="opus")
    config.move_keys()
    c = load_config()
    assert (c.google_client_id, c.google_client_secret, c.audio_format) == ("ID", "SECRET", "opus")
    for path in (local_settings_path(), local_settings_path().with_name("settings.json.bak")):
        assert "SECRET" not in path.read_text("utf-8")
    _old_client(lib, google_client_id="mine", google_client_secret="too")  # the library's own stays
    config.move_keys()
    assert load_config().google_client_id == "mine" and "SECRET" not in local_settings_path().read_text("utf-8")


def test_the_google_client_is_not_lost_while_the_library_cannot_take_it(tmp_path):
    """Google shows the secret only once: it leaves this computer's settings only when the library has it."""
    lib = tmp_path / "Lib"
    _old_client(lib)
    (lib / ".libsync" / "settings.json").write_text("{damaged", "utf-8")
    (lib / ".libsync" / "settings.json.bak").unlink()
    config.move_keys()
    library_dir.set_library_root(tmp_path / "Gone")  # a drive that isn't connected
    config.move_keys()
    assert not (tmp_path / "Gone").exists()
    save_config(load_config())  # a setting saved before it was moved
    assert json.loads(local_settings_path().read_text("utf-8"))["google_client_secret"] == "SECRET"
    config.move_keys()
    assert load_config().google_client_secret == "SECRET"


def test_a_new_library_can_take_over_the_keys(env, tmp_path):
    from music_organizer.app import app
    lib = env.library_path
    with TestClient(app) as client:
        assert 'name="keys"' not in client.get("/settings").text  # none to copy
        env.acoustid_api_key, env.google_client_id, env.google_client_secret = "K", "ID", "S"
        save_config(env)
        assert 'name="keys"' in client.get("/settings").text
        for name, keys in (("A", {"keys": "true"}), ("B", {})):
            library_dir.set_library_root(lib)
            client.post("/library/create", data={"folder": str(tmp_path / name)} | keys)
            c = load_config()
            assert (c.acoustid_api_key, c.google_client_id, c.google_client_secret) == (("K", "ID", "S") if keys else ("", "", ""))
            assert c.normalize
        library_dir.set_library_root(lib)


def test_a_trial_run_on_a_data_copy_never_uses_this_computers_library(tmp_path, monkeypatch):
    monkeypatch.delenv("LIBSYNC_LOCAL")
    monkeypatch.setenv("MUSIC_ORGANIZER_DATA", str(tmp_path / "copy"))
    assert config.local_dir() == tmp_path / "copy" / "local"


def test_without_settings_this_computer_is_not_set_up(tmp_path):
    assert not config.is_set_up()
    assert load_config().library_root == str(config.DEFAULT_LIBRARY)
    library_dir.set_library_root(tmp_path / "Lib")
    assert config.is_set_up() and config.get_data_dir() == tmp_path / "Lib" / ".libsync"


# ---- the old data/ folder ----

# ---- backups ----

def test_one_backup_a_day_and_the_last_seven_kept(env):
    data = config.get_data_dir()
    make_db(data / "library.db", 4)
    backups = data / "backups"
    backups.mkdir()
    for day in range(1, 9):
        (backups / f"library-2026-01-0{day}.db").write_bytes(b"old")
    (backups / "my own copy.db").write_bytes(b"mine")
    made = library_dir.daily_backup()
    assert made is not None and songs_in(made) == 4
    assert library_dir.daily_backup() is None  # once a day
    ours = sorted(p.name for p in backups.glob("library-*.db"))
    assert len(ours) == 7 and ours[-1] == made.name and "library-2026-01-01.db" not in ours
    assert (backups / "my own copy.db").exists()


# ---- in use on another computer ----

def test_in_use_on_another_computer(env, monkeypatch):
    path = config.get_data_dir() / "in-use.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("COMPUTERNAME", "HERE")
    assert library_dir.in_use_by_other() is None
    path.write_text(json.dumps({"computer": "LAPTOP", "last_seen": time.time() - 30}), encoding="utf-8")
    assert library_dir.in_use_by_other() == "LAPTOP"
    path.write_text(json.dumps({"computer": "LAPTOP", "last_seen": time.time() - 600}), encoding="utf-8")
    assert library_dir.in_use_by_other() is None  # gone quiet: crashed or asleep
    library_dir.claim()
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        assert info["computer"] == "HERE" and info["pid"] == os.getpid()
        assert library_dir.in_use_by_other() is None  # ours
    finally:
        library_dir.release()
    assert not path.exists()


def test_the_server_asks_when_another_computer_has_it_open(env, monkeypatch):
    path = config.get_data_dir() / "in-use.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"computer": "LAPTOP", "last_seen": time.time()}), encoding="utf-8")
    monkeypatch.setattr(library_dir, "daily_backup", lambda: None)
    assert server._prepare_library() is None
    assert library_dir.in_use_warning == "LAPTOP"


# ---- moving the library ----

@pytest.fixture
def library(env, session):
    lib = env.library_path
    (lib / "Anime").mkdir(parents=True)
    (lib / "Anime" / "a.mp3").write_bytes(b"a" * 1000)
    (lib / "b.mp3").write_bytes(b"b" * 500)
    (lib / "Mix.m3u").write_text("#EXTM3U\n", encoding="utf-8")
    (lib / "desktop.ini").write_text("[.ShellClassInfo]\n", encoding="utf-8")
    (lib / ".libsync" / "covers").mkdir(parents=True, exist_ok=True)
    (lib / ".libsync" / "covers" / "1.jpg").write_bytes(b"jpg")
    return lib


def test_moving_the_library_copies_everything_then_removes_the_old_copy(library, tmp_path):
    new = tmp_path / "Elsewhere" / "Lib"
    steps = []
    n = library_dir.copy_library(library, new, config.get_data_dir() / "library.db", lambda *a: steps.append(a))
    assert n == 3 and steps
    assert (new / "Anime" / "a.mp3").read_bytes() == b"a" * 1000 and (new / "Mix.m3u").exists()
    assert (new / ".libsync" / "covers" / "1.jpg").exists() and (new / ".libsync" / "library.db").exists()
    assert (library / "b.mp3").exists()  # the old copy stays until the restart
    assert load_config().library_root == str(new)
    db_session.reset_engine()  # the restart
    library_dir.finish_move()
    assert library.exists() and [p.name for p in library.iterdir()] == ["desktop.ini"]  # the folder's own file
    assert not (new / "desktop.ini").exists()
    notes = library_dir.take_notices()
    assert notes[0]["label"] == "The library moved" and "emptied" in notes[0]["message"]


def test_a_file_that_differs_is_kept_after_a_move(library, tmp_path):
    new = tmp_path / "New"
    library_dir.copy_library(library, new, config.get_data_dir() / "library.db", lambda *a: None)
    (library / "b.mp3").write_bytes(b"changed afterwards")
    db_session.reset_engine()
    library_dir.finish_move()
    assert (library / "b.mp3").exists() and not (library / "Anime").exists() and not (library / ".libsync").exists()
    assert "1 files" in library_dir.take_notices()[0]["message"]


def test_a_stopped_move_removes_what_was_copied(library, tmp_path):
    new = tmp_path / "New"

    def progress(done, total, what):
        if done == 2:
            raise jobs.JobCancelled

    with pytest.raises(jobs.JobCancelled):
        library_dir.copy_library(library, new, config.get_data_dir() / "library.db", progress)
    assert not new.exists()
    assert load_config().library_root == str(library)
    assert not (config.local_dir() / "library-move.json").exists()


def test_where_the_library_can_move(library, tmp_path):
    check = library_dir.check_new_place
    assert check(library, tmp_path / "New") == ""
    assert "already" in check(library, library)
    assert "inside" in check(library, library / "sub")
    (tmp_path / "Full").mkdir()
    (tmp_path / "Full" / "x.txt").write_text("x")
    assert "empty folder" in check(library, tmp_path / "Full")
    assert "full path" in check(library, Path("relative/dir"))


# ---- the app ----

@pytest.fixture
def exits(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "request_exit", lambda code=0: calls.append(code) or True)
    return calls


def test_first_start_asks_where_the_library_is(tmp_path):
    from music_organizer.app import app
    db_session.reset_engine()
    with TestClient(app) as client:
        r = client.get("/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/welcome"
        assert client.get("/jobs").text == ""
        page = client.get("/welcome").text
        assert "Where is your library?" in page and str(config.DEFAULT_LIBRARY) in page
        assert client.get("/app/health").json()["app"] == "LibSync"
        assert not config.DEFAULT_LIBRARY.exists()  # nothing created before you chose
        bad = client.post("/welcome", data={"folder": "relative"}, follow_redirects=False)
        assert "full+path" in bad.headers["location"]
        lib = tmp_path / "Chosen"
        page = client.post("/welcome", data={"folder": str(lib)}, follow_redirects=False).text
        assert "Create a new, empty library" in page and "doesn't exist yet" in page  # asked first
        assert not config.is_set_up() and not lib.exists()
        r = client.post("/welcome", data={"folder": str(lib), "new": "yes"}, follow_redirects=False)
        assert r.headers["location"] == "/"
        assert config.is_set_up() and load_config().library_root == str(lib)
        assert client.get("/").status_code == 200
    assert (lib / ".libsync" / "library.db").exists()
    jobs.wait_idle()
    db_session.reset_engine()


def test_welcome_restarts_under_the_launcher(tmp_path, monkeypatch, exits):
    from music_organizer.app import app
    monkeypatch.setenv(config.LAUNCHER_ENV, "1")
    db_session.reset_engine()
    with TestClient(app) as client:
        html = client.post("/welcome", data={"folder": str(tmp_path / "Chosen"), "new": "yes"}).text
    assert "Restarting LibSync" in html and exits == [config.EXIT_RESTART]


def test_open_on_another_computer_asks_first(env, monkeypatch):
    from music_organizer.app import app
    monkeypatch.setattr(library_dir, "in_use_warning", "LAPTOP")
    db_session.reset_engine()
    with TestClient(app) as client:
        r = client.get("/settings", follow_redirects=False)
        assert r.headers["location"] == "/in-use"
        page = client.get("/in-use").text
        assert "The library is open on LAPTOP" in page and "Open it here anyway" in page
        assert db_session._engine is None  # the database wasn't touched
        r = client.post("/in-use/open-anyway", follow_redirects=False)
        assert r.headers["location"] == "/" and library_dir.in_use_warning is None
        assert client.get("/").status_code == 200
    library_dir.release()


def test_open_another_library(env, session, tmp_path, exits, monkeypatch):
    from music_organizer.app import app
    monkeypatch.setenv(config.LAUNCHER_ENV, "1")
    other = tmp_path / "Other"
    make_db(other / ".libsync" / "library.db", 2)
    with TestClient(app) as client:
        r = client.post("/library/open", data={"folder": str(env.library_path)}, follow_redirects=False)
        assert "open+now" in r.headers["location"] and exits == []
        html = client.post("/library/open", data={"folder": str(other)}).text
        assert "Restarting LibSync" in html and exits == [config.EXIT_RESTART]
    assert load_config().library_root == str(other)


def test_move_library_from_settings(env, library, tmp_path, exits):
    from music_organizer.app import app
    with TestClient(app) as client:
        full = tmp_path / "Full"
        full.mkdir()
        (full / "x").write_text("x")
        r = client.post("/library/move", data={"folder": str(full)}, follow_redirects=False)
        assert "empty+folder" in r.headers["location"]
        assert "Choose an empty folder" in client.get(r.headers["location"]).text
        new = tmp_path / "Moved"
        r = client.post("/library/move", data={"folder": str(new)}, follow_redirects=False)
        assert r.headers["location"] == "/settings?tab=library"
        jobs.wait_idle(10)
        assert "Copied 3 files" in client.get("/jobs").text
    assert exits == [config.EXIT_RESTART] and load_config().library_root == str(new)
    assert (new / "Anime" / "a.mp3").exists() and (new / ".libsync" / "library.db").exists()
    # the restart: the copied database still has the move job as running; it ends as done, not "Interrupted"
    db_session.reset_engine()
    library_dir.finish_move()
    with TestClient(app) as client:
        jobs.wait_idle()
        html = client.get("/jobs").text
    assert "Interrupted" not in html and "Your library now lives in" in html and "The library moved" not in html


def test_settings_page_has_a_tab_per_topic(env):
    from music_organizer.app import app
    with TestClient(app) as client:
        def shown(html):
            return [t for t in ("setup", "library", "app", "names") if f'data-panel="{t}" hidden' not in html]
        page = client.get("/settings").text
        at = [page.index(f'data-panel="{t}"') for t in ("setup", "library", "app", "names")]
        setup_tab, library_tab, app_tab, names_tab = (page[a:b] for a, b in zip(at, [*at[1:], None]))
        assert at == sorted(at) and shown(page) == ["setup"]
        assert "Playlist subfolder" in library_tab and 'name="country"' in app_tab and 'name="anime_name_language"' in names_tab
        for name in ("ffmpeg_location", "fpcalc_location", "acoustid_api_key", "cookies_file", "google_client_id"):
            assert f'name="{name}"' in setup_tab, name
        assert shown(client.get("/settings?tab=app").text) == ["app"] and shown(client.get("/settings?tab=computer").text) == ["setup"]
        assert shown(client.get("/settings?tab=app&problem=x").text) == ["library"]  # where the folder is
        assert has_action(page, "library_open") and has_action(page, "library_move")
        assert "Library data subfolder" in library_tab and "<code>.libsync</code>" in library_tab
        assert "Library data subfolder" not in app_tab
        r = client.post("/settings", data={"library_root": "C:/elsewhere", "audio_format": "opus"})
        assert r.json()["ok"]
    c = load_config()
    assert c.library_root == env.library_root and c.audio_format == "opus"  # the folder changes only by Open / Move


def test_notices_show_in_the_jobs_panel_at_start(env):
    from music_organizer.app import app
    library_dir.notice("Your data moved into the library", "It is in X now.")
    with TestClient(app) as client:
        jobs.wait_idle()
        html = client.get("/jobs").text
    assert "Your data moved into the library" in html and "It is in X now." in html


# ---- a new library is asked for; two versions of the database ----

def test_a_folder_with_music_but_no_database_is_asked_about(tmp_path):
    """The library is still syncing from another computer: its songs are there, .libsync\\library.db isn't yet."""
    from music_organizer.app import app
    lib = tmp_path / "Music"
    (lib / "Anime").mkdir(parents=True)
    for name in ("a.mp3", "Anime/b.opus", "cover.jpg"):
        (lib / name).write_bytes(b"x")
    (lib / ".libsync").mkdir()
    (lib / ".libsync" / "covers").mkdir()
    db_session.reset_engine()
    with TestClient(app) as client:
        page = client.post("/welcome", data={"folder": str(lib)}).text
        assert "no database (<code>library.db</code>)" in page and "still syncing" in page
        assert not config.is_set_up() and not (lib / ".libsync" / "library.db").exists()
    q = library_dir.new_library_question(lib)
    assert q["music"] == 2 and q["has_data_dir"] and q["exists"]
    db_session.reset_engine()


def test_an_existing_library_opens_without_asking(tmp_path):
    from music_organizer.app import app
    lib = tmp_path / "Music"
    make_db(lib / ".libsync" / "library.db", 3)
    db_session.reset_engine()
    with TestClient(app) as client:
        r = client.post("/welcome", data={"folder": str(lib)}, follow_redirects=False)
        assert r.headers["location"] == "/" and load_config().library_root == str(lib)
    jobs.wait_idle()
    db_session.reset_engine()


def test_create_another_library(env, tmp_path, exits, monkeypatch):
    from music_organizer.app import app
    monkeypatch.setenv(config.LAUNCHER_ENV, "1")
    empty, syncing = tmp_path / "Empty", tmp_path / "Syncing"
    (syncing / ".libsync").mkdir(parents=True)
    with TestClient(app) as client:
        r = client.post("/library/open", data={"folder": str(empty)}, follow_redirects=False)  # nothing to open there
        assert "ask_new=" in r.headers["location"] and exits == []
        page = client.get(r.headers["location"]).text
        assert "There is no LibSync library in" in page and f'value="{empty}"' in page and 'name="sure"' not in page
        for data in ({}, {"sure": str(empty)}):  # a database may still be on its way: asked first, for just this folder
            r = client.post("/library/create", data={"folder": str(syncing), **data}, follow_redirects=False)
            assert "ask_new=" in r.headers["location"] and "keys=0" in r.headers["location"] and exits == []
        page = client.get(r.headers["location"]).text
        assert "still syncing" in page and f'name="sure" value="{syncing}"' in page
        for at, folder, why in (("create", env.library_path, "a library in that folder already"), ("open", "x", "full path"), ("create", "x", "full path")):
            r = client.post(f"/library/{at}", data={"folder": str(folder)}, follow_redirects=False)
            page = client.get(r.headers["location"]).text
            assert why in page and f'value="{folder}"' in page and page.count('class="libchange" open') == 1 and exits == []
        html = client.post("/library/create", data={"folder": str(syncing), "sure": str(syncing)}).text
        assert "Restarting LibSync" in html and exits == [config.EXIT_RESTART]
        assert load_config().library_root == str(syncing)
        client.post("/library/create", data={"folder": str(empty)})
    assert load_config().library_root == str(empty)


def conflict(env, songs: int, stamp: str = "20261210-010240-GIR4PFJ") -> Path:
    path = config.get_data_dir() / f"library.sync-conflict-{stamp}.db"
    make_db(path, songs)
    return path


def test_two_versions_of_the_database_are_shown_on_every_page(env, session):
    from music_organizer.app import app
    with TestClient(app) as client:
        assert "two versions" not in client.get("/").text
        other = conflict(env, 183)
        for page in ("/", "/settings", "/playlists"):
            html = client.get(page).text
            assert "There are two versions of this library" in html and "183 songs" in html and "0 songs" in html
        assert not other.with_name(other.name + "-shm").exists()  # only looked at: nothing made next to it


def test_keep_this_one_moves_the_other_into_backups(env, session):
    from music_organizer.app import app
    other = conflict(env, 183)
    with TestClient(app) as client:
        r = client.post("/library/db-keep", data={"name": other.name}, headers={"referer": "http://x/playlists"},
                        follow_redirects=False)
        assert r.headers["location"] == "/playlists"
        assert "two versions" not in client.get("/").text
        assert client.post("/library/db-keep", data={"name": "../settings.json"}).status_code == 400
    kept = config.get_data_dir() / "backups" / "library-other-20261210-010240-GIR4PFJ.db"
    assert not other.exists() and songs_in(kept) == 183


def test_use_the_other_one_swaps_them_at_the_next_start(env, exits, monkeypatch):
    from music_organizer.app import app
    monkeypatch.setenv(config.LAUNCHER_ENV, "1")
    other = conflict(env, 183)
    with TestClient(app) as client:
        html = client.post("/library/db-use", data={"name": other.name}).text
        assert "Restarting LibSync" in html and exits == [config.EXIT_RESTART]
    db_session.reset_engine()  # the restart: before the database is opened
    data = config.get_data_dir()
    (data / "library.db-wal").write_bytes(b"")  # the old database's: must not stay next to the other one
    library_dir.finish_swap()
    assert songs_in(data / "library.db") == 183 and not other.exists() and not (data / "library.db-wal").exists()
    kept = list((data / "backups").glob("library-replaced-*.db"))
    assert len(kept) == 1 and songs_in(kept[0]) == 0
    notes = library_dir.take_notices()
    assert notes[0]["label"] == "The other database is in use" and "183 songs" in notes[0]["message"]
    library_dir.finish_swap()  # done once
    assert songs_in(data / "library.db") == 183


def test_a_damaged_other_version_is_not_used(env):
    make_db(config.get_data_dir() / "library.db", 7)
    other = conflict(env, 5)
    other.write_bytes(b"not a database" * 100)
    songs, ok = library_dir.db_check(other)
    assert ok != "ok"
    library_dir.write_json(library_dir._swap_path(), {"data": str(config.get_data_dir()), "name": other.name})
    db_session.reset_engine()
    before = (config.get_data_dir() / "library.db").read_bytes()
    library_dir.finish_swap()
    assert (config.get_data_dir() / "library.db").read_bytes() == before and other.exists()
    assert library_dir.take_notices()[0]["label"] == "Database not changed"


# ---- a power cut ----

@pytest.mark.parametrize("damage", [b"", bytes(200), b'{"library_ro'])
def test_damaged_settings_are_read_from_their_spare_copy(tmp_path, damage):
    lib = tmp_path / "Lib"
    save_config(Config(library_root=str(lib), audio_format="opus"))
    for path in (local_settings_path(), lib / ".libsync" / "settings.json"):
        path.write_bytes(damage)
    assert config.is_set_up() and (load_config().library_root, load_config().audio_format) == (str(lib), "opus")
    local_settings_path().with_name("settings.json.bak").write_bytes(damage)
    assert not config.is_set_up()  # the welcome page asks
    library_dir.set_library_root(lib)
    assert config.is_set_up() and load_config().library_root == str(lib)


def test_a_power_cut_while_a_move_switches_never_costs_the_library(library, tmp_path, monkeypatch):
    new, write = tmp_path / "New", library_dir.write_json

    def cut(path, data):
        if path == library_dir._pending_path():
            raise KeyboardInterrupt
        write(path, data)
    monkeypatch.setattr(library_dir, "write_json", cut)
    with pytest.raises(KeyboardInterrupt):
        library_dir.copy_library(library, new, config.get_data_dir() / "library.db", lambda *a: None)
    db_session.reset_engine()
    library_dir.finish_move()
    assert load_config().library_root == str(new) and library_dir.is_library(new) and (library / "b.mp3").exists()


def test_a_move_never_removes_the_library_in_use(library, tmp_path):
    library_dir.copy_library(library, tmp_path / "New", config.get_data_dir() / "library.db", lambda *a: None)
    library_dir.set_library_root(library)
    db_session.reset_engine()
    library_dir.finish_move()
    assert library_dir.is_library(library) and (library / "b.mp3").exists()


@pytest.mark.parametrize("status, again", [("running", True), ("queued", True), ("cancelled", False)])
def test_an_interrupted_renaming_starts_again(env, status, again):
    from sqlmodel import Session, select

    from music_organizer.app import app
    from music_organizer.db.models import Job
    with Session(db_session.get_engine()) as s:
        s.add(Job(kind="rename", label="Rename", status=status))
        s.add(Job(kind="check", label="Search", status="running"))
        s.commit()
    with TestClient(app):
        jobs.wait_idle()
    with Session(db_session.get_engine()) as s:
        kinds = [j.kind for j in s.exec(select(Job))]
        assert kinds.count("rename") == 1 + again and kinds.count("check") == 1
