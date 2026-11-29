"""Shared yt-dlp helpers."""
from __future__ import annotations

import shutil
from typing import Any

from music_organizer.config import Config

DEAD_TITLES = {"[deleted video]", "[private video]", "[unavailable video]"}


class _QuietLogger:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


def base_opts(cfg: Config, **extra: Any) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _QuietLogger(),
        "socket_timeout": 30,
        "retries": 3,
    }
    if cfg.cookies_file.strip():
        opts["cookiefile"] = cfg.cookies_file.strip()
    elif cfg.cookies_from_browser.strip():
        opts["cookiesfrombrowser"] = (cfg.cookies_from_browser.strip(),)
    if cfg.ffmpeg_location.strip():
        opts["ffmpeg_location"] = cfg.ffmpeg_location.strip()
    opts.update(extra)
    return opts


def ffmpeg_available(cfg: Config) -> bool:
    if cfg.ffmpeg_location.strip():
        from pathlib import Path
        loc = Path(cfg.ffmpeg_location.strip())
        return (loc / "ffmpeg.exe").exists() or (loc / "ffmpeg").exists() or loc.is_file()
    return shutil.which("ffmpeg") is not None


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
    import yt_dlp  # noqa: PLC0415

    from music_organizer.metadata import http  # noqa: PLC0415
    http.acquire("youtube")
    with yt_dlp.YoutubeDL(base_opts(cfg, skip_download=True, noplaylist=True)) as ydl:
        return ydl.extract_info(url, download=False) or {}
