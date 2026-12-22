"""A song's History: one entry per action, with Undo and redo of the whole action.

    with history.action(session, track, "db_wrong"):
        reject_entry(session, track)        # unchanged code

The song's state is read before and after the action (`snapshot`). What differs is saved as the action's rows
(ChangeLog), one per part of the state (`key`). Nothing changed: no entry. The caller commits.

Undo puts back the "before" of every row, if each part is still as the action left it and no later action that is in
effect changed it too. The undo is an action of its own (undo_of): undoing it is a redo. Old covers and files that
an action replaced are kept on this computer (local_dir()/history) for KEEP_DAYS, so that Undo can bring them back.
YouTube steps are rows too (kind youtube): they are undone on YouTube only when you ask for it (app.job_undo_youtube).
docs/history.md says what is kept and what can be undone.
"""
from __future__ import annotations

import hashlib
import logging
import shutil
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlmodel import Session, select

from music_organizer.config import get_data_dir, local_dir
from music_organizer.db.models import (EDITABLE_FIELDS, Action, AudioFile, ChangeLog, Playlist, PlaylistEntry, Source,
                                       Track, utcnow)

KEEP_DAYS = 30  # kept covers and files: Undo of an older action that needs them is refused

# Parts of the song made of Track columns: an action that changes one of them can be undone.
TRACK_GROUPS = {
    "entry": ("db_status", "db_source", "db_id", "db_url", "db_note", "db_cover_url", "data_status", "data_note",
              "db_checked_at"),
    "rejected": ("db_rejected",),
    "approval": ("user_approved",),
    "data_approval": ("data_approved",),
}
# Bookkeeping that follows the parts above. Put back by Undo where it is still as the action left it; never a reason
# to refuse an Undo, and alone it makes no History entry.
STATE = ("db_dirty", "db_edited", "db_stale", "db_previews", "name_source", "name_source_url", "category_source",
         "series_id")
DATES = {"db_checked_at", "rejected_at", "last_checked", "created_at"}
SOURCE_FLAGS = ("track_id", "rejected", "suggested", "replacement", "origin")
FILE_COLUMNS = ("path", "source_id", "format", "bitrate", "size", "fingerprint")
FIELD_NAMES = {"title": "Title", "artist": "Artist", "series": "Series", "theme": "Info", "category": "Category",
               "variant": "Variant", "year": "Year"}

# Names of actions that aren't buttons (app.ACTIONS has the others).
LABELS = {
    "edit": "Edit", "reset_field": "Reset field", "undo": "Undo", "redo": "Redo", "lookup": "Look up with the new video",
    "playlist_add": "Add to playlist", "playlist_remove": "Remove from playlist", "playlist_category": "Playlist category",
    "cleanup": "Format clean-up", "names": "Names page", "import": "Import", "legacy": "Change",
    # Entries made by actions that are gone (from older versions)
    "redetect": "Re-detect names", "lock": "Lock",
}
# Actions whose Undo the next search may take back: the page says how to keep it.
SEARCHES = {"db_search", "db_accept", "data_auto", "video_check", "lookup", "redetect"}
# What wrote a field without an action of its own (set_field outside `action`): the History entry it gets.
ORIGIN_KEYS = {"manual": "edit", "database": "db_search", "re-detect": "redetect", "reset": "reset_field",
               "playlist": "playlist_category", "cleanup": "cleanup", "import": "import"}


class UndoError(ValueError):
    pass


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
    """The mark of the field itself (the whole-track lock is part of `state`)."""
    return "lock" if field in (track.locked_fields or []) else "hint" if field in (track.hinted_fields or []) else ""


def _cover_file(track: Track) -> Path | None:
    if not track.cover_path:
        return None
    path = get_data_dir() / track.cover_path
    return path if path.is_file() else None


def _source_data(src: Source) -> dict:
    return {c: _plain(getattr(src, c)) for c in Source.model_fields}


def snapshot(session: Session, track: Track) -> dict[str, Any]:
    """The song's state, part by part ({key: data}). A part that isn't there (an upload the song doesn't have, a
    playlist it isn't in) has no key: `_default` says what it is."""
    session.flush()
    snap: dict[str, Any] = {}
    for f in EDITABLE_FIELDS:
        snap[f] = {"value": getattr(track, f), "mark": field_mark(track, f)}
    for group, columns in TRACK_GROUPS.items():
        snap[group] = {c: _plain(getattr(track, c)) for c in columns}
    cover = _cover_file(track)
    snap["cover"] = {"source": track.cover_source, "path": track.cover_path,
                     "hash": hashlib.sha1(cover.read_bytes()).hexdigest() if cover else ""}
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
    came from, an upload by its marks (not its title, which YouTube changes), a playlist by being in it."""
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
        return (a.get("exists"), a.get("source_id")) == (b.get("exists"), b.get("source_id"))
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
            changed.append("file")  # the same upload downloaded again: the file before is kept all the same
        if not changed and self.row is None:
            return None
        self.action_id()
        _keep_covers(self.before.get("cover"), self.cover_before, after.get("cover"))
        existing = {r.field: r for r in self.session.exec(select(ChangeLog).where(ChangeLog.action_id == self.row.id))}
        for key in changed:
            old, new = self.before.get(key, _default(key)), after.get(key, _default(key))
            if key == "file" and self.kept_file:
                old = {**old, "kept": self.kept_file}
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
            if key != "state" and same(key, old, new) and not (old or {}).get("kept"):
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
    """Both images of a changed cover are kept by their hash: Undo and redo put them back."""
    if before is None or after is None or before.get("hash") == after.get("hash"):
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
    """An action replaces the song's file: the old one is moved to the kept files, not deleted. False outside of an
    action (the caller deletes it as before)."""
    rec = current(track_id)
    if rec is None or not path.is_file():
        return False
    prune_kept()
    folder = kept_dir("files")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{uuid.uuid4().hex[:12]}-{path.name}"
    shutil.move(str(path), str(target))
    rec.kept_file = str(target)
    return True


def prune_kept() -> None:
    """Kept covers and files older than KEEP_DAYS are deleted (a file to the Recycle Bin). Whenever something new is
    kept."""
    from music_organizer import recycle  # noqa: PLC0415
    limit = time.time() - KEEP_DAYS * 86400
    for what in ("covers", "files"):
        folder = kept_dir(what)
        if not folder.is_dir():
            continue
        for p in folder.iterdir():
            try:
                if p.stat().st_mtime < limit:
                    recycle.recycle(p) if what == "files" else p.unlink()
            except OSError:
                pass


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
            return "not checked"
        what = {"matched": "found", "doubt": "found, unsure", "not_found": "not found",
                "unavailable": "databases unreachable"}.get(status, status)
        return f"{what} in {data['db_source']}" if data.get("db_source") and status in ("matched", "doubt") else what
    if kind == "rejected":
        return ", ".join(data.get("db_rejected") or []) or "none"
    if kind in ("approval", "data_approval"):
        return "yes" if any(data.values()) else "no"
    if kind == "cover":
        return {"database": "official cover", "manual": "your own", "youtube": "YouTube thumbnail", "file": "from the file",
                "thumbnail": "YouTube thumbnail", "none": "no cover"}.get(data.get("source") or "",
                                                                         "YouTube thumbnail" if data.get("path") else "none")
    if kind == "video":
        return data.get("label") or "none"
    if kind == "file":
        return "downloaded" if data.get("exists") else "none"
    if kind == "source":
        marks = [m for m, on in (("wrong song", data.get("rejected")), ("suggestion", data.get("suggested")),
                                 ("replacement", data.get("replacement"))) if on]
        return ", ".join(marks) or "one of its uploads"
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
        return f"Upload “{title}”", row.old_value, row.new_value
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
    return {"entry": "DB entry", "rejected": "Wrong DB entries", "approval": "Approved without DB entry",
            "data_approval": "Data approved", "cover": "Cover", "video": "Video", "file": "File"}.get(kind, key), \
        row.old_value or "—", row.new_value or "—"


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
    """The rows Undo puts back: not YouTube (that is asked for), not told-only rows, not uploads the action found."""
    return [r for r in rows if r.kind not in ("youtube", "merge", "state")
            and not (r.kind == "source" and r.old_data is None)]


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
        if not same(r.field, now.get(r.field, _default(r.field)), r.new_data):
            what, _old, _new = describe(session, r)
            return f"{what} changed since then"
    for r in todo:
        old = r.old_data or {}
        if r.kind == "cover" and old.get("hash") and not (kept_dir("covers") / f"{old['hash']}.jpg").is_file():
            return f"The cover from before is no longer kept (only for {KEEP_DAYS} days)"
        if r.kind == "file" and old.get("exists") and not (old.get("kept") and Path(old["kept"]).is_file()):
            return f"The file from before is no longer kept (only for {KEEP_DAYS} days)" if old.get("kept") \
                else "The file from before wasn't kept"
        if r.kind == "video" and old.get("label") and not old.get("id"):
            return "The upload from before is no longer known"
        if r.kind == "video" and old.get("id"):
            src = session.get(Source, old["id"])
            back = next((x for x in todo if x.field == f"source:{old['id']}"), None)
            if (src is None or src.track_id != act.track_id) and back is None:
                return "The upload from before is no longer known"
        if r.kind == "source" and session.get(Source, int(r.field.partition(":")[2])) is None:
            taken = session.exec(select(Source).where(Source.platform == old.get("platform"),
                                                      Source.external_id == old.get("external_id"))).first()
            if taken is not None:
                return f"The upload {old.get('platform')}:{old.get('external_id')} belongs to another song now"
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

def undo(session: Session, act: Action, batch: str = "") -> Action:
    """Put back what the entry changed, as a new entry (an undo; of an undo: a redo). Raises UndoError. The caller
    commits, then brings the file up to date (app.after_track_change)."""
    from music_organizer.services import jobs  # noqa: PLC0415
    problem = undo_problem(session, act, busy=bool(jobs.pending_for(act.track_id)))
    if problem:
        raise UndoError(problem)
    track = session.get(Track, act.track_id)
    redo = act.undo_of is not None and act.key != "redo"  # undoing an undo
    label = ("Redo: " if redo else "Undo: ") + label_of(base_of(session, act))
    todo = _undoable(rows_of(session, act))
    state = next((r for r in rows_of(session, act) if r.kind == "state"), None)
    with action(session, track, "redo" if redo else "undo", batch=batch, label=label, undo_of=act.id) as rec:
        for order in ("source", "video", "playlist", "file", "cover", "entry", "rejected", "approval",
                      "data_approval", "field"):
            for r in todo:
                if r.kind == order:
                    _put_back(session, track, r, rec)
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


def _put_back(session: Session, track: Track, row: ChangeLog, rec: Recording) -> None:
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
        _put_back_cover(track, old or {})
    elif kind == "video":
        sid = (old or {}).get("id")
        src = session.get(Source, sid) if sid else None
        track.preferred_source_id = src.id if src is not None else None
    elif kind == "source":
        _put_back_source(session, int(row.field.partition(":")[2]), old)
    elif kind == "playlist":
        _put_back_playlist(session, track, int(row.field.partition(":")[2]), old or {})
    elif kind == "file":
        _put_back_file(session, track, old or {})
    session.add(track)


def _put_back_cover(track: Track, old: dict) -> None:
    data = get_data_dir()
    if old.get("hash"):
        rel = old.get("path") or f"covers/{track.id}.jpg"
        (data / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kept_dir("covers") / f"{old['hash']}.jpg", data / rel)
        track.cover_path = rel
    else:
        if track.cover_path:  # kept by its hash (Recording.finish): a redo brings it back
            (data / track.cover_path).unlink(missing_ok=True)
        track.cover_path = old.get("path")
    track.cover_source = old.get("source") or ""


def _put_back_source(session: Session, source_id: int, old: dict | None) -> None:
    src = session.get(Source, source_id)
    if old is None:
        return  # found by the action: it stays one of the song's uploads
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


def _put_back_file(session: Session, track: Track, old: dict) -> None:
    from music_organizer.config import load_config  # noqa: PLC0415
    lib = load_config().library_path
    f = session.exec(select(AudioFile).where(AudioFile.track_id == track.id)).first()
    if f is not None and (lib / f.path).is_file():
        keep_file(track.id, lib / f.path)  # the file the action made: kept for a redo
    if not old.get("exists"):
        if f is not None:
            session.delete(f)
        return
    rel = old["path"]
    target = lib / rel
    if target.exists():  # (another song took the name meanwhile)
        target = target.with_name(f"{target.stem} ({track.id}){target.suffix}")
        rel = target.relative_to(lib).as_posix()
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(old["kept"], str(target))
    if f is None:
        f = AudioFile(track_id=track.id, path=rel)
    for c in FILE_COLUMNS:
        if c in old:
            setattr(f, c, old[c])
    f.path, f.tagged_playlists = rel, ""  # tagged again by sync_track_file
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


# ---------------- entries from before actions were kept ----------------

LEGACY_LABELS = {"manual": "Edit", "database": "Search Databases", "re-detect": "Names from the video",
                 "reset": "Reset", "playlist": "Playlist category", "cleanup": "Format clean-up", "undo": "Undo",
                 "import": "Import", "merge": "Merge into this song", "search": "Replace song locally",
                 "link": "Add video link"}


def migrate_legacy(session: Session) -> int:
    """Once: every History row from before actions were kept becomes an entry of its own (as it was shown). Its Undo
    puts back the value (an old `video` row: the upload, if it is still known). An undone row and the undo row that
    undid it are paired. Returns the number of rows."""
    import re  # noqa: PLC0415
    rows = list(session.exec(select(ChangeLog).where(ChangeLog.action_id == None).order_by(ChangeLog.id)))  # noqa: E711
    if not rows:
        return 0
    made: dict[int, Action] = {}
    for r in rows:
        act = Action(track_id=r.track_id, key="dup_merge" if r.field == "merged" else "legacy",
                     label="" if r.field == "merged" else LEGACY_LABELS.get(r.origin, r.origin.capitalize() or "Change"),
                     origin="you" if r.origin in ("manual", "undo", "reset", "search", "link") else "auto",
                     created_at=r.created_at)
        session.add(act)
        session.flush()
        made[r.id] = act
        r.action_id = act.id
        if r.field == "merged":
            r.kind = "merge"
        elif r.field == "video":
            r.kind = "video"
            ids = []
            for label in (r.old_value, r.new_value):
                m = re.search(r"\((\w+):([^()]+)\)$", label or "")
                src = session.exec(select(Source).where(Source.platform == m.group(1), Source.external_id == m.group(2))
                                   ).first() if m else None
                ids.append({"id": src.id if src else None, "label": label} if label else {"id": None, "label": ""})
            r.old_data, r.new_data = ids
        elif r.field in EDITABLE_FIELDS:
            r.kind = "field"
            r.old_data, r.new_data = {"value": r.old_value}, {"value": r.new_value}
        else:
            r.kind = "merge"  # (nothing else was ever written; told only)
        session.add(r)
    undone = [r for r in rows if r.undone and r.field != "merged"]
    for r in rows:
        if r.origin != "undo":
            continue
        target = next((u for u in reversed(undone) if u.id < r.id and u.track_id == r.track_id and u.field == r.field
                       and u.new_value == r.old_value and u.old_value == r.new_value
                       and made[u.id].undone_by is None), None)
        if target is not None:
            made[target.id].undone_by = made[r.id].id
            made[r.id].undo_of = made[target.id].id
            made[r.id].key, made[r.id].label = "undo", "Undo: " + made[target.id].label
            session.add_all([made[target.id], made[r.id]])
    for r in undone:  # undone, but no undo row found: undone all the same
        if made[r.id].undone_by is None:
            made[r.id].undone_by = -1
            session.add(made[r.id])
    return len(rows)
