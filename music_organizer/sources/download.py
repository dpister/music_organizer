"""Download the best audio for a track and file it into the library."""
from __future__ import annotations

import shutil
from dataclasses import dataclass, replace
from pathlib import Path

import yt_dlp
from sqlmodel import Session

from music_organizer import recycle, safe_files

from music_organizer.config import Config, get_data_dir, local_dir
from music_organizer.db.models import AudioFile, Source, Track
from music_organizer.importers.youtube_playlist import snapshot_source
from music_organizer.metadata.covers import cover_origin, fetch_image, normalize_cover, save_cover, youtube_thumbnail_urls
from music_organizer.metadata.tagger import render_relative_path
from music_organizer.services import file_info, history, jobs, normalize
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
from music_organizer.services.file_types import NO_FFMPEG, ConversionError, encode, ffmpeg_path
from music_organizer.services.tools import deno_path


class DownloadError(RuntimeError):
    pass


AGE_HELP = ("The video is 18+: YouTube only plays it to a signed-in, age-verified account. Set YouTube cookies in "
            "Settings → This computer, or use another source.")
IN_USE = "Its audio file is open in another program (is it being played?). Close it there and try again."
NEEDS_DENO = ("Signed in with the YouTube cookies, YouTube only gives the audio to a program that can answer its "
              "JavaScript challenges: download Deno in Settings → This computer.")
AGE_HELP_WITH_COOKIES = ("The video is 18+ and YouTube still asks for the age with the cookies in Settings: the "
                         "cookies may have expired, or the account isn't age-verified.")


# What is fetched: the stream as YouTube serves it. ffmpeg makes the song's file of it (convert).
_STREAMS = {"mp3": "bestaudio/best", "opus": "bestaudio[acodec=opus]/bestaudio/best"}
FORMATS = tuple(_STREAMS)


# The audio of a source kept from the source window (services/videos.fetch_preview) is yt-dlp's "bestaudio/best"
# as YouTube serves it, the whole file. It is used instead of a second download when it is exactly what the
# download would fetch: always for mp3 (the same "bestaudio/best", then converted), for opus only an opus stream (copied).
_PREVIEW_FITS = {"mp3": lambda ext: True, "opus": lambda ext: ext in (".webm", ".opus")}


@dataclass
class Fetched:
    """A song's audio as it was downloaded (or kept from the source window), until it is the song's file."""
    track_id: int
    source_id: int
    audio: Path
    staging: Path       # this song's folder, deleted at the end (drop)
    format: str         # the library's
    ffmpeg: str
    info: dict | None   # None: the kept audio (the source's details came with the search)
    signed_in: bool
    image: bytes | None  # the thumbnail, for a song without a cover
    normalize: bool = False  # the setting
    converted_from: str = ""  # the video has no opus: what the opus file was made of (convert; the song's History says so)

    def copies(self) -> bool:
        """The stream is the library's format already: copied, not encoded a second time."""
        if self.format == "mp3":
            return False
        codec = ((self.info or {}).get("acodec") or "").lower()
        if codec in ("", "none"):
            return _PREVIEW_FITS[self.format](self.audio.suffix.lower())
        return codec.startswith("opus")

    def drop(self) -> None:
        shutil.rmtree(self.staging, ignore_errors=True)


class Overtaken(DownloadError):
    """The song was changed while its file was being made: the result is thrown away."""


def usable_preview(src, cfg: Config) -> Path | None:
    """The kept audio of this source, if it is the same as a download would get (see _PREVIEW_FITS)."""
    from music_organizer.services.videos import preview_file  # noqa: PLC0415 - (videos imports the library)
    if src is None or src.platform != "youtube" or src.video_state == "age":
        return None
    path = preview_file(src.external_id)
    return path if path and _PREVIEW_FITS[cfg.audio_format](path.suffix.lower()) else None


def download_track(session: Session, track: Track, cfg: Config, force: bool = False, to_bin: bool = False) -> AudioFile:
    """The song's video as its file: the three stages in a row (app.job_download: the second one beside the job). force: also if
    it has one; that one is deleted when the new one is there (to_bin: into the Recycle Bin)."""
    fetched = fetch_song(session, track, cfg, force)
    if fetched is None:
        return audio_file_for(session, track.id)
    try:
        return file_song(session, track, cfg, fetched, convert(fetched), force, to_bin)
    finally:
        fetched.drop()


def fetch_song(session: Session, track: Track, cfg: Config, force: bool = False) -> Fetched | None:
    """1. The audio and the thumbnail (everything that is online). None: the song has its file already. Writes nothing but what
    YouTube says about a video it doesn't give."""
    existing = audio_file_for(session, track.id)
    if existing and file_exists(cfg, existing) and not force:
        return None
    if not ffmpeg_available(cfg):
        raise DownloadError(NO_FFMPEG)
    src = preferred_source(session, track)
    if src is None:
        raise DownloadError("Track has no source to download from")
    if not src.alive:
        raise DownloadError("The source video is unavailable; pick a replacement first")
    return _fetch_into_staging(session, track, cfg, src, with_image=not track.cover_path)


def fetch_again(session: Session, track: Track, cfg: Config, src: Source, format: str) -> Fetched:
    """A file the song had before, for Undo: from that video (src), in the type it had. convert makes the file of it."""
    if not ffmpeg_available(cfg):
        raise DownloadError(NO_FFMPEG)
    return _fetch_into_staging(session, track, replace(cfg, audio_format=format), src, with_image=False)


def _fetch_into_staging(session: Session, track: Track, cfg: Config, src: Source, with_image: bool) -> Fetched:
    staging = local_dir() / "staging" / str(track.id)  # on this computer: never synced with the library
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        return _fetch(session, track, cfg, src, staging, with_image)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _fetch(session: Session, track: Track, cfg: Config, src: Source, staging: Path, with_image: bool) -> Fetched:
    def fetch(cookies: bool) -> dict:
        return download(src.url, cfg, cookies=cookies, format=_STREAMS[cfg.audio_format], outtmpl=str(staging / "%(id)s.%(ext)s"),
                        fixup="never",  # (ffmpeg writes the file anew anyway: convert)
                        # ✕ Stop / closing the app ends a download mid-file
                        progress_hooks=[lambda _d: jobs.check_stop()])

    # Signed in only for an 18+ video (known, or YouTube asks for the age): fewer requests carry the account
    signed_in = src.video_state == "age" and has_cookies(cfg)
    audio = usable_preview(src, cfg)  # already here from the source window: no second download
    info: dict | None = None
    try:
        if not audio:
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
        if state and src in session:  # (not: a source an Undo would bring back)
            set_video_state(src, state, reason)
            session.add_all([src, track])
            session.commit()
        if state == "age":
            raise DownloadError(AGE_HELP_WITH_COOKIES if has_cookies(cfg) else AGE_HELP) from e
        if signed_in and "requested format is not available" in msg.lower() and not deno_path():
            raise DownloadError(NEEDS_DENO) from e
        raise DownloadError(msg) from e

    if not audio:
        audio = next((p for p in staging.iterdir() if p.is_file() and p.suffix.lower() not in (".part", ".ytdl")), None)
        if audio is None:
            raise DownloadError("Download finished but no audio file was produced")
    image = fetch_image([*youtube_thumbnail_urls(src.external_id), (info or {}).get("thumbnail") or ""]) \
        if with_image else None
    return Fetched(track.id, src.id, audio, staging, cfg.audio_format, ffmpeg_path(cfg), info, signed_in, image, cfg.normalize)


def convert(fetched: Fetched) -> Path:
    """2. The file in the library's format, still in staging. Only ffmpeg: may run beside the job (services/beside.py)."""
    target = fetched.staging / f"converted.{fetched.format}"
    try:
        copied = encode(fetched.ffmpeg, fetched.audio, target, fetched.copies())
    except ConversionError as e:
        raise DownloadError(str(e)) from e
    if fetched.format == "opus" and not copied:
        fetched.converted_from = f"{fetched.audio.suffix.lstrip('.')}, as the video has no opus"
    if fetched.normalize:
        normalize.staged(fetched.ffmpeg, target)
    return target


def file_song(session: Session, track: Track, cfg: Config, fetched: Fetched, audio_path: Path, force: bool = False,
              to_bin: bool = False) -> AudioFile:
    """3. Into the library. Raises Overtaken if the song got another video or a file meanwhile."""
    src, existing = preferred_source(session, track), audio_file_for(session, track.id)
    if src is None or src.id != fetched.source_id:
        raise Overtaken("it got another video meanwhile")
    if existing and file_exists(cfg, existing) and not force:
        raise Overtaken("it got a file meanwhile")
    info, img = fetched.info, fetched.image

    if info is not None:  # (the kept audio: the source's details came with the search)
        snapshot_source(src, info)
        set_video_state(src, "age" if fetched.signed_in else info_state(info))  # signed in only for 18+ videos
        src.best_abr, src.best_acodec = best_audio(info)
        session.add(src)

    if not track.cover_path:
        if img:
            track.cover_path = save_cover(get_data_dir(), track.id, normalize_cover(img),
                                          cover_origin("youtube", youtube_thumbnail_urls(src.external_id)))
            track.cover_source = "youtube"
            session.add(track)

    return put_file(session, track, cfg, audio_path, src.id, (info or {}).get("abr"), to_bin, fetched.converted_from)


def put_file(session: Session, track: Track, cfg: Config, audio_path: Path, source_id: int | None, bitrate: float | None = None,
             to_bin: bool = False, converted_from: str = "") -> AudioFile:
    """audio_path, whose sound is that of source_id, becomes the song's file, with its name and tags; the one it has goes to the History
    (or is deleted, outside of an action). Commits: all of it, or nothing."""
    # Place it at its templated path, then let sync_track_file tag (and de-collide) it.
    lib, existing, format = cfg.library_path, audio_file_for(session, track.id), audio_path.suffix[1:]
    rel = render_relative_path(track, cfg, format).as_posix()
    f, old = existing or AudioFile(track_id=track.id, path=rel), lib / existing.path if existing else None
    tmp_rel = f"{Path(rel).parent.as_posix()}/.incoming-{track.id}.{format}".lstrip("/")
    if converted_from and (rec := history.current(track.id)) is not None:
        rec.converted_from = converted_from
    try:
        with safe_files.all_or_nothing():
            safe_files.move(audio_path, lib / tmp_rel)
            if old is not None and old.exists() and not history.keep_file(track.id, old):  # in an action: for its Undo
                recycle.recycle(old) if to_bin else old.unlink()
            f.path, f.source_id, f.format, f.bitrate = tmp_rel, source_id, format, bitrate
            f.tagged_playlists = ""
            f.fingerprint = None  # a new file: its sound is taken again at the next search
            file_info.take_gain(f, lib / tmp_rel)
            session.add(f)
            session.flush()
            sync_track_file(session, track, cfg)
            session.commit()
    except BaseException as e:  # the old one is the song's file again
        session.rollback()
        if isinstance(e, PermissionError):
            raise DownloadError(IN_USE) from e
        raise
    return f
