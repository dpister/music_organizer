"""The launcher: the server child, the app window, the tray icon, one instance. A fake server, window and tray stand
in for the real ones (no process, no window, no icon)."""
import queue
import subprocess
import sys
import threading
import time
from datetime import date

import pytest

from music_organizer import launcher
from music_organizer.config import APP_URL, EXIT_RESTART, LAUNCHER_ENV


def wait_for(cond, timeout: float = 8.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


class FakeServer:
    def __init__(self):
        self.running = False
        self.job = self.question = None
        self.starts = []
        self.paths = []
        self._exits: queue.Queue = queue.Queue()

    def popen(self, args, keep_console=False, env=None):
        self.starts.append((args, (env or {}).get(LAUNCHER_ENV), keep_console))
        self.paths.append((env or {}).get("PATH", ""))
        self.running = True
        return FakeChild(self)

    def health(self):
        return {"app": "LibSync", "pid": len(self.starts), "job": self.job, "question": self.question} if self.running else None

    def end(self, code: int) -> None:
        self.running = False
        self._exits.put(code)

    def quit(self) -> None:  # POST /app/quit
        self.job = None
        self.end(0)


class FakeChild:
    def __init__(self, server: FakeServer):
        self.server = server
        self.code = None

    def wait(self):
        self.code = self.server._exits.get(timeout=15)
        return self.code

    def poll(self):
        return self.code

    def terminate(self):
        self.server.end(1)


class FakeWindow:
    def __init__(self, owner):
        self.owner = owner
        self.loaded = []
        self.visible = True
        self.gone = threading.Event()
        self.page_answers = True
        self.confirm_answer = False
        self.asked = None
        self.fail = False
        self.front = False
        self.flashed = 0

    def run(self):  # blocks like pywebview until the window is gone
        if self.fail:
            raise RuntimeError("no WebView2")
        self.gone.wait(15)

    def load(self, url):
        self.loaded.append(url)

    def show(self):
        self.visible = True

    def in_front(self):
        return self.front

    def flash(self):
        self.flashed += 1

    def hide(self):
        self.visible = False

    def destroy(self):
        self.owner.on_close_requested()  # pywebview fires `closing` on destroy too
        self.gone.set()

    def ask_in_page(self, text):
        self.asked = text
        return self.page_answers

    def confirm(self, text):
        self.asked = text
        return self.confirm_answer

    def user_closes(self) -> bool:  # the ✕
        ok = self.owner.on_close_requested()
        if ok:
            self.gone.set()
        return ok


class FakeTray:
    def __init__(self, owner):
        self.visible = False
        self.title = ""
        self.stopped = False
        self.shown_ever = False

    def show(self, title):
        self.visible, self.title, self.shown_ever = True, title, True

    def hide(self):
        self.visible = False

    def set_title(self, title):
        self.title = title

    def stop(self):
        self.visible, self.stopped = False, True


class FakeUI:
    def __init__(self):
        self.webview2 = True
        self.answer = False
        self.questions, self.messages, self.notes = [], [], []
        self.beeps = 0
        self.Window = FakeWindow
        self.Tray = FakeTray

    def webview2_available(self):
        return self.webview2

    def ask(self, text):
        self.questions.append(text)
        return self.answer

    def message(self, text):
        self.messages.append(text)

    def beep(self):
        self.beeps += 1

    def notify(self, tray, text, title="", silent=False):
        self.notes.append((title, text))


@pytest.fixture
def setup(monkeypatch, tmp_path, env):
    monkeypatch.setenv("LIBSYNC_LOCAL", str(tmp_path / "local"))
    server, ui, opened = FakeServer(), FakeUI(), []
    monkeypatch.setattr(launcher, "health", server.health)
    monkeypatch.setattr(launcher, "post_quit", server.quit)
    monkeypatch.setattr(launcher.procs, "popen", server.popen)
    monkeypatch.setattr(launcher.webbrowser, "open", opened.append)
    monkeypatch.setattr(launcher, "WATCH_EVERY", 0.05)
    return server, ui, opened


def start(ui, argv=("--no-update",)) -> tuple[launcher.Launcher, threading.Thread, dict]:
    owner = launcher.Launcher(list(argv), ui=ui)
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("code", owner.run()), daemon=True)
    t.start()
    return owner, t, result


def finished(t, result, code=0):
    t.join(15)
    assert not t.is_alive() and result["code"] == code


def test_window_opens_the_app_and_closing_it_quits(setup):
    server, ui, opened = setup
    owner, t, result = start(ui)
    wait_for(lambda: owner.window is not None and owner.window.loaded)
    assert owner.window.loaded == [APP_URL] and opened == []
    assert server.starts[0][0][-1] == "music_organizer.server" and server.starts[0][1:] == ("1", True)
    assert owner.window.user_closes()  # no job: it closes, LibSync quits
    finished(t, result)
    assert not owner.tray.shown_ever and owner.tray.stopped


def test_closing_during_a_job_can_finish_in_the_background(setup):
    server, ui, _ = setup
    owner, t, result = start(ui)
    wait_for(lambda: owner.window is not None and owner.window.loaded)
    server.job = {"label": "Check 40 songs", "progress": 12, "total": 40}
    assert not owner.window.user_closes()  # stays open: the page asks
    wait_for(lambda: owner.window.asked)
    assert "Check 40 songs (12/40)" in owner.window.asked
    owner.close_choice("background")  # the page's answer
    assert not owner.window.visible and owner.tray.visible
    assert owner.tray.title == "LibSync is finishing: Check 40 songs (12/40)"
    server.job = {"label": "Check 40 songs", "progress": 30, "total": 40}
    wait_for(lambda: "30/40" in owner.tray.title)
    server.job = None  # done: LibSync quits by itself
    finished(t, result)
    assert ui.notes == [("Done: Check 40 songs", "LibSync finished its work and closed.")] and owner.tray.stopped


def test_a_job_that_asks_something_is_announced(setup):
    server, ui, _opened = setup
    owner, t, _result = start(ui)
    wait_for(lambda: owner.window and owner.window.loaded)
    server.question = {"id": "a", "title": "YouTube does not respond", "text": "Download 9 songs: what should LibSync do?"}
    wait_for(lambda: owner.window.flashed)
    time.sleep(0.2)
    assert ui.notes == [("YouTube does not respond", "Download 9 songs: what should LibSync do?")]  # once per question
    assert ui.beeps == 1 and owner.tray.visible  # (Windows needs the icon for a notification)
    server.question = None
    wait_for(lambda: not owner.tray.visible)
    owner.window.front = True  # you see the question in the window: only the sound
    server.question = {"id": "b", "title": "t", "text": "x"}
    wait_for(lambda: ui.beeps == 2)
    assert len(ui.notes) == owner.window.flashed == 1 and not owner.tray.visible
    owner.window.user_closes()
    t.join(8)


def test_tray_open_brings_the_window_back(setup):
    server, ui, _ = setup
    owner, t, result = start(ui)
    wait_for(lambda: owner.window is not None and owner.window.loaded)
    server.job = {"label": "Download 3 songs", "progress": 0, "total": 3}
    owner.window.user_closes()
    owner.close_choice("background")
    owner.open_window()  # tray "Open LibSync"
    assert owner.window.visible and not owner.tray.visible and not owner.finishing
    server.job = None
    time.sleep(0.3)  # the job ends (several tray checks): with the window open, LibSync keeps running
    assert t.is_alive()
    assert owner.window.user_closes()
    finished(t, result)


def test_closing_during_a_job_stop_it_and_quit(setup):
    server, ui, _ = setup
    owner, t, result = start(ui)
    wait_for(lambda: owner.window is not None and owner.window.loaded)
    server.job = {"label": "Check", "progress": 1, "total": 2}
    owner.window.user_closes()
    owner.close_choice("stop")
    finished(t, result)
    assert not owner.tray.shown_ever


def test_closing_during_a_job_when_the_page_cannot_ask(setup):
    server, ui, _ = setup
    owner, t, result = start(ui)
    wait_for(lambda: owner.window is not None and owner.window.loaded)
    owner.window.page_answers = False
    server.job = {"label": "Check", "progress": 1, "total": 2}
    owner.window.confirm_answer = False  # Cancel: stays open
    assert not owner.window.user_closes()
    wait_for(lambda: owner.window.asked)
    time.sleep(0.1)
    assert owner.window.visible and not owner.tray.visible
    owner.window.asked = None
    owner.window.confirm_answer = True  # OK: finish in the background
    owner.window.user_closes()
    wait_for(lambda: owner.tray is not None and owner.tray.visible)
    assert not owner.window.visible
    owner.request_quit()  # tray "Quit LibSync"
    finished(t, result)


def test_quit_in_the_navbar_closes_the_window(setup):
    server, ui, _ = setup
    owner, t, result = start(ui)
    wait_for(lambda: owner.window is not None and owner.window.loaded)
    server.end(0)  # the server quit (⏻ Quit, or Ctrl+C in the console)
    finished(t, result)
    assert owner.window.gone.is_set()


def test_restart_starts_the_server_again_and_keeps_the_window(setup):
    server, ui, _ = setup
    owner, t, result = start(ui)
    wait_for(lambda: owner.window is not None and owner.window.loaded)
    server.end(EXIT_RESTART)
    wait_for(lambda: len(server.starts) == 2 and server.running)
    time.sleep(0.5)
    assert owner.window.loaded == [APP_URL]  # the Restarting… page reloads by itself
    assert not owner.window.gone.is_set()
    owner.window.user_closes()
    finished(t, result)


def test_restart_finds_a_program_installed_meanwhile(setup, monkeypatch):
    """winget install Gyan.FFmpeg while LibSync runs: ⏻ Restart gives the server the new PATH entry."""
    server, ui, _ = setup
    monkeypatch.setenv("PATH", r"C:\Windows;C:\venv\Scripts")
    registry = [r"C:\Windows", r"C:\Tools"]
    monkeypatch.setattr(launcher, "registry_path", lambda: list(registry))
    owner, t, result = start(ui)
    wait_for(lambda: owner.window is not None and owner.window.loaded)
    assert server.paths[0].split(";")[:2] == [r"C:\Windows", r"C:\venv\Scripts"]
    registry.append(r"C:\ffmpeg\bin")  # installed now
    server.end(EXIT_RESTART)
    wait_for(lambda: len(server.starts) == 2 and server.running)
    assert server.paths[1].split(";") == [r"C:\Windows", r"C:\venv\Scripts", r"C:\Tools",
                                          r"C:\ffmpeg\bin"]
    owner.window.user_closes()
    finished(t, result)


def test_fresh_path_keeps_the_process_path_first_and_adds_new_folders():
    assert launcher.fresh_path(r"C:\venv\Scripts;C:\Windows", [r"c:\windows\\", r"C:\ffmpeg\bin", r"C:\ffmpeg\bin"]) \
        == r"C:\venv\Scripts;C:\Windows;C:\ffmpeg\bin"


def test_registry_path_reads_the_real_path():
    folders = launcher.registry_path()
    assert any(f.lower().rstrip("\\").endswith(r"\system32") for f in folders)
    assert not any("%SystemRoot%".lower() in f.lower() for f in folders)  # variables are expanded


def test_a_crash_asks_to_start_again(setup):
    server, ui, _ = setup
    owner, t, result = start(ui)
    wait_for(lambda: owner.window is not None and owner.window.loaded)
    ui.answer = True
    server.end(1)
    wait_for(lambda: len(server.starts) == 2 and server.running)
    assert "stopped unexpectedly (exit code 1)" in ui.questions[0]
    ui.answer = False
    server.end(1)
    finished(t, result, code=1)


def test_without_webview2_a_tab_and_the_tray_icon(setup):
    server, ui, opened = setup
    ui.webview2 = False
    owner, t, result = start(ui)
    wait_for(lambda: opened)
    assert owner.window is None and opened == [APP_URL]
    assert owner.tray.visible and owner.tray.title == "LibSync"
    owner.request_quit()  # tray "Quit LibSync"
    finished(t, result)


def test_a_window_that_fails_falls_back_to_a_tab(setup, monkeypatch):
    server, ui, opened = setup

    class Broken(FakeWindow):
        def __init__(self, owner):
            super().__init__(owner)
            self.fail = True

    ui.Window = Broken
    owner, t, result = start(ui)
    wait_for(lambda: owner.tray is not None and owner.tray.visible)
    assert owner.window is None
    wait_for(lambda: opened)
    owner.request_quit()
    finished(t, result)


def test_open_in_tab_setting(setup, env):
    from music_organizer.config import save_config
    server, ui, opened = setup
    env.open_in = "tab"
    save_config(env)
    owner, t, result = start(ui)
    wait_for(lambda: opened)
    assert owner.window is None and owner.tray.visible
    owner.request_quit()
    finished(t, result)


def test_a_second_start_brings_the_first_window_back(setup):
    server, ui, opened = setup
    first, t, result = start(ui)
    wait_for(lambda: first.window is not None and first.window.loaded)
    server.job = {"label": "Check", "progress": 1, "total": 2}
    first.window.user_closes()
    first.close_choice("background")
    assert not first.window.visible
    second = launcher.Launcher(["--no-update"], ui=ui)
    assert second.run() == 0  # hands over and ends
    wait_for(lambda: first.window.visible)
    assert len(server.starts) == 1 and opened == []
    first.request_quit()
    finished(t, result)


def test_a_server_started_by_hand_is_only_opened(setup):
    server, ui, opened = setup
    server.running = True  # `python -m music_organizer.server`, no launcher
    assert launcher.Launcher(["--no-update"], ui=ui).run() == 0
    assert opened == [APP_URL] and server.starts == []


# ---- yt-dlp ----

@pytest.fixture
def local(monkeypatch, tmp_path):
    monkeypatch.setenv("LIBSYNC_LOCAL", str(tmp_path / "local"))
    return tmp_path / "local"


def test_ytdlp_is_updated_once_a_day(local, monkeypatch):
    runs = []
    monkeypatch.setattr(launcher.procs, "run", lambda args, **kw: runs.append(args) or
                        subprocess.CompletedProcess(args, 0, "", ""))
    launcher.update_ytdlp()
    launcher.update_ytdlp()
    assert len(runs) == 1 and runs[0][1:4] == ["-m", "pip", "install"] and runs[0][-2:] == ["-U", "yt-dlp[default]"]
    assert (local / "yt-dlp-updated.txt").read_text() == date.today().isoformat()


def test_a_failed_ytdlp_update_is_tried_again_next_start(local, monkeypatch):
    runs = []
    monkeypatch.setattr(launcher.procs, "run", lambda args, **kw: runs.append(args) or
                        subprocess.CompletedProcess(args, 1, "", "offline"))
    launcher.update_ytdlp()
    launcher.update_ytdlp()
    assert len(runs) == 2
    assert not (local / "yt-dlp-updated.txt").exists()


def test_a_ytdlp_update_that_fails_for_days_is_told(local, monkeypatch):
    """Days count, not starts; one that works ends it."""
    from music_organizer import ytdlp_update
    code = [1]
    monkeypatch.setattr(launcher.procs, "run", lambda args, **kw: subprocess.CompletedProcess(args, code[0], "", "no"))
    for day in (1, 1, 1, 2, 9):
        assert not ytdlp_update.banner()

        class Day(date):
            @classmethod
            def today(cls, day=day):
                return cls(2027, 1, day)
        monkeypatch.setattr(ytdlp_update, "date", Day)
        launcher.update_ytdlp()
    assert ytdlp_update.banner()
    code[0] = 0
    launcher.update_ytdlp()
    assert not ytdlp_update.banner()


def test_the_window_fits_the_screens_there_are():
    from types import SimpleNamespace as Screen

    from music_organizer.desktop import _fit
    laptop = [Screen(x=0, y=0, width=1280, height=720)]
    assert _fit({}, laptop) == {"width": 1152, "height": 648}  # 90 %, centred
    big = [Screen(x=0, y=0, width=2560, height=1440)]
    assert _fit({}, big) == {"width": 1400, "height": 900}
    saved = {"width": 1600, "height": 1000, "x": 100, "y": 50, "maximized": False}
    assert _fit(saved, big) == saved
    # saved on a second monitor that is gone: same size, centred on the main one
    assert _fit({**saved, "x": 3000}, big) == {"width": 1600, "height": 1000, "maximized": False}


def test_pinned_window_starts_libsync_from_the_repo():
    """Pinning the window pins this command (desktop.set_relaunch), not pythonw.exe: LibSync.pyw in the repo, with
    no code in the command (a path like C:\\Dan's Folders broke the old one) and short enough for Windows."""
    from music_organizer import desktop, install
    cmd = desktop.relaunch_command()
    assert cmd == f'"{install.target()}" "{install.PROJECT_ROOT / 'LibSync.pyw'}"'
    assert len(cmd) <= desktop.RELAUNCH_MAX


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' taskbar")
def test_windows_takes_the_pinned_start_command():
    """Windows refuses a RelaunchCommand over 255 characters: set it on a real (hidden) window."""
    import ctypes
    import tkinter

    from music_organizer import desktop
    root = tkinter.Tk()
    try:
        root.withdraw()
        root.update()
        desktop.set_relaunch(ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id())
    finally:
        root.destroy()


def test_too_long_a_start_command_says_why(monkeypatch):
    from music_organizer import desktop
    monkeypatch.setattr(desktop, "relaunch_command", lambda: '"C:\\x.exe" ' + "a" * 300)
    with pytest.raises(OSError, match="shorter path"):
        desktop.set_relaunch(1)


def test_libsync_pyw_starts_libsync_from_any_folder(tmp_path):
    """The pinned command has no working folder: LibSync.pyw goes to the repo and runs the package."""
    from music_organizer import install
    code = ("import runpy, os, sys; runpy.run_module = lambda name, **k: print(name, os.getcwd()); "
            "exec(open(sys.argv[1], encoding='utf-8').read(), {'__file__': sys.argv[1]})")
    out = subprocess.run([sys.executable, "-c", code, str(install.PROJECT_ROOT / "LibSync.pyw")], cwd=tmp_path,
                         capture_output=True, text=True, check=True).stdout.strip()
    assert out == f"music_organizer {install.PROJECT_ROOT}"
