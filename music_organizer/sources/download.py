"""Download the best audio for a track and file it into the library."""
from __future__ import annotations

import shutil
from pathlib import Path

import yt_dlp
from sqlmodel import Session

from music_organizer import procs, recycle

from music_organizer.config import Config, get_data_dir, local_dir
from music_organizer.db.models import AudioFile, Track
from music_organizer.importers.youtube_playlist import snapshot_source
from music_organizer.metadata.covers import cover_origin, fetch_image, normalize_cover, save_cover, youtube_thumbnail_urls
from music_organizer.metadata.tagger import render_relative_path
from music_organizer.services import history, jobs
from music_organizer.services.library import audio_file_for, file_exists, preferred_source, sync_track_file
from music_organizer.sources.ytdlp import (
    download,
    best_audio,
    classify_error,
    ffmpeg_available,
    has_cookies,
    info_state,
    set_video_state,
)
from music_organizer.services.tools import deno_path, ffmpeg_dir


class DownloadError(RuntimeError):
    pass


AGE_HELP = ("The video is 18+: YouTube only plays it to a signed-in, age-verified account. Set YouTube cookies in "
            "Settings → This computer, or use another source.")
NEEDS_DENO = ("Signed in with the YouTube cookies, YouTube only gives the audio to a program that can answer its "
              "JavaScript challenges: download Deno in Settings → This computer.")
AGE_HELP_WITH_COOKIES = ("The video is 18+ and YouTube still asks for the age with the cookies in Settings: the "
                         "cookies may have expired, or the account isn't age-verified.")


_FORMATS = {
    "mp3": ("bestaudio/best", {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"}),
    "m4a": ("bestaudio[ext=m4a]/bestaudio/best", {"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}),
    "opus": ("bestaudio[acodec=opus]/bestaudio/best", {"key": "FFmpegExtractAudio", "preferredcodec": "opus"}),
}


# The audio of a source kept from the source window (services/videos.fetch_preview) is yt-dlp's "bestaudio/best"
# as YouTube serves it, the whole file. It is used instead of a second download when it is exactly what the
# download would fetch: always for mp3 (the same "bestaudio/best", then converted), for m4a only an m4a stream, for
# opus only an opus stream (those two are copied, never converted again).
_PREVIEW_FITS = {"mp3": lambda ext: True, "m4a": lambda ext: ext == ".m4a", "opus": lambda ext: ext in (".webm", ".opus")}
_FFMPEG_ARGS = {"mp3": ["-codec:a", "libmp3lame", "-q:a", "0"], "m4a": ["-codec:a", "copy"],
                "opus": ["-codec:a", "copy"]}


def usable_preview(src, cfg: Config) -> Path | None:
    """The kept audio of this source, if it is the same as a download would get (see _PREVIEW_FITS)."""
    from music_organizer.services.videos import preview_file  # noqa: PLC0415 - (videos imports the library)
    if src is None or src.platform != "youtube" or src.video_state == "age":
        return None
    path = preview_file(src.external_id)
    return path if path and _PREVIEW_FITS[cfg.audio_format](path.suffix.lower()) else None


def _convert_preview(preview: Path, cfg: Config, target: Path) -> None:
    folder = ffmpeg_dir(cfg)
    exe = str(Path(folder) / "ffmpeg") if folder else "ffmpeg"
    if folder and Path(folder).is_file():
        exe = folder
    jobs.check_stop()
    result = procs.run([exe, "-hide_banner", "-loglevel", "error", "-y", "-i", str(preview), "-vn",
                        *_FFMPEG_ARGS[cfg.audio_format], str(target)], capture_output=True, timeout=600)
    if result.returncode != 0 or not target.is_file():
        raise DownloadError(f"ffmpeg couldn't convert the kept audio: {(result.stderr or b'')[-300:]!r}")


def download_track(session: Session, track: Track, cfg: Config, force: bool = False, to_bin: bool = False) -> AudioFile:
    """The song's video as its file. force: also if it has one; that one is deleted when the new one is there (to_bin:
    into the Recycle Bin)."""
    existing = audio_file_for(session, track.id)
    if existing and file_exists(cfg, existing) and not force:
        return existing
    if not ffmpeg_available(cfg):
        raise DownloadError("ffmpeg not found: download it (or set its folder) in Settings → This computer.")
    src = preferred_source(session, track)
    if src is None:
        raise DownloadError("Track has no source to download from")
    if not src.alive:
        raise DownloadError("The source video is unavailable; pick a replacement first")

    staging = local_dir() / "staging" / str(track.id)  # on this computer: never synced with the library
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    fmt, post = _FORMATS[cfg.audio_format]

    def fetch(cookies: bool) -> dict:
        return download(src.url, cfg, cookies=cookies, format=fmt, outtmpl=str(staging / "%(id)s.%(ext)s"),
                         postprocessors=[post],
                         # ✕ Stop / closing the app ends a download mid-file (the staging folder is cleared next time)
                         progress_hooks=[lambda _d: jobs.check_stop()],
                         postprocessor_hooks=[lambda _d: jobs.check_stop()])

    # Signed in only for an 18+ video (known, or YouTube asks for the age): fewer requests carry the account
    signed_in = src.video_state == "age" and has_cookies(cfg)
    preview = usable_preview(src, cfg)
    info: dict | None = None
    try:
        if preview:  # already here from the source window: no second download
            _convert_preview(preview, cfg, staging / f"{src.external_id}.{cfg.audio_format}")
        else:
            try:
                info = fetch(signed_in)
            except yt_dlp.utils.DownloadError as e:
                if signed_in or not has_cookies(cfg) or classify_error(str(e))[0] != "age":
                    raise
                signed_in = True
                info = fetch(True)
    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        state, reason = classify_error(msg)
        if state:
            set_video_state(src, state, reason)
            session.add_all([src, track])
            session.commit()
        if state == "age":
            raise DownloadError(AGE_HELP_WITH_COOKIES if has_cookies(cfg) else AGE_HELP) from e
        if signed_in and "requested format is not available" in msg.lower() and not deno_path():
            raise DownloadError(NEEDS_DENO) from e
        raise DownloadError(msg) from e

    produced = [p for p in staging.iterdir() if p.suffix.lower() == f".{cfg.audio_format}"]
    if not produced:
        raise DownloadError(f"Download finished but no .{cfg.audio_format} file was produced")
    audio_path = produced[0]
    # online before anything is written: no write lock while waiting (services/replay.py)
    img = fetch_image([*youtube_thumbnail_urls(src.external_id), (info or {}).get("thumbnail") or ""]) \
        if not track.cover_path else None

    if info is not None:  # (the kept audio: the source's details came with the search)
        snapshot_source(src, info)
        set_video_state(src, "age" if signed_in else info_state(info))  # signed in only for 18+ videos
        src.best_abr, src.best_acodec = best_audio(info)
        session.add(src)

    if not track.cover_path:
        if img:
            track.cover_path = save_cover(get_data_dir(), track.id, normalize_cover(img),
                                          cover_origin("youtube", youtube_thumbnail_urls(src.external_id)))
            track.cover_source = "youtube"
            session.add(track)

    # Place it at its templated path, then let sync_track_file tag (and de-collide) it.
    lib = cfg.library_path
    rel = render_relative_path(track, cfg, cfg.audio_format).as_posix()
    if existing:
        old = lib / existing.path
        if old.exists() and not history.keep_file(track.id, old):  # in an action: kept for its Undo
            recycle.recycle(old) if to_bin else old.unlink()
        f = existing
    else:
        f = AudioFile(track_id=track.id, path=rel)
    tmp_rel = f"{Path(rel).parent.as_posix()}/.incoming-{track.id}.{cfg.audio_format}".lstrip("/")
    (lib / tmp_rel).parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(audio_path), str(lib / tmp_rel))
    f.path, f.source_id, f.format = tmp_rel, src.id, cfg.audio_format
    f.bitrate = (info or {}).get("abr")
    f.tagged_playlists = ""
    f.fingerprint = None  # a new file: its sound is taken again at the next search
    session.add(f)
    session.flush()
    sync_track_file(session, track, cfg)
    session.commit()
    shutil.rmtree(staging, ignore_errors=True)
    return f
