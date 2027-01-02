"""A service that doesn't respond during a job of several songs: LibSync asks you what to do (docs/outages.md).

    for done, tid in outages.songs(ctx, track_ids, outages.SEARCH, needs, again=lambda tid: ...):
        ...one song...

- Before the first song every service in `needs` is asked one small question; after each song the ones that didn't
  respond to it are. Still silent: the outage window opens (`ask`) and the job waits for your answer: Wait, Continue
  without, Stop. No answer within ASK_FOR: the default, by what the job can still do without them (`Work.vital`).
- Between two songs only: a song is never left half-way. The ones a silent service cost something (`again`) are done
  again when it is back: right after waiting, else at the end of the job.
- A job of one song never asks. Without an internet connection it doesn't start (connection.require).
- A search (`collect`) doesn't ask you about a database: what one doesn't answer is asked again in the background, and its song
  comes again when it did (services/collector.py). The window is left for the others, and for all of MUSIC silent at once.
- No service responds because there is no internet connection (services/connection.py): the window says so, and the job
  waits for the connection (OFFLINE, in the place of the services).
"""
from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Hashable, Iterable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, ContextManager, TypeVar

from music_organizer.metadata import answers, http
from music_organizer.services import collector, connection, jobs, time_left
from music_organizer.services.search_log import service_name

log = logging.getLogger("libsync")
K = TypeVar("K", bound=Hashable)

ASK_FOR = 120             # seconds the window waits for your answer
ASK_AGAIN = 30            # meanwhile the services are asked that often: back, the window closes
RETRY = 300               # while waiting, and while going on without a service: how often it is asked
WAIT_AT_MOST = 3 * 3600   # then the job does what makes sense without the service (vital: stop)
IN_A_ROW = 3              # songs in a row it didn't respond to, although it answers the small question
SECOND_LOOK = 3           # before the first song: a service that didn't respond is asked again after that
TICK = 0.5
LOOK_AGAIN = 30           # a search: how often it is made sure that the internet connection or all of MUSIC isn't gone
ASLEEP = 60                # a longer gap between two ticks: the computer slept, that time doesn't count

MUSIC = frozenset({"deezer", "itunes", "musicbrainz"})
OFFLINE = "connection"     # among the silent "services": the internet connection itself, then alone


@dataclass(frozen=True)
class Work:
    """What a job needs the services for."""
    vital: tuple[frozenset[str], ...]  # all of one group silent: going on makes no sense, the default is Wait
    without: dict[str, str] = field(default_factory=dict)  # service: what going on without it costs (else WITHOUT)
    offline: str = ""  # it can do something without an internet connection: what that costs ("": it can only wait)


WITHOUT = {
    **dict.fromkeys(MUSIC, "Songs that no other music database has become Incomplete."),
    "acoustid": "Songs that are only recognised by their sound become Incomplete.",
    "anisongdb": "Series and Info of anime songs may be missing: these songs become Incomplete.",
    "anilist": "The series of anime songs may keep an unofficial spelling: these songs become Incomplete.",
    **dict.fromkeys(("animethemes", "ann", "jikan"), "An anime named in a video title may not be recognised."),
    "vocadb": "Songs credited only to a voice synth lack their producer and become Incomplete.",
    "images": "Songs that need a new cover don't get it and become Incomplete.",
    "youtube": "Video descriptions aren't read.",
    "archive": "Videos that are gone keep a placeholder as their name.",
}
NO_MUSIC = "No entry can be found: songs without one become Incomplete."
_youtube = (frozenset({"youtube"}),)
SEARCH = Work((MUSIC,), {"youtube": "Songs whose video was never read are searched with the names in their file and become "
                                    "Incomplete. Video descriptions aren't read."})
DOWNLOAD = Work(_youtube, {"youtube": "Each song is still tried. The ones that fail stay without an audio file.",
                           "images": "Songs without a cover don't get one."})
UNDO = Work(_youtube, {"youtube": "Each song is still tried. The ones that fail stay as they are.",
                       "images": "Covers that are no longer kept stay as they are now."})
IMPORT = Work(_youtube, {"youtube": "Files with a link to their video get the names in their tags and "
                                    "become Incomplete. Files with only a video ID in their name aren't imported.",
                         "images": "Songs are imported without their cover."},
              offline="Files get the names in their tags and no cover. Files with only a video ID in their name aren't "
                      "imported.")
PLAYLIST = Work(_youtube, {"youtube": "The playlist probably can't be read. Then nothing is imported."})
VIDEOS = Work(_youtube, {"youtube": "Videos that YouTube doesn't respond about stay as they are."})
SOURCES = Work(_youtube, {"youtube": "No other sources can be found."})
ON_YOUTUBE = Work(())  # changes in your YouTube playlists (connection_back)
COVERS = Work((frozenset({"images"}),), {"images": "The songs keep the cover they have."})

_lock = threading.Lock()
_watches: dict[int, Watch] = {}   # job id -> what it is doing about its services
_turn = threading.Lock()          # held by the job whose window is open: one asks after the other
_standing: dict[str, str] = {}    # service -> "continue" | "stop": your answer for the jobs that follow (forget)


def responds(service: str) -> bool:
    """One small question (http.check). False also when today's budget is used up."""
    return http.check(service) is True


def _asked(services: Iterable[str], enough: Callable[[], object] = lambda: False) -> dict[str, bool]:
    """Which of them respond, all asked at once. A silent one takes until its timeout (up to http.CHECK_TIMEOUT): a stop of the
    job doesn't wait for it, nor does your answer (enough): the ones still asked then count as silent. Daemon threads:
    they don't hold up the app's end."""
    found = dict.fromkeys(services, False)
    answers_: queue.Queue[tuple[str, bool | Exception]] = queue.Queue()

    def ask(service: str) -> None:
        try:
            answers_.put((service, responds(service)))
        except jobs.JobCancelled:  # the app is closing
            answers_.put((service, False))
        except Exception as e:  # noqa: BLE001 - raised in the job's thread
            answers_.put((service, e))
    for service in found:
        threading.Thread(target=ask, args=(service,), name=f"responds-{service}", daemon=True).start()
    left = len(found)
    while left and not enough():
        jobs.check_stop()
        try:
            service, ok = answers_.get(timeout=0.1)
        except queue.Empty:
            continue
        if isinstance(ok, Exception):
            raise ok
        found[service] = ok
        left -= 1
    return found


def _names(services: Iterable[str]) -> str:
    services = list(services)
    if OFFLINE in services:
        return "the internet connection"
    return " and ".join(", ".join(service_name(s) for s in services).rsplit(", ", 1))


def _back(silent: set[str]) -> set[str]:
    """Those that respond again. When AnisongDB's song search is back is known."""
    back = {s for s, ok in _asked(silent - {http.SONG_SEARCH}).items() if ok}
    return back | {http.SONG_SEARCH} if http.SONG_SEARCH in silent and not http.song_search_off() else back


class Watch:
    """What one job does about services that don't respond."""

    def __init__(self, ctx: Any, work: Work, needs: Iterable[str], label: str = "", collect: bool = False):
        self.ctx, self.work, self.needs = ctx, work, list(dict.fromkeys(needs))
        self.collect = collect                # the databases are asked again in the background (services/collector.py)
        if collect:                           # (a used up budget isn't: nothing would answer today)
            self.needs = [s for s in self.needs if s not in answers.AGES or http.budget_used(s)]
        self._looked = -1e9                   # (monotonic) _databases
        self.label = label
        self.mode = ""                        # "" | next (another job's window is open) | asking | waiting
        self.told_to_wait: set[str] = set()   # for these, by you: other jobs that need them wait too
        self.down: dict[str, str] = {}        # asking / waiting: service -> why it didn't respond
        self.skipped: dict[str, str] = {}     # the job goes on without them: service -> why
        self.left = 0                         # songs not done yet
        self.question = ""                    # the id of the open question
        self.stopped = self.waited = self.last_round = False
        self._choice = ""                     # your answer, until the job takes it
        self._row: dict[str, int] = {}        # songs in a row the service didn't respond to
        self._since: dict[str, float] = {}    # waited for since then, no song got an answer yet
        self._odd: set[str] = set()           # answers the small question, but not the songs' ones
        self._connection: connection.Watch | None = None  # while it waits for the internet connection
        self.until = 0.0                      # (monotonic) the end of the timer / of the waiting
        self.next_try = 0.0

    # ---- what you see ----

    def default(self) -> str:
        """What happens when the timer runs out: wait while the job makes no sense without them, else go on."""
        silent = {*self.down, *self.skipped}
        return "wait" if OFFLINE in silent or any(group <= silent for group in self.work.vital) else "continue"

    def cost(self) -> list[dict[str, str]]:
        """The services of the window: name, why, what going on without it costs."""
        silent = {**self.skipped, **self.down}
        no_music = MUSIC in self.work.vital and silent.keys() >= MUSIC
        return [{"name": service_name(s), "why": why,
                 "cost": NO_MUSIC if no_music and s in MUSIC else self.work.without.get(s) or WITHOUT.get(s, "")}
                for s, why in silent.items()]

    def offline(self) -> bool:
        return OFFLINE in self.down or OFFLINE in self.skipped

    def title(self) -> str:
        silent = {**self.skipped, **self.down}
        if self.offline():
            return "No internet connection"
        if len(silent) == 1:
            (service, why), = silent.items()
            return http.problem(service_name(service), why)
        return f"{len(silent)} services do not respond"

    def budget_only(self) -> bool:
        return bool(self.down) and all(http.budget_used(s) for s in self.down)

    # ---- the answer ----

    def _take(self) -> str:
        with _lock:
            choice, self._choice = self._choice, ""
        return choice

    def give(self, choice: str) -> None:
        with _lock:
            self._choice = choice

    # ---- between two songs ----

    def look_around(self) -> bool:
        """Before the first song. False: stop."""
        if self.needs and connection.windows() == connection.NONE:
            return self.decide({OFFLINE: ""})  # (the services needn't be asked)
        silent = [s for s, ok in _asked(self.needs).items() if not ok]
        if silent and not all(http.budget_used(s) for s in silent):
            jobs.sleep(SECOND_LOOK)
            silent = [s for s, ok in _asked(silent).items() if not ok]
        return self.decide({s: http.last_error(s) or "no answer" for s in silent}) if silent else True

    def before_song(self) -> bool:
        choice = self._take()
        if choice == "stop":
            return self.stop(self.skipped)
        if choice == "wait" and self.skipped:
            down, self.skipped = self.skipped, {}
            for s in down:
                _standing.pop(s, None)
            return self.wait(down, by_timer=False)
        # a service the job goes on without: asked again when its pause is over, not with a song's searches
        if OFFLINE in self.skipped:
            if self._connection is None or not self._connection.back():
                return True
            self.skipped.pop(OFFLINE)
            _standing.pop(OFFLINE, None)
        due = [s for s in self.skipped if s not in self._odd and not http.is_down(s)]
        for s, ok in _asked(due).items():
            if ok:
                self.skipped.pop(s)
                _standing.pop(s, None)
        return True

    def after_song(self, asked: http.AskLog) -> bool:
        errors: dict[str, str] = {}
        for (_step, service), a in asked.asked.items():
            if a.error and a.error != http.SONG_SEARCH_OFF and not self.collected(service):  # (that is no outage: the song comes again at the end, songs)
                errors.setdefault(service, a.error)
        if self.collect and not self._databases(asked):
            return False
        for s in {service for _step, service in asked.asked} - errors.keys():
            self._row.pop(s, None)
            self._since.pop(s, None)
            self._odd.discard(s)
        for s in errors:
            self._row[s] = self._row.get(s, 0) + 1
        new = [s for s in errors if s not in self.skipped]
        if self.last_round or not new or OFFLINE in self.skipped:
            return True
        if connection.windows() == connection.NONE:
            return self.decide({OFFLINE: ""})
        # one is silent: the others the job needs are asked too, so one window names them all
        down = {}
        for s, ok in _asked(dict.fromkeys([*new, *(n for n in self.needs if n not in self.skipped)])).items():
            if not ok:
                down[s] = http.last_error(s) or errors.get(s) or "no answer"
            elif s in errors and (s in self._since or self._row[s] >= IN_A_ROW):
                down[s] = errors[s]
                self._odd.add(s)
        return self.decide(down) if down else True

    def collected(self, service: str) -> bool:
        """Its requests are asked again in the background: no reason to ask you."""
        return self.collect and service in answers.AGES and not http.budget_used(service)

    def _databases(self, asked: http.AskLog) -> bool:
        """After a song with unanswered requests: the window only if there is no internet connection, or none of MUSIC
        responds. False: the job stops."""
        why = {service: a.error for (_step, service), a in asked.asked.items() if a.error and self.collected(service)}
        if not why or self.last_round or OFFLINE in self.skipped or time.monotonic() - self._looked < LOOK_AGAIN:
            return True
        self._looked = time.monotonic()
        if connection.windows() == connection.NONE or any(map(http.no_connection, why.values())) and connection.offline(sure=True):
            return self.decide({OFFLINE: ""})
        if MUSIC <= self.skipped.keys() or not all(map(collector.flaky, MUSIC)) or any(_asked(MUSIC).values()):
            return True
        return self.decide({s: http.last_error(s) or "no answer" for s in sorted(MUSIC)})

    def decide(self, down: dict[str, str]) -> bool:
        """These don't respond: ask you, unless you said already. False: the job stops."""
        jobs.will_wait()
        with time_left.paused(self.ctx.job_id):
            return self._decide(down)

    def _decide(self, down: dict[str, str]) -> bool:
        if OFFLINE in down or any(map(http.no_connection, down.values())) and connection.offline(sure=True):
            down = {OFFLINE: ""}
            self._connection = connection.Watch()
            if OFFLINE in self._since:  # gone again: no new window, but the longest wait starts again
                self._since[OFFLINE] = time.monotonic()
        if all(s in self._since for s in down):  # back for a moment only: the waiting goes on
            return self.wait(down, by_timer=True)
        self.down = dict(down)
        said = self._said()
        if not said:
            with self._my_turn():
                said = self._said()  # (your answer to the other job)
                choice = "" if said else self.ask()
                # noted before the next window could open about the same services
                if choice == "wait":
                    self.told_to_wait = set(self.down)
                elif choice == "continue" or choice == "timer" and self.default() == "continue":
                    _standing.update(dict.fromkeys(self.down, "continue"))
        if said == "stop":
            return self.stop(self.down)
        if not self.down:  # they are back, or the job goes on without them
            return True
        if said == "wait":
            return self.wait(self.down, by_timer=False)
        return self.act(self.default() if choice == "timer" else choice, self.down, by_timer=choice == "timer")

    def _said(self) -> str:
        """What you said already about these services (self.down): "stop", "wait", "continue": without all of them (then none is
        left in self.down). "": the window."""
        down = self.down
        if self.default() == "wait" and any(_standing.get(s) == "stop" for s in down):
            return "stop"
        known = {s: why for s, why in down.items() if _standing.get(s) == "continue" and (s != OFFLINE or self.work.offline)}
        self.skipped |= known
        self.down = {s: why for s, why in down.items() if s not in known}
        if not self.down:
            return "continue"
        # another job waits for them because you said so: this one too
        if any(w is not self and self.down.keys() <= w.told_to_wait for w in list(_watches.values())):
            return "wait"
        return ""

    @contextmanager
    def _my_turn(self) -> Iterator[None]:
        """One window at a time: the next one opens, and its timer starts, when the other is answered."""
        again = time.monotonic() + ASK_AGAIN
        try:
            while not _turn.acquire(blocking=False):
                self.mode = "next"
                jobs.sleep(TICK)
                if OFFLINE in self.down or time.monotonic() >= again:
                    self._still_down()
                    again = time.monotonic() + ASK_AGAIN
        finally:
            self.mode = ""
        try:
            yield
        finally:
            _turn.release()

    def act(self, choice: str, down: dict[str, str], by_timer: bool) -> bool:
        reasons = ", ".join(f"{service_name(s)}: {why}" for s, why in down.items() if why)
        log.info("%s not responding%s: %s%s", _names(down), f" ({reasons})" if reasons else "", choice,
                 " (no answer from you)" if by_timer else "")
        if choice == "stop":
            return self.stop(down)
        if choice == "wait":
            return self.wait(down, by_timer)
        self.skipped |= down
        self.down = {}
        _standing.update(dict.fromkeys(down, "continue"))
        return True

    def ask(self) -> str:
        """The window: "wait" | "continue" | "stop", "timer" (it ran out), "" (every service responds again)."""
        self._take()
        self.question, self.mode = uuid.uuid4().hex, "asking"
        self.until, again = time.monotonic() + ASK_FOR, time.monotonic() + ASK_AGAIN
        offline = OFFLINE in self.down
        try:
            while time.monotonic() < self.until:
                jobs.sleep(TICK)
                if choice := self._take():
                    return choice
                if offline or time.monotonic() >= again:
                    self._still_down()
                    if not self.down:
                        return ""
                    again = time.monotonic() + ASK_AGAIN
            return self._take() or "timer"
        finally:
            self.question = self.mode = ""

    def _still_down(self) -> None:
        if OFFLINE in self.down:  # (as often as you like: connection.Watch)
            if self._connection is None or self._connection.back():
                self.down = {}
            return
        for s, ok in _asked((s for s in self.down if s not in self._odd), enough=lambda: self._choice).items():
            if ok:
                self.down = {k: why for k, why in self.down.items() if k != s}

    def wait(self, down: dict[str, str], by_timer: bool) -> bool:
        """Until they respond, at most WAIT_AT_MOST (budget used up: until after midnight). False: the job stops."""
        now = time.monotonic()
        self.down = dict(down)
        for s in down:
            self._since.setdefault(s, now)
        self.until = min(self._since[s] for s in down) + WAIT_AT_MOST
        if any(http.budget_used(s) for s in down):
            self.until = max(self.until, now + _to_midnight())
        self.next_try, self.mode = now + RETRY, "waiting"
        self.told_to_wait = set() if by_timer else set(down)
        try:
            while self.down:
                before = time.monotonic()
                jobs.sleep(TICK)
                if (slept := time.monotonic() - before) > ASLEEP:
                    self.until += slept
                    self._since = {s: since + slept for s, since in self._since.items()}
                choice = self._take()
                if choice in ("stop", "continue"):
                    return self.act(choice, self.down, by_timer=False)
                if choice == "wait":
                    by_timer, self.told_to_wait = False, set(self.down)
                now = time.monotonic()
                if OFFLINE in self.down:
                    self._still_down()
                elif now >= self.next_try:
                    self.next_try = now + RETRY
                    odd = {s for s in self.down if s in self._odd}  # only a song can tell: one is tried
                    self._still_down()
                    if self._choice:  # your answer came meanwhile: it goes first
                        continue
                    self.down = {s: why for s, why in self.down.items() if s not in odd}
                    if self.down and by_timer and self.default() == "continue":
                        self.waited = True
                        return self.act("continue", self.down, by_timer=True)
                if self.down and now >= self.until:
                    if self.default() == "continue":
                        return self.act("continue", self.down, by_timer=True)
                    _standing.update(dict.fromkeys(self.down, "stop"))
                    return self.stop(self.down)
            self.waited = True
            return True
        finally:
            self.mode, self.down, self.told_to_wait = "", {}, set()

    def stop(self, down: dict[str, str]) -> bool:
        self.stopped = True
        self.ctx.status = "cancelled"
        said = http.problem(_names(down), next(iter(down.values()))) if len(down) == 1 else ""
        if not said or said.endswith("does not respond"):
            said = f"{_names(down)} did not respond"
        self.ctx.note = ("Stopped: no internet connection." if OFFLINE in down else f"Stopped: {said}.") + \
            (f" {self.left} song{'' if self.left == 1 else 's'} not done." if self.left else "")
        return False


def _to_midnight() -> float:
    now = datetime.now()
    return ((now + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0) - now).total_seconds()


# ---------------- for the jobs ----------------

def _open(ctx: Any, work: Work, needs: Iterable[str], collect: bool = False) -> Watch:
    watch = Watch(ctx, work, needs, jobs.label_of(ctx.job_id), collect)
    _watches[ctx.job_id] = watch
    return watch


def ready(ctx: Any, work: Work, needs: Iterable[str]) -> bool:
    """Before work that isn't song by song (reading a playlist): False: it stops (say so with ctx.note)."""
    watch = _open(ctx, work, needs)
    try:
        return watch.look_around()
    finally:
        _watches.pop(ctx.job_id, None)


def songs(ctx: Any, keys: Iterable[K], work: Work, needs: Iterable[str] = (),
          again: Callable[[K], bool] = lambda _key: True, refuse: bool = True, collect: bool = False,
          follow: bool = False) -> Iterator[tuple[int, K]]:
    """(how many songs are done, the next one) for each song of a job. again(song): what a silent service cost it is
    worth doing it again. A song can come twice: count by song, at the end. It just ends when the job stops.
    refuse: a job of one song isn't started without an internet connection (jobs.JobRefused).
    collect: the songs are searched: one that misses an answer comes again when it is there (collector.finish throws its run
    away), at the latest at the end, to be saved as it is. follow: nobody waits for this job: also with one song."""
    queue = deque(keys)
    total = len(queue)
    if total < 2 and not follow:
        if queue and refuse and not work.offline:
            connection.require()
        for key in queue:
            yield 0, key
        return
    watch = _open(ctx, work, needs, collect)
    watch.left = total
    waiting: dict[K, None] = {}  # thrown away, until the requests of the song are answered
    later: list[tuple[K, set[str]]] = []  # done without a service that may be back
    try:
        go = watch.look_around()
        watch.waited = False
        while go and queue:
            while go and queue:
                go = watch.before_song()
                if go and not watch.waited:
                    key = queue.popleft()
                    asked = http.AskLog()
                    with http.asking(asked), _collecting(collect, ctx, key) as run:
                        yield total - watch.left, key
                    silent = {http.SONG_SEARCH if a.error == http.SONG_SEARCH_OFF else service
                              for (_step, service), a in asked.asked.items() if a.error and not watch.collected(service)
                              or a.error == http.SONG_SEARCH_OFF}
                    if run is not None and run.put_off:
                        waiting[key] = None
                    elif silent and not watch.last_round and again(key):
                        later.append((key, silent))
                    for answered in [k for k in waiting if not collector.waits((ctx.job_id, k))]:
                        del waiting[answered]
                        queue.appendleft(answered)
                    watch.left = len(queue) + len(later) + len(waiting)
                    go = watch.after_song(asked)
                if watch.waited:  # they are back: first the songs they didn't respond to
                    songs_off = [x for x in later if x[1] == {http.SONG_SEARCH}]  # (not waited for: at the end)
                    queue.extendleft(key for key, silent in reversed(later) if silent != {http.SONG_SEARCH})
                    later, watch.waited = songs_off, False
            if go and later:
                back = _back({s for _key, silent in later for s in silent} - watch._odd)
                queue = deque(key for key, silent in later if silent & back)
                later, watch.last_round = [], True
                watch.left = len(queue) + len(waiting)
        if go:  # only songs that wait are left: saved as they are, the job doesn't wait for them
            for key in waiting:
                with _collecting(collect, ctx, key, final=True):
                    yield total - watch.left, key
                watch.left -= 1
    finally:
        _watches.pop(ctx.job_id, None)


def _collecting(collect: bool, ctx: Any, key: Hashable, final: bool = False) -> ContextManager[collector.Song | None]:
    return collector.collecting(ctx.job_id, key, final) if collect else nullcontext()


def connection_back(ctx: Any, left: int) -> bool:
    """In a job of several songs that found out by itself that there is no internet connection (it changes your YouTube
    playlists): the outage window, then it waits. False: it stops; ctx says so. left: songs not done."""
    watch = getattr(ctx, "offline_watch", None) or Watch(ctx, ON_YOUTUBE, (), jobs.label_of(ctx.job_id))
    ctx.offline_watch = watch  # (gone again: no new window)
    watch.left = left
    _watches[ctx.job_id] = watch
    try:
        return watch.decide({OFFLINE: ""})
    finally:
        _watches.pop(ctx.job_id, None)


def _job_ended(job_id: int, idle: bool) -> None:
    _watches.pop(job_id, None)
    if idle:  # (no bulk job is left) your answers hold for the jobs that were waiting, not for one you start later
        _standing.clear()


jobs.ended.append(_job_ended)


# ---------------- for the pages ----------------

def _in(seconds: float) -> datetime:
    return datetime.now() + timedelta(seconds=seconds)


def state(job_id: int) -> dict[str, Any] | None:
    """What the job does about silent services now (the jobs panel, the outage window); None: nothing."""
    watch = _watches.get(job_id)
    if watch is None or not (watch.mode or watch.skipped):
        return None
    left = max(0, watch.until - time.monotonic())
    return {"job_id": job_id, "label": watch.label, "mode": watch.mode or "skipping", "question": watch.question,
            "title": watch.title(), "services": [] if watch.offline() else watch.cost(),
            "names": _names(watch.down or watch.skipped), "offline": watch.offline(), "without": watch.work.offline,
            "again": connection.AGAIN,
            "songs": watch.left, "default": watch.default(), "seconds": round(left),
            "until": f"{_in(left):%H:%M}", "next_try": f"{_in(watch.next_try - time.monotonic()):%H:%M}",
            "budget": watch.budget_only(), "hours": WAIT_AT_MOST // 3600, "minutes": RETRY // 60}


def question() -> dict[str, str] | None:
    """The open question, for the launcher's notification."""
    for job_id, watch in list(_watches.items()):
        if watch.mode == "asking" and (now := state(job_id)):
            then = "waits for the connection" if now["offline"] else "waits" if now["default"] == "wait" else "goes on without it" if len(now["services"]) == 1 else "goes on without them"
            return {"id": watch.question, "title": now["title"],
                    "text": f"{watch.label}: what should LibSync do? Without an answer it {then} in {ASK_FOR // 60} minutes."}
    return None


def answer(job_id: int, choice: str) -> bool:
    """Your answer in the outage window: wait | continue | stop. Also later, while the job waits or goes on without a
    service. False: the job has nothing to decide any more."""
    watch = _watches.get(job_id)
    if watch is None or choice not in ("wait", "continue", "stop") or watch.mode == "next" or not (watch.mode or watch.skipped):
        return False
    if choice == "continue" and watch.offline() and not watch.work.offline:
        return False
    watch.give(choice)
    return True
