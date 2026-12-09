"""Quit / Restart, the launcher, and programs started without a console window."""
import subprocess
import threading
from datetime import date

import pytest
from fastapi.testclient import TestClient

from music_organizer import __main__ as launcher
from music_organizer import procs, server
from music_organizer.config import EXIT_RESTART
from music_organizer.services import jobs


@pytest.fixture
def exits(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "request_exit", lambda code=0: calls.append(code) or True)
    return calls


@pytest.fixture
def client(env):
    from music_organizer.app import app
    with TestClient(app) as c:
        yield c


def test_health(client):
    import os
    assert client.get("/app/health").json() == {"app": "LibSync", "pid": os.getpid()}


def test_quit(client, exits):
    html = client.post("/app/quit").text
    assert "LibSync is closed" in html
    assert exits == [0]  # after the page was sent


def test_restart_only_under_the_launcher(client, exits, monkeypatch):
    monkeypatch.delenv(server.LAUNCHER_ENV, raising=False)
    assert client.post("/app/restart").status_code == 400
    assert exits == []
    assert "⟳ Restart LibSync" not in client.get("/").text and "⏻ Quit LibSync" in client.get("/").text

    monkeypatch.setenv(server.LAUNCHER_ENV, "1")
    assert "⟳ Restart LibSync" in client.get("/").text
    html = client.post("/app/restart", headers={"referer": "http://127.0.0.1:8765/names?kind=series&q=a"}).text
    assert "Restarting LibSync…" in html and '"/names?kind=series\\u0026q=a"' in html
    assert exits == [EXIT_RESTART]


def test_quit_says_which_job_it_stops(client):
    started, gate = threading.Event(), threading.Event()
    jobs.submit("check", "Check 40 songs", lambda ctx: (started.set(), gate.wait(5)))
    assert started.wait(5)
    try:
        html = client.get("/").text
        assert "&#34;Check 40 songs&#34; is still running" in html
    finally:
        gate.set()
        jobs.wait_idle(5)
    assert "is still running" not in client.get("/").text


def test_request_exit_outside_a_server_does_nothing():
    assert server._server is None
    assert server.request_exit(0) is False


def test_programs_start_without_a_console_window(monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: seen.append(("run", kw)))
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: seen.append(("popen", kw)))
    procs.run(["fpcalc"], capture_output=True)
    procs.popen(["explorer"])
    procs.popen(["python"], keep_console=True)
    assert seen[0][1]["creationflags"] & procs.NO_WINDOW == procs.NO_WINDOW and seen[0][1]["capture_output"]
    assert seen[1][1]["creationflags"] == procs.NO_WINDOW
    assert "creationflags" not in seen[2][1]  # the server shares run.bat's console


# ---- the launcher ----

class FakeChild:
    def __init__(self, code):
        self.code = code

    def wait(self):
        return self.code


@pytest.fixture
def quiet_launcher(monkeypatch, tmp_path):
    monkeypatch.setenv("LIBSYNC_LOCAL", str(tmp_path / "local"))
    monkeypatch.setattr(launcher.logs, "setup", lambda name: tmp_path / f"{name}.log")
    opened = []
    monkeypatch.setattr(launcher.webbrowser, "open", opened.append)
    return opened


def test_launcher_when_already_running_only_opens_the_browser(quiet_launcher, monkeypatch):
    monkeypatch.setattr(launcher, "_health", lambda: {"app": "LibSync", "pid": 1})
    monkeypatch.setattr(launcher.procs, "popen", lambda *a, **k: pytest.fail("a second server was started"))
    assert launcher.main([]) == 0
    assert quiet_launcher == [launcher.APP_URL]


def test_launcher_starts_the_server_again_after_restart(quiet_launcher, monkeypatch):
    monkeypatch.setattr(launcher, "_health", lambda: None)
    codes, started, browser = [EXIT_RESTART, 0], [], []
    monkeypatch.setattr(launcher, "_open_when_ready", lambda: browser.append(1))

    def popen(args, **kw):
        started.append((args, kw["env"].get(server.LAUNCHER_ENV), kw["keep_console"]))
        return FakeChild(codes.pop(0))

    monkeypatch.setattr(launcher.procs, "popen", popen)
    assert launcher.main(["--no-update"]) == 0
    assert len(started) == 2 and started[0][0][-1] == "music_organizer.server"
    assert started[0][1:] == ("1", True)
    assert browser == [1]  # once: after a restart the page reloads by itself


def test_launcher_reports_a_crash(quiet_launcher, monkeypatch):
    monkeypatch.setattr(launcher, "_health", lambda: None)
    monkeypatch.setattr(launcher, "_open_when_ready", lambda: None)
    monkeypatch.setattr(launcher.procs, "popen", lambda *a, **k: FakeChild(1))
    reported = []
    monkeypatch.setattr(launcher, "_report_crash", lambda code, path: reported.append(code))
    assert launcher.main(["--no-update"]) == 1
    assert reported == [1]
    monkeypatch.setattr(launcher.procs, "popen", lambda *a, **k: FakeChild(launcher.CTRL_C_EXIT))
    assert launcher.main(["--no-update"]) == 0  # Ctrl+C is not a crash
    assert reported == [1]


def test_ytdlp_is_updated_once_a_day(quiet_launcher, monkeypatch, tmp_path):
    runs = []
    monkeypatch.setattr(launcher.procs, "run", lambda args, **kw: runs.append(args) or
                        subprocess.CompletedProcess(args, 0, "", ""))
    launcher._update_ytdlp()
    launcher._update_ytdlp()
    assert len(runs) == 1 and runs[0][1:4] == ["-m", "pip", "install"] and runs[0][-2:] == ["-U", "yt-dlp"]
    assert (tmp_path / "local" / "yt-dlp-updated.txt").read_text() == date.today().isoformat()


def test_a_failed_ytdlp_update_is_tried_again_next_start(quiet_launcher, monkeypatch, tmp_path):
    runs = []
    monkeypatch.setattr(launcher.procs, "run", lambda args, **kw: runs.append(args) or
                        subprocess.CompletedProcess(args, 1, "", "offline"))
    launcher._update_ytdlp()
    launcher._update_ytdlp()
    assert len(runs) == 2
    assert not (tmp_path / "local" / "yt-dlp-updated.txt").exists()
