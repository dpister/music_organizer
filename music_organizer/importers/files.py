"""Import audio files: ones already in the library folder that LibSync doesn't know, or ones you pick (copied into
the library, the originals stay). The library keeps mp3 and opus: a file of another type is converted
(services/file_types.py), what its tags say is read from the file as it was given.

A file whose tags name its YouTube video becomes the song of that video (names, cover and state as from a
playlist); if the library has that song without a file, it becomes its file. Any other file is a song without a
video: its names come from its tags, else from its file name (Track.file_tags, naming.detect_tags).
A file that LibSync wrote also says what it knew about the song (services/file_info.py): a new song gets that back."""
from __future__ import annotations

import re
import shutil
from collections.abc import Callable
from pathlib import Path

from sqlmodel import Session, select

from music_organizer import recycle
from music_organizer.config import Config, get_data_dir
from music_organizer.db.models import AudioFile, Source, Track, Untracked
from music_organizer.importers.youtube_playlist import ImportReport, claim_source, found_only, import_entry
from music_organizer.metadata import http
from music_organizer.metadata.covers import normalize_cover, save_cover
from music_organizer.metadata.tagger import FileTags, read_cover, read_tags
from music_organizer.metadata.title_parser import VARIANTS
from music_organizer.services import file_info, history
from music_organizer.services.library import audio_file_for, file_exists, sync_track_file
from music_organizer.services.naming import detect_tags
from music_organizer.sources.ytdlp import read_video, set_video_state, watch_url

_LINK = re.compile(r"(?:youtube\.com/(?:watch\?(?:[^\s#]*&)?v=|shorts/|embed/)|youtu\.be/)([\w-]{11})(?![\w-])")
_NAME_ID = re.compile(r"\s*\[([\w-]{11})\]$")  # yt-dlp's file names: 'Title [dQw4w9WgXcQ].mp3'


class AlreadyThere(Exception):
    """The library has this song, with its file. `track` is that song."""

    def __init__(self, track: Track):
        super().__init__(f"{track.artist} - {track.title}".strip(" -"))
        self.track = track


class VideoNotChecked(Exception):
    """The file's name may name its video, but YouTube didn't respond: not imported, rather than without its video."""

    def __init__(self, video_id: str):
        super().__init__(f"YouTube did not respond, so [{video_id}] in the file name couldn't be checked. Import it again "
                         f"later (or take it out of the name if it is no video ID)")


def link_in(tags: FileTags) -> str:
    """The YouTube video the tags name: 'youtube:<id>' (LibSync's own tag, else an address in a comment)."""
    if re.fullmatch(r"youtube:[\w-]{11}", tags.source_id):
        return tags.source_id
    found = next((m for text in tags.texts if (m := _LINK.search(text))), None)
    return f"youtube:{found[1]}" if found else ""


def asks_youtube(path: Path) -> bool:
    """The file names a video, which its import asks YouTube about."""
    if _NAME_ID.search(path.stem):
        return True
    try:
        return bool(link_in(read_tags(path)))
    except Exception:  # noqa: BLE001 - no audio file: its import says so
        return False


def names_in(tags: FileTags, stem: str) -> tuple[str, str]:
    """(title, artist) as the file says it; without a title tag its name is the title."""
    return (tags.title, tags.artist) if tags.title.strip() else (_NAME_ID.sub("", stem).strip() or stem, tags.artist)


def _source(session: Session, video_id: str) -> Source | None:
    return session.exec(select(Source).where(Source.platform == "youtube", Source.external_id == video_id)).first()


def import_file(session: Session, cfg: Config, path: Path, report: ImportReport, default_category: str = "",
                rel: str = "", converted: Callable[[], Path] | None = None) -> Track:
    """Make the file the file of a song. rel: its path in the library folder when it is already there; else it is
    moved into the library. converted: gives its copy of a type the library keeps (file_types.conversions): that one becomes the song's
    file, and the file itself goes to the Recycle Bin if it is in the library folder, once the song is saved. Raises AlreadyThere, VideoNotChecked, or another exception when it is no audio file.
    Commits nothing."""
    tags = read_tags(path)
    audio_path = converted() if converted else path  # (waits for it: before anything is written)
    info, songs_before = file_info.unpack(tags.info), len(report.new_track_ids)
    link = link_in(tags).removeprefix("youtube:")
    sure = bool(link)
    if not link and (m := _NAME_ID.search(path.stem)):  # only if YouTube confirms it: '[Remastered2]' looks alike
        link = m[1]
    track, state, reason = None, "", ""
    if link:
        track = song_with(session, [link, *file_info.youtube_ids(info)])
        if track is not None:
            report.existing_tracks += 1
        else:
            track, state, reason = _song_of_video(session, cfg, link, report, default_category, sure)
        if track is not None and file_exists(cfg, audio_file_for(session, track.id)):
            raise AlreadyThere(track)
    if track is None:
        track = _from_tags(session, cfg, path, tags, default_category)
        report.new_tracks += 1
        report.new_track_ids.append(track.id)
        if link and sure:  # gone, or YouTube can't be asked now: the link is kept
            src = _source(session, link) or Source(track_id=track.id, external_id=link, url=watch_url(link))
            claim_source(src, track)
            if state:
                set_video_state(src, state, reason)
            session.add(src)
            session.flush()
            track.preferred_source_id = src.id
    new, audio = len(report.new_track_ids) > songs_before, ""
    if info:
        audio = info["audio"]
        file_info.restore_sources(session, track, info, new)
        if new:
            _restore(session, track, info, tags, path, report)
    _attach(session, cfg, track, audio_path, "" if converted else rel, audio, bool(converted))
    if converted and rel:
        history.after_commit(session, lambda: recycle.recycle(path))  # (open in a player: it stays, and is listed as untracked)
    return track


def song_with(session: Session, video_ids: list[str]) -> Track | None:
    """The song that has one of these videos (not only as a suggestion or a wrong source); the first one counts."""
    found = {s.external_id: s for s in session.exec(select(Source).where(
        Source.platform == "youtube", Source.external_id.in_(video_ids))) if not found_only(s)}
    return next((session.get(Track, found[v].track_id) for v in video_ids if v in found), None)


def _restore(session: Session, track: Track, info: dict, tags: FileTags, path: Path, report: ImportReport) -> None:
    """The song is as it was when the file was written: its video, names, hints, locks, database entry, cover."""
    video = file_info.find_source(session, tags.source_id)
    if video is not None and video.track_id == track.id:
        track.preferred_source_id = video.id
    had_cover = track.cover_source
    if not file_info.restore_song(track, info, tags):
        return
    if track.cover_source == "none":
        track.cover_path = None
    elif not _cover_from(track, path):
        track.cover_source = had_cover
    session.add(track)
    if track.db_status:
        report.restored_ids.append(track.id)  # searched already


def _cover_from(track: Track, path: Path) -> bool:
    """The picture in the file becomes the song's cover."""
    try:
        picture = read_cover(path)
        if picture:
            track.cover_path = save_cover(get_data_dir(), track.id, normalize_cover(picture))
        return bool(picture)
    except Exception:  # noqa: BLE001 - a broken picture: no cover
        return False


def _song_of_video(session: Session, cfg: Config, video_id: str, report: ImportReport, default_category: str,
                   sure: bool) -> tuple[Track | None, str, str]:
    """(the song of that video, or None if YouTube can't say what it is; the video's state; why). Not sure that it is a
    video (an id in the file's name) and no answer: VideoNotChecked."""
    src = _source(session, video_id)
    if src is not None and not found_only(src):
        report.existing_tracks += 1
        return session.get(Track, src.track_id), "", ""
    # a check of your playlists may have listed it already: no need to ask YouTube
    listed = session.exec(select(Untracked).where(Untracked.kind == "video", Untracked.key == video_id)).first()
    if listed is not None and not listed.dead:
        entry, state, reason = dict(listed.entry), "", ""
    else:
        try:
            entry, state, reason = read_video(watch_url(video_id), cfg)
        except http.ProviderDown:  # today's budget is used up
            entry, state, reason = None, "", ""
        if entry is None and not state and not sure:
            raise VideoNotChecked(video_id)
    if not entry or not entry.get("title") or entry.get("id") != video_id:
        return None, state, reason
    track = import_entry(session, cfg, entry, report, default_category)
    if state:  # 18+
        src = _source(session, video_id)
        set_video_state(src, state, reason)
        session.add(src)
    return track, state, reason


def _from_tags(session: Session, cfg: Config, path: Path, tags: FileTags, default_category: str) -> Track:
    """A song without a (known) video: names, year and cover from the file."""
    title, artist = names_in(tags, path.stem)
    kept = {"title": title, "artist": artist, "album": tags.album, "genre": tags.genre, "duration": tags.duration,
            "variant": tags.variant if tags.variant in VARIANTS else ""}
    d = detect_tags(kept, cfg, session, default_category, lookup=not cfg.music_db_lookup)
    track = Track(**{**d.values, "title": d.values["title"] or title}, year=tags.year if tags.year.isdigit() else "",
                  file_tags=kept, name_source=d.source, name_source_url=d.source_url, category_source=d.category_source)
    session.add(track)
    session.flush()
    if _cover_from(track, path):
        track.cover_source = "file"
    return track


def _attach(session: Session, cfg: Config, track: Track, path: Path, rel: str, audio: str = "", made: bool = False) -> None:
    """audio: the source its sound came from, if the file says that it isn't its video. made: LibSync converted it just now."""
    ext = path.suffix.lower()
    lib = cfg.library_path
    if not rel:
        rel = f".incoming-{track.id}{ext}"
        lib.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(lib / rel))
    f = audio_file_for(session, track.id) or AudioFile(track_id=track.id, path=rel)
    f.path, f.format, f.source_id = rel, ext.lstrip("."), track.preferred_source_id
    if audio:
        src = file_info.find_source(session, audio)
        f.source_id = src.id if src is not None and src.track_id == track.id else None
    f.bitrate = f.fingerprint = None
    file_info.take_gain(f, lib / rel, sure=made)
    f.tagged_playlists = ""
    session.add_all([track, f])
    session.flush()
    try:
        sync_track_file(session, track, cfg)  # its name, its place and its tags
    except Exception:
        if (lib / rel).name.startswith(".incoming-") and (lib / rel).exists():
            shutil.move(str(lib / rel), str(path))  # nothing is left behind in the library
        raise
