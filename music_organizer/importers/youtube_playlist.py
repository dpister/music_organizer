"""Import a YouTube playlist: snapshot every video so nothing is lost if it disappears later."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

import yt_dlp
from sqlmodel import Session, select

from music_organizer.config import Config, get_data_dir
from music_organizer.db.models import Playlist, Source, Track, utcnow
from music_organizer.metadata import http
from music_organizer.metadata.covers import cover_origin, fetch_image, normalize_cover, save_cover, youtube_thumbnail_urls
from music_organizer.services.library import add_to_playlist, create_playlist
from music_organizer.services.naming import detect
from music_organizer.sources.ytdlp import base_opts, entry_is_dead, entry_state, has_cookies, watch_url

ProgressFn = Callable[[int, int, str], None]


@dataclass
class ImportReport:
    playlist_id: int = 0
    playlist_name: str = ""
    new_tracks: int = 0
    existing_tracks: int = 0
    added_to_playlist: int = 0
    unavailable: list[str] = field(default_factory=list)
    newly_dead: list[str] = field(default_factory=list)
    notes: set[str] = field(default_factory=set)
    new_track_ids: list[int] = field(default_factory=list)
    dead_track_ids: list[int] = field(default_factory=list)  # new songs whose video was already gone
    restored_ids: list[int] = field(default_factory=list)  # new songs whose file says what LibSync knew about them
    new_video_ids: list[int] = field(default_factory=list)  # known songs that got another video (a suggestion)


class PlaylistGone(ValueError):
    """YouTube says that there is no such playlist (or only its owner can see it). Not: no connection, try again."""


# YouTube's answers about the playlist itself. Anything else (a network error, throttling) is no answer.
_GONE = ("does not exist", "playlist is private", "playlist type is unviewable", "been terminated")


def fetch_playlist(url: str, cfg: Config) -> dict[str, Any]:
    """The playlist's entries. Read without signing in; a playlist only your account can see (private) is read
    again with the YouTube cookies from Settings. Raises PlaylistGone when YouTube says it isn't there."""
    info, error = _read_playlist(url, cfg, cookies=False)
    if not info and has_cookies(cfg):
        info, error = _read_playlist(url, cfg, cookies=True)
    if info:
        return info
    if any(words in error.lower() for words in _GONE):
        raise PlaylistGone("the playlist is private or deleted (your own private playlist: set YouTube cookies in Settings)")
    raise ValueError(f"Could not read that playlist{f': {error[:200]}' if error else ''}")


def _read_playlist(url: str, cfg: Config, cookies: bool) -> tuple[dict[str, Any] | None, str]:
    """(the playlist or None, what yt-dlp said)"""
    with yt_dlp.YoutubeDL(base_opts(cfg, cookies=cookies, extract_flat="in_playlist", skip_download=True)) as ydl:
        http.acquire("youtube")
        try:
            return ydl.extract_info(url, download=False), ""
        except yt_dlp.utils.DownloadError as e:
            return None, str(e)


def _best_thumb(entry: dict[str, Any]) -> str:
    thumbs = entry.get("thumbnails") or []
    if thumbs:
        return max(thumbs, key=lambda t: (t.get("width") or 0) * (t.get("height") or 0)).get("url", "")
    return entry.get("thumbnail") or ""


def snapshot_source(source: Source, entry: dict[str, Any]) -> None:
    """Fill snapshot fields; never blank out information we already have."""
    mapping = {
        "title": entry.get("title"),
        "uploader": entry.get("channel") or entry.get("uploader"),
        "channel_id": entry.get("channel_id"),
        "duration": entry.get("duration"),
        "description": entry.get("description"),
        "thumbnail_url": _best_thumb(entry),
        "view_count": entry.get("view_count"),
        "upload_date": entry.get("upload_date"),
    }
    for key, value in mapping.items():
        if value not in (None, "") and str(value).lower() not in ("[deleted video]", "[private video]") \
                and not (key == "title" and str(value).startswith("youtube video #")):  # yt-dlp's stub
            setattr(source, key, value)


def found_only(source: Source) -> bool:
    """Known only because a search found it (or you pasted its link) and not used: a suggestion, or one you said is
    another song ("Find something else"). Such a video is no song of the library yet."""
    return source.suggested or (source.rejected and bool(source.origin))


def update_known(session: Session, source: Source, entry: dict[str, Any], report: ImportReport | None = None) -> None:
    """A playlist lists a video the library knows: keep its snapshot, notice that it is gone, or back."""
    dead, reason = entry_is_dead(entry)
    if dead and source.alive:
        track = session.get(Track, source.track_id)
        source.alive = False
        source.unavailable_reason = reason
        source.video_state = entry_state(entry)
        if track.preferred_source_id in (None, source.id) and report is not None:
            report.newly_dead.append(f"{track.artist} - {track.title}".strip(" -"))
    elif not dead:
        snapshot_source(source, entry)
        if not source.alive and source.video_state in ("gone", "members", ""):
            # listed with its details again: it is back (a listing never shows blocks or age limits)
            source.alive, source.video_state, source.unavailable_reason = True, "", ""
    source.last_checked = utcnow()
    session.add(source)


def import_entry(session: Session, cfg: Config, entry: dict[str, Any], report: ImportReport,
                 default_category: str = "", fetch_covers: bool = True) -> Track:
    """The song of one video (a playlist entry, or a video's details): the one the library has, else a new one."""
    vid = entry["id"]
    dead, reason = entry_is_dead(entry)
    source = session.exec(select(Source).where(Source.platform == "youtube", Source.external_id == vid)).first()
    if source is not None and source.suggested and not source.rejected:
        # LibSync had found it as another source of a song, now it is in a playlist of yours: it is that song's video
        from music_organizer.services import history  # noqa: PLC0415
        from music_organizer.services.videos import use_source  # noqa: PLC0415 - (videos imports this module)
        track = session.get(Track, source.track_id)
        update_known(session, source, entry)
        with history.action(session, track, "import", origin="auto"):
            if use_source(session, track, source):
                report.new_video_ids.append(track.id)
        report.existing_tracks += 1
        return track
    if source is not None and not found_only(source):
        report.existing_tracks += 1
        update_known(session, source, entry, report)
        return session.get(Track, source.track_id)

    # Online first, then the writes: no write lock while waiting (services/replay.py). The search that follows an import
    # looks the names up; only without one (music_db_lookup off) the anime databases are asked here.
    img = fetch_image([*youtube_thumbnail_urls(vid), _best_thumb(entry)]) if fetch_covers and not dead else None
    if dead:
        track = Track(title=f"Unavailable video ({vid})", name_source="")
    else:
        d = detect(entry.get("title") or "", entry.get("channel") or entry.get("uploader") or "", cfg,
                   session, default_category, entry.get("description") or "", lookup=not cfg.music_db_lookup)
        track = Track(**d.values, name_source=d.source, name_source_url=d.source_url, category_source=d.category_source)
        report.notes.update(d.notes)
    session.add(track)
    session.flush()
    if source is None:
        source = Source(track_id=track.id, platform="youtube", external_id=vid, url=watch_url(vid))
    else:  # you said it isn't the song it was found for: it is its own song
        claim_source(source, track)
    source.alive, source.unavailable_reason, source.video_state = not dead, reason, entry_state(entry)
    source.last_checked = utcnow()
    snapshot_source(source, entry)
    session.add(source)
    session.flush()
    track.preferred_source_id = source.id
    if img:
        try:
            track.cover_path = save_cover(get_data_dir(), track.id, normalize_cover(img),
                                          cover_origin("youtube", youtube_thumbnail_urls(vid)))
            track.cover_source = "youtube"
        except Exception:
            pass
    session.add(track)
    report.new_tracks += 1
    report.new_track_ids.append(track.id)
    if dead:
        report.unavailable.append(vid)
        report.dead_track_ids.append(track.id)
    return track


def claim_source(source: Source, track: Track) -> None:
    """A source that was only found for another song is this song's own video."""
    source.track_id, source.suggested, source.rejected, source.origin = track.id, False, False, ""
    source.replacement, source.sound_match = False, None


def import_entries(session: Session, cfg: Config, entries: list[dict[str, Any]], playlist: Playlist,
                   progress: ProgressFn | None = None, fetch_covers: bool = True) -> ImportReport:
    report = ImportReport(playlist_id=playlist.id, playlist_name=playlist.name)
    total = len(entries)
    for i, entry in enumerate(entries, start=1):
        if not entry.get("id"):
            continue
        track = import_entry(session, cfg, entry, report, playlist.default_category, fetch_covers)
        if add_to_playlist(session, playlist.id, track.id):
            report.added_to_playlist += 1
        session.commit()
        if progress:
            progress(i, total, entry.get("title") or entry["id"])
    return report


def import_playlist(session: Session, cfg: Config, url: str, name: str = "",
                    progress: ProgressFn | None = None) -> ImportReport:
    info = fetch_playlist(url, cfg)
    entries = [e for e in (info.get("entries") or []) if e]
    playlist = session.exec(select(Playlist).where(Playlist.origin_url == url)).first()
    if playlist is None:
        base = (name or info.get("title") or "Imported playlist").strip()
        candidate, n = base, 2
        while session.exec(select(Playlist).where(Playlist.name == candidate)).first():
            candidate, n = f"{base} ({n})", n + 1
        playlist = create_playlist(session, candidate, origin_url=url)
        session.commit()
    report = import_entries(session, cfg, entries, playlist, progress)
    from music_organizer.services.untracked import compare  # noqa: PLC0415 - (untracked imports this module)
    compare(session, playlist, [e for e in entries if e.get("id")])  # what it has now (a song you remove is listed)
    session.commit()
    return report
