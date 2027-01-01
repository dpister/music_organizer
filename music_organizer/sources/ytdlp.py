"""Shared yt-dlp helpers."""
from __future__ import annotations

import logging
import re
import shutil
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

from music_organizer.config import Config, local_dir
from music_organizer.services.tools import deno_path, ffmpeg_dir

log = logging.getLogger("libsync")

COOKIES_IN_USE = "cookies-in-use"
DEAD_TITLES = {"[deleted video]", "[private video]", "[unavailable video]"}


class _QuietLogger:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def cookies_copy(path: str) -> str:
    """yt-dlp writes the cookies back into the file it was given when it is done, and drops the ones YouTube
    expired: one failed sign-in would empty your file (and a synced copy on every computer). So it gets a copy in
    this computer's folder, made fresh from yours each time; yours is only read. "" if yours can't be read.
    Each call has its own (two lanes can ask at once); youtube_dl deletes it afterwards."""
    folder = local_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for left in folder.glob(f"{COOKIES_IN_USE}*.txt"):  # (LibSync ended during a call)
            if time.time() - left.stat().st_mtime > 86400:
                left.unlink(missing_ok=True)
    except OSError:
        pass
    target = folder / f"{COOKIES_IN_USE}-{uuid.uuid4().hex}.txt"
    try:
        shutil.copyfile(path, target)
    except OSError:
        target.unlink(missing_ok=True)
        return ""
    return str(target)


def base_opts(cfg: Config, cookies: bool = False, **extra: Any) -> dict[str, Any]:
    """yt-dlp's options. cookies: signed in with the YouTube cookies from Settings. Only for what needs it (an 18+
    video, a private playlist): fewer requests carry the account, and signed-in requests need Deno for YouTube's
    challenges (without it YouTube offers no audio at all)."""
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _QuietLogger(),
        "socket_timeout": 30,
        "retries": 3,
    }
    if cookies and cfg.cookies_file.strip():
        copy = cookies_copy(cfg.cookies_file.strip())
        if copy:
            opts["cookiefile"] = copy
    elif cookies and cfg.cookies_from_browser.strip():
        opts["cookiesfrombrowser"] = (cfg.cookies_from_browser.strip(),)
    deno = deno_path()
    if deno:  # YouTube's JavaScript challenges (with yt-dlp-ejs): on PATH or downloaded in Settings
        opts["js_runtimes"] = {"deno": {"path": deno}}
    ffmpeg = ffmpeg_dir(cfg)
    if ffmpeg:  # set in Settings, or the downloaded copy ("": on PATH, yt-dlp finds it itself)
        opts["ffmpeg_location"] = ffmpeg
    opts.update(extra)
    return opts


@contextmanager
def youtube_dl(cfg: Config, cookies: bool = False, **extra: Any) -> Iterator[Any]:
    """yt-dlp with `base_opts`; the copy of the cookies it used is deleted afterwards."""
    import yt_dlp  # noqa: PLC0415
    opts = base_opts(cfg, cookies=cookies, **extra)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            yield ydl
    finally:
        if cookies and opts.get("cookiefile"):
            with suppress(OSError):
                Path(opts["cookiefile"]).unlink(missing_ok=True)


_CONNECTION = ("timed out", "timeout", "connection", "unreachable", "getaddrinfo", "failed to resolve",
               "http error 403")  # (now and then a server refuses an address it was just given for)


SLOW = 200 * 1024  # bytes per second: a server slower than that for
SLOW_FOR = 4.0     # seconds is given up for the next one (most send several MB per second, a bad one 7-40 KB)


SLOW_KEPT = 3600   # so long the servers of that place come last for the next files
_slow_places: dict[str, float] = {}  # place -> (monotonic) when it was slow


def _place(address: str) -> str:
    """Servers with the same start of their name are in the same place: sn-ajhp55-53 and sn-ajhp55-5w ("" : not one of YouTube's)."""
    found = re.search(r"---(sn-\w{4})", urlsplit(address).hostname or "")
    return found[1] if found else ""


def _was_slow(address: str) -> bool:
    return time.monotonic() - _slow_places.get(_place(address), -SLOW_KEPT) < SLOW_KEPT


class _TooSlow(Exception):
    pass


class _Speed:
    """A progress hook that ends a slow download (_TooSlow)."""

    def __init__(self) -> None:
        self.on = True
        self._at = self._bytes = 0.0

    def start(self, on: bool) -> None:
        self.on, self._at = on, 0.0

    def __call__(self, d: dict[str, Any]) -> None:
        if not self.on or d.get("status") != "downloading":
            return
        now, got = time.monotonic(), d.get("downloaded_bytes") or 0
        if not self._at:
            self._at, self._bytes = now, got
        elif (took := now - self._at) >= SLOW_FOR:
            if got - self._bytes < SLOW * took:
                raise _TooSlow
            self._at, self._bytes = now, got


def other_servers(url: str) -> list[str]:
    """The same file on the other servers that YouTube's address of it names (mn: their names, fvip: the number of the
    machine), as YouTube's own player uses them when the first one fails."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host.endswith(".googlevideo.com") or "---" not in host:
        return []
    asked = parse_qs(parts.query)
    number = asked.get("fvip", ["1"])[0]
    return [urlunsplit(parts._replace(netloc=f"rr{number}---{name}.googlevideo.com"))
            for name in asked.get("mn", [""])[0].split(",") if re.fullmatch(r"[\w-]+", name) and number.isdigit()
            and name != host.split("---")[1].split(".")[0]]


def _get_file(ydl: Any, info: dict[str, Any], speed: _Speed) -> None:
    """The file of a video from the first of its servers that sends it at a usable speed; what is there already is kept. The last
    one may take its time (your own connection may be the slow one)."""
    import yt_dlp  # noqa: PLC0415
    own = info.get("url") or ""
    servers = sorted([own, *other_servers(own)], key=_was_slow)
    for n, address in enumerate(servers):
        last = n == len(servers) - 1
        speed.start(not last)
        try:
            return ydl.process_info({**info, "url": address} if address != own else info)
        except _TooSlow:
            why = "is slow"
        except yt_dlp.utils.DownloadError as e:
            if last or "403" in str(e) or not any(word in str(e).lower() for word in _CONNECTION):
                raise
            why = "doesn't respond"
        _slow_places[_place(address)] = time.monotonic()
        log.info("YouTube's server %s %s: %s is asked instead", urlsplit(address).hostname, why, urlsplit(servers[n + 1]).hostname)


def download(url: str, cfg: Config, cookies: bool = False, **extra: Any) -> dict[str, Any]:
    """Download with yt-dlp; returns the video's details. YouTube names the server that has the file, and which one
    depends on how it is asked: over IPv6 some connections are sent to servers that never answer (seen 2026-12-20:
    sn-2oh0j5-5w), and retrying asks the same server again; others send 7-40 KB per second (2027-01-01). So: over IPv4 first, from the
    other server YouTube names if the first is slow or silent (_get_file), then, if the connection fails or is refused, all over
    again without that choice."""
    import yt_dlp  # noqa: PLC0415

    from music_organizer.metadata import http  # noqa: PLC0415

    def fetch(**more: Any) -> dict[str, Any]:
        http.acquire("youtube")
        speed = _Speed()
        hooks = [*extra.get("progress_hooks", ()), speed]
        with youtube_dl(cfg, cookies=cookies, **(extra | more | {"progress_hooks": hooks})) as ydl:
            info = ydl.extract_info(url, download=False)
            _get_file(ydl, info, speed)
            return info
    with _asking_youtube():
        try:
            return fetch(source_address="0.0.0.0", socket_timeout=10, retries=1)
        except yt_dlp.utils.DownloadError as e:
            if not any(word in str(e).lower() for word in _CONNECTION):
                raise
            return fetch()


def ffmpeg_available(cfg: Config) -> bool:
    return ffmpeg_dir(cfg) is not None


# The states of a video (Source.video_state), as the State column names them. "" = available.
# gone / blocked / members: LibSync can't use the source (Source.alive is False): "Video gone".
# age: 18+, the video is there; it needs the cookies of an age-verified account (Settings).
VIDEO_STATES = {
    "gone": "Video gone",
    "blocked": "Blocked here",
    "members": "Members only",
    "age": "18+",
}
DEAD_STATES = ("gone", "blocked", "members")

# What yt-dlp's errors say, checked in this order. Anything else (a network error, an unknown text) is no answer
# about the video: nothing changes.
_ERROR_STATES: list[tuple[str, tuple[str, ...]]] = [
    # YouTube's answers when it is throttling or wants a sign-in from a bot: the video may be fine
    ("", ("try again later", "not a bot", "http error 429", "too many requests", "timed out", "timeout",
          "requested format is not available", "unable to download", "connection", "network")),
    ("age", ("confirm your age", "age-restricted", "age restricted", "inappropriate for some users")),
    ("members", ("members-only", "members only", "join this channel", "channel's members", "requires payment",
                 "youtube premium", "premium members")),
    ("blocked", ("in your country", "blocked it on copyright", "blocked it in your country", "geo restrict",
                 "not available in your location")),
    ("gone", ("private video", "video is private", "has been removed", "been terminated", "no longer available",
              "copyright claim", "violating youtube", "video unavailable", "does not exist", "deleted video")),
]


def no_answer(message: str) -> str:
    """Why YouTube didn't respond, in a few words; "" for an error that is an answer about the video (or an unknown
    one)."""
    low = message.lower()
    if "not a bot" in low:
        return "it takes LibSync for a bot"
    if any(k in low for k in ("try again later", "http error 429", "too many requests")):
        return "too many requests"
    return "no connection" if any(k in low for k in _ERROR_STATES[0][1] if k != "requested format is not available") else ""


@contextmanager
def _asking_youtube() -> Iterator[None]:
    """One question to YouTube through yt-dlp: whether it responded is noted (http.note_result)."""
    import yt_dlp  # noqa: PLC0415

    from music_organizer.metadata import http  # noqa: PLC0415
    try:
        yield
    except http.LimitReached as e:
        http.note_outage("youtube", e)
        raise
    except yt_dlp.utils.DownloadError as e:
        http.note_result("youtube", no_answer(str(e)))
        raise
    http.note_result("youtube")


# YouTube's whole answer for an id without a video: deleted long ago, or never one (both tried 2026-12-30). Only at the
# end: "... unavailable on this device" says something else.
_NO_SUCH_VIDEO = re.compile(r"\bthis video is unavailable\.?\s*$", re.IGNORECASE)


def classify_error(message: str) -> tuple[str, str]:
    """(video state, reason) of a yt-dlp error about one video. State "" with reason "": not an answer about the
    video (try again later); the source's state stays as it was."""
    low = message.lower()
    for state, keys in _ERROR_STATES:
        if any(k in low for k in keys):
            if not state:
                return "", ""
            # "ERROR: [youtube] <id>: Video unavailable. ..." -> YouTube's words only
            reason = re.sub(r"^\s*(?:ERROR:\s*)?(?:\[[\w:]+\]\s*)?(?:[\w-]{6,}:\s+)?", "", message)
            # yt-dlp adds how to pass cookies: not part of YouTube's answer
            reason = reason.split(" Use --cookies")[0].split(" Use --cookies-from-browser")[0].strip()
            return state, reason[:300]
    return ("gone", "This video is unavailable") if _NO_SUCH_VIDEO.search(message) else ("", "")


def entry_is_dead(entry: dict[str, Any]) -> tuple[bool, str]:
    title = (entry.get("title") or "").strip().lower()
    if title in DEAD_TITLES:
        return True, title.strip("[]")
    if not title:  # e.g. the uploader's account was terminated: YouTube lists the video with no information
        return True, "unavailable (no information from YouTube)"
    availability = entry.get("availability")
    if availability in ("private", "needs_auth", "subscriber_only", "premium_only"):
        return True, availability
    return False, ""


def entry_state(entry: dict[str, Any]) -> str:
    """The video state of a playlist entry (flat listing: it shows deleted, private and members-only videos, never
    blocks or age limits)."""
    dead, _reason = entry_is_dead(entry)
    if not dead:
        return ""
    return "members" if entry.get("availability") in ("subscriber_only", "premium_only") else "gone"


def info_state(info: dict[str, Any]) -> str:
    """The video state of a video whose details yt-dlp could read: "" or age (18+)."""
    return "age" if (info.get("age_limit") or 0) >= 18 else ""


def set_video_state(src: Any, state: str, reason: str = "") -> None:
    """Store what YouTube said about a source (Source). gone / blocked / members: LibSync can't use it."""
    from music_organizer.db.models import utcnow  # noqa: PLC0415
    src.video_state = state
    src.alive = state not in DEAD_STATES
    src.unavailable_reason = reason if state else ""
    src.last_checked = utcnow()


def has_cookies(cfg: Config) -> bool:
    return bool(cfg.cookies_file.strip() or cfg.cookies_from_browser.strip())


def best_audio(info: dict[str, Any]) -> tuple[float | None, str]:
    """Best audio-only bitrate/codec YouTube offers for this video."""
    best: tuple[float | None, str] = (None, "")
    for fmt in info.get("formats") or []:
        if fmt.get("vcodec") != "none" or fmt.get("acodec") in (None, "none"):
            continue  # audio-only streams only
        abr = fmt.get("abr") or fmt.get("tbr")
        if abr and (best[0] is None or abr > best[0]):
            best = (float(abr), (fmt.get("acodec") or "").split(".")[0])
    return best


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def fetch_video_info(url: str, cfg: Config) -> dict:
    """Full metadata of one video (description etc.), counted against the YouTube budget."""
    from music_organizer.metadata import http  # noqa: PLC0415
    http.acquire("youtube")
    with youtube_dl(cfg, skip_download=True, noplaylist=True) as ydl:
        return ydl.extract_info(url, download=False) or {}


class _CollectingLogger(_QuietLogger):
    """Keeps yt-dlp's warnings and errors: with ignore_no_formats_error, why a video can't be played is only a
    warning."""
    def __init__(self):
        self.messages: list[str] = []

    def warning(self, msg):
        self.messages.append(str(msg))

    def error(self, msg):
        self.messages.append(str(msg))


def read_video(url: str, cfg: Config) -> tuple[dict[str, Any] | None, str, str]:
    """Ask YouTube about one video without downloading it: (info or None, video state, reason).
    info is None when the video can't be played (state says why) or YouTube gave no answer about the video (state "").
    An 18+ video is asked again with the cookies from Settings, if there are any: then it is fine ("") when the account
    may see it."""
    info, state, reason = _read_video(url, cfg, cookies=False)
    if state == "age" and has_cookies(cfg):
        signed_in = _read_video(url, cfg, cookies=True)
        if signed_in[0] is not None or signed_in[1]:
            info, state, reason = signed_in
            if info is not None and state == "":
                state = "age"  # still 18+: the account may see it, a download needs the cookies
    return info, state, reason


def _read_video(url: str, cfg: Config, cookies: bool) -> tuple[dict[str, Any] | None, str, str]:
    import yt_dlp  # noqa: PLC0415

    from music_organizer.metadata import http  # noqa: PLC0415
    log = _CollectingLogger()
    try:
        with _asking_youtube():
            http.acquire("youtube")
            with youtube_dl(cfg, cookies=cookies, skip_download=True, noplaylist=True,
                                            ignore_no_formats_error=True, logger=log) as ydl:
                info = ydl.extract_info(url, download=False) or {}
    except yt_dlp.utils.DownloadError as e:
        state, reason = classify_error(str(e))
        return None, state, reason
    if not info.get("formats"):  # a stub ("youtube video #<id>"): the reason is in the warnings
        silent = no_answer(" ".join(log.messages))
        for message in log.messages:
            state, reason = classify_error(message)
            if state and not (silent and _NO_SUCH_VIDEO.search(message)):  # (it may only be busy)
                return (info if state == "age" else None), state, reason
        if not info.get("duration"):
            if silent:
                http.note_result("youtube", silent)
            return None, "", ""  # nothing known about the video
    return info, info_state(info), ""


def search(query: str, cfg: Config, n: int = 15) -> list[dict[str, Any]]:
    """YouTube search, flat (id, title, channel, duration of each result): one call."""
    from music_organizer.metadata import http  # noqa: PLC0415
    with _asking_youtube():
        http.acquire("youtube")
        with youtube_dl(cfg, extract_flat=True, skip_download=True) as ydl:
            info = ydl.extract_info(f"ytsearch{n}:{query}", download=False) or {}
    return [e for e in info.get("entries") or [] if e and e.get("id")]


def search_url(query: str) -> str:
    """YouTube's own search page, for "Search on YouTube" (opens in your browser)."""
    from urllib.parse import quote_plus  # noqa: PLC0415
    return f"https://www.youtube.com/results?search_query={quote_plus(query)}"
