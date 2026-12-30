"""Quit / Restart, the launcher, and programs started without a console window."""
import subprocess
import threading
from datetime import date

import pytest
from fastapi.testclient import TestClient

from music_organizer import launcher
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
    assert client.get("/app/health").json() == {"app": "LibSync", "pid": os.getpid(), "job": None, "question": None}
    started, gate = threading.Event(), threading.Event()

    def work(ctx):
        ctx.progress(12, 40, "a song")
        started.set()
        gate.wait(5)

    jobs.submit("check", "Check 40 songs", work)
    assert started.wait(5)
    try:
        assert client.get("/app/health").json()["job"] == {"label": "Check 40 songs", "progress": 12, "total": 40}
    finally:
        gate.set()
        jobs.wait_idle(5)


def test_quit(client, exits):
    html = client.post("/app/quit").text
    assert "LibSync is closed" in html
    assert exits == [0]  # after the page was sent


def test_restart_only_under_the_launcher(client, exits, monkeypatch):
    monkeypatch.delenv(server.LAUNCHER_ENV, raising=False)
    assert client.post("/app/restart").status_code == 400
    assert exits == []
    assert 'data-tip="Restart LibSync"' not in client.get("/").text and 'data-tip="Quit LibSync"' in client.get("/").text

    monkeypatch.setenv(server.LAUNCHER_ENV, "1")
    assert 'data-tip="Restart LibSync"' in client.get("/").text
    html = client.post("/app/restart", headers={"referer": "http://127.0.0.1:8765/names?kind=series&q=a"}).text
    assert "Restarting LibSync…" in html and '"/names?kind=series\\u0026q=a"' in html
    assert exits == [EXIT_RESTART]


def test_quit_says_which_job_it_stops(client):
    """The jobs panel names the running job: Quit / Restart ask first only then (script in base.html)."""
    started, gate = threading.Event(), threading.Event()
    jobs.submit("check", "Check 40 songs", lambda ctx: (started.set(), gate.wait(5)))
    assert started.wait(5)
    try:
        assert 'class="running-job" data-label="Check 40 songs"' in client.get("/jobs").text
    finally:
        gate.set()
        jobs.wait_idle(5)
    assert "running-job" not in client.get("/jobs").text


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


