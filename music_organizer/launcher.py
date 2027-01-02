"""The launcher: `python -m music_organizer` (run.bat, with a console) or `pythonw -m music_organizer` (no console).

- Starts the server (server.py) as a child process and starts it again when it ends with EXIT_RESTART. Each start
  gets PATH as the registry has it now (server_env), so a program installed meanwhile (ffmpeg) is found.
- Shows LibSync in its own window (desktop.Window: pywebview + WebView2), or in a browser tab.
- While LibSync runs you can always see it: the window, or (only without a window) the tray icon by the clock.
  Closing the window quits LibSync; while a job runs it asks: finish in the background (window hidden, tray icon
  shown, LibSync quits when the job is done) or stop it and quit.
- One instance: a second start only brings the first one's window back (through a local connection).
- Once a day, before the server starts, yt-dlp is updated (YouTube changes often).

Options: --no-window (a browser tab instead of the window), --no-browser (neither: for tests), --no-update.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import signal
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import date
from multiprocessing.connection import Client, Listener
from pathlib import Path
from types import ModuleType

from music_organizer import logs, procs, ytdlp_update
from music_organizer.config import (
    APP_URL, EXIT_RESTART, LAUNCHER_ENV, load_config, local_dir,
)
from music_organizer.services import storage

log = logging.getLogger("launcher")

CTRL_C_EXIT = 0xC000013A  # a process ended by Ctrl+C / closing the console: not a crash


def health() -> dict | None:
    """The running LibSync's /app/health (on this computer, not an online service), or None."""
    try:
        with urllib.request.urlopen(f"{APP_URL}/app/health", timeout=1) as r:
            data = json.loads(r.read())
        return data if data.get("app") == "LibSync" else None
    except Exception:  # noqa: BLE001 - nothing answers (yet)
        return None


def post_quit() -> None:
    """Ask the server to quit (⏻ Quit does the same). Raises if it doesn't answer."""
    urllib.request.urlopen(urllib.request.Request(f"{APP_URL}/app/quit", method="POST"), timeout=5).read()


def job_text(job: dict | None) -> str:
    if not job:
        return ""
    return job["label"] + (f" ({job['progress']}/{job['total']})" if job.get("total") else "")


def update_ytdlp() -> None:
    """`pip install -U yt-dlp[default]`, at most once a day, before the server imports it (no window, errors ignored).
    [default] brings yt-dlp-ejs, the solver of YouTube's JavaScript challenges (with Deno: signed-in downloads)."""
    stamp = local_dir() / "yt-dlp-updated.txt"
    today = date.today().isoformat()
    try:
        if stamp.read_text(encoding="utf-8").strip() == today:
            return
    except OSError:
        pass
    python = Path(sys.executable).with_name("python.exe")  # pip under pythonw.exe has no stdout
    if not python.exists():
        python = Path(sys.executable)
    log.info("Updating yt-dlp")
    try:
        r = procs.run([str(python), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-U", "yt-dlp[default]"],
                      capture_output=True, text=True, timeout=120)
        if r.returncode == 0:
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(today, encoding="utf-8")
            ytdlp_update.worked()
            return
        log.warning("yt-dlp update failed: %s", (r.stderr or r.stdout).strip()[-500:])
    except Exception as e:  # noqa: BLE001 - offline, pip missing...: the installed version is used
        log.warning("yt-dlp update failed: %s", e)
    try:
        ytdlp_update.failed()
    except OSError as e:
        log.warning("The failed yt-dlp update couldn't be noted: %s", e)


def registry_path() -> list[str]:
    """PATH as Windows has it now (system, then user), also folders added after LibSync started (winget install)."""
    try:
        import winreg  # noqa: PLC0415
    except ImportError:  # not Windows
        return []
    keys = [(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
            (winreg.HKEY_CURRENT_USER, "Environment")]
    folders = []
    for root, sub in keys:
        try:
            with winreg.OpenKey(root, sub) as key:
                value, _ = winreg.QueryValueEx(key, "Path")
        except OSError:
            continue
        folders += [os.path.expandvars(p) for p in str(value).split(os.pathsep) if p.strip()]
    return folders


def fresh_path(current: str, registry: list[str]) -> str:
    """The process's PATH plus the registry's folders it doesn't have yet (at the end: nothing it finds changes)."""
    have = [p for p in current.split(os.pathsep) if p]
    seen = {os.path.normcase(p.rstrip("\\/")) for p in have}
    for p in registry:
        if os.path.normcase(p.rstrip("\\/")) not in seen:
            seen.add(os.path.normcase(p.rstrip("\\/")))
            have.append(p)
    return os.pathsep.join(have)


def server_env() -> dict[str, str]:
    """The server's environment: this process's, with PATH brought up to date, so a program installed while
    LibSync runs (ffmpeg, fpcalc) is found after ⏻ Restart, not only after logging off."""
    env = {**os.environ, LAUNCHER_ENV: "1"}
    try:
        env["PATH"] = fresh_path(os.environ.get("PATH", ""), registry_path())
    except Exception as e:  # noqa: BLE001 - the old PATH still works
        log.warning("Could not read PATH from the registry: %s", e)
    return env


# How often the tray asks the server about its job (seconds)
WATCH_EVERY = 1.5


class Launcher:
    def __init__(self, argv: list[str], ui: ModuleType | None = None):
        if ui is None:
            from music_organizer import desktop as ui  # noqa: PLC0415 - pywebview / pystray only when needed
        self.ui = ui
        self.argv = argv
        try:
            open_in = load_config().open_in
        except Exception:  # noqa: BLE001 - a broken config must not keep LibSync from starting
            open_in = "window"
        self.mode = "tab" if "--no-window" in argv or "--no-browser" in argv or open_in == "tab" else "window"
        self.open_browser = "--no-browser" not in argv
        self.window = None
        self.tray = None
        self.child = None
        self.exit_code = 0
        self.done = threading.Event()    # the server has ended for good
        self.quitting = False            # Quit is under way: the window may close
        self.finishing = False           # the window was closed while a job runs: quit when it is done
        self._told = ""                  # the question of a job you were told about (outages.question)
        self._tray_lent = False          # the tray icon shows beside the window, for that notification
        self._last_job = ""              # its label, for the notification when it is done
        self._lock_file = None
        self._listener: Listener | None = None

    # ---- one instance ----

    def _info_path(self) -> Path:
        return local_dir() / "launcher.json"

    def take_lock(self) -> bool:
        """True if this is the only launcher. The lock is held as long as the process lives (also if it crashes)."""
        path = local_dir() / "launcher.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(path, "a+")  # noqa: SIM115 - kept open on purpose
        try:
            import msvcrt  # noqa: PLC0415
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except ImportError:  # not Windows
            import fcntl  # noqa: PLC0415
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                f.close()
                return False
        except OSError:
            f.close()
            return False
        self._lock_file = f
        return True

    def hand_over(self) -> int:
        """Another launcher runs: ask it to show its window, then end."""
        try:
            info = json.loads(self._info_path().read_text(encoding="utf-8"))
            with Client(("127.0.0.1", info["port"]), authkey=bytes.fromhex(info["key"])) as conn:
                conn.send("show")
            log.info("LibSync is already running: its window was brought back")
            return 0
        except Exception as e:  # noqa: BLE001
            log.warning("LibSync is already running, but it didn't answer: %s", e)
        if health() and self.open_browser:
            webbrowser.open(APP_URL)
        else:
            self.ui.message("LibSync is already starting. If no window appears, see the log in\n"
                            f"{logs.log_dir()}")
        return 0

    def _listen(self) -> None:
        key = secrets.token_bytes(16)
        self._listener = Listener(("127.0.0.1", 0), authkey=key)
        self._info_path().write_text(json.dumps({"port": self._listener.address[1], "key": key.hex(),
                                                 "pid": os.getpid()}), encoding="utf-8")

        def serve() -> None:
            while not self.done.is_set():
                try:
                    with self._listener.accept() as conn:
                        if conn.recv() == "show":
                            self.open_window()
                except Exception:  # noqa: BLE001 - closed at the end, or a stranger knocked
                    if self.done.is_set():
                        return
        threading.Thread(target=serve, name="listener", daemon=True).start()

    # ---- the server ----

    def _supervise(self) -> None:
        first = True
        while True:
            self.child = procs.popen([sys.executable, "-m", "music_organizer.server"], keep_console=True,
                                     env=server_env())
            threading.Thread(target=self._when_ready, args=(first,), daemon=True).start()
            first = False
            code = _wait(self.child)
            if code == EXIT_RESTART and not self.quitting:
                log.info("Restarting the server")
                continue
            if code not in (0, CTRL_C_EXIT) and not self.quitting:
                log.error("The server stopped unexpectedly (exit code %s)", code)
                if self.ui.ask(f"LibSync stopped unexpectedly (exit code {code}).\n\nStart it again?\n\n"
                               f"Details are in the log:\n{logs.log_dir() / 'libsync.log'}"):
                    continue
            break
        self.exit_code = 0 if code in (0, CTRL_C_EXIT) else code
        self.shutdown()

    def _when_ready(self, first: bool, timeout: float = 60) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self.done.is_set():
            if health():
                if first:
                    self._show_app()
                return
            time.sleep(0.3)
        if not self.done.is_set():
            log.warning("The server did not answer within %s s", timeout)

    def _show_app(self) -> None:
        if self.window is not None:
            self.window.load(APP_URL)
        elif self.open_browser:
            webbrowser.open(APP_URL)

    def request_quit(self) -> None:
        """Quit: the server stops its job and ends; then everything closes (shutdown)."""
        self.quitting = True
        try:
            post_quit()
        except Exception as e:  # noqa: BLE001 - the server doesn't answer: end it
            log.warning("Quit request failed (%s); ending the server", e)
            if self.child is not None and self.child.poll() is None:
                self.child.terminate()

    def shutdown(self) -> None:
        """The server has ended: close the window and the tray icon."""
        self.quitting = True
        self.done.set()
        if self.window is not None:
            self.window.destroy()
        if self.tray is not None:
            self.tray.stop()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass

    # ---- the window and the tray icon ----

    def on_close_requested(self) -> bool:
        """The window's ✕ (or the window is being destroyed). True: let it close."""
        if self.quitting:
            return True
        job = (health() or {}).get("job")
        if not job:
            self.quitting = True
            threading.Thread(target=self.request_quit, daemon=True).start()
            return True
        threading.Thread(target=self._ask_close, args=(job,), daemon=True).start()
        return False

    def _ask_close(self, job: dict) -> None:
        text = (f"“{job_text(job)}” is still running. It can finish in the background: LibSync closes when it is "
                f"done. Or stop it now: the song it is on stays as it was.")
        if self.window.ask_in_page(text):
            return  # the page answers through close_choice()
        if self.window.confirm(f"{text}\n\nOK: finish it in the background.\nCancel: keep LibSync open."):
            self.close_choice("background")

    def close_choice(self, choice: str) -> None:
        """The answer to "Close LibSync?": background | stop."""
        if choice == "background":
            self.finishing = True
            self.window.hide()
            self._show_tray()
        elif choice == "stop":
            self.request_quit()

    def open_window(self) -> None:
        """Tray "Open LibSync", or LibSync started a second time."""
        if self.window is not None:
            self.finishing = False
            self.window.show()
            self.tray.hide()
        elif self.open_browser:
            webbrowser.open(APP_URL)

    def _show_tray(self) -> None:
        job = (health() or {}).get("job")
        if job:
            self._last_job = job["label"]
        self.tray.show(self._tray_title(job))

    def _tray_title(self, job: dict | None) -> str:
        if self.finishing and job:
            return f"LibSync is finishing: {job_text(job)}"[:120]
        return "LibSync" + (f": {job_text(job)}" if job else "")[:120]

    def _watch(self) -> None:
        """Tell you when a job asks something. While the tray icon shows: keep its tooltip current; when finishing and
        the job is done: quit."""
        while not self.done.wait(WATCH_EVERY):
            status = health()
            if status is None:
                continue
            self._tell(status.get("question"))
            if not self.tray.visible:
                continue
            job = status.get("job")
            if job:
                self._last_job = job["label"]
            self.tray.set_title(self._tray_title(job))
            if self.finishing and not job and not self.quitting:
                log.info("The job is done: quitting")
                self.ui.notify(self.tray, "LibSync finished its work and closed.",
                               f"Done: {self._last_job}" if self._last_job else "Done")
                self.request_quit()

    def _tell(self, question: dict | None) -> None:
        """A job asks what to do about a silent service: a sound, a notification and a flashing taskbar button; the
        window never jumps to the front by itself. A click on the notification opens it."""
        if question is None:
            if self._tray_lent:
                self._tray_lent = False
                if self.window is not None and not self.finishing:
                    self.tray.hide()
            return
        if question["id"] == self._told:
            return
        self._told = question["id"]
        self.ui.beep()
        if self.window is not None and self.window.in_front():
            return  # you see the question
        if not self.tray.visible:  # Windows shows notifications only for a visible icon
            self.tray.show("LibSync")
            self._tray_lent = True
        self.ui.notify(self.tray, question["text"], question["title"], silent=True)
        if self.window is not None:
            self.window.flash()

    # ---- run ----

    def run(self) -> int:
        if not self.take_lock():
            return self.hand_over()
        if health():  # a server started by hand (python -m music_organizer.server): just show it
            log.info("A LibSync server is already running; opening it in the browser")
            if self.open_browser:
                webbrowser.open(APP_URL)
            return 0
        if "--no-update" not in self.argv:
            update_ytdlp()
        if self.mode == "window" and not self.ui.webview2_available():
            log.warning("WebView2 is not installed: LibSync opens in a browser tab")
            self.mode = "tab"
        self.tray = self.ui.Tray(self)
        self._listen()
        storage.clear_window_cache()
        if self.mode == "window":
            self.window = self.ui.Window(self)
        threading.Thread(target=self._supervise, name="supervise", daemon=True).start()
        threading.Thread(target=self._watch, name="watch", daemon=True).start()
        if self.window is not None:
            try:
                self.window.run()  # until the window is closed or destroyed
            except Exception:  # noqa: BLE001 - no window possible: a browser tab, the tray icon stays visible
                log.exception("The app window could not be opened; LibSync opens in a browser tab")
                self.window = None
                self.mode = "tab"
                if health() and self.open_browser:
                    webbrowser.open(APP_URL)
        if self.window is None:
            self.tray.show("LibSync")  # a tab can't be found in the taskbar: the icon shows that LibSync runs
        if not self.done.wait(20 if self.window is not None else None):
            log.warning("The server did not end after the window closed; ending it")
            if self.child is not None:
                self.child.terminate()
            self.done.wait(10)
        self.tray.stop()
        return self.exit_code


def _wait(child) -> int:
    """Wait for the server. Ctrl+C reaches it too (same console): it shuts down by itself, we keep waiting."""
    while True:
        try:
            return child.wait()
        except KeyboardInterrupt:
            continue


def main(argv: list[str]) -> int:
    logs.setup("launcher")
    # Ctrl+C / Ctrl+Break reach the server too (same console): it shuts down by itself and the launcher follows.
    signal.signal(signal.SIGINT, lambda *_: None)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, lambda *_: None)
    return Launcher(argv).run()
