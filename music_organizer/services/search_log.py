"""Incomplete searches (docs/states.md, "Incomplete"): what a search asked the services, step by step, and which steps
stayed open because one of them didn't respond. `Track.incomplete` keeps it:
{"open": ["entry"], "log": [{"step", "service", "ok", "error", "at", "verified"}]}; {} = the last search was complete.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from music_organizer.db.models import Track
from music_organizer.metadata import http

# The steps of a search (http.step), in their order, as the song page names them
STEPS = {"names": "Names from the video", "entry": "Database entry", "anime": "Anime, opening / ending",
         "producer": "Producer", "latin": "Names in Latin letters", "cover": "Cover",
         "details": "Other details (is the channel an artist)"}
# Which steps' failures leave a step open
CAUSES = {"entry": ("names", "entry"), "anime": ("anime",), "producer": ("producer",),
          "latin": ("latin",), "cover": ("cover",)}
OPEN_WORDS = {"entry": "the database entry", "anime": "the anime", "producer": "the producer",
              "latin": "the names in Latin letters", "cover": "the cover"}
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
    return http.SERVICES[key].name if key in http.SERVICES else key


def message(incomplete: dict | None) -> str:
    """The first line of the Incomplete label's menu ("" for a complete search)."""
    if not incomplete:
        return ""
    steps = {cause for s in incomplete["open"] for cause in CAUSES[s]}
    silent = list(dict.fromkeys(r["service"] for r in incomplete["log"] if not r["ok"] and r["step"] in steps))
    if not silent:
        return "Incomplete search"
    who = service_name(silent[0]) if len(silent) == 1 else f"{len(silent)} services"
    return f"Incomplete search: {who} did not respond"


def view(incomplete: dict | None) -> dict[str, Any] | None:
    """The section "Search logs" of the song page. None for a complete search."""
    if not incomplete:
        return None
    words = [OPEN_WORDS[s] for s in incomplete["open"]]
    steps = []
    for step, name in STEPS.items():
        rows = [r for r in incomplete["log"] if r["step"] == step]
        if rows:
            steps.append({"name": name, "open": step in incomplete["open"],
                          "guess": step in AFTER_ENTRY and not rows[0]["verified"],
                          "rows": [{**r, "service": service_name(r["service"]), "at": _time(r)} for r in rows]})
    return {"message": message(incomplete), "steps": steps,
            "open": " and ".join(", ".join(words).rsplit(", ", 1))}
