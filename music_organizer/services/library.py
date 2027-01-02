"""Keeping files on disk in sync with the database, plus playlist membership operations."""
from __future__ import annotations

from pathlib import Path, PurePosixPath

from sqlalchemy import func
from sqlmodel import Session, select, or_

from music_organizer import safe_files
from music_organizer.config import Config, get_data_dir
from music_organizer.db.models import Action, AudioFile, ChangeLog, DuplicatePair, Playlist, PlaylistEntry, Source, Track, Untracked
from music_organizer.metadata.covers import forget_kept
from music_organizer.services import file_info
from music_organizer.metadata.tagger import (
    PLAYLIST_SEP, TagData, move_file, render_relative_path, unique_relative_path, write_tags,
)


# ---------- queries ----------

def audio_file_for(session: Session, track_id: int) -> AudioFile | None:
    return session.exec(select(AudioFile).where(AudioFile.track_id == track_id)).first()


def preferred_source(session: Session, track: Track) -> Source | None:
    if track.preferred_source_id:
        src = session.get(Source, track.preferred_source_id)
        if src is not None:
            return src
    return session.exec(select(Source).where(Source.track_id == track.id, Source.rejected == False,  # noqa: E712
                                             Source.suggested == False)  # noqa: E712
                        .order_by(Source.alive.desc(), Source.id)).first()


def names_source(session: Session, track: Track) -> Source | None:
    """The source the song's names come from ("what the video says"). Usually the preferred one; when that is a
    replacement for a dead source, the song's own video: the first source that isn't a replacement, a suggestion
    or marked as wrong source and whose title is known (from its snapshot, also when the video is gone)."""
    src = preferred_source(session, track)
    if src is None or not src.replacement:
        return src
    own = session.exec(select(Source).where(Source.track_id == track.id, Source.rejected == False,  # noqa: E712
                                            Source.suggested == False, Source.replacement == False,  # noqa: E712
                                            Source.title != "").order_by(Source.origin != "", Source.id)).first()
    return own or src


def playlists_of(session: Session, track_id: int) -> list[Playlist]:
    return list(session.exec(
        select(Playlist).join(PlaylistEntry, PlaylistEntry.playlist_id == Playlist.id)
        .where(PlaylistEntry.track_id == track_id).order_by(Playlist.name)
    ))


def playlist_names_for(session: Session, track_id: int) -> list[str]:
    return [p.name for p in playlists_of(session, track_id)]


def playlist_tracks(session: Session, playlist_id: int) -> list[tuple[PlaylistEntry, Track]]:
    return list(session.exec(
        select(PlaylistEntry, Track).join(Track, Track.id == PlaylistEntry.track_id)
        .where(PlaylistEntry.playlist_id == playlist_id).order_by(PlaylistEntry.position, PlaylistEntry.id)
    ))


# ---------- files ----------

def tag_data_for(session: Session, track: Track) -> TagData:
    src, f = preferred_source(session, track), audio_file_for(session, track.id)
    cover = None
    if track.cover_path:
        cover_file = get_data_dir() / track.cover_path
        if cover_file.exists():
            cover = cover_file.read_bytes()
    return TagData(
        title=track.title, artist=track.artist, album=track.series, genre=track.category,
        year=track.year, variant=track.variant,
        source_url=src.url if src else "", source_id=f"{src.platform}:{src.external_id}" if src else "",
        playlists=playlist_names_for(session, track.id), cover_jpeg=cover,
        info=file_info.pack(session, track, src, f), normalized=file_info.normalized(f),
    )


def sync_track_file(session: Session, track: Track, cfg: Config) -> AudioFile | None:
    """Rename/move the track's file to match its metadata and rewrite its tags."""
    f = audio_file_for(session, track.id)
    if f is None:
        return None
    lib = cfg.library_path
    if not (lib / f.path).exists():
        return f  # missing on disk; shown in UI, nothing to rewrite
    ext = PurePosixPath(f.path).suffix
    taken = {p.lower() for p in session.exec(select(AudioFile.path).where(AudioFile.track_id != track.id))}
    new_rel = unique_relative_path(render_relative_path(track, cfg, ext), taken, track.id).as_posix()
    new_rel = _not_over_another_file(lib, f.path, new_rel, track.id)
    with safe_files.all_or_nothing():  # (the tags fail: it has its old name again)
        safe_files.on_failure(lambda old=f.path: setattr(f, "path", old))
        move_file(lib, f.path, new_rel)
        f.path = new_rel
        data = tag_data_for(session, track)
        write_tags(lib / new_rel, data)
        f.tagged_playlists = PLAYLIST_SEP.join(data.playlists)
        f.size = (lib / new_rel).stat().st_size
    session.add(f)
    return f


def _not_over_another_file(lib: Path, old_rel: str, new_rel: str, track_id: int) -> str:
    """A file LibSync doesn't know (yet) may already have that name: it is never overwritten."""
    target, n = lib / new_rel, 1
    while target.exists() and not target.samefile(lib / old_rel):
        stem = Path(new_rel).stem.removesuffix(f" [{track_id}]")
        target = (lib / new_rel).with_name(f"{stem} [{track_id}{'' if n == 1 else f'-{n}'}]{target.suffix}")
        n += 1
    return target.relative_to(lib).as_posix()


def file_exists(cfg: Config, f: AudioFile | None) -> bool:
    return f is not None and (cfg.library_path / f.path).exists()


def absolute_path(cfg: Config, f: AudioFile) -> Path:
    return cfg.library_path / f.path


# ---------- playlists ----------

class PlaylistError(ValueError):
    pass


def create_playlist(session: Session, name: str, origin_url: str = "") -> Playlist:
    name = name.strip()
    if not name:
        raise PlaylistError("Playlist name is required")
    if session.exec(select(Playlist).where(func.lower(Playlist.name) == name.lower())).first():
        raise PlaylistError(f"A playlist called '{name}' already exists")
    pl = Playlist(name=name, origin_url=origin_url)
    session.add(pl)
    session.flush()
    return pl


def free_playlist_name(session: Session, name: str) -> str:
    """The name, or "name (2)", "name (3)", ... if there is a playlist called that."""
    name = name.strip()
    taken = {n.lower() for n in session.exec(select(Playlist.name))}
    candidate, n = name, 2
    while candidate.lower() in taken:
        candidate, n = f"{name} ({n})", n + 1
    return candidate


def rename_playlist(session: Session, playlist: Playlist, name: str) -> None:
    name = name.strip()
    other = session.exec(select(Playlist).where(func.lower(Playlist.name) == name.lower(),
                                                Playlist.id != playlist.id)).first()
    if not name or other:
        raise PlaylistError("Name is empty or already used")
    playlist.name = name
    session.add(playlist)


def add_to_playlist(session: Session, playlist_id: int, track_id: int) -> bool:
    exists = session.exec(select(PlaylistEntry).where(PlaylistEntry.playlist_id == playlist_id,
                                                      PlaylistEntry.track_id == track_id)).first()
    if exists:
        return False
    last = session.exec(select(func.max(PlaylistEntry.position)).where(PlaylistEntry.playlist_id == playlist_id)).one()
    session.add(PlaylistEntry(playlist_id=playlist_id, track_id=track_id, position=(last or 0) + 1))
    return True


def remove_from_playlist(session: Session, playlist_id: int, track_id: int) -> None:
    entry = session.exec(select(PlaylistEntry).where(PlaylistEntry.playlist_id == playlist_id,
                                                     PlaylistEntry.track_id == track_id)).first()
    if entry:
        session.delete(entry)


def delete_song(session: Session, track: Track) -> None:
    """The song and everything kept about it leave the database, and its cover. Its file stays where it is: like its
    video in a YouTube playlist, it is an untracked song then (services/untracked.py)."""
    track.preferred_source_id = None
    for model in (PlaylistEntry, ChangeLog, Action, AudioFile, Source):  # (a file names its source: files first)
        for row in session.exec(select(model).where(model.track_id == track.id)):
            session.delete(row)
        session.flush()
    for pair in session.exec(select(DuplicatePair).where(or_(DuplicatePair.a_id == track.id, DuplicatePair.b_id == track.id))):
        session.delete(pair)
    session.flush()
    for cover in {track.cover_path, f"covers/{track.id}.jpg"} - {None}:  # (the next song may get the same id)
        (get_data_dir() / cover).unlink(missing_ok=True)
    forget_kept(get_data_dir(), track.id)
    from music_organizer.services import aliases  # noqa: PLC0415
    aliases.forget_song(session, track.id)  # its titles (the next song may get the same id)
    session.delete(track)


def reorder_playlist(session: Session, playlist_id: int, track_ids: list[int]) -> None:
    """The playlist's songs in the given order. Songs not named (added meanwhile) keep their order, at the end;
    ids that aren't in the playlist are ignored."""
    entries = [e for e, _ in playlist_tracks(session, playlist_id)]
    place = {tid: i for i, tid in enumerate(dict.fromkeys(track_ids))}
    entries.sort(key=lambda e: place.get(e.track_id, len(place)))  # stable: the rest stays as it was
    for pos, e in enumerate(entries, start=1):
        e.position = pos
        session.add(e)


def forget_playlist(session: Session, playlist: Playlist) -> None:
    """Forget which videos its YouTube playlist has."""
    for row in session.exec(select(Untracked).where(Untracked.kind == "video")):
        if playlist.id in row.playlist_ids:
            row.playlist_ids = [p for p in row.playlist_ids if p != playlist.id]
            session.add(row) if row.playlist_ids else session.delete(row)


def delete_playlist(session: Session, playlist: Playlist) -> None:
    for e in session.exec(select(PlaylistEntry).where(PlaylistEntry.playlist_id == playlist.id)):
        session.delete(e)
    forget_playlist(session, playlist)  # (the id is used again)
    session.flush()  # entries must be gone before the playlist (FK); no ORM relationship orders this for us
    session.delete(playlist)
