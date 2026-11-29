"""All track metadata changes go through here: locking + change history + undo."""
from __future__ import annotations

from sqlmodel import Session, select

from music_organizer.db.models import EDITABLE_FIELDS, ChangeLog, Track, utcnow
from music_organizer.metadata.title_parser import VARIANT_LABELS, VARIANTS


# Fields that decide which database entry a song matches.
IDENTITY_FIELDS = ("title", "artist", "variant", "series")


class EditError(ValueError):
    pass


def _normalize(field: str, value: str) -> str:
    value = (value or "").strip()
    if field == "variant":
        by_name = {k.lower(): k for k in VARIANTS} | {v.lower(): k for k, v in VARIANT_LABELS.items()}
        if value.lower() not in by_name:
            raise EditError(f"Unknown variant '{value}'. Pick one from Labels found.")
        value = by_name[value.lower()]
    if field == "title" and not value:
        raise EditError("Title can't be empty")
    return value


def set_field(session: Session, track: Track, field: str, value: str, origin: str = "manual") -> bool:
    """Change one field. Returns True if changed.

    Manual edits lock the field; automatic edits (origin != manual/undo) skip locked fields.
    """
    if field not in EDITABLE_FIELDS:
        raise EditError(f"Field '{field}' is not editable")
    value = _normalize(field, value)
    automatic = origin not in ("manual", "undo")
    if automatic and track.is_locked(field):
        return False
    old = getattr(track, field)
    if origin == "manual" and field not in (track.locked_fields or []):
        track.locked_fields = [*(track.locked_fields or []), field]
    if old == value:
        session.add(track)
        return False
    setattr(track, field, value)
    track.updated_at = utcnow()
    if field in IDENTITY_FIELDS and origin != "database":
        track.db_dirty = True  # name changed since the last database check: "Recheck changed songs" picks it up
        if origin == "manual" and field in ("title", "artist"):
            track.name_source = "manual"
    session.add(track)
    session.add(ChangeLog(track_id=track.id, field=field, old_value=old, new_value=value, origin=origin))
    return True


def set_lock(session: Session, track: Track, field: str | None, locked: bool) -> None:
    """field=None toggles the whole-track lock."""
    if field is None:
        track.locked = locked
    else:
        current = set(track.locked_fields or [])
        current.add(field) if locked else current.discard(field)
        track.locked_fields = sorted(current)
    session.add(track)


def undo_change(session: Session, change_id: int) -> Track:
    change = session.get(ChangeLog, change_id)
    if change is None or change.undone:
        raise EditError("Nothing to undo")
    track = session.get(Track, change.track_id)
    if getattr(track, change.field) != change.new_value:
        raise EditError(f"'{change.field}' was changed again afterwards; undo the newer change first")
    setattr(track, change.field, change.old_value)
    track.updated_at = utcnow()
    change.undone = True
    session.add_all([track, change])
    session.add(ChangeLog(track_id=track.id, field=change.field, old_value=change.new_value,
                          new_value=change.old_value, origin="undo"))
    return track


def history(session: Session, track_id: int) -> list[ChangeLog]:
    return list(session.exec(
        select(ChangeLog).where(ChangeLog.track_id == track_id).order_by(ChangeLog.id.desc())
    ))
