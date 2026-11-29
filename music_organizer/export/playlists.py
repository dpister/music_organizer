"""Publish playlists so any player can use them, while each song is stored once.

1. .m3u8 files with relative paths (PC players + Android: Musicolet, Poweramp, ...)
2. PLAYLISTS / Grouping tag inside every file (rebuild playlists from tags if needed)
3. optional hardlink folders (PC only) for players that only understand folders
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from sqlmodel import Session, select

from music_organizer.config import Config
from music_organizer.db.models import AudioFile, Playlist, Track
from music_organizer.metadata.tagger import PLAYLIST_SEP, sanitize_component
from music_organizer.services.library import (
    audio_file_for, playlist_names_for, playlist_tracks, preferred_source, sync_track_file,
)

M3U_MARKER = "#MUSIC-ORGANIZER"
FOLDER_VIEW_MARKER = ".music-organizer-folder-view"


@dataclass
class ExportReport:
    playlists_written: int = 0
    entries_written: int = 0
    missing_files: int = 0
    tags_updated: int = 0
    stale_removed: list[str] = field(default_factory=list)
    folder_view: str = "disabled"


def export_all(session: Session, cfg: Config) -> ExportReport:
    report = ExportReport()
    lib = cfg.library_path
    lib.mkdir(parents=True, exist_ok=True)
    playlist_dir = (lib / cfg.playlist_dir) if cfg.playlist_dir.strip() else lib
    playlist_dir.mkdir(parents=True, exist_ok=True)
    playlists = list(session.exec(select(Playlist).order_by(Playlist.name)))

    # 1. m3u8
    written: set[str] = set()
    for pl in playlists:
        fname = f"{sanitize_component(pl.name)}.m3u8"
        lines = ["#EXTM3U", M3U_MARKER, f"#PLAYLIST:{pl.name}"]
        for _entry, track in playlist_tracks(session, pl.id):
            f = audio_file_for(session, track.id)
            if f is None or not (lib / f.path).exists():
                report.missing_files += 1
                continue
            src = preferred_source(session, track)
            dur = int(src.duration) if src and src.duration else -1
            rel = Path(os.path.relpath(lib / f.path, playlist_dir)).as_posix()
            lines += [f"#EXTINF:{dur},{track.artist or 'Unknown Artist'} - {track.title}", rel]
            report.entries_written += 1
        (playlist_dir / fname).write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.add(fname.lower())
        report.playlists_written += 1

    for old in playlist_dir.glob("*.m3u8"):
        if old.name.lower() in written:
            continue
        try:
            head = old.read_text(encoding="utf-8", errors="ignore").splitlines()[:2]
        except OSError:
            continue
        if M3U_MARKER in head:  # only ever delete files we created
            old.unlink()
            report.stale_removed.append(old.name)

    # 2. playlist tags (only rewrite files whose membership changed)
    for f in session.exec(select(AudioFile)):
        desired = PLAYLIST_SEP.join(playlist_names_for(session, f.track_id))
        if desired != f.tagged_playlists and (lib / f.path).exists():
            sync_track_file(session, session.get(Track, f.track_id), cfg)
            report.tags_updated += 1

    # 3. hardlink folder view
    if cfg.folder_view_path is not None:
        report.folder_view = rebuild_folder_view(session, cfg, playlists)
    session.commit()
    return report


def rebuild_folder_view(session: Session, cfg: Config, playlists: list[Playlist]) -> str:
    errors = cfg.validate()
    if errors:
        return "skipped: " + "; ".join(errors)
    root = cfg.folder_view_path
    lib = cfg.library_path
    marker = root / FOLDER_VIEW_MARKER
    if root.exists() and any(root.iterdir()) and not marker.exists():
        return f"skipped: {root} is not empty and wasn't created by Music Organizer"
    root.mkdir(parents=True, exist_ok=True)
    for child in root.iterdir():  # wipe previous view (hardlinks only; library files are untouched)
        if child.is_dir():
            shutil.rmtree(child)
    marker.write_text("Managed by Music Organizer. Folders here are rebuilt from playlists; "
                      "files are hardlinks to the library.\n", encoding="utf-8")
    links = 0
    for pl in playlists:
        folder = root / sanitize_component(pl.name)
        folder.mkdir(exist_ok=True)
        for pos, (_entry, track) in enumerate(playlist_tracks(session, pl.id), start=1):
            f = audio_file_for(session, track.id)
            if f is None or not (lib / f.path).exists():
                continue
            target = folder / sanitize_component(f"{pos:03d} - {Path(f.path).name}")
            os.link(lib / f.path, target)
            links += 1
    return f"{links} hardlinks in {len(playlists)} folders"
