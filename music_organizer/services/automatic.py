"""What a field you hinted or locked would be without you: the last search's value, or the cleaned-up video title's if
nothing was searched. Reset and "Automatic Data" put it back (docs/fields.md, "Automatic values").

`Track.auto_values`, only while a field is hinted or locked ({} = every field shows its automatic value):
{"<field>": value, ...,
 "name_source" | "name_source_url" | "category_source": what they were,
 "searched": the fields that were hinted or locked during the last search (its result relied on them),
 "edited": the fields you changed since, "dirty": the song was "Search DB" before the first of them}"""
from __future__ import annotations

from typing import Any

from music_organizer.db.models import EDITABLE_FIELDS, Track

ORIGINS = ("name_source", "name_source_url", "category_source")
LISTS = ("searched", "edited")


def _marked(track: Track) -> list[str]:
    return [f for f in EDITABLE_FIELDS if track.mark(f)]


def names(track: Track, what: str) -> list[str]:
    """what: searched | edited."""
    return (track.auto_values or {}).get(what) or []


def before_edit(track: Track, field: str) -> None:
    """You are about to hint or lock `field` (edits.set_field): its automatic value is kept."""
    auto = dict(track.auto_values or {})
    if not auto.get("edited"):
        auto["dirty"] = track.db_dirty
    if not track.mark(field):
        auto[field] = getattr(track, field)
        if field in ("title", "artist") and track.name_source != "manual":
            auto["name_source"], auto["name_source_url"] = track.name_source, track.name_source_url
        if field == "category" and track.category_source != "manual":
            auto["category_source"] = track.category_source
    auto["edited"] = list(dict.fromkeys([*(auto.get("edited") or []), field]))
    track.auto_values = auto


def start(track: Track, values: dict[str, str], origins: dict[str, str], searched: bool) -> None:
    """The names were put back to the video (naming.start_from_video). searched: a search goes on from here."""
    marked, old = _marked(track), track.auto_values or {}
    if not marked:
        track.auto_values = {}
        return
    auto: dict[str, Any] = {f: old[f] for f in marked if f in old}
    auto |= {f: values[f] for f in marked if f in values and (values[f] or f != "title")} | origins
    auto["searched"] = marked if searched else []
    track.auto_values = auto


def found(track: Track, field: str, value: str) -> None:
    """The search's value of a field that shows yours."""
    if track.mark(field):
        track.auto_values = {**(track.auto_values or {}), field: value}


def forget(track: Track, field: str) -> None:
    """`field` shows its automatic value again."""
    auto = {k: v for k, v in (track.auto_values or {}).items() if k != field}
    for what in LISTS:
        if what in auto:
            auto[what] = [f for f in auto[what] if f != field]
    track.auto_values = auto if _marked(track) else {}


def clean(value: Any) -> dict[str, Any]:
    """`Track.auto_values` as an audio file's tag has it: only what this module could have written."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {k: v for k, v in value.items() if k in (*EDITABLE_FIELDS, *ORIGINS) and isinstance(v, str)}
    for what in LISTS:
        if isinstance(value.get(what), list):
            out[what] = [f for f in value[what] if f in EDITABLE_FIELDS]
    if "dirty" in value:
        out["dirty"] = value["dirty"] is True
    return out
