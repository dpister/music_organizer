"""Import a YouTube playlist: snapshot every video so nothing is lost if it disappears later."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

import yt_dlp
from sqlmodel import Session, select

from music_organizer.config import Config, get_data_dir
from music_organizer.db.models import Playlist, Source, Track, utcnow
from music_organizer.metadata import http
from music_organizer.metadata.covers import fetch_image, normalize_cover, save_cover, youtube_thumbnail_urls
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


def fetch_playlist(url: str, cfg: Config) -> dict[str, Any]:
    """The playlist's entries. Read without signing in; a playlist only your account can see (private) is read
    again with the YouTube cookies from Settings."""
    info = _read_playlist(url, cfg, cookies=False)
    if not info and has_cookies(cfg):
        info = _read_playlist(url, cfg, cookies=True)
    if not info:
        raise ValueError("Could not read that playlist (is it private? set YouTube cookies in Settings)")
    return info


def _read_playlist(url: str, cfg: Config, cookies: bool) -> dict[str, Any] | None:
    with yt_dlp.YoutubeDL(base_opts(cfg, cookies=cookies, extract_flat="in_playlist", skip_download=True,
                                    ignoreerrors=True)) as ydl:
        http.acquire("youtube")
        return ydl.extract_info(url, download=False)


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


def import_entries(session: Session, cfg: Config, entries: list[dict[str, Any]], playlist: Playlist,
                   progress: ProgressFn | None = None, fetch_covers: bool = True) -> ImportReport:
    report = ImportReport(playlist_id=playlist.id, playlist_name=playlist.name)
    total = len(entries)
    for i, entry in enumerate(entries, start=1):
        vid = entry.get("id")
        if not vid:
            continue
        dead, reason = entry_is_dead(entry)
        source = session.exec(select(Source).where(Source.platform == "youtube", Source.external_id == vid)).first()

        if source is None:
            if dead:
                track = Track(title=f"Unavailable video ({vid})", needs_review=True, name_source="")
            else:
                d = detect(entry.get("title") or "", entry.get("channel") or entry.get("uploader") or "", cfg,
                           session, playlist.default_category, entry.get("description") or "")
                # Database finds are suggestions too: everything new gets reviewed unless it's clear-cut.
                track = Track(**d.values, name_source=d.source, category_source=d.category_source,
                              needs_review=True)  # only a database match (or you) approves a name
                report.notes.update(d.notes)
            session.add(track)
            session.flush()
            source = Source(track_id=track.id, platform="youtube", external_id=vid, url=watch_url(vid),
                            alive=not dead, unavailable_reason=reason, video_state=entry_state(entry),
                            last_checked=utcnow())
            snapshot_source(source, entry)
            session.add(source)
            session.flush()
            track.preferred_source_id = source.id
            if fetch_covers and not dead:
                img = fetch_image([*youtube_thumbnail_urls(vid), source.thumbnail_url])
                if img:
                    try:
                        track.cover_path = save_cover(get_data_dir(), track.id, normalize_cover(img))
                        track.cover_source = "youtube"
                    except Exception:
                        pass
            session.add(track)
            report.new_tracks += 1
            report.new_track_ids.append(track.id)
            if dead:
                report.unavailable.append(vid)
                report.dead_track_ids.append(track.id)
        else:
            track = session.get(Track, source.track_id)
            report.existing_tracks += 1
            if dead and source.alive:
                source.alive = False
                source.unavailable_reason = reason
                source.video_state = entry_state(entry)
                track.needs_review = True
                session.add(track)
                report.newly_dead.append(f"{track.artist} - {track.title}".strip(" -"))
            elif not dead:
                snapshot_source(source, entry)
                if not source.alive and source.video_state in ("gone", "members", ""):
                    # listed with its details again: it is back (a listing never shows blocks or age limits)
                    source.alive, source.video_state, source.unavailable_reason = True, "", ""
            source.last_checked = utcnow()
            session.add(source)

        if add_to_playlist(session, playlist.id, track.id):
            report.added_to_playlist += 1
        session.commit()
        if progress:
            progress(i, total, entry.get("title") or vid)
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
    return import_entries(session, cfg, entries, playlist, progress)
