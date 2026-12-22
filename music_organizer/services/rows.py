"""The rows of a list of songs (library page, a playlist's page), and which songs changed since the library page last
asked (its poll draws those rows again).

What the rows need is read with a few queries for all of them instead of several per song. The answers are the same
as the per-song functions give (`library.preferred_source`, `library.audio_file_for`, `library.playlists_of`,
`videos.alternatives`, `untracked.on_youtube`): tests/test_rows.py compares them."""
import threading
from dataclasses import dataclass, field
from typing import Iterable

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import Session, select

from music_organizer.db.models import AudioFile, DuplicatePair, Playlist, PlaylistEntry, Source, Track, Untracked

CHUNK = 900  # ids per query (SQLite's limit of variables per statement)


def _chunks(ids: list[int]) -> Iterable[list[int]]:
    for i in range(0, len(ids), CHUNK):
        yield ids[i:i + CHUNK]


@dataclass
class Prefetch:
    sources: dict[int, list[Source]] = field(default_factory=dict)  # per song, by id
    files: dict[int, AudioFile] = field(default_factory=dict)
    playlists: dict[int, list[Playlist]] = field(default_factory=dict)  # per song, by name
    places: dict[int, dict[str, list[int]]] = field(default_factory=dict)  # per song: untracked.on_youtube
    all_playlists: dict[int, Playlist] = field(default_factory=dict)

    def preferred_source(self, session: Session, track: Track) -> Source | None:
        """library.preferred_source."""
        mine = self.sources.get(track.id, [])
        if track.preferred_source_id:
            src = next((s for s in mine if s.id == track.preferred_source_id), None)
            if src is None:  # (another song's upload: not prefetched)
                src = session.get(Source, track.preferred_source_id)
            if src is not None:
                return src
        usable = sorted((s for s in mine if not s.rejected and not s.suggested), key=lambda s: (not s.alive, s.id))
        return usable[0] if usable else None

    def alternatives(self, track: Track, current: Source | None) -> list[Source]:
        """videos.alternatives."""
        found = sorted((s for s in self.sources.get(track.id, []) if s.alive and not s.rejected),
                       key=lambda s: (s.suggested, s.id))
        return [s for s in found if current is None or s.id != current.id]


def prefetch(session: Session, tracks: list[Track], places: bool = True) -> Prefetch:
    """places: also where the songs' videos are on YouTube (only the rows shown need it: prefetch_places later)."""
    ids = [t.id for t in tracks]
    out = Prefetch(sources={i: [] for i in ids}, playlists={i: [] for i in ids})
    for part in _chunks(ids):
        for s in session.exec(select(Source).where(Source.track_id.in_(part)).order_by(Source.id)):
            out.sources[s.track_id].append(s)
        for f in session.exec(select(AudioFile).where(AudioFile.track_id.in_(part)).order_by(AudioFile.id)):
            out.files.setdefault(f.track_id, f)  # (audio_file_for: the first)
        for tid, p in session.exec(select(PlaylistEntry.track_id, Playlist)
                                   .join(Playlist, PlaylistEntry.playlist_id == Playlist.id)
                                   .where(PlaylistEntry.track_id.in_(part)).order_by(Playlist.name)):
            out.playlists[tid].append(p)
    # untracked.mismatch looks playlists up by id: from the session's memory now (it keeps them while they are held)
    out.all_playlists = {p.id: p for p in session.exec(select(Playlist))}
    if places:
        prefetch_places(session, out, tracks)
    return out


def prefetch_places(session: Session, pre: Prefetch, tracks: list[Track]) -> None:
    """untracked.on_youtube of these songs, into pre.places (those it has already are kept)."""
    ids = [t.id for t in tracks if t.id not in pre.places]
    for tid in ids:
        pre.places[tid] = {}
    for part in _chunks(ids):
        for tid, key, pids in session.exec(
                select(Source.track_id, Untracked.key, Untracked.playlist_ids)
                .join(Source, Source.external_id == Untracked.key)
                .where(Untracked.kind == "video", Source.track_id.in_(part), Source.platform == "youtube",
                       Source.rejected == False, Source.suggested == False)).all():  # noqa: E712
            pre.places[tid][key] = list(pids or [])


# ---- which songs changed: the library page's poll ----

class Changes:
    """Songs whose row may look different since a point in time (a number counted up with every change). Kept in
    memory: the app runs in one process. Fed by every commit of every session (below) and by the jobs (a song
    queued or done)."""
    KEEP = 20000  # songs remembered; older changes: "all"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._at: dict[int, int] = {}  # song id -> the number of its last change
        self._all_at = 0  # the last change that can't say which songs (a playlist renamed, a bulk update)
        self._floor = 0  # changes up to here were forgotten
        self._tables: dict[str, int] = {}  # table -> committed writes to it (version())

    def seq(self) -> int:
        with self._lock:
            return self._seq

    def touch(self, track_ids: Iterable[int | None]) -> None:
        with self._lock:
            ids = [i for i in track_ids if i is not None]
            if not ids:
                return
            self._seq += 1
            for i in ids:
                self._at.pop(i, None)
                self._at[i] = self._seq  # (dicts keep their order: the oldest first)
            while len(self._at) > self.KEEP:
                _old, at = next(iter(self._at.items()))
                del self._at[_old]
                self._floor = at

    def touch_all(self) -> None:
        with self._lock:
            self._seq += 1
            self._all_at = self._seq
            self._tables["*"] = self._tables.get("*", 0) + 1

    def wrote(self, tables: Iterable[str]) -> None:
        with self._lock:
            for t in tables:
                self._tables[t] = self._tables.get(t, 0) + 1

    def version(self, *tables: str) -> int:
        """Changes with every committed write to one of these tables (and when another library is opened): what
        is worked out from them can be kept while it stays the same (untracked_count, the Names page's hints)."""
        with self._lock:
            return sum(self._tables.get(t, 0) for t in (*tables, "*"))

    def since(self, seq: int) -> list[int] | str:
        """The songs changed after `seq`, or "all"."""
        with self._lock:
            if seq < self._all_at or seq < self._floor:
                return "all"
            return [i for i, at in self._at.items() if at > seq]


changes = Changes()

_ROW_TABLES = {Track.__tablename__, Source.__tablename__, AudioFile.__tablename__, PlaylistEntry.__tablename__,
               DuplicatePair.__tablename__, Playlist.__tablename__}


def _track_ids(obj) -> list[int | None]:
    """The songs whose row shows this object (also the one it belonged to before a change)."""
    if isinstance(obj, Track):
        return [obj.id]
    if isinstance(obj, DuplicatePair):
        return [obj.a_id, obj.b_id]
    if isinstance(obj, (Source, AudioFile, PlaylistEntry)):
        hist = inspect(obj).attrs.track_id.history
        return [obj.track_id, *hist.deleted]
    return []


def _pending(session) -> dict:
    """What this session's writes change, counted once they are committed: a page that reads in between still sees
    the old data, so it must not be told yet that it changed."""
    return session.info.setdefault("rows_changed", {"ids": set(), "all": False, "tables": set()})


@event.listens_for(OrmSession, "after_flush")
def _after_flush(session, _flush_context) -> None:
    objs = (*session.new, *session.dirty, *session.deleted)
    if not objs:
        return
    p = _pending(session)
    p["tables"].update(t for obj in objs if (t := getattr(obj, "__tablename__", None)))
    for obj in objs:
        if isinstance(obj, Playlist):  # a name or a link: the rows of all its songs
            p["all"] = True
        p["ids"].update(i for i in _track_ids(obj) if i is not None)


@event.listens_for(OrmSession, "do_orm_execute")
def _bulk(state) -> None:
    """An UPDATE or DELETE statement (not through objects) on a table the rows show: which songs is unknown."""
    table = getattr(state.statement, "table", None) if state.is_update or state.is_delete else None
    if table is not None:
        p = _pending(state.session)
        p["tables"].add(table.name)
        p["all"] = p["all"] or table.name in _ROW_TABLES


@event.listens_for(OrmSession, "after_commit")
def _after_commit(session) -> None:
    p = session.info.pop("rows_changed", None)
    if p is None:
        return
    if p["all"]:
        changes.touch_all()
    changes.touch(p["ids"])
    changes.wrote(p["tables"])


@event.listens_for(OrmSession, "after_rollback")
def _after_rollback(session) -> None:
    session.info.pop("rows_changed", None)  # (undone: nothing changed)
