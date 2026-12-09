"""Identify a downloaded song by its sound: Chromaprint fingerprint (fpcalc) -> AcoustID -> MusicBrainz recording.

The strongest evidence there is, and safe for variants: a nightcore / slowed / remixed upload sounds different,
so its fingerprint does not match the original recording. Needs:
  - fpcalc (Chromaprint), on PATH or set in Settings
  - a free AcoustID application API key (https://acoustid.org/new-application), set in Settings
"""
from __future__ import annotations

import json
import shutil
import urllib.error
import urllib.parse
from pathlib import Path

from music_organizer import procs
from music_organizer.metadata.artists import character_mask
from music_organizer.metadata.http import get_json
from music_organizer.metadata.musicdb import DbCandidate

MIN_SCORE = 0.85  # AcoustID's own confidence that the audio is this recording


def fpcalc_path(configured: str = "") -> str | None:
    if configured.strip():
        p = Path(configured.strip())
        for candidate in (p, p / "fpcalc.exe", p / "fpcalc"):
            if candidate.is_file():
                return str(candidate)
        return None
    return shutil.which("fpcalc")


def fingerprint(audio_path: Path, fpcalc: str) -> tuple[float, str]:
    """(duration in seconds, fingerprint) of an audio file."""
    out = procs.run([fpcalc, "-json", str(audio_path)], capture_output=True, text=True, timeout=120,
                         check=True)
    data = json.loads(out.stdout)
    return float(data["duration"]), data["fingerprint"]


def lookup(api_key: str, duration: float, fp: str) -> list[tuple[float, DbCandidate]]:
    """AcoustID matches as (score, candidate), best first. Only recordings MusicBrainz knows."""
    body = urllib.parse.urlencode({
        "client": api_key, "duration": int(duration), "fingerprint": fp, "format": "json",
        "meta": "recordings releasegroups sources compress",
    }).encode()
    try:
        data = get_json_post("https://api.acoustid.org/v2/lookup", body)
    except urllib.error.HTTPError as e:  # AcoustID explains errors in the body ("invalid API key")
        try:
            message = json.loads(e.read().decode("utf-8")).get("error", {}).get("message") or str(e)
        except Exception:  # noqa: BLE001
            message = str(e)
        raise RuntimeError(f"AcoustID: {message}") from e
    if data.get("status") != "ok":
        raise RuntimeError(f"AcoustID: {data.get('error', {}).get('message', data)}")
    out: list[tuple[float, DbCandidate]] = []
    for result in data.get("results") or []:
        score = float(result.get("score") or 0)
        for rec in result.get("recordings") or []:
            if not rec.get("title"):
                continue
            groups = rec.get("releasegroups") or []
            # prefer an album/single over compilations for the cover
            group = next((g for g in groups if g.get("type") in ("Album", "Single", "EP")), groups[0] if groups else {})
            credit = [a for a in rec.get("artists") or [] if a.get("name")]
            # character songs: the characters, not their voice actors ('桜島麻衣(CV:瀬戸麻沙美)' -> 桜島麻衣)
            mask = character_mask([a.get("joinphrase", "") for a in credit])
            voiced_by = [a["name"] for a, keep in zip(credit, mask) if not keep]
            credit = [a for a, keep in zip(credit, mask) if keep]
            out.append((score, DbCandidate(
                provider="AcoustID", id=f"musicbrainz:{rec['id']}", url=f"https://musicbrainz.org/recording/{rec['id']}",
                title=rec["title"], artist=", ".join(a["name"] for a in credit),
                artists=[a["name"] for a in credit],
                artist_ids=[a.get("id", "") for a in credit], performers=voiced_by,
                popularity=int(rec.get("sources") or 0),
                duration=float(rec["duration"]) if rec.get("duration") else None, album=group.get("title", ""),
                cover_url=f"https://coverartarchive.org/release-group/{group['id']}/front-500" if group.get("id") else "",
            )))
    out.sort(key=lambda x: -x[0])
    return out


def get_json_post(url: str, body: bytes) -> dict:
    from music_organizer.metadata.http import get_bytes  # noqa: PLC0415
    return json.loads(get_bytes(url, "acoustid", data=body, accept="application/json",
                                content_type="application/x-www-form-urlencoded").decode("utf-8"))


__all__ = ["MIN_SCORE", "fingerprint", "fpcalc_path", "get_json", "lookup"]
