"""Artist fields are always a clean comma-separated list: 'A, B, C'.

No 'feat.' / 'ft.' / 'featuring' / 'starring' / 'x' / 'vs'. Featured artists written in the title
('Senpai (feat. Hentai Dude)') move into the artist list, and a remix's remixer is added too
('Shelter (Zedd Remix)' -> 'Porter Robinson, Zedd').

'&' is NOT split by default: it's part of many band names (MYTH & ROID). Databases that list artists
separately (Deezer main artist, MusicBrainz artist credits) give us exact names instead.
"""
from __future__ import annotations

import re

SEP = ", "
_SPLIT = re.compile(
    # No bare "with": it's part of names ("MAN WITH A MISSION"); "(with X)" in brackets is handled by _BRACKET_FEAT.
    r"\s*(?:,|、|;|\s/\s|(?<=\]):|\bfeat\.|\bfeat\b|\bft\.|\bft\b|\bfeaturing\b|\bstarring\b|\s[x×]\s|×"
    r"|\bvs\.?(?=\s))\s*",  # "(?<=\]):" = "SawanoHiroyuki[nZk]:Tielle & Gemie"
    re.IGNORECASE)
# "Hanezeve Caradhina (ft.Takeshi Saito)" -> "Hanezeve Caradhina, Takeshi Saito" (not "Hanezeve Caradhina (")
_BRACKET_FEAT = re.compile(r"\s*[(\[]\s*(?:feat\.?|ft\.?|featuring|with|vo\.|vocals?:?|cv\.?)\s*([^)\]]+)[)\]]",
                           re.IGNORECASE)
_SPLIT_AMP = re.compile(r"\s+(?:&|and|＆)\s+", re.IGNORECASE)
_TITLE_FEAT = re.compile(r"\s*[(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s+([^)\]]+?)\s*[)\]]"
                         r"|\s+(?:feat\.?|ft\.?|featuring)\s+(.+?)(?=\s*[(\[]|$)", re.IGNORECASE)
_REMIX = re.compile(r"[(\[]\s*([^()\[\]]+?)\s+(?:remix|rmx|bootleg|flip|edit|mix)\s*[)\]]", re.IGNORECASE)
_SQUARE_REMIX = re.compile(r"\[\s*([^\[\]]+?\s+(?:remix|rmx|bootleg|flip|edit|mix))\s*\]", re.IGNORECASE)


def _strip_unbalanced(p: str) -> str:
    """Drop brackets left over from splitting ('(Reol' -> 'Reol') but keep real ones ('SawanoHiroyuki[nZk]')."""
    for o, c in ("()", "[]"):
        while p.startswith(o) and p.count(o) > p.count(c):
            p = p[1:].strip()
        while p.endswith(c) and p.count(c) > p.count(o):
            p = p[:-1].strip()
        if p.startswith(o) and p.endswith(c):
            p = p[1:-1].strip()
    return p.strip(" -–—/|")


# "獅白ぼたん【original】" / "Sayuri 『Sanketsu-girl』" (ANN adds the unit name in Japanese quotes)
_JUNK = re.compile(r"\s*【\s*(?:original|official|公式|オリジナル)[^】]*】\s*|\s*[『「][^』」]*[』」]\s*$", re.IGNORECASE)


# 'Shiki(TMNS) #TeamImouto': hashtags are tags, not part of a name ('C#' has no space before it)
_HASHTAG = re.compile(r"(?:^|\s)#[^\s,#]+")


def core_tokens(name: str) -> frozenset[str]:
    """The words of a person's name, whatever the order, joining or project tag: 'SawanoHiroyuki[nZk]',
    'Hiroyuki Sawano' and 'Sawano Hiroyuki' all give {'hiroyuki', 'sawano'}. Empty for one-word names."""
    s = re.sub(r"\s*[\[(][^\])]*[\])]\s*$", "", name or "")  # project tag: '[nZk]'
    s = re.sub(r"(?<=[a-z])(?=[A-Z][a-z])", " ", s)  # 'SawanoHiroyuki' -> 'Sawano Hiroyuki'
    words = [w for w in re.split(r"[\s\-_.]+", s.lower()) if w]
    return frozenset(words) if len(words) >= 2 else frozenset()


# Character songs: '桜島麻衣(CV:瀬戸麻沙美)' or '桜島麻衣、古賀朋絵(CV:瀬戸麻沙美、東山奈央)'. The characters are
# credited; their voice actors (the names inside the CV brackets) are not.
_CV = r"[(（\[]\s*C\.?V(?![A-Za-z])\.?\s*[.:：．]?\s*"
_CV_GROUP = re.compile(_CV + r"([^)）\]]*)[)）\]]", re.IGNORECASE)
_CV_OPEN = re.compile(_CV + r"$", re.IGNORECASE)
_CLOSE = re.compile(r"[)）\]]")


def character_mask(joinphrases: list[str]) -> list[bool]:
    """For a database credit given as names + the joinphrase after each name (MusicBrainz, AcoustID): False for
    the voice actors inside '(CV: …)' brackets, True for everyone else (the characters, a band next to them)."""
    keep = [True] * len(joinphrases)
    inside = False
    for i, j in enumerate(joinphrases):
        j = j or ""
        if inside:
            keep[i] = False
            inside = not _CLOSE.search(j)
        elif _CV_OPEN.search(j):
            inside = True
    return keep if any(keep) else [True] * len(joinphrases)


def _split_cv(text: str, split_ampersand: bool) -> list[str]:
    """The names outside the CV brackets; a credit that is only a CV bracket keeps its names."""
    return (split_artists(_CV_GROUP.sub(", ", text), split_ampersand)
            or split_artists(", ".join(m.group(1) for m in _CV_GROUP.finditer(text)), split_ampersand))


def split_artists(text: str, split_ampersand: bool = False) -> list[str]:
    text = _HASHTAG.sub(" ", text or "")
    if _CV_GROUP.search(text):
        return _split_cv(text, split_ampersand)
    parts = _SPLIT.split(_BRACKET_FEAT.sub(r", \1", _JUNK.sub(" ", text)))
    if split_ampersand:
        parts = [p for part in parts for p in _SPLIT_AMP.split(part)]
    out: list[str] = []
    for p in parts:
        p = _strip_unbalanced(p.strip(" -–—"))
        p = re.sub(r"^(?:vo\.|vocals?:|cv\.)\s*", "", p, flags=re.IGNORECASE)  # 'Vo. 歌愛ユキ' -> '歌愛ユキ'
        if len(parts) > 1:  # 'A, B, & C' / 'A, B, and C': the last name of a list, not a name starting with '&'
            p = re.sub(r"^(?:[&＆]|and\s)\s*", "", p)
        if p and p.lower() not in {o.lower() for o in out}:
            out.append(p)
    return out


def join_artists(artists: list[str]) -> str:
    seen: list[str] = []
    for a in artists:
        a = a.strip()
        if a and a.lower() not in {s.lower() for s in seen}:
            seen.append(a)
    return SEP.join(seen)


def normalize_artist_field(text: str) -> str:
    """Format-only cleanup of an artist field (used for every save, manual ones included)."""
    return join_artists(split_artists(text))


def featured_from_title(title: str) -> tuple[str, list[str]]:
    """'Senpai (feat. Hentai Dude)' -> ('Senpai', ['Hentai Dude'])."""
    featured: list[str] = []

    def _take(m: re.Match) -> str:
        featured.extend(split_artists(m.group(1) or m.group(2) or ""))
        return ""

    new = _TITLE_FEAT.sub(_take, title or "")
    return re.sub(r"\s+", " ", new).strip(), featured


def tidy_remix_title(title: str) -> str:
    """'ECHO [ dj-Jo Remix ]' -> 'ECHO (dj-Jo Remix)'."""
    return re.sub(r"\s+", " ", _SQUARE_REMIX.sub(lambda m: f"({m.group(1).strip()})", title or "")).strip()


def remixers_from_title(title: str) -> list[str]:
    m = _REMIX.search(title or "")
    if not m or m.group(1).strip().lower() in ("original", "extended", "radio", "club", "full"):
        return []
    return split_artists(m.group(1), split_ampersand=True)


def finalize(artist: str, title: str, variant: str) -> tuple[str, str]:
    """Clean artist list + title together: featured artists from the title, remixers for remixes."""
    title, featured = featured_from_title(tidy_remix_title(title))
    artists = split_artists(artist) + featured
    if variant == "remix":
        artists += remixers_from_title(title)
    return join_artists(artists), title


def merge_ampersand_groups(artists: list[str]) -> list[str]:
    """'Tielle & Gemie' next to 'Tielle' and 'Gemie' (a database lists them separately) -> 'Tielle', 'Gemie';
    'Tielle & Gemie' next to only 'Gemie' -> 'Tielle & Gemie'. A band name with '&' alone stays."""
    lower = [a.lower() for a in artists]
    out: list[str] = []
    for a in artists:
        pieces = [p.lower() for p in _SPLIT_AMP.split(a)]
        if len(pieces) > 1 and all(p in lower for p in pieces):
            continue  # every member is listed on its own
        if any(len(_SPLIT_AMP.split(g)) > 1 and a.lower() in [p.lower() for p in _SPLIT_AMP.split(g)]
               and not all(p.lower() in lower for p in _SPLIT_AMP.split(g)) for g in artists if g != a):
            continue  # already part of a group that stays
        out.append(a)
    return out
