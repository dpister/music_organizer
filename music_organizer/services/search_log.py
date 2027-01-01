"""Incomplete searches (docs/states.md, "Incomplete"): what a search asked the services, step by step, and which steps
stayed open because one of them didn't respond. `Track.incomplete` keeps it:
{"open": ["entry"], "log": [{"step", "service", "ok", "error", "at", "verified"}]}; {} = the last search was complete.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from music_organizer.db.models import Track
from music_organizer.metadata import http

# The steps of a search (http.step), as the song page names them; it lists them in the order they were asked
STEPS = {"video": "The video's title",
         "names": "Which song is it? (the anime in the video title)", "entry": "Database entry", "anime": "Anime, opening / ending",
         "producer": "Producer", "latin": "Names in Latin letters", "cover": "Cover",
         "details": "Other details (is the channel an artist)"}
# Which steps' failures leave a step open
CAUSES = {"video": ("video",), "entry": ("video", "names", "entry"), "anime": ("anime",), "producer": ("producer",),
          "latin": ("latin",), "cover": ("cover",)}
# The fields of the table "Unverified fields", in its order
FIELDS = {"title": "Title", "artist": "Artist", "series": "Series", "theme": "Info", "year": "Year", "cover": "Cover"}
# The steps after the entry are searched with its names if they are verified (matching.names_verified)
AFTER_ENTRY = ("anime", "producer")


def pack(log: http.AskLog, open_steps: list[str], verified: bool) -> dict[str, Any]:
    """Track.incomplete after a search."""
    if not open_steps:
        return {}
    rows = [{"step": step, "service": service, "ok": not a.error, "error": a.error,
             "at": a.at.isoformat(timespec="seconds"), "verified": verified and step in AFTER_ENTRY}
            for (step, service), a in log.asked.items() if step in STEPS]
    return {"open": open_steps, "log": rows}


def close(track: Track, step: str) -> None:
    """This step has its answer without another search (a cover was loaded or chosen)."""
    now = track.incomplete or {}
    if step in now.get("open", []):
        left = [s for s in now["open"] if s != step]
        track.incomplete = {**now, "open": left} if left else {}


def clean(value: Any) -> dict[str, Any]:
    """`Track.incomplete` as an audio file's tag has it: only what pack() could have written."""
    if not isinstance(value, dict):
        return {}
    open_steps = [s for s in CAUSES if s in (value.get("open") if isinstance(value.get("open"), list) else [])]
    rows = []
    for row in value.get("log") if isinstance(value.get("log"), list) else []:
        if isinstance(row, dict) and row.get("step") in STEPS and isinstance(row.get("service"), str) and _time(row):
            rows.append({"step": row["step"], "service": row["service"], "ok": row.get("ok") is True,
                         "error": str(row.get("error") or "")[:200], "at": row["at"],
                         "verified": row.get("verified") is True})
    return {"open": open_steps, "log": rows} if open_steps else {}


def _time(row: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(row["at"]).astimezone()
    except (KeyError, TypeError, ValueError):
        return None


def service_name(key: str) -> str:
    if key == http.SONG_SEARCH:
        return f"{service_name('anisongdb')}'s song search"
    return http.SERVICES[key].name if key in http.SERVICES else key


def message(incomplete: dict | None) -> str:
    """The first line of the Incomplete label's menu ("" for a complete search)."""
    if not incomplete:
        return ""
    silent = _silent(incomplete, *(cause for s in incomplete["open"] for cause in CAUSES[s]))
    if not silent:
        return "Incomplete search"
    return "Incomplete search: " + (_did_not_respond(silent) if len(silent) == 1 else f"{len(silent)} services did not respond")


def lacks_song_search(incomplete: dict | None) -> bool:
    """Incomplete because AnisongDB's song search was off (http.SongSearchOff), maybe among others."""
    return bool(incomplete) and http.SONG_SEARCH in _silent(incomplete, *(c for s in incomplete["open"] for c in CAUSES[s]))


def _silent(incomplete: dict, *steps: str) -> list[str]:
    """The services; http.SONG_SEARCH instead of AnisongDB if only its song search was off."""
    return list(dict.fromkeys(http.SONG_SEARCH if r["error"] == http.SONG_SEARCH_OFF else r["service"]
                              for r in incomplete["log"] if not r["ok"] and r["step"] in steps))


def _did_not_respond(services: list[str]) -> str:
    if services == [http.SONG_SEARCH]:
        return f"{service_name(http.SONG_SEARCH)} was off"
    names = [service_name(s) for s in services] or ["a service"]
    return " and ".join(", ".join(names).rsplit(", ", 1)) + " did not respond"


def unverified_fields(track: Track) -> list[dict[str, Any]]:
    """The fields the open steps left unverified: [{"name", "value", "why": [reasons]}]."""
    why = reasons(track)
    return [{"name": name, "value": "" if field == "cover" else getattr(track, field), "why": why[field]}
            for field, name in FIELDS.items() if field in why]


def reasons(track: Track) -> dict[str, list[str]]:
    """{field: why an open step left it unverified}. Fields you locked are yours."""
    from music_organizer.services.matching import unreadable  # noqa: PLC0415 - (it writes the log)
    now = track.incomplete or {}
    why: dict[str, list[str]] = {}
    open_steps = now.get("open", [])

    def add(field: str, reason: str) -> None:
        if not track.is_locked(field):
            why.setdefault(field, []).append(reason[0].upper() + reason[1:])

    if "video" in open_steps:
        for field in ("title", "artist", "series", "theme"):
            add(field, f"searched with the names in the file, not the video's: {_did_not_respond(_silent(now, 'video'))}")
    if "entry" in open_steps:
        source = track.db_source or "a database"
        origin = (f"Best guess from an unsure {source} entry" if track.db_status == "doubt"
                  else f"Still from the {source} entry of an earlier search" if track.db_status == "matched" and track.db_id
                  else f"Only found in {source}, not in a music database" if track.db_status == "matched"
                  else "No database entry found")
        for field in ("title", "artist", "year"):
            add(field, f"{origin}: {_did_not_respond(_silent(now, *CAUSES['entry']))}")
    if "anime" in open_steps:
        silent = _silent(now, *CAUSES["anime"])
        for field in ("series", "theme"):
            if "entry" in open_steps:
                add(field, "looked up with an unverified title and artist")
            if silent:
                add(field, _did_not_respond(silent))
    if "producer" in open_steps:
        add("artist", f"the producer may be missing: {_did_not_respond(_silent(now, *CAUSES['producer']))}")
    if "latin" in open_steps:
        silent = _silent(now, *CAUSES["latin"])
        for field, asked in (("artist", [s for s in silent if s == "musicbrainz"]),
                             ("title", [s for s in silent if s != "musicbrainz"])):
            if asked and unreadable(track, field):
                add(field, f"no name in Latin letters: {_did_not_respond(asked)}")
    if "cover" in open_steps:
        add("cover", f"couldn't be loaded: {_did_not_respond(_silent(now, *CAUSES['cover']))}")
    return why


def view(track: Track) -> dict[str, Any] | None:
    """The section "Search logs" of the song page. None for a complete search."""
    incomplete = track.incomplete
    if not incomplete:
        return None
    steps = []
    for step in dict.fromkeys(r["step"] for r in incomplete["log"]):  # (the log is in the order asked)
        rows = [r for r in incomplete["log"] if r["step"] == step]
        steps.append({"name": STEPS[step], "open": step in incomplete["open"],
                      "guess": step in AFTER_ENTRY and not rows[0]["verified"],
                      "rows": [{**r, "service": service_name(r["service"]), "at": _time(r)} for r in rows]})
    return {"message": message(incomplete), "fields": unverified_fields(track), "steps": steps}
