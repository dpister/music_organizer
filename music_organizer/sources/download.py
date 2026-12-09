"""Download the best audio for a track and file it into the library."""
from __future__ import annotations

import shutil
from pathlib import Path

import yt_dlp
from sqlmodel import Session

from music_organizer.config import Config, get_data_dir, local_dir
from music_organizer.db.models import AudioFile, Track
from music_organizer.importers.youtube_playlist import snapshot_source
from music_organizer.metadata import http
from music_organizer.metadata.covers import fetch_image, normalize_cover, save_cover, youtube_thumbnail_urls
from music_organizer.metadata.tagger import render_relative_path
from music_organizer.services import jobs
from music_organizer.services.library import audio_file_for, file_exists, preferred_source, sync_track_file
from music_organizer.sources.ytdlp import base_opts, best_audio, ffmpeg_available


class DownloadError(RuntimeError):
    pass


_FORMATS = {
    "mp3": ("bestaudio/best", {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"}),
    "m4a": ("bestaudio[ext=m4a]/bestaudio/best", {"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}),
    "opus": ("bestaudio[acodec=opus]/bestaudio/best", {"key": "FFmpegExtractAudio", "preferredcodec": "opus"}),
}


def download_track(session: Session, track: Track, cfg: Config, force: bool = False) -> AudioFile:
    existing = audio_file_for(session, track.id)
    if existing and file_exists(cfg, existing) and not force:
        return existing
    if not ffmpeg_available(cfg):
        raise DownloadError("ffmpeg not found. Install it (winget install Gyan.FFmpeg) or set its folder in Settings.")
    src = preferred_source(session, track)
    if src is None:
        raise DownloadError("Track has no source to download from")
    if not src.alive:
        raise DownloadError("The source video is unavailable; pick a replacement first")

    staging = local_dir() / "staging" / str(track.id)  # on this computer: never synced with the library
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    fmt, post = _FORMATS[cfg.audio_format]
    opts = base_opts(cfg, format=fmt, outtmpl=str(staging / "%(id)s.%(ext)s"), postprocessors=[post],
                     # ✕ Stop / closing the app ends a download mid-file (the staging folder is cleared next time)
                     progress_hooks=[lambda _d: jobs.check_stop()],
                     postprocessor_hooks=[lambda _d: jobs.check_stop()])
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            http.acquire("youtube")
            info = ydl.extract_info(src.url, download=True)
    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        if any(k in msg.lower() for k in ("unavailable", "private", "removed", "terminated", "copyright")):
            src.alive = False
            src.unavailable_reason = msg[:300]
            track.needs_review = True
            session.add_all([src, track])
            session.commit()
        raise DownloadError(msg) from e

    produced = [p for p in staging.iterdir() if p.suffix.lower() == f".{cfg.audio_format}"]
    if not produced:
        raise DownloadError(f"Download finished but no .{cfg.audio_format} file was produced")
    audio_path = produced[0]

    snapshot_source(src, info)
    src.best_abr, src.best_acodec = best_audio(info)
    session.add(src)

    if not track.cover_path:
        img = fetch_image([*youtube_thumbnail_urls(src.external_id), info.get("thumbnail") or ""])
        if img:
            track.cover_path = save_cover(get_data_dir(), track.id, normalize_cover(img))
            track.cover_source = "youtube"
            session.add(track)

    # Place it at its templated path, then let sync_track_file tag (and de-collide) it.
    lib = cfg.library_path
    rel = render_relative_path(track, cfg, cfg.audio_format).as_posix()
    if existing:
        old = lib / existing.path
        if old.exists():
            old.unlink()
        f = existing
    else:
        f = AudioFile(track_id=track.id, path=rel)
    tmp_rel = f"{Path(rel).parent.as_posix()}/.incoming-{track.id}.{cfg.audio_format}".lstrip("/")
    (lib / tmp_rel).parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(audio_path), str(lib / tmp_rel))
    f.path, f.source_id, f.format = tmp_rel, src.id, cfg.audio_format
    f.bitrate = info.get("abr")
    f.tagged_playlists = ""
    f.fingerprint = None  # a new file: its sound is taken again at the next search
    session.add(f)
    session.flush()
    sync_track_file(session, track, cfg)
    session.commit()
    shutil.rmtree(staging, ignore_errors=True)
    return f
