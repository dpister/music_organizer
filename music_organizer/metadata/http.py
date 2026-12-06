"""Every call to an online service goes through here.

- Each provider has published (or, where none is published, conservative) limits: minimum gap between calls,
  calls per minute, calls per day. `acquire()` waits for the per-second/per-minute limits and refuses
  (LimitReached) once the daily budget is used up - the caller then skips that provider.
- Usage is counted per provider and saved to data/api_usage.json (shown on the Settings page).
- Retries on 429/503 ("too many requests"), and a circuit breaker: a provider that fails is skipped for 5 minutes
  instead of slowing down every song.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import date

UA = "MusicOrganizer/0.1 ( https://github.com/dpister/music_organizer )"
TIMEOUT = 8
DOWN_PAUSE = 300


@dataclass(frozen=True)
class Limit:
    min_interval: float          # seconds between two calls
    per_minute: int | None       # rolling 60 s window
    per_day: int | None          # our own daily budget
    source: str                  # where the limit comes from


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
    "youtube": Limit(2.0, 25, 3000, "YouTube via yt-dlp: ours (polite, avoids blocks)"),
    "images": Limit(0.2, 200, 20000, "Cover images (CDNs, Cover Art Archive): ours"),
}
DEFAULT_LIMIT = Limit(1.0, 30, 1000, "ours")


class ProviderDown(RuntimeError):
    pass


class LimitReached(ProviderDown):
    """Daily budget used up: skip this provider until tomorrow."""


_lock = threading.RLock()
_last_call: dict[str, float] = {}
_recent: dict[str, deque] = {}       # timestamps of calls in the last minute
_down_until: dict[str, float] = {}
_usage: dict = {}                    # {"date": "2026-11-29", "calls": {provider: n}, "total": {provider: n}}
_usage_path = None
_unsaved = 0


def _limit(provider: str) -> Limit:
    return LIMITS.get(provider, DEFAULT_LIMIT)


def _usage_file():
    from music_organizer.config import get_data_dir  # noqa: PLC0415
    return get_data_dir() / "api_usage.json"


def _load_usage() -> None:
    global _usage, _usage_path
    path = _usage_file()
    if _usage_path == path and _usage:
        return
    _usage_path = path
    try:
        _usage = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - missing or broken file: start fresh
        _usage = {}
    _usage.setdefault("calls", {})
    _usage.setdefault("total", {})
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


def acquire(provider: str, min_interval: float = 0.0) -> None:
    """Wait until a call to `provider` is allowed and count it. Raises LimitReached if today's budget is used."""
    global _unsaved
    lim = _limit(provider)
    gap = max(min_interval, lim.min_interval)
    with _lock:
        _load_usage()
        if lim.per_day is not None and _usage["calls"].get(provider, 0) >= lim.per_day:
            raise LimitReached(f"{provider}: daily budget of {lim.per_day} calls used")
        recent = _recent.setdefault(provider, deque())
        while True:
            now = time.monotonic()
            while recent and now - recent[0] > 60:
                recent.popleft()
            waits = [_last_call.get(provider, 0) + gap - now]
            if lim.per_minute is not None and len(recent) >= lim.per_minute:
                waits.append(recent[0] + 60 - now)
            wait = max(waits)
            if wait <= 0:
                break
            time.sleep(wait)
        _last_call[provider] = now
        recent.append(now)
        _usage["calls"][provider] = _usage["calls"].get(provider, 0) + 1
        _usage["total"][provider] = _usage["total"].get(provider, 0) + 1
        _unsaved += 1
        if _unsaved >= 10:
            save_usage()


def usage_report() -> list[dict]:
    """For the Settings page: calls today / last minute vs. the limits."""
    with _lock:
        _load_usage()
        now = time.monotonic()
        out = []
        for name in sorted(set(LIMITS) | set(_usage["calls"])):
            lim = _limit(name)
            recent = [t for t in _recent.get(name, ()) if now - t <= 60]
            out.append({
                "provider": name, "today": _usage["calls"].get(name, 0), "per_day": lim.per_day,
                "last_minute": len(recent), "per_minute": lim.per_minute, "total": _usage["total"].get(name, 0),
                "source": lim.source, "paused": _down_until.get(name, 0) > now,
            })
        return out


def is_down(provider: str) -> bool:
    """Is the provider paused after a failure, or today's budget used up?"""
    lim = _limit(provider)
    with _lock:
        _load_usage()
        used = lim.per_day is not None and _usage["calls"].get(provider, 0) >= lim.per_day
    return used or _down_until.get(provider, 0) > time.monotonic()


def get_json(url: str, provider: str, min_interval: float = 0.0, data: bytes | None = None) -> dict:
    return json.loads(get_bytes(url, provider, min_interval, data, "application/json").decode("utf-8"))


def get_bytes(url: str, provider: str, min_interval: float = 0.0, data: bytes | None = None,
              accept: str = "*/*", breaker: bool = True, content_type: str = "application/json") -> bytes:
    if _down_until.get(provider, 0) > time.monotonic():
        raise ProviderDown(provider)
    try:
        return _fetch(url, provider, min_interval, data, accept, content_type)
    except LimitReached:
        raise
    except urllib.error.HTTPError as e:
        # 404 / 400 are answers ("no such entry"), not an outage: the provider stays usable
        if breaker and (e.code >= 500 or e.code == 429):
            _down_until[provider] = time.monotonic() + DOWN_PAUSE
        raise
    except Exception:
        if breaker:
            _down_until[provider] = time.monotonic() + DOWN_PAUSE
        raise


def _fetch(url: str, provider: str, min_interval: float, data: bytes | None, accept: str,
           content_type: str = "application/json") -> bytes:
    headers = {"User-Agent": UA, "Accept": accept}
    if data is not None:
        headers["Content-Type"] = content_type
    for attempt in range(4):
        acquire(provider, min_interval)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers),
                                        timeout=TIMEOUT) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            # 429 = too many requests; MusicBrainz answers 503 when you go too fast. Wait as long as the service
            # asks (AniList: Retry-After ~60 s) instead of giving up on it for minutes.
            if e.code in (429, 503) and attempt < 3:
                time.sleep(_retry_after(e, 1.5 * (attempt + 1)))
                continue
            raise
    raise RuntimeError("unreachable")


def _retry_after(e: urllib.error.HTTPError, default: float) -> float:
    try:
        return min(65.0, max(default, float(e.headers.get("Retry-After") or 0)))
    except (TypeError, ValueError, AttributeError):
        return default


def reset() -> None:
    with _lock:
        _last_call.clear()
        _recent.clear()
        _down_until.clear()
