"""Check songs against music databases (Deezer, MusicBrainz).

A song only counts as *matched* when a database entry agrees on title, artist, variant AND length.
The length check is what protects variants: a nightcore upload is ~70-93% as long as the original,
so an "original" whose YouTube length is 80% of the database entry is NOT accepted - it's flagged
("maybe a nightcore / sped-up version?") instead of silently matched to the original song.
"""
from __future__ import annotations

import re
import unicodedata
import urllib.parse
from dataclasses import dataclass

from rapidfuzz import fuzz

from music_organizer.metadata.http import get_json
from music_organizer.metadata.title_parser import VARIANT_LABELS, detect_variant


@dataclass
class DbCandidate:
    provider: str
    id: str
    url: str
    title: str
    artist: str
    duration: float | None = None  # seconds
    album: str = ""
    year: str = ""
    cover_url: str = ""


@dataclass
class MatchResult:
    status: str  # matched | doubt | not_found
    candidate: DbCandidate | None = None
    note: str = ""


# ---------------- providers ----------------

def deezer_search(title: str, artist: str) -> list[DbCandidate]:
    q = f"{artist} {title}".strip()
    data = get_json("https://api.deezer.com/search?" + urllib.parse.urlencode({"q": q, "limit": 15}), "deezer", 0.15)
    out = []
    for t in data.get("data") or []:
        album = t.get("album") or {}
        out.append(DbCandidate(
            provider="Deezer", id=f"deezer:{t['id']}", url=t.get("link") or f"https://www.deezer.com/track/{t['id']}",
            title=t.get("title") or "", artist=(t.get("artist") or {}).get("name", ""),
            duration=float(t["duration"]) if t.get("duration") else None, album=album.get("title", ""),
            cover_url=album.get("cover_xl") or album.get("cover_big") or "",
        ))
    return out


def _lucene(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def musicbrainz_search(title: str, artist: str) -> list[DbCandidate]:
    query = f'recording:"{_lucene(title)}"' + (f' AND artist:"{_lucene(artist)}"' if artist else "")
    url = "https://musicbrainz.org/ws/2/recording?" + urllib.parse.urlencode({"query": query, "fmt": "json", "limit": 10})
    data = get_json(url, "musicbrainz", 1.1)  # MusicBrainz allows ~1 request/second
    out = []
    for r in data.get("recordings") or []:
        releases = r.get("releases") or []
        dates = sorted(x.get("date", "") for x in releases if x.get("date"))
        rg = next(((x.get("release-group") or {}).get("id") for x in releases if x.get("release-group")), None)
        rel = releases[0]["id"] if releases else None
        cover = (f"https://coverartarchive.org/release-group/{rg}/front-500" if rg
                 else f"https://coverartarchive.org/release/{rel}/front-500" if rel else "")
        out.append(DbCandidate(
            provider="MusicBrainz", id=f"musicbrainz:{r['id']}", url=f"https://musicbrainz.org/recording/{r['id']}",
            title=r.get("title") or "", artist="".join(
                c.get("name", "") + c.get("joinphrase", "") for c in r.get("artist-credit") or []),
            duration=r["length"] / 1000 if r.get("length") else None,
            album=releases[0].get("title", "") if releases else "", year=dates[0][:4] if dates else "",
            cover_url=cover,
        ))
    return out


PROVIDERS = [deezer_search, musicbrainz_search]


# ---------------- matching rules ----------------

# Versions that databases list as their own entries: only an entry of the same version can match.
# (Nightcore / sped up / slowed / 8D aren't in databases: those match the original + a length-ratio check.)
OWN_ENTRY_VARIANTS = {"remix", "cover", "live", "acoustic", "instrumental", "tv_size", "extended"}

def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"\b(?:feat\.?|ft\.?|featuring)\b.*$", "", s)  # featured artists don't decide identity
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _fmt(sec: float) -> str:
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def length_check(variant: str, yt: float | None, db: float | None) -> tuple[bool, str]:
    """Does the YouTube length fit the database length for this variant?"""
    if not yt or not db:
        return True, "length not verified"
    r = yt / db
    if variant in ("nightcore", "sped_up"):
        ok = 0.68 <= r <= 0.93
    elif variant in ("slowed", "slowed_reverb"):
        ok = 1.07 <= r <= 1.5
    elif variant == "extended":
        ok = r >= 0.97
    else:
        ok = abs(yt - db) <= max(7.0, 0.05 * db)
    if ok:
        return True, ""
    if variant not in ("nightcore", "sped_up") and 0.68 <= r <= 0.93:
        hint = "maybe a nightcore / sped-up version? Set the variant and check again"
    elif variant not in ("slowed", "slowed_reverb") and 1.07 <= r <= 1.5:
        hint = "maybe a slowed version? Set the variant and check again"
    elif r < 0.6:
        hint = "maybe a TV-size / short version?"
    else:
        hint = "maybe a different edit, or a video with intro/outro"
    return False, f"Length {_fmt(yt)} vs {_fmt(db)} in {{provider}} ({r:.0%}): {hint}"


def best_match(title: str, artist: str, variant: str, yt_duration: float | None,
               candidates: list[DbCandidate]) -> MatchResult:
    t_norm, a_norm = _norm(title), _norm(artist)
    if not t_norm:
        return MatchResult("not_found", note="no title to search for")
    best: tuple[float, DbCandidate, str] | None = None
    doubt: tuple[float, DbCandidate, str] | None = None
    rejected_variant = ""
    for c in candidates:
        c_variant = detect_variant(c.title)
        if c_variant != variant and (c_variant != "original" or variant in OWN_ENTRY_VARIANTS):
            rejected_variant = rejected_variant or (
                f"{c.provider} only has the {VARIANT_LABELS[c_variant]} version" if c_variant != "original"
                else f"{c.provider} only has the original, not the {VARIANT_LABELS[variant]} version")
            continue
        ts = fuzz.token_set_ratio(t_norm, _norm(re.sub(r"\s*[(\[-].*$", "", c.title)) or _norm(c.title))
        ts = max(ts, fuzz.token_set_ratio(t_norm, _norm(c.title)))
        if ts < 85:
            continue
        if a_norm:
            ascore = fuzz.token_set_ratio(a_norm, _norm(c.artist))
            if ascore < 75:
                continue
        else:
            ascore = 0
            # No artist: need the same title (not just overlapping words) + a length within 3 seconds.
            if (fuzz.ratio(t_norm, _norm(c.title)) < 95 or not (yt_duration and c.duration)
                    or abs(yt_duration - c.duration) > 3):
                continue
        # Entry is the same version (e.g. a "Nightcore" entry for a nightcore track): lengths should be equal.
        ok, note = length_check("original" if c_variant == variant else variant, yt_duration, c.duration)
        closeness = 0 if not (yt_duration and c.duration) else -abs(yt_duration - c.duration) / 10
        score = ts + ascore + closeness
        target = "best" if ok else "doubt"
        if target == "best" and (best is None or score > best[0]):
            best = (score, c, note)
        elif target == "doubt" and (doubt is None or score > doubt[0]):
            doubt = (score, c, note.format(provider=c.provider))
    if best:
        return MatchResult("matched", best[1], best[2])
    if doubt:
        return MatchResult("doubt", doubt[1], doubt[2])
    return MatchResult("not_found", note=rejected_variant or "no matching entry")
