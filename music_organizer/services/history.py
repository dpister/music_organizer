"""A song's History: one entry per action, with Undo and redo of the whole action.

    with history.action(session, track, "db_wrong"):
        reject_entry(session, track)        # unchanged code

The song's state is read before and after the action (`snapshot`). What differs is saved as the action's rows
(ChangeLog), one per part of the state (`key`). Nothing changed: no entry. The caller commits.

Undo puts back the "before" of every row, if each part is still as the action left it and no later action that is in
effect changed it too. The undo is an action of its own (undo_of): undoing it is a redo. Old covers and files that
an action replaced are kept on this computer (local_dir()/history) for KEEP_DAYS, so that Undo can bring them back. An
audio file whose video still works isn't: Undo downloads it again (to_load, app.job_undo).
YouTube steps are rows too (kind youtube): they are undone on YouTube only when you ask for it (app.job_undo).
docs/history.md says what is kept and what can be undone.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlmodel import Session, select

from music_organizer import safe_files
from music_organizer.config import get_data_dir, local_dir
from music_organizer.db.models import (EDITABLE_FIELDS, Action, AudioFile, ChangeLog, Playlist, PlaylistEntry, Source,
                                       Track, utcnow)

KEEP_DAYS = 30  # kept covers and files: Undo of an older action that needs them is refused
LENGTH_OFF = 1.0  # s: a file whose length differs more from its video's was cut (YouTube's length is rounded up)

# Parts of the song made of Track columns: an action that changes one of them can be undone.
TRACK_GROUPS = {
    "entry": ("db_status", "db_source", "db_id", "db_url", "db_note", "db_cover_url", "data_status", "data_note",
              "db_checked_at"),
    "rejected": ("db_rejected",),
    "approval": ("user_approved",),
    "data_approval": ("data_approved",),
    "local_only": ("local_only",),
}
# Bookkeeping that follows the parts above. Put back by Undo where it is still as the action left it; never a reason
# to refuse an Undo, and alone it makes no History entry.
STATE = ("db_dirty", "db_edited", "db_stale", "incomplete", "auto_values", "data_open", "db_previews", "name_source", "name_source_url", "category_source",
         "series_id")
DATES = {"db_checked_at", "rejected_at", "last_checked", "created_at"}
SOURCE_FLAGS = ("track_id", "rejected", "suggested", "replacement", "origin")
FILE_COLUMNS = ("path", "source_id", "format", "bitrate", "size", "fingerprint")
FIELD_NAMES = {"title": "Title", "artist": "Artist", "series": "Series", "theme": "Info", "category": "Category",
               "variant": "Version", "year": "Year"}

# Names of actions that aren't buttons (app.ACTIONS has the others).
LABELS = {
    "edit": "Edit", "reset_field": "Reset field", "undo": "Undo", "redo": "Redo", "lookup": "Look up with the new video",
    "playlist_add": "Add to playlist", "playlist_remove": "Remove from playlist", "playlist_category": "Playlist category",
    "cleanup": "Format clean-up", "names": "Names page", "import": "Import", "legacy": "Change",
    "redetect": "Re-detect names",
    "cover_thumbnail": "Use YouTube thumbnail", "video_next_search": "Find something else",  # (these no longer exist)
}
# Actions whose Undo the next search may take back: the page says how to keep it.
SEARCHES = {"db_search", "db_accept", "video_check", "lookup", "redetect"}
# What wrote a field without an action of its own (set_field outside `action`): the History entry it gets.
ORIGIN_KEYS = {"manual": "edit", "database": "db_search", "re-detect": "redetect", "reset": "reset_field",
               "playlist": "playlist_category", "cleanup": "cleanup", "import": "import"}


class UndoError(ValueError):
    pass


@dataclass
class Loaded:
    """What an Undo needs and LibSync doesn't keep, loaded before it (app.job_undo)."""
    file: Path | None = None
    cover: bytes | None = None


# ---------------- the state of a song ----------------

def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, dict)):
        return type(value)(value)  # a copy: JSON columns are changed in place sometimes
    return value


def _column(name: str, value: Any) -> Any:
    if name in DATES and isinstance(value, str):
        return datetime.fromisoformat(value)
    return value


def field_mark(track: Track, field: str) -> str:
    """The mark of the field: lock, hint or ""."""
    return "lock" if field in (track.locked_fields or []) else "hint" if field in (track.hinted_fields or []) else ""


def _cover_file(track: Track) -> Path | None:
    if not track.cover_path:
        return None
    path = get_data_dir() / track.cover_path
    return path if path.is_file() else None


def _source_data(src: Source) -> dict:
    return {c: _plain(getattr(src, c)) for c in Source.model_fields}


def snapshot(session: Session, track: Track) -> dict[str, Any]:
    """The song's state, part by part ({key: data}). A part that isn't there (a source the song doesn't have, a
    playlist it isn't in) has no key: `_default` says what it is."""
    from music_organizer.metadata.covers import origin_of  # noqa: PLC0415
    session.flush()
    snap: dict[str, Any] = {}
    for f in EDITABLE_FIELDS:
        snap[f] = {"value": getattr(track, f), "mark": field_mark(track, f)}
    for group, columns in TRACK_GROUPS.items():
        snap[group] = {c: _plain(getattr(track, c)) for c in columns}
    cover = _cover_file(track)
    image = cover.read_bytes() if cover else b""
    snap["cover"] = {"source": track.cover_source, "path": track.cover_path,
                     "hash": hashlib.sha1(image).hexdigest() if image else "", "origin": origin_of(image)}
    src = session.get(Source, track.preferred_source_id) if track.preferred_source_id else None
    snap["video"] = {"id": track.preferred_source_id, "label": video_label(src)}
    f = session.exec(select(AudioFile).where(AudioFile.track_id == track.id)).first()
    snap["file"] = {"exists": False} if f is None else {"exists": True, **{c: getattr(f, c) for c in FILE_COLUMNS}}
    for s in session.exec(select(Source).where(Source.track_id == track.id)):
        snap[f"source:{s.id}"] = _source_data(s)
    for e in session.exec(select(PlaylistEntry).where(PlaylistEntry.track_id == track.id)):
        snap[f"playlist:{e.playlist_id}"] = {"in": True, "position": e.position}
    snap["state"] = {c: _plain(getattr(track, c)) for c in STATE}
    return snap


def kind_of(key: str) -> str:
    return "field" if key in EDITABLE_FIELDS else key.partition(":")[0]


def _default(key: str) -> Any:
    return {"in": False, "position": None} if kind_of(key) == "playlist" else None


def same(key: str, a: Any, b: Any) -> bool:
    """Is the part the same in both? Only what the part is about counts: a cover by its image, a file by where it
    came from and its type, a source by its marks (not its title, which YouTube changes), a playlist by being in it."""
    kind = kind_of(key)
    if a is None or b is None:
        return a is b
    if kind == "field" and not ("mark" in a and "mark" in b):
        return a.get("value") == b.get("value")  # (entries from before actions were kept have no mark)
    if kind == "cover":
        return (a.get("source"), a.get("hash")) == (b.get("source"), b.get("hash"))
    if kind == "video":
        return a.get("id") == b.get("id")
    if kind == "file":
        return all(a.get(c) == b.get(c) for c in ("exists", "source_id", "format"))
    if kind == "source":
        return all(a.get(c) == b.get(c) for c in SOURCE_FLAGS)
    if kind == "playlist":
        return a.get("in") == b.get("in")
    return a == b


def video_label(src: Source | None) -> str:
    if src is None:
        return ""
    return f"{src.title or src.external_id} ({src.platform}:{src.external_id})"


# ---------------- recording ----------------

class Recording:
    """An action under way for one song."""

    def __init__(self, session: Session, track: Track, key: str, batch: str, origin: str, join: int | None,
                 label: str, undo_of: int | None):
        self.session, self.track, self.key, self.batch, self.origin = session, track, key, batch, origin
        self.join, self.label, self.undo_of = join, label, undo_of
        self.row: Action | None = None
        self.origins: dict[str, str] = {}  # name field -> what set_field said wrote it
        self.kept_file: str = ""  # the song's file this action replaced, kept (local_dir()/history/files)
        self.converted_from = ""  # what the new file was made of, if it isn't the video's sound as it is
        self.again = False  # kept only until the new one is there: Undo downloads it again
        self.before = snapshot(session, track)
        cover = _cover_file(track)
        self.cover_before = cover.read_bytes() if cover else b""

    def action_id(self) -> int:
        """The entry, made now if it isn't yet (a job that goes on with it, a YouTube step)."""
        if self.row is None:
            if self.join:
                joined = self.session.get(Action, self.join)
                if joined is not None and joined.undone_by is None and joined.track_id == self.track.id:
                    self.row = joined
            if self.row is None:
                self.row = Action(track_id=self.track.id, key=self.key, batch=self.batch, origin=self.origin,
                                  label=self.label, undo_of=self.undo_of)
                self.session.add(self.row)
                self.session.flush()
        return self.row.id

    def finish(self) -> Action | None:
        after = snapshot(self.session, self.track)
        changed = [k for k in dict.fromkeys([*self.before, *after])
                   if k != "state" and not same(k, self.before.get(k, _default(k)), after.get(k, _default(k)))]
        if self.kept_file and "file" not in changed:
            changed.append("file")  # the same source downloaded again: the file before is kept all the same
        if not changed and self.row is None:
            return None
        self.action_id()
        _keep_covers(self.before.get("cover"), self.cover_before, after.get("cover"))
        existing = {r.field: r for r in self.session.exec(select(ChangeLog).where(ChangeLog.action_id == self.row.id))}
        for key in changed:
            old, new = self.before.get(key, _default(key)), after.get(key, _default(key))
            if key == "file" and self.kept_file:
                old = {**old, **({"again": True} if self.again else {"kept": self.kept_file})}
            if key == "file" and self.converted_from:
                new = {**new, "from": self.converted_from}
            self._row(existing, key, old, new)
        state_old = {c: v for c, v in self.before["state"].items() if after["state"].get(c) != v}
        if state_old:
            self._row(existing, "state", state_old, {c: after["state"][c] for c in state_old})
        self.session.flush()
        return self.row

    def _row(self, existing: dict[str, ChangeLog], key: str, old: Any, new: Any) -> None:
        row = existing.get(key)
        if row is not None:  # a job that goes on with an entry: the first "before", the last "after"
            if key == "state":
                old = {**new, **(row.old_data or {})}
                old = {c: old[c] for c in old if c in new or c in (row.old_data or {})}
                new = {**(row.new_data or {}), **new}
            else:
                old = row.old_data
            if key != "state" and same(key, old, new) and not ((old or {}).get("kept") or (old or {}).get("again")):
                self.session.delete(row)
                return
        else:
            row = ChangeLog(track_id=self.track.id, action_id=self.row.id, kind=kind_of(key), field=key)
        row.old_data, row.new_data = old, new
        row.old_value, row.new_value = words(key, old), words(key, new)
        if row.kind == "field":
            row.origin = self.origins.get(key, "undo" if self.undo_of else "re-detect")
        self.session.add(row)


_now = threading.local()  # {track id: Recording} of this thread


def _current() -> dict[int, Recording]:
    if not hasattr(_now, "actions"):
        _now.actions = {}
    return _now.actions


def current(track_id: int) -> Recording | None:
    return _current().get(track_id)


@contextmanager
def action(session: Session, track: Track, key: str, batch: str = "", origin: str = "you", join: int | None = None,
           label: str = "", undo_of: int | None = None, merge_within: int = 0) -> Iterator[Recording]:
    """Record what the code inside does to the song as one History entry. Inside another action of the same song,
    it is part of that one. join: go on with that entry (a job that finishes what a button started); merge_within:
    with the song's last entry, if it is the same action, not undone and that many seconds old at most. Nothing is
    recorded when the code inside raises."""
    open_ = _current()
    outer = open_.get(track.id)
    if outer is not None:
        yield outer
        return
    if merge_within and join is None:  # typed: one entry while you type, not one per key
        last = session.exec(select(Action).where(Action.track_id == track.id).order_by(Action.id.desc())).first()
        if last is not None and last.key == key and last.undone_by is None and last.undo_of is None:
            at = last.created_at if last.created_at.tzinfo else last.created_at.replace(tzinfo=timezone.utc)
            if (utcnow() - at).total_seconds() < merge_within:
                join = last.id
    rec = Recording(session, track, key, batch, origin, join, label, undo_of)
    open_[track.id] = rec
    try:
        yield rec
    finally:
        open_.pop(track.id, None)
    rec.finish()


def after_commit(session: Session, fn: Any) -> None:
    """Run fn once the session's changes are saved: a job that goes on with an entry must see it."""
    from sqlalchemy import event  # noqa: PLC0415

    def run(_session: Session) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001 - what is saved stays saved
            logging.getLogger("libsync").exception("After saving")
    event.listen(session, "after_commit", run, once=True)


def new_batch() -> str:
    return uuid.uuid4().hex[:12]


def field_written(session: Session, track: Track, field: str, old: str, old_mark: str, origin: str) -> None:
    """set_field changed a name field (or its mark). In an action: what wrote it. Outside of one: an entry of its own."""
    rec = current(track.id)
    if rec is not None:
        rec.origins[field] = origin
        return
    new = {"value": getattr(track, field), "mark": field_mark(track, field)}
    old_data = {"value": old, "mark": old_mark}
    if new == old_data:
        return
    act = Action(track_id=track.id, key=ORIGIN_KEYS.get(origin, "edit"),
                 origin="you" if origin in ("manual", "reset") else "auto")
    session.add(act)
    session.flush()
    session.add(ChangeLog(track_id=track.id, action_id=act.id, kind="field", field=field, origin=origin,
                          old_value=old, new_value=new["value"], old_data=old_data, new_data=new))


def note(session: Session, track: Track, kind: str, text: str) -> None:
    """A row that is only told (a merge): the entry has nothing to undo."""
    rec = current(track.id)
    act_id = rec.action_id() if rec is not None else None
    if act_id is None:
        act = Action(track_id=track.id, key="dup_merge" if kind == "merge" else kind)
        session.add(act)
        session.flush()
        act_id = act.id
    session.add(ChangeLog(track_id=track.id, action_id=act_id, kind=kind, field="merged" if kind == "merge" else kind,
                          new_value=text, origin=kind))


def move_entries(session: Session, from_id: int, to_id: int, merge_id: int) -> None:
    """A merge: the History of the merged song (from_id) becomes part of the kept song's, shown under the merge entry
    (merge_id), without Undo. Entries it had from an earlier merge go along."""
    for act in session.exec(select(Action).where(Action.track_id == from_id)):
        act.track_id, act.merged_into, act.batch = to_id, merge_id, ""  # ("Undo for all" leaves it out)
        session.add(act)
    for row in session.exec(select(ChangeLog).where(ChangeLog.track_id == from_id)):
        row.track_id = to_id
        session.add(row)
    session.flush()


# ---------------- kept covers and files ----------------

def kept_dir(what: str) -> Path:
    return local_dir() / "history" / what


def _keep_covers(before: dict | None, before_bytes: bytes, after: dict | None) -> None:
    """Both images of a changed cover are kept by their hash: Undo and redo put them back. (Also when only its source
    changed: "Keep Thumbnail".)"""
    if before is None or after is None or same("cover", before, after):
        return
    prune_kept()
    folder = kept_dir("covers")
    folder.mkdir(parents=True, exist_ok=True)
    if before.get("hash") and before_bytes:
        (folder / f"{before['hash']}.jpg").write_bytes(before_bytes)
    if after.get("hash") and after.get("path"):
        path = get_data_dir() / after["path"]
        if path.is_file():
            shutil.copyfile(path, folder / f"{after['hash']}.jpg")


def keep_file(track_id: int, path: Path) -> bool:
    """An action replaces the song's file (or takes it away): the old one is moved to the kept files, not deleted. One that can be
    downloaded again stays there only until the action is saved. False outside of an action (the caller deletes it as before)."""
    rec = current(track_id)
    if rec is None or not path.is_file():
        return False
    prune_kept()
    again = _from_a_working_video(rec.session, rec.track, path)
    folder = kept_dir("files")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{uuid.uuid4().hex[:12]}-{path.name}"
    was = path.stat()
    safe_files.on_failure(lambda: os.utime(path, (was.st_atime, was.st_mtime)))
    safe_files.move(path, target)
    os.utime(target)  # kept from today (prune_kept), however old the file is
    safe_files.on_failure(lambda: (setattr(rec, "kept_file", ""), setattr(rec, "again", False)))
    rec.kept_file, rec.again = str(target), again
    if again:
        after_commit(rec.session, lambda: _drop(track_id, target))
    return True


def _from_a_working_video(session: Session, track: Track, path: Path) -> bool:
    """Would a download give the same file? Its sound is that of a video of the song that still works, as far as LibSync knows,
    and nobody cut it."""
    from music_organizer.metadata.tagger import read_tags  # noqa: PLC0415
    from music_organizer.services import videos  # noqa: PLC0415
    from music_organizer.sources.download import FORMATS  # noqa: PLC0415
    f = session.exec(select(AudioFile).where(AudioFile.track_id == track.id)).first()
    src = session.get(Source, f.source_id) if f is not None and f.source_id else None
    if src is None or src.track_id != track.id or src.platform != "youtube" or not src.duration or not videos.usable(src) \
            or f.format not in FORMATS:
        return False
    try:
        length = read_tags(path).duration
    except Exception:  # noqa: BLE001 - it can't be read: kept
        return False
    return length is not None and abs(length - src.duration) <= LENGTH_OFF


def _drop(track_id: int, kept: Path) -> None:
    """The action is saved. Only if the song has its new file, or none any more (an action that wasn't saved has neither)."""
    from music_organizer.config import load_config  # noqa: PLC0415
    from music_organizer.db.session import get_engine  # noqa: PLC0415
    with Session(get_engine()) as s:
        path = s.exec(select(AudioFile.path).where(AudioFile.track_id == track_id)).first()
    if path is None or (load_config().library_path / path).is_file():
        kept.unlink(missing_ok=True)


def prune_kept() -> int:
    """Kept covers and files older than KEEP_DAYS are deleted (a file to the Recycle Bin). Whenever something new is
    kept, and daily (services/cleanup.py). How many."""
    from music_organizer import recycle  # noqa: PLC0415
    limit, n = time.time() - KEEP_DAYS * 86400, 0
    for what in ("covers", "files"):
        folder = kept_dir(what)
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            try:
                if p.stat().st_mtime < limit:
                    recycle.recycle(p) if what == "files" else p.unlink()
                    n += 1
            except OSError:
                pass
    return n


# ---------------- the History page ----------------

def words(key: str, data: Any) -> str:
    """A part of the song in a few words."""
    kind = kind_of(key)
    if data is None:
        return "—"
    if kind == "field":
        value = data.get("value") or "—"
        return value + {"lock": " (locked)", "hint": " (hint)"}.get(data.get("mark") or "", "")
    if kind == "entry":
        status = data.get("db_status") or ""
        if not status:
            return "not searched"
        what = {"matched": "found", "doubt": "found, unsure", "not_found": "not found",
                "unavailable": "databases unreachable"}.get(status, status)
        return f"{what} in {data['db_source']}" if data.get("db_source") and status in ("matched", "doubt") else what
    if kind == "rejected":
        return ", ".join(data.get("db_rejected") or []) or "none"
    if kind in ("approval", "data_approval", "local_only"):
        return "yes" if any(data.values()) else "no"
    if kind == "cover":
        return {"database": "official cover", "manual": "your own", "youtube": "YouTube thumbnail", "file": "from the file",
                "thumbnail": "YouTube thumbnail", "none": "no cover"}.get(data.get("source") or "",
                                                                         "YouTube thumbnail" if data.get("path") else "none")
    if kind == "video":
        return data.get("label") or "none"
    if kind == "file" and data.get("from"):
        return f"{data['format']}, converted from {data['from']}"
    if kind == "file":
        return (f"downloaded ({data['format']})" if data.get("format") else "downloaded") if data.get("exists") else "none"
    if kind == "source":
        marks = [m for m, on in (("wrong source", data.get("rejected")), ("suggestion", data.get("suggested")),
                                 ("replacement", data.get("replacement"))) if on]
        return ", ".join(marks) or "one of its sources"
    if kind == "playlist":
        return "in it" if data.get("in") else "not in it"
    if kind == "state":
        return ""
    return str(data)


def describe(session: Session, row: ChangeLog) -> tuple[str, str, str]:
    """(what, before, after) of a row, for the History."""
    kind, key = row.kind, row.field
    if kind == "field" or (row.action_id is None and key in EDITABLE_FIELDS):
        return FIELD_NAMES.get(key, key), row.old_value or "—", row.new_value or "—"
    if kind == "source":
        data = row.new_data or row.old_data or {}
        title = data.get("title") or data.get("external_id") or key
        return f"Source “{title}”", row.old_value, row.new_value
    if kind == "playlist":
        pl = session.get(Playlist, int(key.partition(":")[2]))
        return f"Playlist “{pl.name if pl else '?'}”", row.old_value, row.new_value
    if kind == "youtube":
        data = row.new_data or {}
        pl = session.get(Playlist, data.get("playlist_id") or 0)
        what = f"YouTube playlist “{pl.name if pl else '?'}”"
        did = ("added " if data.get("op") == "insert" else "removed ") + f"youtube:{data.get('video_id')}"
        return what, "", did + (f" (not done: {data['error']})" if data.get("error") else "")
    if kind == "merge":
        return "Merged", "", row.new_value
    return {"entry": "DB entry", "rejected": "Wrong DB entries", "approval": "DB approved",
            "data_approval": "Data approved", "cover": "Cover", "video": "Video", "file": "Audio File",
            "local_only": "Local only"}.get(kind, key), \
        row.old_value or "—", "the same video's, downloaded again" if _same_again(row) else row.new_value or "—"


def in_effect(session: Session, act: Action) -> bool:
    """Undone an even number of times (undo, redo, undo...): what it changed is the song's state."""
    n, at = 0, act
    while at.undone_by:
        at = session.get(Action, at.undone_by) if at.undone_by > 0 else None
        if at is None:
            break
        n += 1
    return n % 2 == 0


def rows_of(session: Session, act: Action) -> list[ChangeLog]:
    return list(session.exec(select(ChangeLog).where(ChangeLog.action_id == act.id).order_by(ChangeLog.id)))


def _undoable(rows: list[ChangeLog]) -> list[ChangeLog]:
    """The rows Undo puts back: not YouTube (that is asked for), not told-only rows, not sources the action found, not the same
    video downloaded again."""
    return [r for r in rows if r.kind not in ("youtube", "merge", "state")
            and not (r.kind == "source" and r.old_data is None) and not _same_again(r)]


def only_file(session: Session, act: Action) -> bool:
    """The Undo of this entry puts back the audio file and nothing else."""
    return [r.kind for r in _undoable(rows_of(session, act))] == ["file"]


def _same_again(row: ChangeLog) -> bool:
    return row.kind == "file" and bool((row.old_data or {}).get("again")) and same("file", row.old_data, row.new_data)


def _kept_cover(track_id: int, old: dict) -> bytes | None:
    """The cover from before, if it is on this computer or in the library (covers/kept)."""
    from music_organizer.metadata.covers import kept_cover  # noqa: PLC0415
    path = kept_dir("covers") / f"{old['hash']}.jpg"
    if path.is_file():
        return path.read_bytes()
    return kept_cover(get_data_dir(), track_id, old["origin"]) if old.get("origin") else None


def to_load(session: Session, act: Action, rows: list[ChangeLog] | None = None) -> dict[str, dict]:
    """What the Undo of this entry has to load first: {"file" | "cover": the part as it was before}."""
    out = {}
    for r in _undoable(rows_of(session, act) if rows is None else rows):
        old = r.old_data or {}
        if r.kind == "file" and old.get("exists") and old.get("again") \
                or r.kind == "cover" and old.get("hash") and old.get("origin") and _kept_cover(act.track_id, old) is None:
            out[r.kind] = old
    return out


def file_source(session: Session, act: Action, old: dict, rows: list[ChangeLog] | None = None) -> Source | None:
    """The video an audio file from before (old) is downloaded from. One the action forgot: as it was, not in the session."""
    src = session.get(Source, old.get("source_id") or 0)
    if src is not None:
        return src
    rows = rows_of(session, act) if rows is None else rows
    data = next((r.old_data for r in rows if r.field == f"source:{old.get('source_id')}" and r.old_data), None)
    return Source(**{c: _column(c, v) for c, v in data.items() if c in Source.model_fields}) if data else None


def _no_download(session: Session, act: Action, old: dict, rows: list[ChangeLog]) -> str:
    """Why the audio file from before can't be downloaded again ("" if it can, as far as LibSync knows)."""
    from music_organizer.services import videos  # noqa: PLC0415
    from music_organizer.sources.download import FORMATS  # noqa: PLC0415
    src = file_source(session, act, old, rows)
    if old.get("format") not in FORMATS:
        why = f"LibSync no longer makes {old.get('format')} files"
    elif src is None:
        why = "its video is no longer known"
    elif src.track_id != act.track_id and not any(r.field == f"source:{src.id}" for r in _undoable(rows)):
        why = "its video belongs to another song now"
    elif not videos.usable(src):
        why = "its video is 18+" if src.video_state == "age" else src.unavailable_reason or "its video is gone"
    else:
        return ""
    return f"The audio file from before can't be downloaded again: {why}"


def last_entry(session: Session, track_id: int) -> int | None:
    """The id of the song's newest entry (an Undo is one too)."""
    return session.exec(select(Action.id).where(Action.track_id == track_id).order_by(Action.id.desc())).first()


def entries(session: Session, track_id: int) -> list[Action]:
    return list(session.exec(select(Action).where(Action.track_id == track_id).order_by(Action.id.desc())))


def undo_problem(session: Session, act: Action, now: dict | None = None, rows: list[ChangeLog] | None = None,
                 later: list[tuple[Action, set[str]]] | None = None, busy: bool = False) -> str:
    """Why this entry can't be undone now ("" if it can). now / rows / later: already read (the History page)."""
    if act.undone_by:
        return "Already undone"
    if act.merged_into:
        return "It belongs to the merged song: it can't be undone"
    if busy:
        return "A job works on this song: wait until it is done"
    rows = rows_of(session, act) if rows is None else rows
    if any(r.kind == "merge" for r in rows):
        return "A merge can't be undone"
    todo = _undoable(rows)
    if not todo:
        if any(map(_same_again, rows)):
            return "The same video was downloaded again: there is nothing to put back"
        return "Nothing LibSync can undo" if any(r.kind == "youtube" for r in rows) else "Nothing to undo"
    track = session.get(Track, act.track_id)
    if track is None:
        return "The song is gone"
    keys = {r.field for r in todo}
    if later is None:
        later = [(a, {r.field for r in _undoable(rows_of(session, a))})
                 for a in session.exec(select(Action).where(Action.track_id == act.track_id, Action.id > act.id,
                                                            Action.merged_into == None))]  # noqa: E711
    for other, touched in later:
        if other.id > act.id and other.undo_of is None and keys & touched and in_effect(session, other):
            return f"Changed again afterwards by “{label_of(other)}” ({other.created_at:%Y-%m-%d %H:%M}): undo that first"
    now = snapshot(session, track) if now is None else now
    for r in todo:
        if r.kind == "source" and r.field not in now and (r.new_data or {}).get("suggested"):
            continue  # a suggestion that was deleted after a week (services/cleanup.py)
        if not same(r.field, now.get(r.field, _default(r.field)), r.new_data):
            what, _old, _new = describe(session, r)
            return f"{what} changed since then"
    for r in todo:
        old = r.old_data or {}
        if r.kind == "cover" and old.get("hash") and not old.get("origin") and len(todo) == 1 and _kept_cover(track.id, old) is None:
            return f"The cover from before is no longer kept (only for {KEEP_DAYS} days)"
        if r.kind == "file" and old.get("exists") and old.get("again"):
            if why := _no_download(session, act, old, rows):
                return why
        elif r.kind == "file" and old.get("exists") and not (old.get("kept") and Path(old["kept"]).is_file()):
            return f"The audio file from before is no longer kept (only for {KEEP_DAYS} days)" if old.get("kept") \
                else "The audio file from before wasn't kept"
        if r.kind == "video" and old.get("label") and not old.get("id"):
            return "The source from before is no longer known"
        if r.kind == "video" and old.get("id"):
            src = session.get(Source, old["id"])
            back = next((x for x in todo if x.field == f"source:{old['id']}"), None)
            if (src is None or src.track_id != act.track_id) and back is None:
                return "The source from before is no longer known"
        if r.kind == "source" and session.get(Source, int(r.field.partition(":")[2])) is None:
            taken = session.exec(select(Source).where(Source.platform == old.get("platform"),
                                                      Source.external_id == old.get("external_id"))).first()
            if taken is not None:
                return f"The source {old.get('platform')}:{old.get('external_id')} belongs to another song now"
    return ""


def label_of(act: Action, names: dict[str, str] | None = None) -> str:
    """The entry's name. names: app.ACTIONS names, set by the app (history.NAMES)."""
    if act.label:
        return act.label
    return (names or NAMES).get(act.key) or LABELS.get(act.key) or act.key


NAMES: dict[str, str] = {}  # app.ACTIONS names by key (filled by app.py)


def page(session: Session, track: Track, busy: bool) -> list[dict]:
    """The History of a song: its entries, newest first, each with its rows and whether it can be undone. A merge
    entry has the entries of the merged song under it ("merged"), without Undo."""
    acts = entries(session, track.id)
    merged: dict[int, list[Action]] = {}
    for a in acts:
        if a.merged_into:
            merged.setdefault(a.merged_into, []).append(a)
    acts = [a for a in acts if not a.merged_into]
    rows = {a.id: rows_of(session, a) for a in acts}
    touched = {a.id: {r.field for r in _undoable(rows[a.id])} for a in acts}
    now = snapshot(session, track)
    out = []
    for act in acts:
        later = [(a, touched[a.id]) for a in acts if a.id > act.id]
        why_not = undo_problem(session, act, now, rows[act.id], later, busy)
        steps = [r for r in rows[act.id] if r.kind == "youtube" and not (r.new_data or {}).get("error")]
        undone = act.undone_by is not None if act.undo_of else not in_effect(session, act)
        batch = 0
        if act.batch:
            batch = len(session.exec(select(Action.id).where(Action.batch == act.batch)).all())
        out.append({"a": act, "label": label_of(act), "undone": undone, "why_not": why_not,
                    "rows": [describe(session, r) for r in rows[act.id] if r.kind != "state"],
                    "youtube": steps, "batch": batch if batch > 1 else 0,
                    "can_undo": not why_not and not act.undone_by,
                    "loads": to_load(session, act, rows[act.id]) if not why_not else {},
                    "cover_lost": not why_not and cover_lost(track.id, rows[act.id]),
                    "merged": _merged_page(session, merged.get(act.id, [])),
                    "merged_from": next((r.new_value for r in rows[act.id] if r.kind == "merge"), "")})
    return [e for e in out if e["rows"] or e["a"].undo_of]


def _merged_page(session: Session, acts: list[Action]) -> list[dict]:
    """The entries of a merged song, as they were on its page (no Undo)."""
    out = []
    for act in acts:
        rows = [describe(session, r) for r in rows_of(session, act) if r.kind != "state"]
        if rows:
            out.append({"a": act, "label": label_of(act), "rows": rows,
                        "undone": act.undone_by is not None if act.undo_of else not in_effect(session, act)})
    return out


# ---------------- Undo ----------------

def undo_label(session: Session, act: Action) -> str:
    """What the Undo of this entry is called (of an undo: a redo)."""
    return ("Redo: " if act.undo_of is not None and act.key != "redo" else "Undo: ") + label_of(base_of(session, act))


def cover_lost(track_id: int, rows: list[ChangeLog]) -> bool:
    """The Undo of these rows will leave the cover as it is: your own one from before is no longer kept."""
    return any(r.kind == "cover" and (old := r.old_data or {}).get("hash") and not old.get("origin")
               and _kept_cover(track_id, old) is None for r in _undoable(rows))


def cover_left(session: Session, act: Action, new: Action) -> bool:
    """new, the Undo of act, couldn't put back the cover: it is no longer kept."""
    return any(r.kind == "cover" for r in _undoable(rows_of(session, act))) and not any(r.kind == "cover" for r in rows_of(session, new))


def undo(session: Session, act: Action, batch: str = "", in_job: bool = False, loaded: Loaded | None = None) -> Action:
    """Put back what the entry changed, as a new entry (an undo; of an undo: a redo). Raises UndoError. The caller
    commits, then brings the file up to date (app.after_track_change). in_job: the job that works on the song does it. loaded: what to_load
    asked for. A cover that isn't there any more stays out; the file must be there. Files are moved: inside
    safe_files.all_or_nothing with the commit (app.undo_now)."""
    from music_organizer.services import jobs  # noqa: PLC0415
    problem = undo_problem(session, act, busy=not in_job and bool(jobs.pending_for(act.track_id)))
    if problem:
        raise UndoError(problem)
    loaded = loaded or Loaded()
    if "file" in to_load(session, act) and loaded.file is None:
        raise UndoError("The audio file from before has to be downloaded first")
    parts = _undoable(rows_of(session, act))
    if len(parts) == 1 and parts[0].kind == "cover" and (was := parts[0].old_data or {}).get("hash") and not loaded.cover \
            and _kept_cover(act.track_id, was) is None:
        raise UndoError("The cover from before couldn't be loaded again")
    track = session.get(Track, act.track_id)
    redo = act.undo_of is not None and act.key != "redo"  # undoing an undo
    label = undo_label(session, act)
    todo = _undoable(rows_of(session, act))
    state = next((r for r in rows_of(session, act) if r.kind == "state"), None)
    with action(session, track, "redo" if redo else "undo", batch=batch, label=label, undo_of=act.id) as rec:
        for order in ("source", "video", "playlist", "file", "cover", "entry", "rejected", "approval",
                      "data_approval", "local_only", "field"):
            for r in todo:
                if r.kind == order:
                    _put_back(session, track, r, rec, loaded)
        if state is not None:  # only what is still as the action left it
            for c, v in (state.old_data or {}).items():
                if _plain(getattr(track, c)) == (state.new_data or {}).get(c):
                    setattr(track, c, _column(c, v))
        track.updated_at = utcnow()
        session.add(track)
        rec.action_id()
    act.undone_by = rec.row.id
    session.add(act)
    session.flush()
    return rec.row


def base_of(session: Session, act: Action) -> Action:
    """The action an undo or redo is about."""
    seen = set()
    while act.undo_of and act.id not in seen:
        seen.add(act.id)
        before = session.get(Action, act.undo_of)
        if before is None:
            break
        act = before
    return act


def _put_back(session: Session, track: Track, row: ChangeLog, rec: Recording, loaded: Loaded) -> None:
    old, kind = row.old_data, row.kind
    if kind == "field":
        if old is None:
            return
        f = row.field
        setattr(track, f, old.get("value", ""))
        rec.origins[f] = "undo"
        if "mark" in old:  # (entries from before actions were kept have no mark)
            locked = [x for x in (track.locked_fields or []) if x != f]
            hinted = [x for x in (track.hinted_fields or []) if x != f]
            track.locked_fields = [*locked, f] if old["mark"] == "lock" else locked
            track.hinted_fields = [*hinted, f] if old["mark"] == "hint" else hinted
        elif f in ("title", "artist", "variant", "series"):
            track.db_dirty = True  # no record of the state around it: the names may not be the entry's any more
        if f == "title":
            from music_organizer.services import aliases  # noqa: PLC0415
            aliases.follow(session, aliases.title_kind(track), track.title)
    elif kind in TRACK_GROUPS:
        for c, v in (old or {}).items():
            setattr(track, c, _column(c, v))
    elif kind == "cover":
        _put_back_cover(track, old or {}, loaded.cover)
    elif kind == "video":
        sid = (old or {}).get("id")
        src = session.get(Source, sid) if sid else None
        track.preferred_source_id = src.id if src is not None else None
    elif kind == "source":
        _put_back_source(session, int(row.field.partition(":")[2]), old)
    elif kind == "playlist":
        _put_back_playlist(session, track, int(row.field.partition(":")[2]), old or {})
    elif kind == "file":
        _put_back_file(session, track, old or {}, loaded.file)
    session.add(track)


def _put_back_cover(track: Track, old: dict, loaded: bytes | None) -> None:
    data = get_data_dir()
    if old.get("hash"):
        image = _kept_cover(track.id, old) or loaded
        if image is None:  # no longer kept: the cover stays as it is (cover_left)
            return
        rel = old.get("path") or f"covers/{track.id}.jpg"
        _cover_back_on_failure(data / rel)
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        safe_files.write(data / rel, image)
        track.cover_path = rel
    else:
        if track.cover_path:  # kept by its hash (Recording.finish): a redo brings it back
            _cover_back_on_failure(data / track.cover_path)
            (data / track.cover_path).unlink(missing_ok=True)
        track.cover_path = old.get("path")
    track.cover_source = old.get("source") or ""


def _cover_back_on_failure(path: Path) -> None:
    now = path.read_bytes() if path.is_file() else None
    safe_files.on_failure(lambda: path.unlink(missing_ok=True) if now is None else safe_files.write(path, now))


def _put_back_source(session: Session, source_id: int, old: dict | None) -> None:
    src = session.get(Source, source_id)
    if old is None:
        return  # found by the action: it stays one of the song's sources
    if src is None:  # forgotten by the action (a discarded suggestion, Reset Song): known again, with its id
        src = Source(**{c: _column(c, v) for c, v in old.items() if c in Source.model_fields})
    for c in (*SOURCE_FLAGS, "rejected_at"):
        if c in old:
            setattr(src, c, _column(c, old[c]))
    session.add(src)
    session.flush()


def _put_back_playlist(session: Session, track: Track, playlist_id: int, old: dict) -> None:
    entry = session.exec(select(PlaylistEntry).where(PlaylistEntry.playlist_id == playlist_id,
                                                     PlaylistEntry.track_id == track.id)).first()
    if not old.get("in"):
        if entry is not None:
            session.delete(entry)
        return
    if entry is not None or session.get(Playlist, playlist_id) is None:
        return
    at = old.get("position") or 0
    for e in session.exec(select(PlaylistEntry).where(PlaylistEntry.playlist_id == playlist_id,
                                                      PlaylistEntry.position >= at)):
        e.position += 1  # back at its place: the songs after it move down by one
        session.add(e)
    session.add(PlaylistEntry(playlist_id=playlist_id, track_id=track.id, position=at))


def _put_back_file(session: Session, track: Track, old: dict, loaded: Path | None) -> None:
    from music_organizer.config import load_config  # noqa: PLC0415
    lib = load_config().library_path
    f = session.exec(select(AudioFile).where(AudioFile.track_id == track.id)).first()
    incoming = None
    if old.get("exists"):  # first into the library (the disk may be full), then the other one leaves
        back = loaded if old.get("again") else Path(old["kept"])
        incoming = lib / f".incoming-{track.id}{Path(old['path']).suffix}"
        safe_files.move(back, incoming)
    if f is not None and (lib / f.path).is_file():
        keep_file(track.id, lib / f.path)  # the file the action made: kept for a redo
    if incoming is None:
        if f is not None:
            session.delete(f)
        return
    rel = old["path"]
    target = lib / rel
    if target.exists():  # (another song took the name meanwhile)
        target = target.with_name(f"{target.stem} ({track.id}){target.suffix}")
        rel = target.relative_to(lib).as_posix()
    safe_files.move(incoming, target)
    if f is None:
        f = AudioFile(track_id=track.id, path=rel)
    for c in FILE_COLUMNS:
        if c in old:
            setattr(f, c, old[c])
    f.path, f.tagged_playlists = rel, ""  # tagged again by sync_track_file
    from music_organizer.services.file_info import take_gain  # noqa: PLC0415
    take_gain(f, target)
    session.add(f)


# ---------------- YouTube ----------------

def youtube_step(session: Session, track_id: int, playlist_id: int, video_id: str, op: str, position: int | None,
                 error: str = "", action_id: int | None = None) -> None:
    """A change LibSync made (or tried) in a YouTube playlist, as a row of the action it belongs to: the one under way
    for the song, else action_id (a job that does the YouTube part of an action later)."""
    rec = current(track_id)
    if rec is not None:
        action_id = rec.action_id()
    if action_id is None or session.get(Action, action_id) is None:
        return
    data = {"playlist_id": playlist_id, "video_id": video_id, "op": op, "position": position, "error": error}
    session.add(ChangeLog(track_id=track_id, action_id=action_id, kind="youtube",
                          field=f"youtube:{playlist_id}:{video_id}", new_value=op, new_data=data, origin="youtube"))


def youtube_steps(session: Session, act: Action) -> list[dict]:
    """The YouTube steps of an entry that were done, newest first: what an Undo on YouTube reverses."""
    rows = [r for r in rows_of(session, act) if r.kind == "youtube" and not (r.new_data or {}).get("error")]
    return [r.new_data for r in reversed(rows)]
