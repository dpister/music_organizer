"""What is in your YouTube playlists or in the library folder, but not in the library (the database).

Four things belong together: the video in the YouTube playlist, the song's video in the database, the link in the
file's tags, and the file. The database decides:
- `check_files`: an audio file in the library folder that no song has is listed; a song's file whose link isn't
  the song's video gets the right one written. Only reads the disk.
- `check_playlists`: keeps which videos each imported YouTube playlist has; known videos get their state (gone,
  back). One listing per playlist.
The Import page shows (`listed`, compared anew each time) the files and videos no song has, the songs that
aren't in the LibSync playlist of their YouTube playlist (you removed them), and the videos whose song uses another
one now ("Replace source link locally"). Nothing is imported by itself. `replace_on_youtube` swaps a song's video in the
YouTube playlist.
"""
from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from pathlib import Path
from typing import Callable

from sqlalchemy.orm import defer
from sqlmodel import Session, func, select

from music_organizer import recycle, safe_files
from music_organizer.config import Config
from music_organizer.db.models import AudioFile, Playlist, PlaylistEntry, Source, Track, Untracked, utcnow
from music_organizer.importers.files import link_in, names_in
from music_organizer.importers.youtube_playlist import ImportReport, PlaylistGone, fetch_playlist, found_only, update_known
from music_organizer.metadata.romaji import fold
from music_organizer.metadata.tagger import AUDIO_EXTENSIONS, read_tags, remove_empty_dirs
from music_organizer.metadata.title_parser import parse_title
from music_organizer.services import file_info, history, jobs, replay
from music_organizer.services.duplicates import Names
from music_organizer.services.file_types import STAYS
from music_organizer.services.library import create_playlist, forget_playlist, preferred_source, sync_track_file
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
    """(audio files no song has, files whose tags were corrected)."""
    safe_files.remove_left_over(cfg.library_path)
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
        row.also = [v for v in file_info.youtube_ids(file_info.unpack(tags.info)) if f"youtube:{v}" != row.link]
        session.add(row)
    session.commit()
    fixed = 0
    known = [(f, rel) for rel in on_disk if (f := ours.get(rel.lower())) is not None]
    for i, (f, rel) in enumerate(known, start=1):
        if i % 20 == 1:
            progress(i, len(known), rel)
        fixed += refresh_tags(session, cfg, f)
    found = session.exec(select(func.count()).select_from(Untracked).where(Untracked.kind == "file")).one()
    return found, fixed


def refresh_tags(session: Session, cfg: Config, f: AudioFile) -> bool:
    """The link in a song's file is the link of the song's video, and what LibSync notes in it (file_info.py) is what the
    database says now. Written again if not: the database is right. Commits."""
    track, path = session.get(Track, f.track_id), f.path
    src = preferred_source(session, track)
    try:
        tags = read_tags(cfg.library_path / path)
        if (tags.source_id, tags.info) == (file_info.key(src) if src else "", file_info.pack(session, track, src, f)):
            return False
        sync_track_file(session, track, cfg)
        session.commit()
        return True
    except Exception as e:  # noqa: BLE001 - open in a player, damaged: the next check tries again
        session.rollback()
        log.warning("The tags of %s couldn't be checked: %s", path, e)
        return False


# ---------- the YouTube playlists ----------

@dataclass
class PlaylistsReport:
    newly_dead: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)  # private or deleted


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
            entries, gone = [e for e in fetch_playlist(pl.origin_url, cfg).get("entries") or [] if e and e.get("id")], False
        except PlaylistGone:  # a local playlist, until it can be read again
            entries, gone = [], True
            report.gone.append(pl.name)
        except Exception as e:  # noqa: BLE001 - offline, private: what was found before stays
            report.unread.append(f"{pl.name}: {str(e)[:120]}")
            continue
        report.newly_dead += compare(session, pl, entries)
        pl.gone = gone
        session.commit()
    return report


_KEPT = ("id", "title", "channel", "uploader", "channel_id", "duration", "description", "availability", "view_count",
         "upload_date")


def _kept(entry: dict) -> dict:
    """What an Untracked video keeps of a playlist entry: the filled-in _KEPT fields and the largest thumbnail."""
    thumbs = [t for t in entry.get("thumbnails") or [] if t.get("url")]
    return {k: entry[k] for k in _KEPT if entry.get(k) not in (None, "")} | {"thumbnails": thumbs[-1:]}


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
        row.entry = _kept(entry)
        if pl.id not in row.playlist_ids:
            row.playlist_ids = [*row.playlist_ids, pl.id]
        session.add(row)
    pl.checked_at, pl.video_count, pl.gone = utcnow(), len(found), False
    session.add(pl)
    return changes.newly_dead


def change_link(session: Session, pl: Playlist, url: str) -> None:
    """Another YouTube playlist for this one (moved to another account, a copy), or none (""). What the old one had is
    forgotten; the next check reads the new one. Raises ValueError. Commits nothing."""
    url = url.strip()
    new, old = youtube_account.playlist_id(url), youtube_account.playlist_id(pl.origin_url)
    if url and not new:
        raise ValueError("That isn't the link of a YouTube playlist (youtube.com/playlist?list=…)")
    if url and new == old:
        return
    for other in session.exec(select(Playlist).where(Playlist.origin_url != "", Playlist.id != pl.id)):
        if new and youtube_account.playlist_id(other.origin_url) == new:
            raise ValueError(f"“{other.name}” already has that link")
    forget_playlist(session, pl)
    pl.origin_url = f"https://www.youtube.com/playlist?list={new}" if new else ""
    pl.checked_at, pl.video_count, pl.gone = None, None, False
    session.add(pl)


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
            raise ValueError("the audio file was changed since the last check: check again first")
        recycle.recycle(path)
        remove_empty_dirs(path.parent, stop=root)
    session.delete(row)


def delete_video(session: Session, cfg: Config, item: Item, read: dict[int, dict[str, list[str]]],
                 refused: dict[int, str]) -> tuple[list[str], list[str]]:
    """An untracked video out of the YouTube playlists it is listed for, not out of those of another channel: it stays
    listed for them. read: the playlists asked about so far; refused: those YouTube refused to change, and what it said
    (not tried again). Returns (the playlists it left, what YouTube refused). Raises youtube_account.AccountError if
    YouTube would refuse the others too."""
    done, problems = [], []
    for pl in item.playlists:
        if youtube_account.of_another_channel(cfg, pl.origin_url):
            continue
        if pl.id in refused:
            problems.append(f"{pl.name}: {refused[pl.id]}")
            continue
        try:
            with playlist_lock(pl.id):
                if pl.id not in read:
                    read[pl.id] = youtube_account.playlist_items(cfg, pl.origin_url)
                youtube_account.remove_video(cfg, read[pl.id].get(item.row.key, []))
                read[pl.id].pop(item.row.key, None)
        except youtube_account.AccountError as e:
            if not e.refused:
                raise
            refused[pl.id] = str(e)
            problems.append(f"{pl.name}: {e}")
            continue
        done.append(pl.name)
        item.row.playlist_ids = [p for p in item.row.playlist_ids if p != pl.id]
        session.add(item.row)
        session.commit()  # done on YouTube: kept whatever happens to the next playlist
    if not item.row.playlist_ids:
        session.delete(item.row)
    return done, problems


# ---------- a song's video and its YouTube playlists ----------

def on_youtube(session: Session, track: Track) -> dict[str, list[int]]:
    """The song's videos that are in your YouTube playlists (as the last check found them): {video id: playlist ids}.
    Not the ones you said are another song, nor mere suggestions."""
    return {key: list(ids or []) for key, ids in session.exec(
        select(Untracked.key, Untracked.playlist_ids).join(Source, Source.external_id == Untracked.key)
        .where(Untracked.kind == "video", Source.track_id == track.id, Source.platform == "youtube",
               Source.rejected == False, Source.suggested == False)).all()}  # noqa: E712


def youtube_playlists(session: Session, track: Track) -> list[Playlist]:
    """The LibSync playlists of the YouTube playlists that have the song's video."""
    src = preferred_source(session, track)
    ids = on_youtube(session, track).get(src.external_id, []) if src is not None else []
    return [p for pid in ids if (p := session.get(Playlist, pid)) is not None and p.origin_url]


def mismatch(session: Session, src: Source | None, playlists: list[Playlist],
             places: dict[str, list[int]]) -> tuple[list[Playlist], list[Playlist]]:
    """Where LibSync and YouTube disagree about the song's video: (the song's playlists that come from YouTube and
    don't have it there, YouTube playlists that have it, or a video it had before, although the song isn't in them in
    LibSync).
    playlists: the song's; places: on_youtube."""
    there = places.get(src.external_id, []) if src is not None and src.platform == "youtube" else []
    mine = {p.id for p in playlists}
    missing = [p for p in playlists if not p.only_here and p.video_count is not None and p.id not in there]
    anywhere = dict.fromkeys(pid for ids in places.values() for pid in ids)
    left = [p for pid in anywhere if pid not in mine and (p := session.get(Playlist, pid)) is not None and p.origin_url]
    return missing, left


def own_videos(session: Session, track: Track) -> list[str]:
    """The ids of the song's YouTube videos: the one in use and the ones before it."""
    return list(session.exec(select(Source.external_id).where(
        Source.track_id == track.id, Source.platform == "youtube", Source.rejected == False,  # noqa: E712
        Source.suggested == False)))  # noqa: E712


def change_on_youtube(session: Session, cfg: Config, pl: Playlist, video_id: str, add: bool,
                      places: dict[str, list[tuple[str, int]]], position: int | None = None) -> None:
    """Put a video into a YouTube playlist (at the end, or at `position`) or take it out, and note it here. places: what
    is in the playlist (youtube_account.playlist_places), kept up to date. Raises youtube_account.AccountError."""
    if add:
        if video_id not in places:
            youtube_account.insert_video(cfg, pl.origin_url, video_id, position)
            places[video_id] = []
        src = session.exec(select(Source).where(Source.platform == "youtube", Source.external_id == video_id)).first()
        if src is not None:
            _now_in(session, pl, src)
    else:
        youtube_account.remove_video(cfg, [item_id for item_id, _at in places.get(video_id, [])])
        places.pop(video_id, None)
        row = session.exec(select(Untracked).where(Untracked.kind == "video", Untracked.key == video_id)).first()
        if row is not None:
            row.playlist_ids = [p for p in row.playlist_ids if p != pl.id]
            session.add(row) if row.playlist_ids else session.delete(row)
    session.commit()


def replaceable(session: Session, track: Track, new: Source | None = None) -> list[tuple[Playlist, list[Untracked]]]:
    """The YouTube playlists of the song that still have another of its videos than `new`, with those videos: there
    "Replace Video on YouTube" can swap it. (A video you said is another song is never touched.)"""
    old = {s.external_id for s in session.exec(select(Source).where(Source.track_id == track.id, Source.platform == "youtube"))
           if not s.rejected and not s.suggested and (new is None or s.id != new.id)}
    if not old:
        return []
    rows = list(session.exec(select(Untracked).where(Untracked.kind == "video", Untracked.key.in_(old))))
    out = []
    for pl in session.exec(select(Playlist).join(PlaylistEntry, PlaylistEntry.playlist_id == Playlist.id)
                           .where(PlaylistEntry.track_id == track.id, Playlist.origin_url != "").order_by(Playlist.name)):
        there = [r for r in rows if pl.id in r.playlist_ids]
        if there:
            out.append((pl, there))
    return out


_playlist_locks: dict[int, threading.RLock] = {}
_playlist_uses: dict[int, int] = {}  # how often each lock was taken
_playlist_locks_guard = threading.Lock()


@contextmanager
def playlist_lock(*playlist_ids: int):
    """Changes to one YouTube playlist, one after another: each reads the playlist (playlist_places) and changes it
    from what it read, so two at once would add a video twice or put one back at a place that moved. Held from the
    reading until its changes are done; changes to other playlists go on meanwhile. Several: taken in order (no two
    callers wait for each other). Waits end when the job is stopped. Never with the database write lock held."""
    ids = sorted(set(playlist_ids))
    with _playlist_locks_guard:
        locks = [_playlist_locks.setdefault(i, threading.RLock()) for i in ids]
    taken = []
    try:
        for lock in locks:
            if not lock.acquire(blocking=False):
                replay.guard("a YouTube playlist another change is busy with")  # (waiting while writing: logged)
                while not lock.acquire(timeout=0.5):
                    jobs.check_stop()
            taken.append(lock)
        for i in ids:
            _playlist_uses[i] = _playlist_uses.get(i, 0) + 1
        yield
    finally:
        for lock in reversed(taken):
            lock.release()


def playlist_uses(playlist_id: int) -> int:
    """How often playlist_lock was taken for it: the same number as before (+1 for your own) means that no other change
    came between."""
    return _playlist_uses.get(playlist_id, 0)


def replace_on_youtube(session: Session, cfg: Config, track: Track, new: Source) -> tuple[list[str], list[str]]:
    """Swap the song's old video for `new` in its YouTube playlists: the new one goes to the old one's place, then
    the old one is taken out (in this order: whatever fails, the song stays in the playlist). Playlists of another
    channel are left alone.
    Returns (playlists that have the new video now, what went wrong)."""
    done, problems = [], []
    if new.platform != "youtube":
        return done, ["Only a YouTube video can be in a YouTube playlist."]
    for pl, rows in replaceable(session, track, new):
        if youtube_account.of_another_channel(cfg, pl.origin_url):
            continue
        with playlist_lock(pl.id):
            done_here, problem = _replace_in(session, cfg, track, new, pl, rows)
        done += done_here
        problems += problem
    return done, problems


def _replace_in(session: Session, cfg: Config, track: Track, new: Source, pl: Playlist,
                rows: list[Untracked]) -> tuple[list[str], list[str]]:
    """replace_on_youtube in one playlist (its lock held)."""
    done, problems = [], []
    try:
        places = youtube_account.playlist_places(cfg, pl.origin_url)
        old = [(row, places.get(row.key, [])) for row in rows]
        if new.external_id not in places:
            if not any(found for _row, found in old):
                raise youtube_account.AccountError("the old video is no longer in it (Import page: Check now)")
            position = min(at for _row, found in old for _id, at in found)
            youtube_account.insert_video(cfg, pl.origin_url, new.external_id, position)
            history.youtube_step(session, track.id, pl.id, new.external_id, "insert", position)
        _now_in(session, pl, new)
        session.commit()  # done on YouTube: kept whatever happens next
        done.append(pl.name)
        for row, found in old:
            youtube_account.remove_video(cfg, [item_id for item_id, _at in found])
            if found:
                history.youtube_step(session, track.id, pl.id, row.key, "remove", min(at for _id, at in found))
            row.playlist_ids = [p for p in row.playlist_ids if p != pl.id]
            session.add(row) if row.playlist_ids else session.delete(row)
            session.commit()
    except youtube_account.AccountError as e:
        session.rollback()
        problems.append(f"{pl.name}: " + (f"the new video was added, but the old one couldn't be removed: {e}"
                                          if pl.name in done else str(e)))
    return done, problems


def _now_in(session: Session, pl: Playlist, src: Source) -> None:
    """LibSync put a video into a YouTube playlist: what the next check would find."""
    row = session.exec(select(Untracked).where(Untracked.kind == "video", Untracked.key == src.external_id)).first()
    if row is None:
        entry = {"id": src.external_id, "title": src.title, "channel": src.uploader, "channel_id": src.channel_id,
                 "duration": src.duration, "description": src.description, "view_count": src.view_count,
                 "upload_date": src.upload_date, "thumbnails": [{"url": src.thumbnail_url}]}
        row = Untracked(kind="video", key=src.external_id, title=src.title, artist=src.uploader, duration=src.duration,
                        entry=_kept(entry))
    if pl.id not in row.playlist_ids:
        row.playlist_ids = [*row.playlist_ids, pl.id]
    session.add(row)


# ---------- the list on the Import page ----------

@dataclass
class Item:
    row: Untracked
    playlists: list[Playlist] = field(default_factory=list)  # a video: the YouTube playlists it is in and the song isn't
    song: Track | None = None  # the song of the library it belongs to, or looks like
    # "" new | fileless (becomes that song's file) | double (that song has its file) | source (found before as another
    # source of that song) | removed (that song isn't in those playlists) | replaced (that song has another video now)
    # | local (that song is local only) | merged (a source of a song merged into that one, which uses another video) | maybe (a song with the same names)
    what: str = ""
    twin: str = ""  # another entry of the list that looks like the same song (the same names)
    other: Untracked | None = None  # imported with it: the file of this video, or the video of this file

    @property
    def file(self) -> Untracked | None:
        """The audio file that is imported."""
        return self.row if self.row.kind == "file" else self.other

    @property
    def converted(self) -> bool:
        """The import converts its audio file (mp3 and opus stay as they are)."""
        f = self.file
        return f is not None and Path(f.key).suffix.lower() not in STAYS

    @property
    def can_import(self) -> bool:
        return self.what not in ("double", "replaced", "merged", "local")

    @property
    def video_id(self) -> str:
        """The video it is, or the one its file names."""
        return self.row.key if self.row.kind == "video" else self.row.link.partition(":")[2]


def listed(session: Session, cfg: Config, names: bool = True) -> list[Item]:
    """What the checks found and the library still doesn't have. names: also look for songs with the same names
    (the number in the navigation bar doesn't need that)."""
    rows = list(session.exec(select(Untracked).options(defer(Untracked.entry)).order_by(Untracked.kind.desc(), Untracked.id)))
    if not rows:
        return []
    ids = {v for r in rows for v in _videos(r)}
    sources = {s.external_id: s for s in session.exec(select(Source).where(Source.platform == "youtube"))
               if s.external_id in ids}
    files = {f.track_id: f for f in session.exec(select(AudioFile))}
    paths = {f.path.lower() for f in files.values()}
    playlists = {p.id: p for p in session.exec(select(Playlist).where(Playlist.origin_url != ""))}
    members = set(session.exec(select(PlaylistEntry.playlist_id, PlaylistEntry.track_id)))
    videos = dict(session.exec(select(Track.id, Track.preferred_source_id)).all())  # the video each song uses
    by_title: dict[str, list[Track]] = {}
    if names:
        for t in session.exec(select(Track)):
            by_title.setdefault(fold(t.title), []).append(t)
    out = []
    for row in rows:
        known = [sources[v] for v in _videos(row) if v in sources]  # (the file's link first, then the song's other videos)
        src = next((s for s in known if not found_only(s)), known[0] if known else None)
        item = Item(row, [playlists[p] for p in row.playlist_ids if p in playlists])
        in_library = src is not None and not found_only(src)
        if row.kind == "video":
            if in_library:
                item.song = session.get(Track, src.track_id)
                used = videos.get(src.track_id) or getattr(preferred_source(session, item.song), "id", None)
                f = files.get(src.track_id)
                if item.song.local_only and f is not None and (cfg.library_path / f.path).exists():
                    item.what = "local"  # in whatever playlist: no video is wanted there
                elif used in (None, src.id):
                    item.playlists = [p for p in item.playlists if (p.id, src.track_id) not in members]
                    item.what = "removed"
                else:
                    item.what = "merged" if src.origin == "merge" else "replaced"
            if not item.playlists:
                continue  # in the library, in all its playlists / its playlist was deleted
            if not in_library and src is not None and not src.rejected:
                item.song, item.what = session.get(Track, src.track_id), "source"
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
    by_video: dict[str, dict[str, Item]] = {}
    for item in out:
        for video_id in _videos(item.row) if item.can_import else ():
            by_video.setdefault(video_id, {}).setdefault(item.row.kind, item)
    for item in out:
        wanted = "file" if item.row.kind == "video" else "video"
        other = next((by_video[v][wanted] for v in _videos(item.row) if wanted in by_video.get(v, {})), None)
        # (a missing file doesn't put its song back into a playlist that you took it out of)
        if other is not None and item.can_import and (item.row.kind == "video" or other.what != "removed"):
            item.other = other.row
    if names:
        _mark_twins(out)
    return out


def _videos(row: Untracked) -> list[str]:
    """The YouTube videos an entry stands for: the video, or the one the file names and the song's others."""
    if row.kind == "video":
        return [row.key]
    return [v for v in (row.link.partition(":")[2], *(row.also or [])) if v]


def _mark_twins(items: list[Item]) -> None:
    """Two new entries that look like the same song: two sources of it, or a file that names another video."""
    seen: dict[tuple[str, str], list[tuple[Item, Names]]] = {}
    for item in items:
        if item.song is not None or not item.can_import:
            continue
        names = _names(item.row)
        if not names.key:
            continue
        for other, theirs in seen.setdefault(names.key, []):
            if names.alike(theirs) and not {item.row.id, other.row.id} & {x.other.id for x in (item, other) if x.other} and (not item.video_id or item.video_id != other.video_id):
                item.twin = item.twin or other.row.title or other.row.key
                other.twin = other.twin or item.row.title or item.row.key
        seen[names.key].append((item, names))


def songs_of(items: list[Item], row_ids: list[int]) -> list[tuple[Item | None, Item | None]]:
    """What importing these rows imports, song by song: (video, file). A video and the file that names it are one song,
    whichever of the two you chose."""
    can = {i.row.id: i for i in items if i.can_import}
    out, done = [], set()
    for item in (can[i] for i in sorted(set(row_ids)) if i in can):
        if item.row.id in done:
            continue
        other = can[item.other.id] if item.other is not None and item.other.id not in done else None
        done |= {item.row.id} | ({other.row.id} if other else set())
        out.append((item, other) if item.row.kind == "video" else (other, item))
    return out


def count(session: Session, cfg: Config) -> int:
    """The number at "Import" in the navigation bar: songs that wait to be imported, and videos of local only songs that
    are still in a YouTube playlist."""
    def song(item: Item) -> str | int:
        row = item.other if item.other is not None and item.row.kind == "video" else item.row  # (its file names its other videos too)
        return row.key if row.kind == "video" else row.link.partition(":")[2] or row.id
    return len({song(item) for item in listed(session, cfg, names=False) if item.can_import or item.what == "local"})


def _twin(by_title: dict[str, list[Track]], row: Untracked) -> Track | None:
    """A song of the library with the same names (duplicates.Names): probably the same song."""
    names = _names(row)
    return next((t for t in by_title.get(names.title, []) if names.alike(Names.of(t.title, t.variant, t.artist))), None)


def _names(row: Untracked) -> Names:
    """The names to compare an entry by, as its video title or file says them."""
    p = parse_title(row.title, row.artist if row.kind == "video" else "")
    return Names.of(p.title, p.variant, p.artist, row.artist if row.kind == "file" else "")


def same_names(session: Session, track: Track) -> Track | None:
    """Another song of the library with the same names (duplicates.Names)."""
    names = Names.of(track.title, track.variant, track.artist)
    return next((t for t in session.exec(select(Track).where(Track.variant == track.variant, Track.id != track.id))
                 if names.alike(Names.of(t.title, t.variant, t.artist))), None)


def playlist_named(session: Session, name: str) -> Playlist:
    """The playlist with that name, made if there is none."""
    found = session.exec(select(Playlist).where(func.lower(Playlist.name) == name.strip().lower())).first()
    return found or create_playlist(session, name)
