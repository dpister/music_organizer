"""Identify a downloaded song by its sound: Chromaprint fingerprint (fpcalc) -> AcoustID -> MusicBrainz recording.

The strongest evidence there is, and safe for variants: a nightcore / slowed / remixed upload sounds different,
so its fingerprint does not match the original recording. Needs:
  - fpcalc (Chromaprint), on PATH, set in Settings or downloaded there
  - a free AcoustID application API key (https://acoustid.org/new-application), set in Settings
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
from pathlib import Path

from music_organizer import procs
from music_organizer.metadata.artists import character_mask
from music_organizer.metadata.http import get_json
from music_organizer.metadata.musicdb import DbCandidate

MIN_SCORE = 0.85  # AcoustID's own confidence that the audio is this recording


def fpcalc_path(configured: str = "") -> str | None:
    """The folder or file set in Settings, else PATH, else the downloaded copy (services/tools.py)."""
    from music_organizer.services import tools  # noqa: PLC0415
    return tools.fpcalc_path(configured)


def fingerprint(audio_path: Path, fpcalc: str) -> tuple[float, str]:
    """(duration in seconds, fingerprint) of an audio file."""
    out = procs.run([fpcalc, "-json", str(audio_path)], capture_output=True, text=True, timeout=120,
                         check=True)
    data = json.loads(out.stdout)
    return float(data["duration"]), data["fingerprint"]


# Comparing two files directly (is this upload the same recording as my file?), on this computer. Measured on the
# library: the same upload again 0.998, the official upload of the same recording 0.93, another version of the song
# 0.77, a 90 s TV edit of it 0.86, another song about 0.5 (chance).
SAME_SOUND = 0.90
COMPARE_SECONDS = 120   # the first two minutes are compared
MAX_SHIFT = 80          # how far the two may be shifted in time: 80 frames of ~0.124 s = 10 s (a longer intro)


def raw_fingerprint(audio_path: Path, fpcalc: str, seconds: int = COMPARE_SECONDS) -> tuple[float, list[int]]:
    """(duration in seconds, the fingerprint as numbers: 32 bits per ~0.124 s) of the start of a file."""
    out = procs.run([fpcalc, "-raw", "-json", "-length", str(seconds), str(audio_path)], capture_output=True,
                    text=True, timeout=120, check=True)
    data = json.loads(out.stdout)
    return float(data["duration"]), [int(x) & 0xFFFFFFFF for x in data["fingerprint"]]


def decode(compressed: str) -> list[int]:
    """The numbers of raw_fingerprint from the compressed text of fingerprint() (Chromaprint's format: which bits
    change from one number to the next, as distances in 3 bits, longer ones with 5 more)."""
    data = base64.urlsafe_b64decode(compressed + "=" * (-len(compressed) % 4))
    count, data, pos = int.from_bytes(data[1:4], "big"), data[4:], 0

    def read(bits: int) -> int:
        nonlocal pos
        if pos + bits > len(data) * 8:
            raise ValueError("not a fingerprint")
        value = int.from_bytes(data[pos >> 3:(pos >> 3) + 2], "little") >> (pos & 7) & (1 << bits) - 1
        pos += bits
        return value
    steps, ends = [], 0
    while ends < count:
        steps.append(read(3))
        ends += steps[-1] == 0
    pos = (pos + 7) // 8 * 8
    out, number, bit = [], 0, 0
    for step in steps:
        if step == 0:  # the next number
            out.append(number)
            bit = 0
            continue
        bit += step + read(5) if step == 7 else step
        number ^= 1 << (bit - 1)
    return out


def similarity(a: list[int], b: list[int], max_shift: int = MAX_SHIFT, min_overlap: int = 50) -> float:
    """How alike two raw fingerprints are, 0.5 (unrelated) to 1.0 (the same sound): the share of equal bits at the
    time shift where they agree best."""
    best = 0.0
    for shift in range(-max_shift, max_shift + 1):
        lo, hi = max(0, -shift), min(len(a), len(b) - shift)
        if hi - lo < min_overlap:
            continue
        differ = sum((a[i] ^ b[i + shift]).bit_count() for i in range(lo, hi))
        best = max(best, 1.0 - differ / (32 * (hi - lo)))
    return best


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
