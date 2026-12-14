"""VocaDB (vocadb.net): who made a song that only credits a voice synth ('World is Mine' by Hatsune Miku -> ryo).

Music databases often credit Vocaloid songs to the voice alone, and the uploading channel is as often a fan as the
producer. VocaDB lists every Vocaloid / UTAU / SynthV song with its roles (producer, vocalist, illustrator, ...).
Asked only for a song whose credited artists are all voices (services/matching.py).
"""
from __future__ import annotations

import urllib.parse

from music_organizer.metadata import romaji, voices
from music_organizer.metadata.http import get_json

API = "https://vocadb.net/api/songs"
LENGTH_TOLERANCE = 30  # seconds: only another song of the same name is this far off (a PV adds an intro)


def _names(entry: dict, category: str) -> list[str]:
    """The names of the artists credited for `category` ("Producer", "Vocalist"), support roles left out."""
    out = []
    for a in entry.get("artists") or []:
        if a.get("isSupport") or category not in (a.get("categories") or ""):
            continue
        name = (a.get("artist") or {}).get("name") or a.get("name") or ""
        if name and name not in out:
            out.append(name)
    return out


def producers(title: str, sung_by: list[str], length: float | None = None) -> list[str]:
    """The producers of the song called `title` that `sung_by` (voice names) sing, in Latin letters where VocaDB
    has them; [] if VocaDB doesn't know it for sure. Originals first, then remasters (never covers)."""
    if not title or not sung_by:
        return []
    query = urllib.parse.urlencode({"query": title, "fields": "Artists", "maxResults": 10, "nameMatchMode": "Auto",
                                    "lang": "Romaji", "sort": "RatingScore", "songTypes": "Original,Remaster"})
    data = get_json(f"{API}?{query}", "vocadb")
    wanted = {voices.voice_name(v) or v for v in sung_by}
    for entry in sorted(data.get("items") or [], key=lambda e: e.get("songType") != "Original"):
        names = [entry.get("name") or "", entry.get("defaultName") or "", *(entry.get("additionalNames") or "").split(", ")]
        if not any(n and romaji.same_name(n, title, 90) for n in names):
            continue
        sung = {voices.voice_name(v) or v for v in _names(entry, "Vocalist")}
        if not wanted & sung:
            continue
        seconds = entry.get("lengthSeconds") or 0
        if length and seconds and abs(seconds - length) > LENGTH_TOLERANCE:
            continue
        found = [p for p in _names(entry, "Producer") if not voices.is_voice(p)]
        if found:
            return found
    return []
