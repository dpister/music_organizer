"""Log files in %LOCALAPPDATA%\\LibSync\\logs (and the console, when there is one)."""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from music_organizer.config import local_dir


def log_dir() -> Path:
    return local_dir() / "logs"


class _LogStream:
    """sys.stdout / sys.stderr under pythonw.exe (there they are None): whatever is printed goes to the log."""

    def __init__(self, logger: logging.Logger, level: int):
        self.logger, self.level, self._buf = logger, level, ""

    def write(self, text: str) -> int:
        self._buf += text
        *lines, self._buf = self._buf.split("\n")
        for line in lines:
            if line.strip():
                self.logger.log(self.level, line.rstrip())
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


def has_console() -> bool:
    return sys.stderr is not None and not isinstance(sys.stderr, _LogStream)


def setup(name: str) -> Path:
    """Log to <log dir>/<name>.log (about 5 × 1 MB kept) and, with a console, to the console too."""
    path = log_dir() / f"{name}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=4, encoding="utf-8")
    file_handler.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    if sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        root.addHandler(console)
    else:  # pythonw.exe: no console
        sys.stdout = _LogStream(logging.getLogger("stdout"), logging.INFO)
        sys.stderr = _LogStream(logging.getLogger("stderr"), logging.ERROR)
    return path
