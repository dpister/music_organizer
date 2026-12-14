"""Publish playlists so any player can use them, while each song is stored once.

1. .m3u files (UTF-8) with paths relative to the file (PC players + Android: Musicolet, Poweramp, ...)
2. PLAYLISTS / Grouping tag inside every file (rebuild playlists from tags if needed)
"""
from __future__ import annotations

import os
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


@dataclass
class ExportReport:
    playlists_written: int = 0
    entries_written: int = 0
    missing_files: int = 0
    tags_updated: int = 0
    stale_removed: list[str] = field(default_factory=list)


def _is_ours(path: Path) -> bool:
    """Did LibSync write this playlist file? Only those are ever deleted."""
    try:
        return M3U_MARKER in path.read_text(encoding="utf-8", errors="ignore").splitlines()[:2]
    except OSError:
        return False


def export_all(session: Session, cfg: Config) -> ExportReport:
    report = ExportReport()
    lib = cfg.library_path
    lib.mkdir(parents=True, exist_ok=True)
    playlist_dir = (lib / cfg.playlist_dir) if cfg.playlist_dir.strip() else lib
    playlist_dir.mkdir(parents=True, exist_ok=True)
    playlists = list(session.exec(select(Playlist).order_by(Playlist.name)))

    # 1. m3u
    written: set[str] = set()
    for pl in playlists:
        fname = f"{sanitize_component(pl.name)}.m3u"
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

    # Files of removed or renamed playlists, and the .m3u8 files earlier versions wrote
    for old in [*playlist_dir.glob("*.m3u"), *playlist_dir.glob("*.m3u8")]:
        if old.name.lower() not in written and _is_ours(old):
            old.unlink()
            report.stale_removed.append(old.name)

    # 2. playlist tags (only rewrite files whose membership changed)
    for f in session.exec(select(AudioFile)):
        desired = PLAYLIST_SEP.join(playlist_names_for(session, f.track_id))
        if desired != f.tagged_playlists and (lib / f.path).exists():
            sync_track_file(session, session.get(Track, f.track_id), cfg)
            report.tags_updated += 1

    session.commit()
    return report
