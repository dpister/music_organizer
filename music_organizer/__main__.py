"""The launcher: `python -m music_organizer` (run.bat, with a console) or `pythonw -m music_organizer` (no console).

It starts the server (music_organizer/server.py) as a child process, opens the browser once it answers, and
starts the server again when it ends with EXIT_RESTART (Restart in the app). If LibSync is already running it only
opens the browser. Once a day, before the server starts, yt-dlp is updated (YouTube changes often).

Options: --no-browser, --no-update.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import date
from pathlib import Path

from music_organizer import logs, procs
from music_organizer.config import APP_URL, EXIT_RESTART, local_dir

log = logging.getLogger("launcher")

CTRL_C_EXIT = 0xC000013A  # a process ended by Ctrl+C / closing the console: not a crash


def _health() -> dict | None:
    """The running LibSync's /app/health (on this computer, not an online service), or None."""
    try:
        with urllib.request.urlopen(f"{APP_URL}/app/health", timeout=1) as r:
            data = json.loads(r.read())
        return data if data.get("app") == "LibSync" else None
    except Exception:  # noqa: BLE001 - nothing answers (yet)
        return None


def _open_when_ready(timeout: float = 60) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if _health():
            webbrowser.open(APP_URL)
            return
        time.sleep(0.3)
    log.warning("The server did not answer within %s s; the browser was not opened", timeout)


def _update_ytdlp() -> None:
    """`pip install -U yt-dlp`, at most once a day, before the server imports it (no window, errors ignored)."""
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
        r = procs.run([str(python), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-U", "yt-dlp"],
                      capture_output=True, text=True, timeout=120)
        if r.returncode == 0:
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(today, encoding="utf-8")
        else:
            log.warning("yt-dlp update failed: %s", (r.stderr or r.stdout).strip()[-500:])
    except Exception as e:  # noqa: BLE001 - offline, pip missing...: the installed version is used
        log.warning("yt-dlp update failed: %s", e)


def _report_crash(code: int, log_path: Path) -> None:
    text = (f"LibSync stopped unexpectedly (exit code {code}).\n\n"
            f"Details are in the log:\n{log_path.parent / 'libsync.log'}")
    log.error(text.replace("\n\n", " ").replace("\n", " "))
    if not logs.has_console():  # pythonw.exe: nobody sees the log, so a message box
        ctypes.windll.user32.MessageBoxW(None, text, "LibSync", 0x10)


def _wait(child) -> int:
    """Wait for the server. Ctrl+C reaches it too (same console): it shuts down by itself, we keep waiting."""
    while True:
        try:
            return child.wait()
        except KeyboardInterrupt:
            continue


def main(argv: list[str]) -> int:
    log_path = logs.setup("launcher")
    if hasattr(signal, "SIGBREAK"):  # Ctrl+Break reaches the server too: it shuts down by itself, we keep waiting
        signal.signal(signal.SIGBREAK, lambda *_: None)
    if _health():  # already running: show it
        log.info("LibSync is already running; opening the browser")
        if "--no-browser" not in argv:
            webbrowser.open(APP_URL)
        return 0
    if "--no-update" not in argv:
        _update_ytdlp()
    env = {**os.environ, "LIBSYNC_LAUNCHER": "1"}
    open_browser = "--no-browser" not in argv
    while True:
        child = procs.popen([sys.executable, "-m", "music_organizer.server"], keep_console=True, env=env)
        if open_browser:  # only the first time: after a restart the page reloads by itself
            threading.Thread(target=_open_when_ready, daemon=True).start()
            open_browser = False
        code = _wait(child)
        if code == EXIT_RESTART:
            log.info("Restarting the server")
            continue
        if code not in (0, CTRL_C_EXIT):
            _report_crash(code, log_path)
        return 0 if code == CTRL_C_EXIT else code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
