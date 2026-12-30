"""Which fields are verified: the Data label is green only if all of them are, or you approved the Data (docs/states.md,
"Data").

`Track.data_open`: {field: why the last search didn't confirm it}, written by the search (matching.judge_data: title,
artist, year; anime_info.enrich_anime: series, Info). None: last searched before LibSync kept it."""
from __future__ import annotations

from typing import Any

from music_organizer.db.models import Track
from music_organizer.services import automatic, search_log

FIELDS = {"title": "Title", "artist": "Artist", "series": "Series", "theme": "Info", "year": "Year"}
NEEDED = ("title", "artist")  # empty is not fine


def unverified(track: Track) -> dict[str, str]:
    """{field: the reason}. A locked field is verified, a hint once a search confirmed it. An empty field is fine if
    every service responded."""
    silent = {f: "; ".join(why) for f, why in search_log.reasons(track).items()} if track.incomplete else {}
    out = {}
    for f in FIELDS:
        if track.is_locked(f):
            continue
        there = bool(getattr(track, f)) or f in NEEDED
        if there and track.is_hinted(f) and not _confirmed(track, f):
            out[f] = "your hint, not confirmed by a search yet"
        elif f in silent:
            out[f] = silent[f][0].lower() + silent[f][1:]
        elif there and (why := _open(track, f)):
            out[f] = why
    return out


def _confirmed(track: Track, field: str) -> bool:
    """The last search confirmed or corrected this hint, or found the same by itself."""
    auto = track.auto_values or {}
    if field not in auto:  # hinted before LibSync kept that
        return track.data_status == "confident" and not track.db_edited
    searched = field in automatic.names(track, "searched") and field not in automatic.names(track, "edited")
    return (searched or auto[field] == getattr(track, field)) and not _open(track, field)


def _open(track: Track, field: str) -> str:
    if not track.data_status:
        return "not searched yet"
    if track.data_open is not None:
        return track.data_open.get(field, "")
    if track.data_status == "confident":
        return ""
    note = track.data_note[:1].lower() + track.data_note[1:]
    if track.data_status == "conflict" and note and not note.startswith("best guess"):
        from music_organizer.services.matching import _field_of  # noqa: PLC0415 - (it imports this package)
        return "; ".join(text for text in note.split("; ") if _field_of(text) == field)
    return (note or "no database confirmed it") if field in NEEDED else ""


def lines(track: Track) -> list[str]:
    """'Series: no anime database knows it', for the Data menu and the song page."""
    return [f"{FIELDS[f]}: {why}" for f, why in unverified(track).items()]


def clean(value: Any) -> dict[str, str] | None:
    """`Track.data_open` as an audio file's tag has it."""
    if not isinstance(value, dict):
        return None
    return {f: v[:300] for f, v in value.items() if f in FIELDS and isinstance(v, str)}
