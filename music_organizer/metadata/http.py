"""Every call to an online service goes through here.

- Each provider has published (or, where none is published, conservative) limits: minimum gap between calls,
  calls per minute, calls per day. `acquire()` waits for the per-second/per-minute limits and refuses
  (LimitReached) once the daily budget is used up - the caller then skips that provider. An hourly limit
  (YouTube): a job waits until it may go on, a page is refused (HourUsedUp).
- Usage is counted per provider and saved to %LOCALAPPDATA%/LibSync/api_usage.json (shown on the Services page).
- Retries on 429/503 ("too many requests") and, for reads, on short failures (timeout, lost connection), and a
  circuit breaker: a provider that still fails is skipped for 5 minutes instead of slowing down every song.
- The last known state of each provider (answered / failed, and when) is remembered from the calls the app
  makes; `check_all()` asks every provider one small question to find out now (Services page, "Check now").
"""
from __future__ import annotations

import http.client
import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from functools import lru_cache, wraps
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from music_organizer.metadata import answers
from music_organizer.services import jobs, replay, time_left

log = logging.getLogger("libsync")

UA = "LibSync/0.1 ( https://github.com/dpister/music_organizer )"
TIMEOUT = 8
TIMEOUTS = {"archive": 45,  # the Wayback Machine takes its time to serve an old copy
            "vocadb": 35}   # often 5-10 s, on a bad day 30 s; then it gives up itself (HTTP 500)
ONE_PATIENT_TRY = frozenset({"vocadb"})  # not asked again after a timeout: it had its time
CHECK_TIMEOUT = 35  # the longest a small question (check) waits
DOWN_PAUSE = 300
SILENT_FOR = 600  # seconds a failure counts as "just now" (recently_silent)
REPEAT_AFTER = (1.0, 3.0)  # seconds before a short failure (_short_failure) is asked again


@dataclass(frozen=True)
class Limit:
    min_interval: float          # seconds between two calls
    per_minute: int | None       # rolling 60 s window
    per_day: int | None          # our own daily budget
    source: str                  # where the limit comes from
    units: bool = False          # per_day counts the units a call costs (acquire's `cost`), and Google's day
    per_hour: int | None = None  # rolling 60 min


# Published limits where they exist; otherwise conservative ones (marked "ours").
LIMITS: dict[str, Limit] = {
    "deezer": Limit(0.15, 300, 20000, "Deezer: 50 requests / 5 s"),
    "itunes": Limit(3.0, 20, 2000, "Apple: ~20 requests / minute"),
    "musicbrainz": Limit(1.1, 50, 10000, "MusicBrainz: 1 request / second"),
    "acoustid": Limit(0.34, 180, 10000, "AcoustID: 3 requests / second"),
    "animethemes": Limit(0.7, 80, 5000, "AnimeThemes: 90 requests / minute"),
    "jikan": Limit(0.5, 55, 5000, "Jikan: 3 / second, 60 / minute"),
    "anilist": Limit(2.1, 28, 5000, "AniList: 90 / minute (30 while degraded)"),
    "ann": Limit(1.0, 50, 2000, "Anime News Network: ours (1 / second)"),
    "anisongdb": Limit(1.0, 40, 3000, "AnisongDB: ours (no published limit; 1 / second)"),
    "youtube": Limit(2.0, 25, 3000, "YouTube via yt-dlp: ~300 videos / hour without a sign-in (yt-dlp wiki)", per_hour=300),
    "youtube_api": Limit(0.2, 60, 10000, "YouTube Data API: 10 000 units / day (reading costs 1 unit, adding or removing a video 50)", units=True),
    "images": Limit(0.2, 200, 20000, "Cover images (CDNs, Cover Art Archive): ours"),
    "github": Limit(2.0, 10, 50, "GitHub: 60 API requests / hour without an account; ours (a few per download)"),
    "archive": Limit(1.0, 15, 500, "Wayback Machine: ours (no published limit; it slows down busy clients)"),
    "vocadb": Limit(1.0, 40, 2000, "VocaDB: ours (no published limit; 1 / second)"),
}
DEFAULT_LIMIT = Limit(1.0, 30, 1000, "ours")
HOUR_RESERVE = 30  # calls of an hourly limit that the bulk lanes' jobs leave to the quick lane and the pages
NEAR_LIMIT = 0.8  # the part of a day's budget from which on the pages warn (near_limit)

# Services whose certificate chain Python's strict check (on by default since 3.13) refuses although it is valid:
# archive.org's GoDaddy intermediate certificate doesn't mark its CA flag as critical. The chain and the host name
# are still verified; only that one strict rule is left out, for these services only.
# Cover images: the Cover Art Archive (covers of MusicBrainz entries) forwards to archive.org.
LEGACY_TLS = frozenset({"archive", "images"})


def _tls_context(provider: str) -> ssl.SSLContext | None:
    if provider not in LEGACY_TLS:
        return None  # urllib's default
    ctx = ssl.create_default_context()
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


@dataclass(frozen=True)
class Service:
    name: str                    # as shown on the Services page
    used_for: str
    probe: str                   # a small request that shows the service answers ("Check now")
    data: bytes | None = None    # POST body of the probe
    content_type: str = "application/json"


SERVICES: dict[str, Service] = {
    "deezer": Service("Deezer", "Song search, covers", "https://api.deezer.com/infos"),
    "itunes": Service("iTunes", "Song search (US and Japan), Western titles",
                      "https://itunes.apple.com/search?term=music&media=music&limit=1"),
    "musicbrainz": Service("MusicBrainz", "Song search, artist names",
                           "https://musicbrainz.org/ws/2/artist?query=artist%3Atest&limit=1&fmt=json"),
    "acoustid": Service("AcoustID", "Audio fingerprints of downloaded songs", "https://api.acoustid.org/v2/lookup"),
    "anisongdb": Service("AnisongDB", "Anime themes; which anime a song is from",
                         "https://anisongdb.com/api/search_request",
                         b'{"anime_search_filter": {"search": "Cowboy Bebop", "partial_match": false}, '
                         b'"and_logic": false, "ignore_duplicate": true, "opening_filter": true, '
                         b'"ending_filter": false, "insert_filter": false}'),
    "animethemes": Service("AnimeThemes", "Anime openings and endings",
                           "https://api.animethemes.moe/anime?page%5Bsize%5D=1"),
    "ann": Service("Anime News Network", "Anime openings and endings",
                   "https://www.animenewsnetwork.com/encyclopedia/api.xml?title=1"),
    "jikan": Service("Jikan (MyAnimeList)", "Anime openings and endings", "https://api.jikan.moe/v4/anime/1"),
    "anilist": Service("AniList", "Official anime names, seasons", "https://graphql.anilist.co",
                       b'{"query": "{Media(id:1){id}}"}'),
    "youtube": Service("YouTube", "Playlist import, video details, downloads (yt-dlp)",
                       "https://www.youtube.com/generate_204"),
    # without a sign-in it answers "API key missing" (403): it is there
    "youtube_api": Service("YouTube Data API", "Your YouTube account: the sign-in, which playlists you may change, adding, removing and replacing videos in them",
                           "https://www.googleapis.com/youtube/v3/videos?part=id&id=x"),
    "images": Service("Cover images", "YouTube thumbnails, database covers", "https://i.ytimg.com/generate_204"),
    # rate_limit is not counted against GitHub's limit
    "github": Service("GitHub", "Downloads of ffmpeg, fpcalc and Deno (Settings), and whether there is a newer version", "https://api.github.com/rate_limit"),
    "archive": Service("Wayback Machine", "What a video was that LibSync never saw before it was gone",
                       "https://archive.org/wayback/available?url=youtube.com"),
    "vocadb": Service("VocaDB", "Producers of songs credited only to a voice synth (Vocaloid)",
                      "https://vocadb.net/api/songs?query=test&maxResults=1"),
}


class ProviderDown(RuntimeError):
    pass


class LimitReached(ProviderDown):
    """Daily budget used up: skip this provider until tomorrow."""


class HourUsedUp(LimitReached):
    """The hourly limit is used up, and whoever asks can't wait for it (a page)."""


class SongSearchOff(ProviderDown):
    """AnisongDB refuses searches by song, artist or composer while Anime Music Quiz plays ranked; searches by anime work."""


class Waiting(ProviderDown):
    """No answer: the request is on the service's waiting list (services/collector.py). Its text says why."""


@dataclass(frozen=True)
class Request:
    """A question to a database that can be asked again later."""
    key: tuple  # of its answer (metadata/answers.py)
    url: str
    provider: str
    min_interval: float
    data: bytes | None
    accept: str
    content_type: str

    @property
    def song_search(self) -> bool:
        return _is_song_search(self.provider, self.data)


collecting = threading.local()  # .ask: Request -> bytes, in a search that puts unanswered requests on a list (services/collector.py)

_lock = threading.RLock()
_last_call: dict[str, float] = {}
_recent: dict[str, deque] = {}       # timestamps of calls in the last minute
_down_until: dict[str, float] = {}
_song_search_off_until = 0.0           # (time.time()) AnisongDB refused a search by song: none is sent before that
_usage: dict = {}                    # {"date": "2026-11-29", "calls": {provider: n}, "total": {provider: n},
                                     #  "units": {provider: {"date": Google's day, "spent": n}},  (Limit.units)
                                     #  "hour": {provider: [time.time() of the last hour's calls]}}  (Limit.per_hour)
_hour_waits: dict[int, str] = {}     # job id -> what the jobs panel says while it waits for an hourly limit
_usage_path = None
_unsaved = 0


_counting = threading.local()  # .calls: a Counter while counting() runs in this thread


@contextmanager
def counting() -> Iterator[Counter]:
    """The calls this thread makes meanwhile, per provider; "<provider> kept": answered from the cache, not asked
    (the log line per song: app.for_song). Nested: the outer count gets them too."""
    outer = getattr(_counting, "calls", None)
    calls: Counter = Counter()
    _counting.calls = calls
    try:
        yield calls
    finally:
        _counting.calls = outer
        if outer is not None:
            outer.update(calls)


@dataclass
class Asked:
    """One service in one step of a search: how it went the last time it was asked there."""
    error: str = ""              # why it didn't respond ("": it answered every time)
    at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class AskLog:
    """The services asked while `asking(log)` runs, per step (`step`), also where the caller swallowed the error."""
    asked: dict[tuple[str, str], Asked] = field(default_factory=dict)  # (step, service), in the order asked
    open: list[str] = field(default_factory=list)  # steps without a conclusive result (matching.check_track says which)

    def note(self, service: str, error: str = "", step: str | None = None) -> None:
        entry = self.asked.setdefault((_step() if step is None else step, service), Asked())
        entry.error = entry.error or error  # (the first one says why; the next ones only that it is paused)
        entry.at = datetime.now(UTC)

    def silent(self, *steps: str) -> list[str]:
        """The services that didn't respond in one of these steps."""
        return list(dict.fromkeys(service for (step, service), a in self.asked.items() if step in steps and a.error))


_asking = threading.local()  # .log: an AskLog while asking() runs in this thread; .step: the name of the step


@contextmanager
def asking(log: AskLog) -> Iterator[None]:
    """Nested: the outer log gets everything too (a job watches its songs: services/outages.py)."""
    outer = getattr(_asking, "log", None)
    _asking.log = log
    try:
        yield
    finally:
        _asking.log = outer
        if outer is not None and outer is not log:
            for (step_name, service), a in log.asked.items():
                outer.note(service, a.error, step_name)


@contextmanager
def step(name: str) -> Iterator[None]:
    """What is asked meanwhile belongs to this step of the search (also a decorator). The innermost one counts."""
    outer = _step()
    _asking.step = name
    try:
        yield
    finally:
        _asking.step = outer


def _step() -> str:
    return getattr(_asking, "step", "")


def note_answer(provider: str) -> None:
    """For asking(): `provider` answered. get_bytes does it itself; to call where an answer is kept elsewhere
    (cached, replay.remember) or doesn't come from get_bytes (yt-dlp)."""
    log = getattr(_asking, "log", None)
    if log is not None:
        log.note(provider)


def note_outage(provider: str, e: Exception) -> None:
    """For asking(): `e` came from `provider`; an error that is an answer counts as one."""
    log = getattr(_asking, "log", None)
    if log is not None:
        log.note(provider, error_words(provider, e) if is_outage(e) else "")


def note_result(provider: str, error: str = "") -> None:
    """How a call went that didn't come from get_bytes (yt-dlp), for asking() and the service's last known state.
    error: why it gave no answer ("": it did)."""
    note_status(provider, not error, error)
    log = getattr(_asking, "log", None)
    if log is not None:
        log.note(provider, error)


def unusable(e: Exception) -> bool:
    """No usable answer to a search: "no such entry" and "bad request" are answers, everything else isn't (also iTunes'
    403 when it is asked too often, or an answer that can't be read)."""
    return not (isinstance(e, urllib.error.HTTPError) and e.code in (400, 404))


def note_unusable(provider: str, e: Exception) -> None:
    """For asking(), where a search was given up because of `e`: more than note_outage, which get_bytes did already."""
    log = getattr(_asking, "log", None)
    if log is not None and unusable(e):
        log.note(provider, error_words(provider, e))


def cached(provider: str, maxsize: int) -> Callable:
    """lru_cache for a function that asks `provider`: an answer it still has counts as one for asking()."""
    def decorate(fn: Callable) -> Callable:
        kept = lru_cache(maxsize)(fn)

        @wraps(fn)
        def ask(*args, **kwargs):
            value = kept(*args, **kwargs)
            note_answer(provider)
            return value
        ask.cache_clear = kept.cache_clear
        return ask
    return decorate


def _calls_now(provider: str) -> None:
    calls = getattr(_counting, "calls", None)
    if calls is not None:
        calls[provider] += 1


def calls_text(calls: Counter) -> str:
    """'itunes 4, deezer 3, musicbrainz 2 (answered from the cache: 5)', most first."""
    asked = sorted(((n, p) for p, n in calls.items() if not p.endswith(" kept")), reverse=True)
    kept = sum(n for p, n in calls.items() if p.endswith(" kept"))
    text = ", ".join(f"{p} {n}" for n, p in asked) or "no calls"
    return text + (f" (answered from the cache: {kept})" if kept else "")


def _limit(provider: str) -> Limit:
    return LIMITS.get(provider, DEFAULT_LIMIT)


def _pacific(now: datetime) -> datetime:
    """`now` (UTC) as the clock in California shows it: Google's quota day begins at midnight there. By the rule of the
    US (summer time from the second Sunday of March to the first of November, 2:00), as Windows has no time zone data
    for Python."""
    def sunday(month: int, nth: int, hour: int) -> datetime:
        first = datetime(now.year, month, 1, hour, tzinfo=UTC)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))
    summer = sunday(3, 2, 10) <= now < sunday(11, 1, 9)
    return (now - timedelta(hours=7 if summer else 8)).replace(tzinfo=None)


def _now() -> datetime:
    return datetime.now(UTC)


def resets_at(provider: str) -> datetime:
    """When the day's budget starts again, in local time: at local midnight, or at midnight in California (Limit.units)."""
    if not _limit(provider).units:
        return datetime.combine(date.today() + timedelta(days=1), datetime.min.time())
    now = _now().replace(minute=0, second=0, microsecond=0)
    today = _pacific(now).date()
    while _pacific(now).date() == today:
        now += timedelta(hours=1)
    return now.astimezone().replace(tzinfo=None)


def _spent(provider: str) -> int:
    """How much of the day's budget is used: calls, or units. (_lock held, usage loaded.)"""
    if not _limit(provider).units:
        return _usage["calls"].get(provider, 0)
    kept = _usage["units"].get(provider) or {}
    return kept.get("spent", 0) if kept.get("date") == _pacific(_now()).date().isoformat() else 0


def _spend(provider: str, spent: int) -> None:
    _usage["units"][provider] = {"date": _pacific(_now()).date().isoformat(), "spent": spent}


def used_up(provider: str) -> None:
    """The service itself says that the day's units are used up (also by another computer with the same Google app)."""
    with _lock:
        _load_usage()
        _spend(provider, _limit(provider).per_day or 0)


def left_today(provider: str) -> int | None:
    """What is left of the day's budget (calls or units); None: it has none."""
    lim = _limit(provider)
    with _lock:
        _load_usage()
        return None if lim.per_day is None else max(0, lim.per_day - _spent(provider))


def _near(lim: Limit, spent: int) -> bool:
    return lim.per_day is not None and spent >= NEAR_LIMIT * lim.per_day


def near_limit() -> list[dict]:
    """The services whose day's budget is nearly or all used (the mark at "Services" in the navigation bar)."""
    with _lock:
        _load_usage()
        return [{"name": service.name, "today": _spent(key), "per_day": _limit(key).per_day,
                 "unit": "units" if _limit(key).units else "calls"}
                for key, service in SERVICES.items() if _near(_limit(key), _spent(key))]


def _usage_file():
    from music_organizer.config import local_dir  # noqa: PLC0415
    return local_dir() / "api_usage.json"  # per computer: the limits count per computer / IP


def _load_usage() -> None:
    global _usage, _usage_path
    path = _usage_file()
    if _usage_path != path or not _usage:
        _usage_path = path
        try:
            _usage = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - missing or broken file: start fresh
            _usage = {}
    _usage.setdefault("calls", {})
    _usage.setdefault("total", {})
    _usage.setdefault("units", {})
    _usage.setdefault("hour", {})
    # a new day: today's counts start again (also while the app keeps running over midnight)
    if _usage.get("date") != date.today().isoformat():
        _usage["date"] = date.today().isoformat()
        _usage["calls"] = {}


def save_usage() -> None:
    global _unsaved
    with _lock:
        if not _usage_path:
            return
        try:
            _usage_path.parent.mkdir(parents=True, exist_ok=True)
            _usage_path.write_text(json.dumps(_usage, indent=1), encoding="utf-8")
            _unsaved = 0
        except OSError:
            pass


def _last_hour(provider: str) -> list[float]:
    """The times of the last hour's calls, in order (the newest may lie a moment ahead: reserved slots). (_lock held, usage
    loaded.) Times far ahead (the clock was set back) don't count."""
    now = time.time()
    calls = _usage["hour"][provider] = [t for t in _usage["hour"].get(provider, ()) if now - 3600 < t < now + 300]
    return calls


def _hour_goes_on(provider: str, reserve: int = 0) -> float:
    """time.time() from which the hourly limit, less `reserve` calls, allows another call; 0: now. (_lock held, usage
    loaded.)"""
    lim = _limit(provider)
    if lim.per_hour is None:
        return 0.0
    calls, most = _last_hour(provider), lim.per_hour - reserve
    return calls[len(calls) - most] + 3600 if len(calls) >= most else 0.0


def _hour_words(provider: str, at: float) -> str:
    service = SERVICES.get(provider)
    return f"{service.name if service else provider}'s hourly limit: goes on at {_clock(at + 59)}"  # (never too early)


def hour_wait(job_id: int) -> str:
    """For the jobs panel: what the job waits for, if it is an hourly limit; else ""."""
    return _hour_waits.get(job_id, "")


def waiting_for_the_hour() -> list[int]:
    """The jobs that wait for an hourly limit."""
    return list(_hour_waits)


def _wait_for_the_hour(provider: str, at: float) -> None:
    """The job waits (HourUsedUp: this isn't a job, or it would keep the database locked meanwhile). No slot is reserved:
    the quick lane's calls go on, and the caller asks again afterwards."""
    job_id, words = jobs.current_id(), _hour_words(provider, at)
    if job_id is None or replay.writing():
        raise HourUsedUp(words)
    if job_id not in _hour_waits:
        log.info("Job '%s' waits. %s", jobs.label_of(job_id), words)
    _hour_waits[job_id] = words
    jobs.will_wait()
    with time_left.paused(job_id):
        while (left := at - time.time()) > 0:
            jobs.sleep(min(left, 30))  # (in pieces: the computer may sleep meanwhile)


def acquire(provider: str, min_interval: float = 0.0, cost: int = 1) -> None:
    """Wait until a call to `provider` is allowed and count it. Raises LimitReached if today's budget is used (or too
    little of it is left). cost: its units, where the budget is counted in them (Limit.units).
    An hourly limit that is used up is waited for first, by jobs only (_wait_for_the_hour).
    The next free slot is reserved under the lock and waited for outside it: a wait for one provider never holds
    up a call to another (or another thread's later slot of the same one). Never with the database write lock
    held (services/replay.py)."""
    replay.guard(provider)
    hourly = _limit(provider).per_hour is not None and cost > 0  # (the small question of check() reads no video)
    reserve = HOUR_RESERVE if jobs.in_bulk_lane() else 0
    try:
        while True:
            with _lock:
                _load_usage()
                goes_on = _hour_goes_on(provider, reserve) if hourly and not budget_used(provider) else 0.0
                if not goes_on:
                    at = _reserve(provider, min_interval, cost, hourly)
                    break
            _wait_for_the_hour(provider, goes_on)
    finally:
        if hourly:
            _hour_waits.pop(jobs.current_id(), None)
    jobs.sleep(at - time.monotonic())  # ends at once when the job is stopped or the app closes


def _reserve(provider: str, min_interval: float, cost: int, hourly: bool) -> float:
    """Take the next free slot and count the call: when it is (time.monotonic())."""
    global _unsaved
    lim = _limit(provider)
    gap = max(min_interval, lim.min_interval)
    with _lock:
        spent, cost = _spent(provider), cost if lim.units else 1
        if lim.per_day is not None and spent + cost > lim.per_day:
            raise LimitReached(f"{provider}: daily budget of {lim.per_day} {'units' if lim.units else 'calls'} used")
        recent = _recent.setdefault(provider, deque())  # the slots taken, in order (some may lie ahead)
        now = time.monotonic()
        while recent and now - recent[0] > 60:
            recent.popleft()
        at = max(now, _last_call.get(provider, -1e9) + gap)
        if lim.per_minute is not None and len(recent) >= lim.per_minute:
            at = max(at, recent[-lim.per_minute] + 60)  # at most per_minute slots in any 60 s
        _last_call[provider] = at
        recent.append(at)
        if hourly:
            _last_hour(provider).append(round(time.time() + at - now, 1))
        _usage["calls"][provider] = _usage["calls"].get(provider, 0) + 1
        _usage["total"][provider] = _usage["total"].get(provider, 0) + 1
        if lim.units:
            _spend(provider, spent + cost)
        _calls_now(provider)
        _unsaved += 1
        if _unsaved >= 10:
            save_usage()
    return at


def note_status(provider: str, ok: bool, note: str = "", quiet: bool = False) -> None:
    """Remember what the provider did last: answered (ok) or failed (note says how). quiet: not in the log."""
    with _lock:
        _load_usage()
        _usage.setdefault("status", {})[provider] = {"ok": ok, "at": time.time(), "note": note}
    if not ok and not quiet:
        service = SERVICES.get(provider)
        log.info("%s did not respond: %s", service.name if service else provider, note or "no answer")


SONG_SEARCH = "anisongdb songs"  # AnisongDB's search by song, artist or composer, where it counts as a service of its own
SONG_SEARCH_OFF = "song search is off while Anime Music Quiz plays ranked"
RANKED_STATUS = "https://anisongdb.com/api/ranked_time_status"  # {"active", "region", "remaining_minutes", "remaining_seconds", ...}
# Once a day in each region, at its local time (from AnisongDB's source code)
RANKED_ZONES = ("Europe/Copenhagen", "America/Chicago", "Asia/Tokyo")
RANKED_TIMES = (day_time(20, 30), day_time(21, 23))
RANKED_AT_MOST = 2 * 3600  # seconds: a longer time left is no answer to trust
RANKED_MARGIN = 60
# Why a service refuses (429, 503), in words: the outage window's title looks for them (problem)
OVERLOADED = "overloaded"
BUSY = "busy or in maintenance"
TOO_MANY = "too many requests"
EXPLAINS = ("anisongdb", "musicbrainz")  # their refusal says why in its body (others' bodies are left to their callers)


def _refusal(e: urllib.error.HTTPError, provider: str) -> str:
    """Why it answered 429 or 503. A body can be read only once: the words are kept on the error."""
    if not hasattr(e, "refusal"):
        said = ""
        if provider in EXPLAINS:
            try:
                said = e.read(2000).decode("utf-8", "replace").lower()
            except Exception:  # noqa: BLE001 - no body, or the connection is gone
                said = ""
        e.refusal = (SONG_SEARCH_OFF if "ranked time" in said else TOO_MANY if e.code == 429
                     else OVERLOADED if "busy" in said else BUSY)
    return e.refusal


def problem(name: str, why: str) -> str:
    """'MusicBrainz is overloaded', from why it gave no usable answer (error_words, last_error)."""
    if TOO_MANY in why:
        return f"{name} got too many requests"
    return next((f"{name} is {words}" for words in (OVERLOADED, BUSY) if words in why), f"{name} does not respond")


def _is_song_search(provider: str, data: bytes | None) -> bool:
    return provider == "anisongdb" and b'"anime_search_filter"' not in (data or b"")


def song_search_off() -> bool:
    """AnisongDB refused a search by song, and ranked isn't over yet: none is sent (SongSearchOff)."""
    return _song_search_off_until > time.time()


def song_search_until() -> float:
    """(time.time()) Until when it is off."""
    return _song_search_off_until


def _song_search_refused() -> None:
    global _song_search_off_until
    _song_search_off_until = _ranked_end()
    log.info("AnisongDB: %s, until %s", SONG_SEARCH_OFF, _clock(_song_search_off_until))


def _clock(at: float) -> str:
    return f"{datetime.fromtimestamp(at):%H:%M}"


def _ranked_end() -> float:
    """(time.time()) When AnisongDB takes searches by song again: it says so itself, else by the schedule, else try
    again after DOWN_PAUSE."""
    now = time.time()
    try:
        acquire("anisongdb")
        status = json.loads(_open(urllib.request.Request(RANKED_STATUS, headers={"User-Agent": UA, "Accept": "application/json"}),
                                  TIMEOUT, "anisongdb"))
        minutes, seconds = int(status.get("remaining_minutes") or 0), int(status.get("remaining_seconds") or 0)
        # (not documented: seconds are all that is left, or what is left beside the minutes)
        left = seconds if seconds >= 60 else minutes * 60 + seconds
        if status.get("active") and 0 < left <= RANKED_AT_MOST:
            return now + left + RANKED_MARGIN
    except Exception:  # noqa: BLE001 - no answer, or one that can't be read
        log.info("AnisongDB didn't say when ranked ends", exc_info=True)
    end = ranked_schedule(datetime.now(UTC))
    return end.timestamp() + RANKED_MARGIN if end else now + DOWN_PAUSE


def ranked_schedule(now: datetime) -> datetime | None:
    """The end of the ranked games played at `now` (with a time zone); None: none are."""
    for zone in RANKED_ZONES:
        try:
            there = now.astimezone(ZoneInfo(zone))
        except ZoneInfoNotFoundError:  # (Windows: the package tzdata is missing)
            return None
        begin, end = (datetime.combine(there.date(), t, there.tzinfo) for t in RANKED_TIMES)
        if begin <= there < end:
            return end
    return None


def _failure(e: Exception, provider: str = "") -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"{_refusal(e, provider)} (HTTP {e.code})" if e.code in (429, 503) else f"HTTP {e.code}"
    if _timed_out(e):
        return "no answer (timeout)"
    return "no connection" if isinstance(e, urllib.error.URLError | OSError) else type(e).__name__


def _timed_out(e: Exception) -> bool:
    return isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError) \
        or "timed out" in str(e).lower()


def _answered(e: Exception) -> bool:
    """An error answer that still shows the service is there (404 'no such entry', 400 'bad request')."""
    return isinstance(e, urllib.error.HTTPError) and e.code < 500 and e.code != 429


def _lost(e: Exception) -> bool:
    """No answer at all: a timeout, no or a lost connection."""
    return not isinstance(e, urllib.error.HTTPError) and isinstance(
        e, urllib.error.URLError | TimeoutError | ConnectionError | http.client.HTTPException)


def _short_failure(e: Exception) -> bool:
    """Often over a second later: no answer, or a gateway that got none (502, 504)."""
    return _lost(e) or isinstance(e, urllib.error.HTTPError) and e.code in (502, 504)


def is_outage(e: Exception) -> bool:
    """The service couldn't be asked (down, paused, budget used up), as opposed to an answer we don't like."""
    if isinstance(e.__cause__, urllib.error.HTTPError):
        e = e.__cause__  # (AcoustID's own words for it)
    return isinstance(e, ProviderDown) or _lost(e) or isinstance(e, urllib.error.HTTPError) and not _answered(e)


def error_words(provider: str, e: Exception) -> str:
    """Why a service gave no usable answer, in a few words (the search logs of the song page)."""
    if isinstance(e, HourUsedUp):
        return str(e)
    if isinstance(e, LimitReached):
        return "today's budget is used up"
    if isinstance(e, SongSearchOff):
        return SONG_SEARCH_OFF
    if isinstance(e, Waiting):
        return str(e)
    if isinstance(e, ProviderDown):
        with _lock:
            note = ((_usage.get("status") or {}).get(provider) or {}).get("note", "")
        return "paused for a few minutes after an error" + (f": {note}" if note else "")
    return _failure(e, provider) if _lost(e) or isinstance(e, urllib.error.HTTPError) else "an answer LibSync can't read"


def _open(request: urllib.request.Request, timeout: float, provider: str = "") -> bytes:
    with urllib.request.urlopen(request, timeout=timeout, context=_tls_context(provider)) as resp:
        return resp.read()


def check(provider: str) -> bool | None:
    """Ask the provider one small question, whatever its pause. An answer ends the pause, a failure starts one.
    None if today's budget is used up (nothing is asked). "Too many requests" / "busy" (429, 503) is asked again
    twice after a short wait, as a normal call would: MusicBrainz answers 503 now and then while it works fine."""
    service = SERVICES[provider]
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if service.data is not None:
        headers["Content-Type"] = service.content_type
    for attempt in range(3):
        try:
            acquire(provider, cost=0)  # (YouTube's: without a sign-in, so not from your quota)
        except LimitReached:
            return None
        try:
            _open(urllib.request.Request(service.probe, data=service.data, headers=headers),
                  min(TIMEOUTS.get(provider, TIMEOUT), CHECK_TIMEOUT), provider)
        except Exception as e:  # noqa: BLE001
            if _answered(e):
                break
            if isinstance(e, urllib.error.HTTPError) and e.code in (429, 503) and attempt < 2:
                jobs.sleep(min(3.0, retry_after(e, 1.5 * (attempt + 1))))
                continue
            _down_until[provider] = time.monotonic() + DOWN_PAUSE
            note_status(provider, False, _failure(e, provider))
            return False
        break
    _down_until.pop(provider, None)
    note_status(provider, True)
    return True


def check_all() -> None:
    with ThreadPoolExecutor(max_workers=len(SERVICES)) as pool:
        list(pool.map(check, SERVICES))
    save_usage()


def status_report() -> list[dict]:
    """For the Services page: every service with today's calls against its budget, the other limits (per minute,
    all time, what the limit is based on) and its last known state:
    'up' | 'down' | 'flaky' (asked again in the background, services/collector.py) | 'paused' (failed, skipped for a few minutes) | 'budget' (today's calls used up) | 'unknown'."""
    from music_organizer.services import collector  # noqa: PLC0415 - (it imports http)
    with _lock:
        _load_usage()
        now, out = time.monotonic(), []
        for key in [*SERVICES, *sorted(set(LIMITS) - set(SERVICES))]:
            lim, service = _limit(key), SERVICES.get(key)
            last = (_usage.get("status") or {}).get(key)
            today = _spent(key)
            paused = _down_until.get(key, 0) > now
            if lim.per_day is not None and today >= lim.per_day:
                state = "budget"
            elif last is None:
                state = "unknown"
            elif last["ok"]:
                state = "up"
            else:
                state = "paused" if paused else "down"
            at = datetime.fromtimestamp(last["at"]) if last else None
            when = at.strftime("%d %b %Y, %H:%M") if at else ""
            note = (last or {}).get("note", "")
            if state in ("down", "paused") and (n := collector.flaky(key)):
                state, note = "flaky", f"{n} request{'' if n == 1 else 's'} waiting: {note}"
            if key == "anisongdb" and state == "up" and song_search_off():
                note = f"song search is off until {_clock(_song_search_off_until)}"
            elif state in ("up", "unknown") and (goes_on := _hour_goes_on(key, HOUR_RESERVE)):
                note = f"hourly limit until {_clock(goes_on + 59)}"
            out.append({"provider": key, "name": service.name if service else key,
                        "used_for": service.used_for if service else "", "today": today, "per_day": lim.per_day,
                        "unit": "units" if lim.units else "calls", "near": _near(lim, today), "resets": resets_at(key),
                        "state": state,
                        "note": note, "when": when,
                        "per_hour": lim.per_hour, "last_hour": len(_last_hour(key)) if lim.per_hour else 0,
                        "resumes_in": max(0, round((_down_until.get(key, 0) - now) / 60)) if paused else 0,
                        "per_minute": lim.per_minute, "total": _usage["total"].get(key, 0), "source": lim.source,
                        "last_minute": sum(1 for t in _recent.get(key, ()) if now - t <= 60)})
        return out


def is_down(provider: str) -> bool:
    """Is the provider paused after a failure, or today's budget used up?"""
    return budget_used(provider) or _down_until.get(provider, 0) > time.monotonic()


def budget_used(provider: str) -> bool:
    """Today's budget is used up: nothing is asked before it starts again (resets_at)."""
    lim = _limit(provider)
    with _lock:
        _load_usage()
        return lim.per_day is not None and _spent(provider) >= lim.per_day


def last_error(provider: str) -> str:
    """Why the service didn't respond the last time it was asked ("": it did, or it was never asked)."""
    if budget_used(provider):
        return "today's budget is used up"
    with _lock:
        last = (_usage.get("status") or {}).get(provider) or {"ok": True}
    return "" if last["ok"] else last.get("note") or "no answer"


def no_connection(why: str) -> bool:
    """Words of error_words / last_error that an internet connection that is gone would explain too (not: HTTP 500,
    the budget, too many requests)."""
    return why.endswith(("no connection", "(timeout)", "no answer"))


def answered_lately(seconds: float) -> bool:
    """The last thing any service did, less than that ago, was to answer (also with an error)."""
    with _lock:
        _load_usage()
        last = max((_usage.get("status") or {}).values(), key=lambda s: s["at"], default=None)
    return last is not None and 0 <= time.time() - last["at"] < seconds and (last["ok"] or "HTTP " in last["note"])


def back_online() -> None:
    """The internet connection was gone and is back (services/connection.py): the services that didn't respond meanwhile
    weren't at fault. None stays paused, and none counts as recently_silent."""
    with _lock:
        _load_usage()
        for provider, s in (_usage.get("status") or {}).items():
            if not s["ok"] and no_connection(s["note"]):
                _down_until.pop(provider, None)
                s["connection"] = True


def recently_silent() -> dict[str, float]:
    """{service: seconds since} for those that didn't respond the last time they were asked, if that was less than
    SILENT_FOR ago (not when the internet connection was gone then)."""
    with _lock:
        _load_usage()
        now = time.time()
        return {p: now - s["at"] for p, s in (_usage.get("status") or {}).items()
                if not s["ok"] and now - s["at"] < SILENT_FOR and not s.get("connection")}


def lift_pauses() -> None:
    """You want to ask again now: no service is skipped because of a failure a moment ago. (AnisongDB's song search
    stays off: when it is back is known.)"""
    _down_until.clear()


def get_json(url: str, provider: str, min_interval: float = 0.0, data: bytes | None = None) -> dict:
    return json.loads(get_bytes(url, provider, min_interval, data, "application/json").decode("utf-8"))


def get_bytes(url: str, provider: str, min_interval: float = 0.0, data: bytes | None = None,
              accept: str = "*/*", breaker: bool = True, content_type: str = "application/json",
              headers: dict[str, str] | None = None, method: str | None = None, cost: int = 1) -> bytes:
    """cost: its units (acquire). headers: more request headers (the YouTube Data API's Authorization). method: "DELETE"; None: GET, or POST
    with data. In a replay unit the answer is kept for the song (services/replay.py); the databases' answers are
    also kept for weeks (metadata/answers.py)."""
    key = ("http", provider, url, data, accept, method, content_type)

    def ask() -> bytes:
        if method is None:
            body = answers.kept(provider, url, data, key)
            if body is not None:
                _calls_now(provider + " kept")
                return body
        collect = getattr(collecting, "ask", None)
        if collect is not None and method is None and provider in answers.AGES:
            replay.guard(provider)
            body = collect(Request(key, url, provider, min_interval, data, accept, content_type))
        else:
            body = _get_bytes(url, provider, min_interval, data, accept, breaker, content_type, headers, method, cost)
        if method is None:
            answers.keep(provider, key, body)
        return body
    try:
        body = replay.online(key, ask)
    except Exception as e:
        note_outage(provider, e)
        raise
    note_answer(provider)
    return body


def _get_bytes(url: str, provider: str, min_interval: float, data: bytes | None, accept: str, breaker: bool,
               content_type: str, headers: dict[str, str] | None, method: str | None, cost: int) -> bytes:
    replay.guard(provider)
    if _down_until.get(provider, 0) > time.monotonic():
        raise ProviderDown(provider)
    if _is_song_search(provider, data) and song_search_off():
        raise SongSearchOff(provider)
    try:
        body = _fetch(url, provider, min_interval, data, accept, content_type, headers, method, cost)
    except LimitReached:
        raise
    except SongSearchOff:  # the service itself works
        note_status(provider, True)
        raise
    except urllib.error.HTTPError as e:
        # 404 / 400 are answers ("no such entry"), not an outage: the provider stays usable
        if _answered(e):
            note_status(provider, True)
        else:
            note_status(provider, False, _failure(e, provider))
            if breaker:
                _down_until[provider] = time.monotonic() + DOWN_PAUSE
        raise
    except Exception as e:
        note_status(provider, False, _failure(e, provider))
        if breaker:
            _down_until[provider] = time.monotonic() + DOWN_PAUSE
        raise
    note_status(provider, True)
    return body


def try_once(request: Request, timeout: float) -> bytes:
    """Ask once, whatever the service's pause: no second try, and a failure starts no pause."""
    return _fetch(request.url, request.provider, request.min_interval, request.data, request.accept, request.content_type,
                  once=timeout)


def _fetch(url: str, provider: str, min_interval: float, data: bytes | None, accept: str,
           content_type: str = "application/json", more: dict[str, str] | None = None,
           method: str | None = None, cost: int = 1, once: float = 0.0) -> bytes:
    """once: one try that waits that many seconds."""
    headers = {"User-Agent": UA, "Accept": accept, **(more or {})}
    if data is not None:
        headers["Content-Type"] = content_type
    # only what surely changes nothing is sent again when its answer got lost: the databases (their POSTs are searches)
    # and images, not your YouTube account
    repeats = REPEAT_AFTER if method is None and (provider in answers.AGES or provider == "images") else ()
    lost = 0
    for attempt in range(4 + len(REPEAT_AFTER)):
        acquire(provider, min_interval, cost)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers, method=method),
                                        timeout=once or TIMEOUTS.get(provider, TIMEOUT),
                                        context=_tls_context(provider)) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            # 429 = too many requests; MusicBrainz answers 503 when you go too fast. Wait as long as the service
            # asks (AniList: Retry-After ~60 s) instead of giving up on it for minutes.
            if e.code == 503 and _refusal(e, provider) == SONG_SEARCH_OFF:  # no use asking again now
                _song_search_refused()
                raise SongSearchOff(provider) from e
            if once:
                raise
            busy = attempt - lost
            if e.code in (429, 503) and busy < 3:
                jobs.sleep(retry_after(e, 1.5 * (busy + 1)))
                continue
            if not _short_failure(e) or lost >= len(repeats):
                raise
        except Exception as e:  # noqa: BLE001
            if once or not _short_failure(e) or lost >= len(repeats) or provider in ONE_PATIENT_TRY and _timed_out(e):
                raise
        jobs.sleep(repeats[lost])
        lost += 1
    raise RuntimeError("unreachable")


DOWNLOAD_TIMEOUT = 30   # seconds without a byte before a file download gives up
CHUNK = 1 << 20


def download(url: str, provider: str, dest, on_progress=None) -> int:
    """Save a (large) file to `dest` piece by piece; one call of `provider`. `on_progress(bytes so far, total or
    0)` after each piece. Stops at once when the job is stopped (JobCancelled; the part already written stays for
    the caller to remove). Doesn't pause the provider when it fails: you asked for it and may try again at once.
    Returns the number of bytes."""
    if _down_until.get(provider, 0) > time.monotonic():
        raise ProviderDown(provider)
    acquire(provider)
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/octet-stream"})
    done = 0
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as resp, open(dest, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            while chunk := resp.read(CHUNK):
                out.write(chunk)
                done += len(chunk)
                if on_progress:
                    on_progress(done, total)
                jobs.check_stop()
    except jobs.JobCancelled:
        raise
    except Exception as e:
        note_status(provider, _answered(e), "" if _answered(e) else _failure(e, provider))
        raise
    note_status(provider, True)
    return done


def retry_after(e: urllib.error.HTTPError, default: float) -> float:
    try:
        return min(65.0, max(default, float(e.headers.get("Retry-After") or 0)))
    except (TypeError, ValueError, AttributeError):
        return default


def reset() -> None:
    global _song_search_off_until
    with _lock:
        _song_search_off_until = 0.0
        _last_call.clear()
        _recent.clear()
        _down_until.clear()
