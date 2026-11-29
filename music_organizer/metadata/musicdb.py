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
from dataclasses import dataclass, field

from rapidfuzz import fuzz

from music_organizer.metadata.artists import split_artists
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
    artists: list[str] = field(default_factory=list)  # separate artist names (Latin where the database has one)
    native_artists: list[str] = field(default_factory=list)  # same artists in original script, if different

    def __post_init__(self):
        if not self.artists and self.artist:
            self.artists = [self.artist]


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


def _mb_latin_name(credit: dict) -> str:
    """MusicBrainz lists Japanese artists in Japanese; its 'sort name' is usually romanized ('Fukuda, Shinta')."""
    name = credit.get("name", "")
    sort = (credit.get("artist") or {}).get("sort-name", "")
    if name and not _latin(name) and sort and _latin(sort):
        last, _, first = sort.partition(", ")
        return f"{first} {last}".strip() if first else last
    return name


def _latin(s: str) -> bool:
    letters = [c for c in s if c.isalpha()]
    return bool(letters) and all(ord(c) < 0x250 for c in letters)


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
            artists=[_mb_latin_name(c) for c in r.get("artist-credit") or [] if c.get("name")],
            native_artists=[c["name"] for c in r.get("artist-credit") or [] if c.get("name")],
            duration=r["length"] / 1000 if r.get("length") else None,
            album=releases[0].get("title", "") if releases else "", year=dates[0][:4] if dates else "",
            cover_url=cover,
        ))
    return out


def itunes_search(title: str, artist: str, country: str = "US") -> list[DbCandidate]:
    term = f"{artist} {title}".strip()
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": term, "media": "music", "entity": "song", "limit": 15, "country": country})
    data = get_json(url, "itunes", 3.0)  # Apple allows roughly 20 requests per minute
    out = []
    for r in data.get("results") or []:
        if r.get("kind") != "song":
            continue
        art = r.get("artworkUrl100") or ""
        out.append(DbCandidate(
            provider="iTunes" if country == "US" else f"iTunes {country}", id=f"itunes:{r['trackId']}",
            url=r.get("trackViewUrl") or "", title=r.get("trackName") or "", artist=r.get("artistName") or "",
            artists=split_artists(r.get("artistName") or "", split_ampersand=True),
            duration=r["trackTimeMillis"] / 1000 if r.get("trackTimeMillis") else None,
            album=r.get("collectionName") or "", year=(r.get("releaseDate") or "")[:4],
            cover_url=art.replace("100x100bb", "1000x1000bb"),
        ))
    return out


def itunes_japan_search(title: str, artist: str) -> list[DbCandidate]:
    return itunes_search(title, artist, "JP")


# (provider, used for queries with Japanese-script names only?)
PROVIDERS = [deezer_search, itunes_search, musicbrainz_search]
NATIVE_PROVIDERS = [itunes_japan_search, musicbrainz_search]


# ---------------- matching rules ----------------

# Versions that databases list as their own entries: only an entry of the same version can match.
# (Nightcore / sped up / slowed / 8D aren't in databases: those match the original + a length-ratio check.)
OWN_ENTRY_VARIANTS = {"remix", "cover", "live", "acoustic", "instrumental", "extended"}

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


def _as_list(x: str | list[str]) -> list[str]:
    return [v for v in ([x] if isinstance(x, str) else x) if v and v.strip()]


def best_match(title: str | list[str], artist: str | list[str], variant: str, yt_duration: float | None,
               candidates: list[DbCandidate]) -> MatchResult:
    """title / artist may be lists of alternative spellings (all known names); any of them may match."""
    titles = [_norm(t) for t in _as_list(title)]
    artists = [_norm(a) for a in _as_list(artist)]
    titles = [t for t in titles if t]
    if not titles:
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
        c_titles = [_norm(c.title), _norm(re.sub(r"\s*[(\[-].*$", "", c.title))]
        ts = max(fuzz.token_set_ratio(t, ct) for t in titles for ct in c_titles if ct)
        if ts < 85:
            continue
        c_artists = [_norm(a) for a in [*c.artists, *c.native_artists, c.artist] if a]
        if artists:
            ascore = max((fuzz.token_set_ratio(a, ca) for a in artists for ca in c_artists), default=0)
            if ascore < 75:
                continue
        else:
            ascore = 0
            # No artist: need the same title (not just overlapping words) + a length within 3 seconds.
            if (max(fuzz.ratio(t, c_titles[0]) for t in titles) < 95 or not (yt_duration and c.duration)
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


# ---------------- fallback: match against the original YouTube title ----------------

_BRACKETED = re.compile(r"[(\[【「『][^)\]】」』]*[)\]】」』]")


def free_text_query(raw_title: str) -> str:
    """'KISS OF DEATH - Mika Nakashima x Hyde (Official Video)' -> a plain search string."""
    from music_organizer.metadata.title_parser import _NOISE  # noqa: PLC0415
    s = _BRACKETED.sub(" ", unicodedata.normalize("NFKC", raw_title or ""))
    s = _NOISE.sub(" ", s)
    s = re.sub(r"[|｜/~\-–—:]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()[:90]


def match_in_text(text: str, variant: str, yt_duration: float | None, candidates: list[DbCandidate]) -> MatchResult:
    """Accept a database entry only if BOTH its title and one of its artists appear in `text` (the original
    YouTube title + channel name) and the length fits. Doesn't depend on how the title was parsed, so it
    also finds songs whose title/artist were swapped or cluttered."""
    hay = _norm(text)
    best: tuple[float, DbCandidate, str] | None = None
    doubt: tuple[float, DbCandidate, str] | None = None
    for c in candidates:
        c_variant = detect_variant(c.title)
        if c_variant != variant and (c_variant != "original" or variant in OWN_ENTRY_VARIANTS):
            continue
        base = _norm(re.sub(r"\s*[(\[].*$|\s+-\s.*$", "", c.title))
        if len(base) < 3:
            continue
        ts = fuzz.partial_ratio(base, hay)
        if ts < 92:
            continue
        names = [_norm(a) for a in [*c.artists, *c.native_artists, c.artist] if a and len(_norm(a)) >= 2]
        ascore = max((fuzz.partial_ratio(a, hay) for a in names), default=0)
        if ascore < 90:
            continue
        ok, note = length_check("original" if c_variant == variant else variant, yt_duration, c.duration)
        if not (yt_duration and c.duration):
            continue  # free-text matches always need a verified length
        score = ts + ascore - abs(yt_duration - c.duration) / 10
        if ok and (best is None or score > best[0]):
            best = (score, c, "matched via the original YouTube title")
        elif not ok and (doubt is None or score > doubt[0]):
            doubt = (score, c, note.format(provider=c.provider))
    if best:
        return MatchResult("matched", best[1], best[2])
    if doubt:
        return MatchResult("doubt", doubt[1], doubt[2])
    return MatchResult("not_found", note="no matching entry")


# ---------------- many readings of one messy title ----------------

_PIECE_SPLIT = re.compile(r"\s+[-–—~|/:]\s+|[|｜/~]|\s+by\s+|\s+(?:feat\.?|ft\.?)\s+|\s*[-–—]\s*$", re.IGNORECASE)
_QUOTE_OR_BRACKET = re.compile(r"[(\[【「『\"“]([^)\]】」』\"”]+)[)\]】」』\"”]")
_MARKERS = re.compile(r"\b(?:op(?:ening)?|ed|ending)\s*\d*\b|\b(?:o\.?s\.?t\.?|(?:original\s+)?sound\s*track)\b"
                      r"|\b(?:season|s)\s*\d+\b|^\s*\d{1,3}\s*[.:)-]\s*", re.IGNORECASE)


def title_pieces(raw_title: str) -> list[str]:
    """Split a YouTube title into its meaningful pieces: the parts between separators and the contents of
    brackets/quotes, without junk ('Official Video', 'Opening 2', 'OST', track numbers).
    'Hanezeve Caradhina (ft.Takeshi Saito) | Made in Abyss OST [Lyrics]'
        -> ['Hanezeve Caradhina', 'Made in Abyss', 'ft.Takeshi Saito']"""
    from music_organizer.metadata.title_parser import _NOISE  # noqa: PLC0415
    s = unicodedata.normalize("NFKC", raw_title or "")
    inside = _QUOTE_OR_BRACKET.findall(s)
    outside = _QUOTE_OR_BRACKET.sub(" | ", s)
    pieces: list[str] = []
    for chunk in [*_PIECE_SPLIT.split(outside), *inside]:
        p = _MARKERS.sub(" ", _NOISE.sub(" ", chunk or ""))
        p = re.sub(r"\s+", " ", p).strip(" -–—:|.,'\"")
        if len(_norm(p)) >= 2 and _norm(p) not in {_norm(x) for x in pieces}:
            pieces.append(p)
    return pieces


def free_text_queries(raw_title: str, limit: int = 6) -> list[str]:
    """Searches to try for a messy title, best first: the whole cleaned title, then every pair of pieces in both
    orders ('artist title' / 'title artist'), then single pieces. Each result is still accepted only if its title
    AND artist appear in the YouTube title (match_in_text), so trying more readings can't loosen the rules."""
    queries = [free_text_query(raw_title)]
    pieces = title_pieces(raw_title)[:4]
    for i, a in enumerate(pieces):
        for b in pieces[i + 1:]:
            queries += [f"{a} {b}", f"{b} {a}"]
    queries += pieces
    out: list[str] = []
    for q in queries:
        q = q.strip()[:90]
        if q and _norm(q) not in {_norm(o) for o in out}:
            out.append(q)
    return out[:limit]


# ---------------- hints from the video description ----------------

_DESC_TITLE_KEYS = r"song(?:\s*title)?|title|track|曲名?|タイトル|楽曲"
_DESC_ARTIST_KEYS = r"artists?|singers?|vocals?|performed\s+by|歌手?|唄|アーティスト|歌唱"
_DESC_LINE = re.compile(rf"^\s*[-•*♪♫►▶]?\s*(?P<key>{_DESC_TITLE_KEYS}|{_DESC_ARTIST_KEYS})\s*[:：\-–]\s*(?P<val>.+?)\s*$",
                        re.IGNORECASE | re.MULTILINE)
_DESC_BY = re.compile(r'^\s*[♪♫►▶•*-]?\s*["“「『]?(?P<title>[^"”」』\n]{2,80}?)["”」』]?\s+by\s+(?P<artist>[^\n(]{2,60}?)\s*$',
                      re.IGNORECASE | re.MULTILINE)


def description_hints(description: str, limit: int = 3) -> list[tuple[str, str]]:
    """(title, artist) pairs that uploaders write into descriptions:
    'Song: Gurenge' + 'Artist: LiSA' / '♪ "Gurenge" by LiSA' / '曲：紅蓮華' + '歌：LiSA'.
    Only the first lines are read (later ones are usually lists of other songs or links)."""
    head = "\n".join((description or "").splitlines()[:25])
    titles, artists = [], []
    for m in _DESC_LINE.finditer(head):
        val = re.sub(r"https?://\S+", "", m.group("val")).strip(" \"'“”「」『』")
        if not val or len(val) > 80:
            continue
        (titles if re.fullmatch(_DESC_TITLE_KEYS, m.group("key"), re.IGNORECASE) else artists).append(val)
    pairs = [(t, a) for t in titles[:2] for a in artists[:2]]
    for m in _DESC_BY.finditer(head):
        if "http" not in m.group(0):
            pairs.append((m.group("title").strip(), m.group("artist").strip()))
    out: list[tuple[str, str]] = []
    for p in pairs:
        if p not in out:
            out.append(p)
    return out[:limit]
