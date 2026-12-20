"""What is in your YouTube playlists or in the library folder, but not in the library (the database).

Four things belong together: the video in the YouTube playlist, the song's video in the database, the link in the
file's tags, and the file. The database decides:
- `check_files`: an audio file in the library folder that no song has is listed; a song's file whose link isn't
  the song's video gets the right one written. Only reads the disk.
- `check_playlists`: keeps which videos each imported YouTube playlist has; known videos get their state (gone,
  back). One listing per playlist.
The Import page shows (`listed`, compared anew each time) the files and videos no song has, and the songs that
aren't in the LibSync playlist of their YouTube playlist (you removed them). Nothing is imported by itself.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from pathlib import Path
from typing import Callable

from sqlalchemy.orm import defer
from sqlmodel import Session, func, select

from music_organizer import recycle
from music_organizer.config import Config
from music_organizer.db.models import AudioFile, Playlist, PlaylistEntry, Source, Track, Untracked, utcnow
from music_organizer.importers.files import link_in, names_in
from music_organizer.importers.youtube_playlist import ImportReport, fetch_playlist, found_only, update_known
from music_organizer.metadata.artists import split_artists
from music_organizer.metadata.romaji import fold
from music_organizer.metadata.tagger import AUDIO_EXTENSIONS, read_tags, remove_empty_dirs
from music_organizer.metadata.title_parser import parse_title
from music_organizer.services.library import create_playlist, preferred_source, sync_track_file
from music_organizer.sources import youtube_account
from music_organizer.sources.ytdlp import entry_is_dead

log = logging.getLogger("libsync")
Progress = Callable[[int, int, str], None]
CHECK_AGAIN = timedelta(hours=6)  # an automatic check reads a playlist again after this long


# ---------- the library folder ----------

def audio_files(root: Path) -> dict[str, os.stat_result]:
    """Every audio file in the library folder by its relative path. Hidden folders and files are left out
    (.libsync, Syncthing's .stversions, a download being filed)."""
    out: dict[str, os.stat_result] = {}

    def walk(folder: str, rel: str) -> None:
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return
        for e in entries:
            if e.name.startswith("."):
                continue
            if e.is_dir(follow_symlinks=False):
                walk(e.path, f"{rel}{e.name}/")
            elif e.name.lower().endswith(AUDIO_EXTENSIONS):
                out[rel + e.name] = e.stat()
    walk(str(root), "")
    return out


def check_files(session: Session, cfg: Config, progress: Progress = lambda *_: None) -> tuple[int, int]:
    """(audio files no song has, files whose link was corrected)."""
    on_disk = audio_files(cfg.library_path)
    ours = {f.path.lower(): f for f in session.exec(select(AudioFile))}
    rows = {r.key: r for r in session.exec(select(Untracked).where(Untracked.kind == "file"))}
    unknown = {rel: st for rel, st in on_disk.items() if rel.lower() not in ours}
    for key, row in rows.items():
        if key not in unknown:
            session.delete(row)
    for rel, st in unknown.items():
        stamp = f"{st.st_size}:{st.st_mtime_ns}"
        row = rows.get(rel) or Untracked(kind="file", key=rel)
        if row.stamp == stamp:
            continue
        try:
            tags = read_tags(cfg.library_path / rel)
        except Exception:  # noqa: BLE001 - not an audio file after all (or still being copied: next time)
            if row.id:
                session.delete(row)
            continue
        row.title, row.artist = names_in(tags, Path(rel).stem)
        row.duration, row.link, row.stamp = tags.duration, link_in(tags), stamp
        session.add(row)
    session.commit()
    fixed = 0
    known = [(f, rel) for rel in on_disk if (f := ours.get(rel.lower())) is not None]
    for i, (f, rel) in enumerate(known, start=1):
        if i % 20 == 1:
            progress(i, len(known), rel)
        fixed += _fix_link(session, cfg, f)
    found = session.exec(select(func.count()).select_from(Untracked).where(Untracked.kind == "file")).one()
    return found, fixed


def _fix_link(session: Session, cfg: Config, f: AudioFile) -> bool:
    """The link in a song's file is the link of the song's video; the database is right."""
    track, path = session.get(Track, f.track_id), f.path
    src = preferred_source(session, track)
    try:
        if read_tags(cfg.library_path / path).source_id == (f"{src.platform}:{src.external_id}" if src else ""):
            return False
        sync_track_file(session, track, cfg)
        session.commit()
        return True
    except Exception as e:  # noqa: BLE001 - open in a player, damaged: the next check tries again
        session.rollback()
        log.warning("The link in %s couldn't be checked: %s", path, e)
        return False


# ---------- the YouTube playlists ----------

@dataclass
class PlaylistsReport:
    playlists: int = 0
    newly_dead: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)


def due(pl: Playlist) -> bool:
    """Was the playlist last compared with YouTube more than CHECK_AGAIN ago (or never)?"""
    return pl.checked_at is None or pl.video_count is None or utcnow() - pl.checked_at.replace(tzinfo=timezone.utc) > CHECK_AGAIN


def check_playlists(session: Session, cfg: Config, progress: Progress = lambda *_: None,
                    only_due: bool = False) -> PlaylistsReport:
    report = PlaylistsReport()
    playlists = list(session.exec(select(Playlist).where(Playlist.origin_url != "").order_by(Playlist.name)))
    if only_due:
        playlists = [pl for pl in playlists if due(pl)]
    for i, pl in enumerate(playlists):
        progress(i, len(playlists), pl.name)
        try:
            entries = [e for e in fetch_playlist(pl.origin_url, cfg).get("entries") or [] if e and e.get("id")]
        except Exception as e:  # noqa: BLE001 - offline, private: what was found before stays
            report.unread.append(f"{pl.name}: {str(e)[:120]}")
            continue
        report.newly_dead += compare(session, pl, entries)
        session.commit()
        report.playlists += 1
    return report


_KEPT = ("id", "title", "channel", "uploader", "channel_id", "duration", "description", "availability", "view_count",
         "upload_date")


def compare(session: Session, pl: Playlist, entries: list[dict]) -> list[str]:
    """Keep which videos a playlist has, as YouTube lists it now, and the state of the videos the library knows.
    Returns the songs whose video is newly gone."""
    sources = {s.external_id: s for s in session.exec(select(Source).where(Source.platform == "youtube"))}
    rows = {r.key: r for r in session.exec(select(Untracked).where(Untracked.kind == "video"))}
    changes = ImportReport()
    found = {entry["id"]: entry for entry in entries}
    for vid, entry in found.items():
        src = sources.get(vid)
        if src is not None and not found_only(src):
            update_known(session, src, entry, changes)
    for vid, row in rows.items():
        if vid not in found and pl.id in row.playlist_ids:  # left the playlist
            row.playlist_ids = [p for p in row.playlist_ids if p != pl.id]
            if row.playlist_ids:
                session.add(row)
            else:
                session.delete(row)
    for vid, entry in found.items():
        row = rows.get(vid) or Untracked(kind="video", key=vid)
        row.dead = entry_is_dead(entry)[0]
        if not row.dead:  # gone since the last check: its title stays known
            row.title = entry.get("title") or ""
            row.artist = entry.get("channel") or entry.get("uploader") or ""
            row.duration = entry.get("duration")
        thumbs = [t for t in entry.get("thumbnails") or [] if t.get("url")]
        row.entry = {k: entry[k] for k in _KEPT if entry.get(k) not in (None, "")} | {"thumbnails": thumbs[-1:]}
        if pl.id not in row.playlist_ids:
            row.playlist_ids = [*row.playlist_ids, pl.id]
        session.add(row)
    pl.checked_at, pl.video_count = utcnow(), len(found)
    session.add(pl)
    return changes.newly_dead


# ---------- "Delete" on the Import page ----------

def delete_file(session: Session, cfg: Config, row: Untracked) -> None:
    """An untracked file into the Recycle Bin. Only exactly the file that was listed, and never a song's."""
    root, path = cfg.library_path.resolve(), (cfg.library_path / row.key).resolve()
    if path.exists():
        if root not in path.parents or session.exec(
                select(AudioFile.id).where(func.lower(AudioFile.path) == row.key.lower())).first():
            raise ValueError("it belongs to a song of the library now")
        st = path.stat()
        if row.stamp != f"{st.st_size}:{st.st_mtime_ns}":
            raise ValueError("the file was changed since the last check: check again first")
        recycle.recycle(path)
        remove_empty_dirs(path.parent, stop=root)
    session.delete(row)


def delete_video(session: Session, cfg: Config, item: Item, read: dict[int, dict[str, list[str]]]) -> None:
    """An untracked video out of the YouTube playlists it is listed for. read: the playlists asked about so far.
    Raises youtube_account.AccountError."""
    for pl in item.playlists:
        if pl.id not in read:
            read[pl.id] = youtube_account.playlist_items(cfg, pl.origin_url)
        youtube_account.remove_video(cfg, read[pl.id].pop(item.row.key, []))
        item.row.playlist_ids = [p for p in item.row.playlist_ids if p != pl.id]
        session.add(item.row)
        session.commit()  # done on YouTube: kept whatever happens to the next playlist
    if not item.row.playlist_ids:
        session.delete(item.row)


# ---------- the list on the Import page ----------

@dataclass
class Item:
    row: Untracked
    playlists: list[Playlist] = field(default_factory=list)  # a video: the YouTube playlists it is in and the song isn't
    song: Track | None = None  # the song of the library it belongs to, or looks like
    # "" new | fileless (becomes that song's file) | double (that song has its file) | upload (found before as another
    # upload of that song) | removed (that song isn't in those playlists) | maybe (a song with the same names)
    what: str = ""

    @property
    def can_import(self) -> bool:
        return self.what != "double"


def listed(session: Session, cfg: Config, names: bool = True) -> list[Item]:
    """What the checks found and the library still doesn't have. names: also look for songs with the same names
    (the number in the navigation bar doesn't need that)."""
    rows = list(session.exec(select(Untracked).options(defer(Untracked.entry)).order_by(Untracked.kind.desc(), Untracked.id)))
    if not rows:
        return []
    ids = {r.key if r.kind == "video" else r.link.partition(":")[2] for r in rows}
    sources = {s.external_id: s for s in session.exec(select(Source).where(Source.platform == "youtube"))
               if s.external_id in ids}
    files = {f.track_id: f for f in session.exec(select(AudioFile))}
    paths = {f.path.lower() for f in files.values()}
    playlists = {p.id: p for p in session.exec(select(Playlist).where(Playlist.origin_url != ""))}
    members = set(session.exec(select(PlaylistEntry.playlist_id, PlaylistEntry.track_id)))
    by_title: dict[str, list[Track]] = {}
    if names:
        for t in session.exec(select(Track)):
            by_title.setdefault(fold(t.title), []).append(t)
    out = []
    for row in rows:
        src = sources.get(row.key if row.kind == "video" else row.link.partition(":")[2])
        item = Item(row, [playlists[p] for p in row.playlist_ids if p in playlists])
        in_library = src is not None and not found_only(src)
        if row.kind == "video":
            if in_library:
                item.playlists = [p for p in item.playlists if (p.id, src.track_id) not in members]
                item.song, item.what = session.get(Track, src.track_id), "removed"
            if not item.playlists:
                continue  # in the library, in all its playlists / its playlist was deleted
            if not in_library and src is not None and not src.rejected:
                item.song, item.what = session.get(Track, src.track_id), "upload"
        else:
            if row.key.lower() in paths:
                continue
            if in_library:
                f = files.get(src.track_id)
                item.song = session.get(Track, src.track_id)
                item.what = "double" if f is not None and (cfg.library_path / f.path).exists() else "fileless"
        if item.song is None and names:
            item.song = _twin(by_title, row)
            item.what = "maybe" if item.song else ""
        out.append(item)
    return out


def count(session: Session, cfg: Config) -> int:
    """How many wait to be imported (the number at "Import" in the navigation bar)."""
    return sum(1 for item in listed(session, cfg, names=False) if item.can_import)


def _twin(by_title: dict[str, list[Track]], row: Untracked) -> Track | None:
    """A song of the library with the same title and variant and an artist in common: probably the same song."""
    p = parse_title(row.title, row.artist if row.kind == "video" else "")
    artists = {fold(a) for a in split_artists(p.artist)}
    if row.kind == "file":
        artists |= {fold(a) for a in split_artists(row.artist)}
    title = fold(p.title)
    return next((t for t in by_title.get(title, []) if title and t.variant == p.variant
                 and artists & {fold(a) for a in split_artists(t.artist)}), None)


def same_names(session: Session, track: Track) -> Track | None:
    """Another song of the library with the same title and variant and an artist in common."""
    title, artists = fold(track.title), {fold(a) for a in split_artists(track.artist)}
    return next((t for t in session.exec(select(Track).where(Track.variant == track.variant, Track.id != track.id))
                 if title and fold(t.title) == title and artists & {fold(a) for a in split_artists(t.artist)}), None)


def playlist_named(session: Session, name: str) -> Playlist:
    """The playlist with that name, made if there is none."""
    found = session.exec(select(Playlist).where(func.lower(Playlist.name) == name.strip().lower())).first()
    return found or create_playlist(session, name)
