"""Polite JSON fetching for online databases: per-provider rate limit, retries, and a circuit breaker
(a provider that fails is skipped for a while instead of slowing down every song)."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

UA = "MusicOrganizer/0.1 ( https://github.com/dpister/music_organizer )"
TIMEOUT = 8
DOWN_PAUSE = 300
_last_call: dict[str, float] = {}
_down_until: dict[str, float] = {}


class ProviderDown(RuntimeError):
    pass


def get_json(url: str, provider: str, min_interval: float, data: bytes | None = None) -> dict:
    if _down_until.get(provider, 0) > time.monotonic():
        raise ProviderDown(provider)
    try:
        return _fetch(url, provider, min_interval, data)
    except Exception:
        _down_until[provider] = time.monotonic() + DOWN_PAUSE
        raise


def _fetch(url: str, provider: str, min_interval: float, data: bytes | None) -> dict:
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    for attempt in range(3):
        wait = _last_call.get(provider, 0) + min_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_call[provider] = time.monotonic()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers),
                                        timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            # 429 = too many requests; MusicBrainz answers 503 when you go too fast.
            if e.code in (429, 503) and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise RuntimeError("unreachable")


def reset() -> None:
    _last_call.clear()
    _down_until.clear()
