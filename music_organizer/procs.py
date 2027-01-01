"""Every program the app starts (ffmpeg, fpcalc, Explorer, pip, the server) goes through here.

LibSync runs without a console (pythonw.exe). A console program started from it would open a console window
of its own for a moment: `CREATE_NO_WINDOW` prevents that. Never call `subprocess` directly."""
from __future__ import annotations

import subprocess
import sys
import time
from typing import Any

NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """subprocess.run without a console window."""
    kwargs["creationflags"] = kwargs.get("creationflags", 0) | NO_WINDOW
    return subprocess.run(args, **kwargs)  # noqa: S603


def run_stoppable(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    """A program that takes a while, in a job: ends with the job (jobs.check_stop). .stdout and .stderr: what it said (bytes)."""
    from music_organizer.services import jobs  # noqa: PLC0415 - (the services import this)
    jobs.check_stop()
    until = time.monotonic() + timeout
    with popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as program:
        try:
            while True:
                try:
                    out, err = program.communicate(timeout=0.2)
                    return subprocess.CompletedProcess(args, program.returncode, out, err)
                except subprocess.TimeoutExpired:
                    jobs.check_stop()
                    if time.monotonic() > until:
                        raise
        except BaseException:
            program.kill()
            raise


def popen(args: list[str] | str, keep_console: bool = False, **kwargs: Any) -> subprocess.Popen:
    """subprocess.Popen without a console window. keep_console: share this process's console instead (the
    server started from run.bat logs into it and gets Ctrl+C); without one it still opens no window."""
    if not keep_console:
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | NO_WINDOW
    return subprocess.Popen(args, **kwargs)  # noqa: S603
