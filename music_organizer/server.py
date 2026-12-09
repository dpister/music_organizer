"""The web server. Started by the launcher (`python -m music_organizer`), which starts it again after Restart.

Ends with exit code 0 (Quit, Ctrl+C) or EXIT_RESTART (Restart). On the way out the running job is stopped (after
the song it is on), queued jobs are cancelled, API usage is saved and the database is written back into one file.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
from types import FrameType

import uvicorn

from music_organizer.config import EXIT_RESTART, HOST, PORT

log = logging.getLogger("libsync")

LAUNCHER_ENV = "LIBSYNC_LAUNCHER"  # set by the launcher for its server: Restart is possible

_server: _Server | None = None
_exit_code = 0


class _Server(uvicorn.Server):
    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        """Ctrl+C: the running job is told to stop at once, so the shutdown doesn't wait for it."""
        from music_organizer.services import jobs  # noqa: PLC0415

        jobs.request_stop()
        super().handle_exit(sig, frame)


def under_launcher() -> bool:
    return os.environ.get(LAUNCHER_ENV) == "1"


def request_exit(code: int = 0) -> bool:
    """Quit (0) or Restart (EXIT_RESTART) from the app. False when not running as a server (tests)."""
    global _exit_code
    if _server is None:
        return False
    from music_organizer.services import jobs  # noqa: PLC0415

    _exit_code = code
    log.info("%s requested", "Restart" if code == EXIT_RESTART else "Quit")
    jobs.request_stop()
    _server.should_exit = True
    return True


def _finish() -> None:
    from music_organizer.db.session import get_engine  # noqa: PLC0415
    from music_organizer.metadata import http  # noqa: PLC0415
    from music_organizer.services import jobs  # noqa: PLC0415

    if not jobs.stop_all(timeout=5):
        log.warning("A job did not stop in time; it is cut off (its song stays as it was)")
    http.save_usage()
    try:  # the WAL file is written back into library.db: a closed library is one file
        with get_engine().connect() as conn:
            conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
        get_engine().dispose()
    except Exception:  # noqa: BLE001 - nothing to lose: SQLite reads the WAL file next time
        log.exception("Database checkpoint failed")


def _interrupt(_sig: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def main() -> int:
    global _server
    from music_organizer import logs  # noqa: PLC0415

    logs.setup("libsync")
    config = uvicorn.Config("music_organizer.app:app", host=HOST, port=PORT, log_config=None, access_log=False,
                            timeout_graceful_shutdown=3)
    _server = _Server(config)
    if hasattr(signal, "SIGBREAK"):
        # uvicorn raises the signal again once it has shut down; Windows' own Ctrl+Break handler would end the
        # process before the jobs are stopped and the database is closed. Ours ends it like Ctrl+C.
        signal.signal(signal.SIGBREAK, _interrupt)
    log.info("LibSync starting (pid %s)", os.getpid())
    try:
        _server.run()
    except KeyboardInterrupt:  # uvicorn raises Ctrl+C again once it has shut down
        pass
    if not _server.started:
        log.error("The server could not start (is port %s in use?)", PORT)
        return 1
    _finish()
    log.info("LibSync stopped%s", " for a restart" if _exit_code == EXIT_RESTART else "")
    return _exit_code


if __name__ == "__main__":
    # `python -m music_organizer.server` runs this file as __main__; the app imports music_organizer.server, a
    # second copy. Run the imported one, so Quit/Restart (server.request_exit) reach the running server.
    from music_organizer import server as _imported

    sys.exit(_imported.main())
