"""Plan step 6: shortcuts (setup.bat, Settings) and removal (uninstall.bat). PowerShell and the registry are faked."""
import json

import pytest
from fastapi.testclient import TestClient

from music_organizer import config, install
from music_organizer.services import library_dir


@pytest.fixture
def places(tmp_path, monkeypatch):
    """The desktop and Start menu are temp folders; 'making' a shortcut writes a small file with its target."""
    desk, start = tmp_path / "Desktop", tmp_path / "Start Menu" / "Programs"
    desk.mkdir()
    made = []

    def make(paths):
        for p in paths:
            p.write_text(str(install.target()), encoding="utf-8")
        made.append(list(paths))

    monkeypatch.setattr(install, "folders", lambda: [desk, start])
    monkeypatch.setattr(install, "_make_links", make)
    monkeypatch.setattr(install, "target", lambda: tmp_path / "venv" / "pythonw.exe")
    (tmp_path / "venv").mkdir()
    (tmp_path / "venv" / "pythonw.exe").write_bytes(b"")
    unregistered = []
    monkeypatch.setattr(install, "unregister_app", lambda: unregistered.append(True))
    monkeypatch.setattr(install, "quit_running", lambda wait=60: True)
    return desk, start, made, unregistered


def test_shortcuts_are_made_on_the_desktop_and_in_the_start_menu(places):
    desk, start, made, _ = places
    links = install.create_shortcuts()
    assert links == [desk / "LibSync.lnk", start / "LibSync.lnk"] and start.is_dir()
    assert install.made() == links
    install.create_shortcuts()  # again (setup.bat after a move): the same two, repaired, not duplicated
    assert len(made) == 2 and install.made() == links
    assert json.loads((config.local_dir() / "shortcuts.json").read_text(encoding="utf-8")) == sorted(map(str, links))


def test_no_shortcuts_without_the_python_environment(places, monkeypatch, tmp_path):
    monkeypatch.setattr(install, "target", lambda: tmp_path / "nothing" / "pythonw.exe")
    with pytest.raises(install.InstallError, match="setup.bat"):
        install.create_shortcuts()


def test_only_the_shortcuts_libsync_made_are_removed(places):
    desk, start, _, _ = places
    install.create_shortcuts()
    (desk / "Other.lnk").write_text("x")
    (start / "LibSync.lnk").unlink()  # removed by hand already
    assert install.remove_shortcuts() == [desk / "LibSync.lnk"]
    assert (desk / "Other.lnk").exists() and not (desk / "LibSync.lnk").exists()
    assert install.made() == [] and not (config.local_dir() / "shortcuts.json").exists()


def test_uninstall_removes_this_computers_files_but_never_the_library(places, tmp_path):
    desk, _, _, unregistered = places
    lib = tmp_path / "Lib"
    library_dir.set_library_root(lib)
    config.prepare_data_dir(lib / ".libsync")
    (lib / ".libsync" / "library.db").write_bytes(b"db")
    (lib / "song.mp3").write_bytes(b"mp3")
    (config.local_dir() / "logs").mkdir(parents=True)
    install.create_shortcuts()
    message = install.uninstall()
    assert not config.local_dir().exists() and not (desk / "LibSync.lnk").exists() and unregistered
    assert (lib / ".libsync" / "library.db").exists() and (lib / "song.mp3").exists()
    assert f"Your library and its data stay in {lib}" in message and "Removed 2 shortcut(s)" in message


def test_uninstall_stops_when_libsync_does_not_close(places, monkeypatch):
    monkeypatch.setattr(install, "quit_running", lambda wait=60: False)
    install.create_shortcuts()
    with pytest.raises(install.InstallError, match="didn't close"):
        install.uninstall()
    assert install.made()  # nothing removed


def test_main_reports_a_failure(places, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(install, "target", lambda: tmp_path / "nothing" / "pythonw.exe")
    assert install.main([]) == 1 and "Failed:" in capsys.readouterr().out


def test_settings_creates_and_removes_shortcuts(env, places):
    from music_organizer.app import app
    desk, start, _, _ = places
    with TestClient(app) as client:
        page = client.get("/settings?tab=computer").text
        assert "No shortcuts yet." in page and "</svg> Create shortcuts" in page and "</svg> Remove shortcuts" not in page
        r = client.post("/app/shortcuts", data={"action": "create"}, follow_redirects=False)
        assert r.headers["location"].startswith("/settings?tab=computer&shortcut_note=Shortcuts+made")
        page = client.get(r.headers["location"]).text
        assert str(desk / "LibSync.lnk") in page and "</svg> Remove shortcuts" in page and 'data-panel="library" hidden' in page
        r = client.post("/app/shortcuts", data={"action": "remove"}, follow_redirects=False)
        assert "Removed+2+shortcut" in r.headers["location"]
    assert install.made() == []
