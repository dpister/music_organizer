"""All track metadata changes go through here: locking and hints, and the History (services/history.py)."""
from __future__ import annotations

from sqlmodel import Session

from music_organizer.db.models import EDITABLE_FIELDS, Track, utcnow
from music_organizer.metadata.artists import normalize_artist_field
from music_organizer.metadata.title_parser import VARIANT_LABELS, VARIANTS
from music_organizer.services import aliases, automatic, history


# Fields that decide which database entry a song matches.
IDENTITY_FIELDS = ("title", "artist", "variant", "series")
# Fields a database check searches with or works from: your hint or lock of one is a reason to check again.
SEARCH_FIELDS = (*IDENTITY_FIELDS, "theme")


class EditError(ValueError):
    pass


def _normalize(field: str, value: str) -> str:
    value = (value or "").strip()
    if field == "variant":
        by_name = {k.lower(): k for k in VARIANTS} | {v.lower(): k for k, v in VARIANT_LABELS.items()}
        if value.lower() not in by_name:
            raise EditError(f"Unknown version '{value}'. Pick one from Labels found.")
        value = by_name[value.lower()]
    if field == "title" and not value:
        raise EditError("Title can't be empty")
    if field == "artist":
        value = normalize_artist_field(value)  # always "A, B, C": no feat./ft./x
    return value


def set_field(session: Session, track: Track, field: str, value: str, origin: str = "manual",
              lock: bool = True, force: bool = False) -> bool:
    """Change one field. Returns True if the value changed.

    Manual edits lock the field (lock=True) or are saved as a *guess* (lock=False: unlocked, so a database
    match may still correct it, e.g. "Lisa" -> "LiSA"). Automatic edits (origin != manual) skip locked fields,
    unless `force` (a format-only change, such as the artist clean-up: the field stays locked).
    The History: inside an action (services/history.action) the action's entry; outside of one, an entry of its own.
    """
    if field not in EDITABLE_FIELDS:
        raise EditError(f"Field '{field}' is not editable")
    value = _normalize(field, value)
    if origin != "manual" and not force and track.is_locked(field):
        return False
    old, old_mark = getattr(track, field), history.field_mark(track, field)
    if origin == "manual":
        automatic.before_edit(track, field)
        current = [f for f in (track.locked_fields or []) if f != field]
        track.locked_fields = [*current, field] if lock else current
        hinted = [f for f in (track.hinted_fields or []) if f != field]
        track.hinted_fields = hinted if lock else [*hinted, field]  # unlocked manual edit = a hint (💡)
        if field == "category":
            track.category_source = "manual"  # your choice: playlist defaults never replace it
    if old == value:
        session.add(track)
        history.field_written(session, track, field, old, old_mark, origin)  # (the mark may have changed)
        return False
    setattr(track, field, value)
    track.updated_at = utcnow()
    if field == "title":
        aliases.follow(session, aliases.title_kind(track), value)  # the Names page shows the title the song shows
    if origin == "manual" and field in SEARCH_FIELDS:
        track.db_edited = True  # the filter "Unsearched hints / locks" shows it
    # Format-only cleanups and our own database fills don't count as "changed since the last check".
    if field in IDENTITY_FIELDS and origin not in ("database", "cleanup"):
        track.db_dirty = True  # name changed since the last database check: the Database state is "Search DB"
        if origin == "manual" and field in ("title", "artist"):
            track.name_source, track.name_source_url = "manual", ""
    session.add(track)
    history.field_written(session, track, field, old, old_mark, origin)
    return True
