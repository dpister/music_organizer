"""Is there an internet connection? (docs/connection.md)

- Windows is asked first (`windows`): about a microsecond, nothing is sent. "No network" is believed. "Internet" only
  until something doesn't respond: a router with a dead line still looks like internet.
- The test: SERVICES are asked their small question at once (http.check). One answer, also an error one (HTTP 500), is
  a connection; none is none. They are run by different companies, so one company's outage isn't taken for yours.
"""
from __future__ import annotations

import ctypes
import logging
import queue
import sys
import threading
import time

from music_organizer.metadata import http
from music_organizer.services import jobs

log = logging.getLogger("libsync")

SERVICES = ("deezer", "musicbrainz", "acoustid", "images")  # the highest daily budgets (http.LIMITS)
AGAIN = 60         # seconds between two tests while there is no connection
SETTLE = 5         # Windows says that it is back, the test doesn't yet: tested once more after that
TEST_FOR = 10      # seconds the test waits for an answer (http.TIMEOUT, and a slow name lookup)
FRESH = 30         # an answer that came less than that ago is as good as a test
MESSAGE = "No internet connection. Nothing was changed."

# NL_NETWORK_CONNECTIVITY_LEVEL_HINT
UNKNOWN, NONE, LOCAL, INTERNET, CONSTRAINED = 0, 1, 2, 3, 4

_offline = False           # what was found last
_tested = -1e9             # (monotonic) when `banner` started its last test
_tested_level = INTERNET   # what Windows said then
_testing = threading.Lock()


class _Hint(ctypes.Structure):  # NL_NETWORK_CONNECTIVITY_HINT
    _fields_ = [("level", ctypes.c_int), ("cost", ctypes.c_int), ("approaching_limit", ctypes.c_ubyte),
                ("over_limit", ctypes.c_ubyte), ("roaming", ctypes.c_ubyte)]


def windows() -> int:
    """What Windows says: NONE, LOCAL (a network without internet), CONSTRAINED (a sign-in page), INTERNET; UNKNOWN
    also where it can't be asked (Windows before 10 2004)."""
    if sys.platform != "win32":
        return UNKNOWN
    hint = _Hint()
    try:
        failed = ctypes.WinDLL("iphlpapi").GetNetworkConnectivityHint(ctypes.byref(hint))
    except (OSError, AttributeError):
        return UNKNOWN
    return UNKNOWN if failed else hint.level


def _answers(service: str) -> bool:
    """It answered, whatever it said."""
    try:
        return http.check(service) is True or http.last_error(service).startswith("HTTP")
    except BaseException:  # noqa: BLE001 - also JobCancelled (the app is closing): a thread of its own
        return False


def _reached() -> bool:
    """The test: ends with the first answer. Daemon threads: a silent service doesn't hold up the app's end."""
    answers: queue.Queue[bool] = queue.Queue()
    for service in SERVICES:
        threading.Thread(target=lambda s=service: answers.put(_answers(s)), name=f"connection-{service}",
                         daemon=True).start()
    left, end = len(SERVICES), time.monotonic() + TEST_FOR
    while left and time.monotonic() < end:
        jobs.check_stop()
        try:
            if answers.get(timeout=0.25):
                return True
            left -= 1
        except queue.Empty:
            pass
    return False


def _found(offline_: bool) -> bool:
    global _offline
    if offline_ != _offline:
        log.info("No internet connection" if offline_ else "The internet connection is back")
        _offline = offline_
        if not offline_:
            http.back_online()  # the services weren't at fault: none of them stays paused
    return offline_


def offline(sure: bool = False) -> bool:
    """Is there no internet connection? sure: not only because Windows says there is one (before a job of one song, or
    a service didn't respond)."""
    level = windows()
    if level == NONE:
        return _found(True)
    if not _offline and (level == INTERNET and not sure or http.answered_lately(FRESH)):
        return False
    return _found(not _reached())


def require() -> None:
    """Before work on one song that makes no sense offline: raises jobs.JobRefused."""
    if offline(sure=True):
        raise jobs.JobRefused(MESSAGE)


def known_offline() -> bool:
    """As far as LibSync knows, without a test."""
    return _offline or windows() == NONE


def banner() -> bool:
    """known_offline for the pages (every 2 s, with the jobs panel). While there seems to be no connection, a test in
    the background finds out when it is back; with a connection nothing is sent."""
    global _tested, _tested_level
    level = windows()
    if level == NONE:
        _tested_level = level
        return _found(True)
    changed = level != _tested_level
    due = changed or _offline and time.monotonic() - _tested >= AGAIN
    if due and (_offline or level in (LOCAL, CONSTRAINED)) and _testing.acquire(blocking=False):
        # back a moment ago: tested again soon, the network may still be starting
        _tested = time.monotonic() - (AGAIN - SETTLE if changed else 0)
        _tested_level = level
        threading.Thread(target=_test_for_banner, name="connection", daemon=True).start()
    return _offline


def _test_for_banner() -> None:
    try:
        offline(sure=True)
    except jobs.JobCancelled:  # closing
        pass
    finally:
        _testing.release()


class Watch:
    """For a job that waits for the connection: `back` as often as you like, it tests every AGAIN seconds, and at once
    when Windows says that there is a connection again."""

    def __init__(self) -> None:
        self.level, self.next = windows(), time.monotonic() + AGAIN

    def back(self) -> bool:
        now, level = time.monotonic(), windows()
        came = level != self.level and level != NONE
        self.level = level
        if not came and now < self.next:
            return False
        self.next = now + (SETTLE if came else AGAIN)
        return not offline(sure=True)
