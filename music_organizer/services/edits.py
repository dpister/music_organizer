"""All track metadata changes go through here: locking + change history + undo."""
from __future__ import annotations

from sqlmodel import Session, select

from music_organizer.db.models import EDITABLE_FIELDS, ChangeLog, Track, utcnow
from music_organizer.metadata.artists import normalize_artist_field
from music_organizer.metadata.title_parser import VARIANT_LABELS, VARIANTS
from music_organizer.services import aliases


# Fields that decide which database entry a song matches.
IDENTITY_FIELDS = ("title", "artist", "variant", "series")
# Fields a database check searches with or works from: your edit of one is a reason to check again.
SEARCH_FIELDS = (*IDENTITY_FIELDS, "theme")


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
    if field == "artist":
        value = normalize_artist_field(value)  # always "A, B, C": no feat./ft./x
    return value


def set_field(session: Session, track: Track, field: str, value: str, origin: str = "manual",
              lock: bool = True) -> bool:
    """Change one field. Returns True if changed.

    Manual edits lock the field (lock=True) or are saved as a *guess* (lock=False: unlocked, so a database
    match may still correct it, e.g. "Lisa" -> "LiSA"). Automatic edits (origin != manual/undo) skip locked fields.
    """
    if field not in EDITABLE_FIELDS:
        raise EditError(f"Field '{field}' is not editable")
    value = _normalize(field, value)
    automatic = origin not in ("manual", "undo")
    if automatic and track.is_locked(field):
        return False
    old = getattr(track, field)
    if origin == "manual":
        current = [f for f in (track.locked_fields or []) if f != field]
        track.locked_fields = [*current, field] if lock else current
        hinted = [f for f in (track.hinted_fields or []) if f != field]
        track.hinted_fields = hinted if lock else [*hinted, field]  # unlocked manual edit = a hint (💡)
        if field == "category":
            track.category_source = "manual"  # your choice: playlist defaults never replace it
    if old == value:
        session.add(track)
        return False
    setattr(track, field, value)
    track.updated_at = utcnow()
    if field == "title":
        aliases.follow(session, aliases.title_kind(track), value)  # the Names page shows the title the song shows
    if origin == "manual" and field in SEARCH_FIELDS:
        track.db_edited = True  # "Recheck changed songs" picks it up
    # Format-only cleanups and our own database fills don't count as "changed since the last check".
    if field in IDENTITY_FIELDS and origin not in ("database", "cleanup"):
        track.db_dirty = True  # name changed since the last database check: the Database state is "Check DB"
        if origin == "manual" and field in ("title", "artist"):
            track.name_source, track.name_source_url = "manual", ""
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
    if change.field == "merged":
        raise EditError("A merge can't be undone")
    if change.field == "video":  # another upload became the song's video: the one before it is again
        from music_organizer.services.videos import undo_video_change  # noqa: PLC0415
        undo_video_change(session, track, change)
        return track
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
