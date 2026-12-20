"""Look up anime theme songs: 'Chobits Opening FULL' -> series, song title, artist, OP/ED number, season.

Providers, tried in order (any of them can be down; we just fall through):
  1. AnisongDB (anisongdb.com, Anime Music Quiz data): every OP/ED/insert song with romaji title + artists,
     searchable by anime, song title AND artist - so it also answers "which anime is this song from?"
  2. AnimeThemes (api.animethemes.moe): anime -> OP/ED themes with song title + artists
  3. Anime News Network encyclopedia (XML) and 4. Jikan (MyAnimeList): theme lines as text
  5. AniList (graphql.anilist.co): official anime names + the prequel chain, which gives the season number

Series names are always clean: the first season's official name (romaji by default), every word capitalized, no
"TV anime", "OP/", Japanese duplicates or season names. The season goes into the Info field: "Season 2 OP1".
"""
from __future__ import annotations

import json
import re
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from functools import lru_cache

from rapidfuzz import fuzz
from rapidfuzz.utils import default_process

from music_organizer.metadata import romaji
from music_organizer.metadata.http import get_bytes as _get_bytes
from music_organizer.metadata.http import get_json as _get_json


@dataclass
class ThemeInfo:
    series: str
    song_title: str = ""
    artist: str = ""
    kind: str = ""  # OP / ED / IN (insert song)
    number: int | None = None
    provider: str = ""
    series_aliases: list[str] = field(default_factory=list)  # other names of the anime
    title_aliases: list[str] = field(default_factory=list)   # e.g. the Japanese song title
    artist_aliases: list[str] = field(default_factory=list)
    season: int | None = None
    anilist_id: int | None = None
    # Each artist's known names (AnisongDB lists romaji + other spellings): [["TK from Ling tosite sigure", "TK"]]
    artist_names: list[list[str]] = field(default_factory=list)
    title_match: str = ""  # find_song: "exact" / "loose" (artist agrees, title is clearly the closest of theirs)
    series_id: int | None = None  # AniList id of the first season (None: AniList didn't confirm the name)
    series_names: dict = field(default_factory=dict)  # {'romaji': ..., 'english': ...} of the first season
    season_names: list[str] = field(default_factory=list)  # names of the season's own entry ('Noragami Aragoto')
    url: str = ""  # the entry's page on the provider's site (AnisongDB has none: the anime's ANN page)

    @property
    def theme(self) -> str:
        return theme_label(self.kind, self.number, self.season)


@dataclass
class SeriesInfo:
    name: str
    season: int | None = None
    aliases: list[str] = field(default_factory=list)
    anilist_id: int | None = None
    format: str = ""  # TV / MOVIE / OVA ... (AniList)
    names: dict = field(default_factory=dict)  # clean {'romaji': ..., 'english': ...} of the first season
    # The names of the entry that was found, when it is a later season ('Noragami Aragoto' for season 2): they stand
    # for that season. Empty for the first season, a movie, or without AniList.
    season_names: list[str] = field(default_factory=list)


def season_from(entry: int | None = None, video: int | None = None, named: int | None = None,
                asked: int | None = None) -> int | None:
    """The season of a song, the one decision for it. From the most certain to the least:
    entry: the anime entry the song is listed under (AnisongDB: the song's own anime);
    video: a number the video writes ('Season 2', 'III'), or the season the song already has;
    named: the season the series name in the video stands for ('Noragami Aragoto' -> 2, learned from AniList);
    asked: AniList asked with a name. Its "1" is only the answer for the whole anime and never replaces a season
    known otherwise (which the order already ensures)."""
    if entry is not None:
        return entry
    return video or named or asked


class LookupUnavailable(RuntimeError):
    """All providers failed (network / outage) - different from 'not found'."""


# ---------------- clean names ----------------

_ROMAN = {"ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}
_ORDINAL = r"(?P<ord>\d+)(?:st|nd|rd|th)"
_SEASON_PATTERNS = [
    re.compile(rf"[\s:-]*\b(?:season|s)\s*(?P<num>\d+)\b(?:\s*(?:part|cour)\s*\d+)?", re.I),
    re.compile(rf"[\s:-]*\b{_ORDINAL}\s+season\b(?:\s*(?:part|cour)\s*\d+)?", re.I),
    re.compile(r"\s*第(?P<num>\d+)期"),
    re.compile(r"\s+(?P<roman>II|III|IV|V|VI|VII|VIII|IX)\s*$"),
    # "owari no seraph 1" / "Boku no Hero Academia 2" - but not "Kaiju No. 8", "Mob Psycho 100", "Steins;Gate 0"
    re.compile(r"(?<![#.])(?<!\bno)\s+(?P<num>[1-9])\s*$", re.I),
]
_JUNK_PATTERNS = [
    r"^\s*(?:tv\s*anime|anime|tvアニメ|テレビアニメ|劇場版|the\s+movie:?)\s*",
    r"\s*[(\[](?:tv(?:\s*series)?|tv\s*anime|anime|movie|ova|oav|ona|special)[)\]]",
    r"\s+tv\s+series\b", r"\s+(?:tv|ova|oav|ona)\s*$",
    r"\s*\bvol(?:ume)?\.?\s*\d+\s*$",
    r"(?:\s*[/|-]?\s*\b(?:op|ed|opening|ending|intro|outro)(?:\s*(?:song|theme))?\s*\d*\b)+\s*/?\s*$",
    r"\s*\b(?:full|official|theme\s+song|main\s+theme|o\.?s\.?t\.?|(?:original\s+)?sound\s*track)\s*$",
]
_JUNK = [re.compile(p, re.I) for p in _JUNK_PATTERNS]
_JUNK_ONLY = re.compile(r"^(?:full|official|op|ed|opening|ending|ost|soundtrack|theme|tv|anime|music|lyrics?|"
                        r"amv|mv|pv|hd|tv\s*size)$", re.I)
_CJK_PAREN = re.compile(r"\s*[(（][^)）]*[぀-ヿ㐀-鿿][^)）]*[)）]")


def season_of(name: str) -> tuple[str, int | None]:
    """'Attack on Titan Season 4' -> ('Attack on Titan', 4); 'Overlord III' -> ('Overlord', 3);
    'Re:Zero 2nd Season' -> ('Re:Zero', 2). Names without a number keep their season name."""
    for rx in _SEASON_PATTERNS:
        m = rx.search(name)
        if not m:
            continue
        g = m.groupdict()
        num = int(g["num"]) if g.get("num") else int(g["ord"]) if g.get("ord") else _ROMAN[g["roman"].lower()]
        base = (name[: m.start()] + name[m.end():]).strip(" -:")
        if base:
            return base, num
    return name, None


def clean_series_name(name: str) -> str:
    """'TV anime『Kabaneri of the Iron Fortress』' -> 'Kabaneri of the Iron Fortress',
    'OVERLORD III ED/' -> 'OVERLORD III', 'Re:Zero ... Ending - Re:ゼロから始める異世界生活' -> 'Re:Zero ...'.
    Returns '' for names that are only junk ('FULL', 'Official')."""
    s = unicodedata.normalize("NFKC", name or "").strip()
    s = re.sub(r"[「『\"“]([^」』\"”]*)[」』\"”]", r" \1 ", s)  # quoted name: keep what's inside
    s = re.sub(r"\s+", " ", s).strip()
    # Several spellings ('幼女戦記 / Youjo Senki', 'Re:Zero ... - Re:ゼロから...'): keep a Latin one.
    pieces = [p.strip() for p in re.split(r"\s+[/|｜]\s+|\s+-\s+|\s*/\s*$", s) if p.strip()]
    if len(pieces) > 1 and any(romaji.is_latin(p) for p in pieces):
        latin = [p for p in pieces if romaji.is_latin(p) and not _JUNK_ONLY.match(p)]
        s = latin[0] if latin else s
    if romaji.is_latin(_CJK_PAREN.sub("", s)):  # 'Inkya Impulse (インキャインパルス) ...': a Latin name was given
        s = _CJK_PAREN.sub("", s)
    prev = None
    while prev != s:
        prev = s
        for rx in _JUNK:
            s = rx.sub("", s).strip(" -–—:|/~,")
    s = re.sub(r"\s+", " ", s).strip()
    return "" if not s or _JUNK_ONLY.match(s) else s


def title_case(name: str) -> str:
    """Every word starts with a capital: 'owari no seraph' -> 'Owari No Seraph', 'OVERLORD' -> 'Overlord',
    'Dr. STONE' -> 'Dr. Stone'. A word that starts with a number or sign stays ('Initial D 1st Stage'), and so do
    mixed-case words ('DxD', 'Re:ZERO' parts like 'Re') and Roman numerals."""
    shouting = name.isupper()  # '[OSHI NO KO]': every word, short ones too

    def word(w: str) -> str:
        letters = [c for c in w if c.isalpha()]
        if not letters or not all(ord(c) < 0x250 for c in letters):
            return w
        if w.islower():
            # only a word that starts with its letter: '1st' and '3rd' stay, '(tv)' and '"oshi' are capitalized
            i = len(w) - len(w.lstrip("([{\"'“‘「『"))
            return w[:i] + w[i:i + 1].upper() + w[i + 1:]
        if w.isupper() and (len(letters) >= 4 or shouting) and not re.fullmatch(r"[IVXLC]+", "".join(letters)):
            return "-".join(p[:1] + p[1:].lower() if p else p for p in w.split("-"))
        return w
    return "".join(word(p) for p in re.split(r"([\s:;×/]+)", name))


def theme_label(kind: str, number: int | None, season: int | None = None, is_ost: bool = False) -> str:
    """Info field: 'OP1', 'Season 2 ED', 'Season 3 OST'. Blank when the song can't be placed with certainty:
    an insert-song listing only says the song was played in some episode."""
    kind = "" if kind == "IN" else kind
    base = f"{kind}{number or ''}" if kind else "OST" if is_ost else ""
    if season and season > 1:
        return f"Season {season} {base}".strip()
    return base


_THEME_RE = re.compile(r"^(?:season\s*(?P<season>\d+)\s*)?(?P<rest>.*)$", re.I)


def parse_theme_label(label: str) -> tuple[str, int | None, int | None, bool]:
    """'Season 2 OP1' -> ('OP', 1, 2, False); 'OST' -> ('', None, None, True)."""
    m = _THEME_RE.match((label or "").strip())
    season = int(m.group("season")) if m.group("season") else None
    rest = m.group("rest").strip()
    km = re.fullmatch(r"(OP|ED)\s*(\d+)?", rest, re.I)
    if km:
        return km.group(1).upper(), int(km.group(2)) if km.group(2) else None, season, False
    if rest.lower() == "insert song":
        return "IN", None, season, False
    return "", None, season, rest.upper() == "OST"


# ---------------- matching helpers ----------------

def _name_score(query: str, names: list[str], partial: bool = True) -> float:
    """How well `query` names this anime. Word order is free, and a shortened name counts too
    ('Monster Musume' for 'Monster Musume no Iru Nichijou'), a bit lower than an exact one."""
    q = default_process(query)
    best = 0.0
    for n in names:
        n = default_process(n or "")
        if not n:
            continue
        best = max(best, fuzz.token_sort_ratio(q, n))
        if partial and len(q) >= 6 and len(n.split()) <= 3 * len(q.split()):  # longer names lose a little: 'Code Geass' is
            best = max(best, fuzz.token_set_ratio(q, n) - 10 - min(10.0, abs(len(n) - len(q)) / 5))  # not R2
    return best


def _pick_theme(themes: list[ThemeInfo], kind: str, number: int | None, title_hint: str,
                artist_hint: str = "") -> ThemeInfo | None:
    if not themes:
        return None
    if title_hint:
        def score(t: ThemeInfo, hint: str) -> float:
            # An exact title beats one that only contains it ('Suzume' is not 'Tears of Suzume')
            return max(fuzz.ratio(hint.lower(), t.song_title.lower()),
                       fuzz.token_set_ratio(hint.lower(), t.song_title.lower()) - 10,
                       romaji.similarity(hint, t.song_title))
        best = max(themes, key=lambda t: score(t, title_hint))
        if score(best, title_hint) >= 75:
            return best
        if artist_hint:  # 「Friend Shitai - Gakuen Seikatsubu」: title and artist may be the other way round
            best = max(themes, key=lambda t: score(t, artist_hint))
            if score(best, artist_hint) >= 85:
                return best
        return None  # we have a title but it matches no song: don't swap in a different song
    wanted_kind = kind or "OP"
    wanted_num = number or 1
    for t in themes:
        if t.kind == wanted_kind and (t.number or 1) == wanted_num:
            return t
    same_kind = [t for t in themes if t.kind == wanted_kind]
    return same_kind[0] if same_kind and number is None else None


# ---------------- providers ----------------

_SONG_TYPE = re.compile(r"^(?P<kind>opening|ending)\s*(?P<num>\d+)?$|^insert", re.I)


def _anisong_request(body: dict) -> list[dict]:
    data = _get_bytes("https://anisongdb.com/api/search_request", "anisongdb",
                      data=json.dumps({"and_logic": False, "ignore_duplicate": False, "opening_filter": True,
                                       "ending_filter": True, "insert_filter": True, **body}).encode(),
                      accept="application/json")
    out = json.loads(data.decode("utf-8"))
    return out if isinstance(out, list) else []


def _anisong_theme(row: dict) -> ThemeInfo:
    m = _SONG_TYPE.match((row.get("songType") or "").strip())
    kind = ("OP" if m.group("kind").lower() == "opening" else "ED") if m and m.group("kind") else "IN" if m else ""
    names = [[n for n in a.get("names") or [] if n] for a in row.get("artists") or []]
    return ThemeInfo(
        series=row.get("animeJPName") or row.get("animeENName") or "", song_title=row.get("songName") or "",
        artist=_theme_artist(row.get("songArtist") or "") or ", ".join(n[0] for n in names if n), kind=kind,
        number=int(m.group("num")) if m and m.group("num") else None, provider="AnisongDB",
        series_aliases=[n for n in [row.get("animeENName"), *(row.get("animeAltName") or [])] if n],
        anilist_id=(row.get("linked_ids") or {}).get("anilist"), artist_names=names,
        artist_aliases=[n for group in names for n in group[1:]],
        url=_ann_url(row.get("annId")),
    )


def _ann_url(ann_id) -> str:
    return f"https://www.animenewsnetwork.com/encyclopedia/anime.php?id={ann_id}" if ann_id else ""


def anilist_url(anilist_id) -> str:
    return f"https://anilist.co/anime/{anilist_id}" if anilist_id else ""


def _anisong_rows_ok(row: dict) -> bool:
    return not row.get("isDub") and not row.get("isRebroadcast")


@lru_cache(maxsize=512)
def _anisongdb(query: str) -> tuple[str, tuple[ThemeInfo, ...]] | None:
    rows = [r for r in _anisong_request({"anime_search_filter": {"search": query, "partial_match": True}})
            if _anisong_rows_ok(r)]
    by_anime: dict = {}
    for r in rows:
        by_anime.setdefault(r.get("annId"), []).append(r)
    best, best_score = None, 0.0
    for ann_id, group in by_anime.items():
        r = group[0]
        names = [r.get("animeJPName") or "", r.get("animeENName") or "", *(r.get("animeAltName") or [])]
        score = _name_score(query, names) + (2 if r.get("animeType") == "TV" else 0)
        if score > best_score:
            best, best_score = ann_id, score
    if best is None or best_score < 70:
        return None
    themes = tuple(_anisong_theme(r) for r in by_anime[best])
    return themes[0].series, themes


@lru_cache(maxsize=512)
def _animethemes(query: str) -> tuple[str, tuple[ThemeInfo, ...]] | None:
    params = urllib.parse.urlencode({
        "q": query, "fields[search]": "anime",
        "include[anime]": "animethemes.song.artists,animesynonyms",
    })
    data = _get_json(f"https://api.animethemes.moe/search?{params}", "animethemes", 0.7)
    best, best_score = None, 0.0
    for anime in (data.get("search") or {}).get("anime") or []:
        names = [anime.get("name", "")] + [s.get("text", "") for s in anime.get("animesynonyms") or []]
        score = _name_score(query, names)
        if score > best_score:
            best, best_score = anime, score
    if best is None or best_score < 70:
        return None
    synonyms = [s.get("text", "") for s in best.get("animesynonyms") or []]
    themes = []
    for t in best.get("animethemes") or []:
        song = t.get("song") or {}
        themes.append(ThemeInfo(
            series=best["name"], song_title=song.get("title") or "",
            artist=", ".join(a.get("name", "") for a in song.get("artists") or []),
            kind=(t.get("type") or "").upper(), number=t.get("sequence"), provider="AnimeThemes",
            series_aliases=list(synonyms),
            url=f"https://animethemes.moe/anime/{best['slug']}" if best.get("slug") else "",
        ))
    return best["name"], tuple(themes)


# '#1: "Pre-Parade" (プレパレード) by Rie Kugimiya (eps 1-16)' - MyAnimeList and Anime News Network format
_JIKAN_LINE = re.compile(r'^(?:#?(?P<num>\d+):?\s*)?"(?P<title>[^"]+)"(?P<native>\s*\([^)]*\))?\s+by\s+'
                         r'(?P<artist>.+?)\s*(?:\((?:eps?|episodes?)\b[^)]*\))?\s*$', re.IGNORECASE)


def _theme_artist(text: str) -> str:
    """'Taiga Aisaka and Ami Kawashima (Rie Kugimiya and Eri Kitamura)' -> 'Rie Kugimiya, Eri Kitamura':
    character songs list the characters with the real singers (voice actors) in parentheses."""
    m = re.match(r"^(?P<chars>[^()]+?)\s*\((?P<real>[^()]+)\)$", text.strip())
    if m and not re.match(r"(?:eps?|episodes?|cv)\b", m.group("real"), re.IGNORECASE):
        text = m.group("real")
    # 'Taiga Aisaka (Rie Kugimiya), Minori Kushieda (Yui Horie) and Ami Kawashima (Eri Kitamura)': each character
    # with its singer
    pairs = re.findall(r"[^,()]+?\s*\((?:cv[.:]?\s*)?([^()]+)\)", text, re.IGNORECASE)
    if len(pairs) >= 2 and not re.sub(r"[^,()]+?\s*\([^()]+\)|,|\band\b|\s", "", text):
        text = ", ".join(p.strip() for p in pairs)
    text = re.sub(r",?\s+and\s+", ", ", text)
    return text.strip()


def parse_jikan_theme(line: str, kind: str, series: str) -> ThemeInfo | None:
    m = _JIKAN_LINE.match(line.strip())
    if not m:
        return None

    def native(text: str) -> list[str]:
        return [x.strip(" ()") for x in _CJK_PAREN.findall(text)]

    return ThemeInfo(series=series, song_title=_CJK_PAREN.sub("", m.group("title")).strip(),
                     artist=_theme_artist(_CJK_PAREN.sub("", m.group("artist")).strip()), kind=kind,
                     number=int(m.group("num")) if m.group("num") else None, provider="MyAnimeList",
                     title_aliases=native(m.group("title") + (m.group("native") or "")),
                     artist_aliases=native(m.group("artist")))


@lru_cache(maxsize=512)
def _jikan(query: str) -> tuple[str, tuple[ThemeInfo, ...]] | None:
    params = urllib.parse.urlencode({"q": query, "limit": 8})
    data = _get_json(f"https://api.jikan.moe/v4/anime?{params}", "jikan", 0.5)
    best, best_score = None, 0.0
    for anime in data.get("data") or []:
        names = [anime.get("title") or "", anime.get("title_english") or ""]
        names += [t.get("title", "") for t in anime.get("titles") or []]
        score = _name_score(query, names)
        if score > best_score:
            best, best_score = anime, score
    if best is None or best_score < 70:
        return None
    series = best.get("title") or query
    series_aliases = [best.get("title_english") or "", *(t.get("title", "") for t in best.get("titles") or [])]
    themes_data = _get_json(f"https://api.jikan.moe/v4/anime/{best['mal_id']}/themes", "jikan", 0.5).get("data") or {}
    themes = []
    for kind, key in (("OP", "openings"), ("ED", "endings")):
        for i, line in enumerate(themes_data.get(key) or [], start=1):
            t = parse_jikan_theme(line, kind, series)
            if t:
                t.number = t.number or i
                t.series_aliases = [a for a in series_aliases if a]
                t.url = best.get("url") or f"https://myanimelist.net/anime/{best['mal_id']}"
                themes.append(t)
    return series, tuple(themes)


@lru_cache(maxsize=512)
def _ann(query: str) -> tuple[str, tuple[ThemeInfo, ...]] | None:
    """Anime News Network encyclopedia: 'Opening Theme: "Let Me Be With You" by ROUND TABLE feat. Nino'."""
    url = "https://www.animenewsnetwork.com/encyclopedia/api.xml?" + urllib.parse.urlencode({"title": f"~{query}"})
    root = ET.fromstring(_get_bytes(url, "ann", 1.0, accept="application/xml"))
    best, best_score = None, 0.0
    for anime in root.findall("anime"):
        names = [anime.get("name", "")] + [i.text or "" for i in anime.findall("info")
                                           if i.get("type") in ("Main title", "Alternative title")]
        score = _name_score(query, names) + (3 if anime.get("type") == "TV" else 0)  # prefer the TV series
        if score > best_score:
            best, best_score = anime, score
    if best is None or best_score < 70:
        return None
    series = next((i.text for i in best.findall("info") if i.get("type") == "Main title" and i.text),
                  re.sub(r"\s*\((?:TV|movie|OAV|ONA|special)\)$", "", best.get("name", ""), flags=re.I))
    alt = [i.text for i in best.findall("info")
           if i.get("type") == "Alternative title" and i.text and i.get("lang") in ("EN", "JA", None)]
    themes = []
    for kind, info_type in (("OP", "Opening Theme"), ("ED", "Ending Theme")):
        for n, info in enumerate([i for i in best.findall("info") if i.get("type") == info_type], start=1):
            t = parse_jikan_theme(info.text or "", kind, series)
            if t:
                t.number = t.number or n
                t.provider = "Anime News Network"
                t.series_aliases = alt
                t.url = _ann_url(best.get("id"))
                themes.append(t)
    return series, tuple(themes)


# ---------------- AniList: official names + season number ----------------

_MEDIA_FIELDS = "id format title{romaji english native} synonyms"


def _nested(depth: int) -> str:
    """Media fields + its relations, `depth` levels deep (AniList answers 3 levels in one call)."""
    inner = _MEDIA_FIELDS if depth == 0 else f"{_MEDIA_FIELDS} relations{{edges{{relationType node{{{_nested(depth - 1)}}}}}}}"
    return inner


def _anilist_call(query: str, variables: dict) -> dict:
    return _get_json("https://graphql.anilist.co", "anilist", 0.7,
                     data=json.dumps({"query": query, "variables": variables}).encode())


@lru_cache(maxsize=512)
def _anilist_search(query: str) -> dict | None:
    """Best-matching anime for a name (with 3 levels of relations), or None."""
    gql = f"query($s:String){{Page(perPage:6){{media(search:$s,type:ANIME){{{_nested(3)}}}}}}}"
    data = _anilist_call(gql, {"s": query})
    scored = []
    for i, m in enumerate(((data.get("data") or {}).get("Page") or {}).get("media") or []):
        names = [m["title"].get("romaji") or "", m["title"].get("english") or "", *(m.get("synonyms") or [])]
        # Prefer the series over its specials / recap DVDs, and AniList's own relevance order on ties.
        score = _name_score(query, names) + (5 if m.get("format") in ("TV", "TV_SHORT") else 0) - i * 0.5
        scored.append((score, _name_score(query, names, partial=False), m))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < 70:
        return None
    score, exact, best = scored[0]
    # A shortened name that fits several anime ('Monster Musume': ...no Iru Nichijou or ...no Oisha-san?)
    # is ambiguous: better no answer than the wrong anime.
    if exact < 85 and len(scored) > 1 and scored[1][0] >= score - 4 and not _same_franchise(best, scored[1][2]):
        return None
    best["_fresh"] = True
    return best


@lru_cache(maxsize=512)
def anilist_knows(name: str) -> bool | None:
    """Is there any anime called (about) this? True / False, None if AniList can't be asked. An album name in the
    video title ('Sayuri - Odd Eye「Mikazuki no Koukai」') is not an anime."""
    try:
        gql = "query($s:String){Page(perPage:6){media(search:$s,type:ANIME){title{romaji english native} synonyms}}}"
        media = (((_anilist_call(gql, {"s": name}).get("data") or {}).get("Page") or {}).get("media")) or []
    except Exception:  # noqa: BLE001 - unreachable / limit
        return None
    cleaned = clean_series_name(name) or name
    return any(_name_score(cleaned, [m["title"].get("romaji") or "", m["title"].get("english") or "",
                                     m["title"].get("native") or "", *(m.get("synonyms") or [])]) >= 70
               for m in media)


@lru_cache(maxsize=512)
def _anilist_media(media_id: int) -> dict | None:
    gql = f"query($id:Int){{Media(id:$id,type:ANIME){{{_nested(3)}}}}}"
    m = (_anilist_call(gql, {"id": media_id}).get("data") or {}).get("Media")
    if m:
        m["_fresh"] = True
    return m


def _anilist(query: str) -> dict | None:
    """{'romaji', 'english', 'native', 'synonyms'} for the best-matching anime, or None."""
    m = _anilist_search(query)
    return _names_of(m) if m else None


def _names_of(m: dict) -> dict:
    t = m.get("title") or {}
    keep = [x for x in m.get("synonyms") or [] if _useful_alias(x)]  # skip Arabic/Thai/... translations
    return {"romaji": t.get("romaji") or "", "english": t.get("english") or "", "native": t.get("native") or "",
            "synonyms": keep}


def _useful_alias(name: str) -> bool:
    """Latin or Japanese script only."""
    return all(ord(c) < 0x250 or 0x3000 <= ord(c) <= 0x9FFF or 0xFF00 <= ord(c) <= 0xFFEF or not c.isalpha()
               for c in name)


def _preferred_name(names: dict, language: str) -> str:
    order = {"english": ("english", "romaji", "native"), "native": ("native", "romaji", "english"),
             "common": ("english", "romaji", "native")}.get(language, ("romaji", "english", "native"))
    return next((names[k] for k in order if names.get(k)), "")


def _all_names(names: dict) -> list[str]:
    return [n for n in (names.get("romaji"), names.get("english"), names.get("native"), *names.get("synonyms", []))
            if n]


TV_FORMATS = ("TV", "TV_SHORT", "ONA")
# A newer entry that only continues a season: 'Season 3 Part 2', '2nd Cour', 'Kanketsu-hen Kouhen'.
_CONTINUATION = re.compile(r"\bpart\s*(?:\d+|ii+)\b|\b(?:2nd|second|\d+(?:st|nd|rd|th))\s+(?:cour|part|half)\b"
                           r"|\bcour\b|\bkouhen\b|\bzenpen\b|後編|前編|第\d+クール", re.I)


def _titles(m: dict) -> list[str]:
    t = m.get("title") or {}
    return [x for x in (t.get("romaji"), t.get("english")) if x]


def _same_franchise(a: dict, b: dict) -> bool:
    """'Naruto: Shippuuden' continues 'Naruto', 'Shingeki no Kyojin: The Final Season' continues 'Shingeki no
    Kyojin Season 3 Part 2'; 'Boruto: Naruto Next Generations' is its own series. Names must start the same."""
    for x in _titles(a):
        for y in _titles(b):
            wx, wy = re.findall(r"\w+", x.lower()), re.findall(r"\w+", y.lower())
            common = 0
            for p, q in zip(wx, wy):
                if p != q:
                    break
                common += 1
            if common and common >= min(3, len(wx), len(wy)):
                return True
    return False


def _prequels(m: dict) -> list[dict]:
    edges = (m.get("relations") or {}).get("edges") or []
    return [e["node"] for e in edges if e.get("relationType") == "PREQUEL" and e.get("node")]


def _prequel(m: dict) -> dict | None:
    prequels = _prequels(m)
    if not prequels and not m.get("_fresh") and m.get("id"):
        # Nested answers are cut off a few levels deep (relations come back empty): ask again from here.
        m = _anilist_media(m["id"]) or {}
        prequels = _prequels(m)
    if not prequels:
        return None
    tv = [p for p in prequels if p.get("format") in TV_FORMATS]
    choice = (tv or prequels)[0]
    return choice if _same_franchise(m, choice) else None


def _season_and_root(m: dict) -> tuple[int | None, dict]:
    """Walk the prequel chain: season = number of TV entries before (and including) this one that start a new
    season; root = the first season. 'Shingeki no Kyojin: The Final Season - Kanketsu-hen Kouhen' -> 4."""
    chain = [m]
    seen = {m.get("id")}
    while len(chain) < 15:
        p = _prequel(chain[-1])
        if p is None or p.get("id") in seen:
            break
        seen.add(p.get("id"))
        chain.append(p)
    root = next((x for x in reversed(chain) if x.get("format") in TV_FORMATS), chain[-1])
    if m.get("format") not in TV_FORMATS and m.get("format") != "SPECIAL":
        return None, m  # a movie / OVA keeps its own name
    tv = [x for x in chain if x.get("format") in TV_FORMATS]
    if not tv:
        return None, m
    season = sum(1 for x in tv if not any(_CONTINUATION.search(t) for t in _titles(x)) or x is tv[-1])
    return max(season, 1), root


def series_info(name: str, language: str = "romaji", anilist_id: int | None = None) -> SeriesInfo:
    """The clean series name and season number for an anime name ('OVERLORD III ED/' -> 'Overlord', 3).
    Uses AniList (first season's official name, prequel chain for the season); without it, the name is cleaned
    by rules only. Never raises."""
    cleaned = clean_series_name(name)
    base, season = season_of(cleaned)
    m = None
    try:
        if anilist_id:
            m = _anilist_media(int(anilist_id))
        for q in dict.fromkeys(x for x in (cleaned, base) if x):
            if m is None:
                m = _anilist_search(q)
    except Exception:  # noqa: BLE001 - offline / limit reached: rules only
        m = None
    if m is None:
        return SeriesInfo(title_case(clean_series_name(base) or base), season, [n for n in (name, cleaned) if n])
    try:
        db_season, root = _season_and_root(m)
    except Exception:  # noqa: BLE001
        db_season, root = None, m
    names = _names_of(root)
    official = clean_series_name(_preferred_name(names, language)) or _preferred_name(names, language)
    official, name_season = season_of(official)  # the root itself is sometimes called "... Season 1"
    if root is m and db_season is None:
        db_season = name_season
    aliases = [*_all_names(names), *_all_names(_names_of(m)), name, cleaned]
    clean = {k: title_case(season_of(clean_series_name(re.sub(r"\s+-([^-]+)-$", r": \1", names[k]))
                                     or names[k])[0])
             for k in ("romaji", "english") if names.get(k)}
    whole = {n.lower() for n in _all_names(names)}
    season_names = [n for n in _all_names(_names_of(m)) if n.lower() not in whole] \
        if root is not m and db_season and db_season > 1 else []
    return SeriesInfo(title_case(official), db_season or season, [a for a in dict.fromkeys(aliases) if a],
                      root.get("id"), m.get("format") or "", clean, season_names)


# ---------------- public ----------------

def anime_name(query: str, language: str = "romaji") -> tuple[str, list[str]] | None:
    """(official name, all other names) if `query` is an anime (AniList), else None. Never raises."""
    try:
        names = _anilist(query.strip())
    except Exception:  # noqa: BLE001
        return None
    return (title_case(_preferred_name(names, language)), _all_names(names)) if names else None


THEME_PROVIDERS = (_anisongdb, _animethemes, _ann, _jikan)


def lookup_theme(series_query: str, kind: str = "", number: int | None = None, title_hint: str = "",
                 language: str = "romaji", artist_hint: str = "") -> ThemeInfo | None:
    """Best guess for this anime theme, or None if not found. Raises LookupUnavailable if every provider failed.
    language: "romaji", "english" or "native" for the anime name. The result's series is clean and its season set."""
    series_query = clean_series_name(series_query) or series_query.strip()
    if not series_query:
        return None
    failures = 0
    found_series = None
    official: dict | None = None
    for provider in THEME_PROVIDERS:
        try:
            result = provider(series_query)
            if result is None:  # "Highschool DxD" -> the database calls it "High School DxD"; English vs romaji
                if official is None:
                    try:
                        official = _anilist(series_query) or {}
                    except Exception:  # noqa: BLE001
                        official = {}
                for other in (official.get("romaji"), official.get("english")):
                    if other and result is None and other.lower() != series_query.lower():
                        result = provider(other)
        except Exception:  # noqa: BLE001 - outage / timeout / bad JSON: try the next one
            failures += 1
            continue
        if result is None:
            continue
        found_series, themes = result
        theme = _pick_theme(list(themes), kind, number, title_hint, artist_hint)
        if theme:
            info = series_info(theme.series, language, theme.anilist_id)
            theme.series_aliases = [*theme.series_aliases, *info.aliases, theme.series]
            theme.series, theme.season = info.name, info.season
            theme.series_id, theme.series_names = info.anilist_id, info.names
            theme.season_names = info.season_names
            return theme
    if found_series:
        info = series_info(found_series, language)
        return ThemeInfo(series=info.name, provider="anime database", series_aliases=[*info.aliases, found_series],
                         season=info.season, series_id=info.anilist_id, series_names=info.names,
                         season_names=info.season_names, url=anilist_url(info.anilist_id))
    try:
        names = _anilist(series_query)
    except Exception:  # noqa: BLE001
        names = None
        failures += 1
    if names:
        info = series_info(series_query, language)
        return ThemeInfo(series=info.name, provider="AniList", series_aliases=info.aliases, season=info.season,
                         series_id=info.anilist_id, series_names=info.names, season_names=info.season_names,
                         url=anilist_url(info.anilist_id))
    if failures == len(THEME_PROVIDERS) + 1:
        raise LookupUnavailable("Anime databases are unreachable right now")
    return None


def _particles_apart(s: str) -> str:
    """'Koino Uta' / 'koi nouta' -> 'Koi no Uta' / 'koi no uta': the particle 'no' as its own word."""
    words = []
    for w in s.split():
        m = re.fullmatch(r"(?i)([a-z]{2,})(no)", w) or re.fullmatch(r"(?i)(no)([a-z]{2,})", w)
        words += [m.group(1), m.group(2)] if m else [w]
    return " ".join(words)


def _plain(s: str) -> str:
    """Without accents: 'Yōko Takahashi' -> 'Yoko Takahashi' (the anime database writes it plainly)."""
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))


def _unique_title(titles: list[str], queries: list[dict], series_hint: str = "") -> tuple[float, ThemeInfo] | None:
    """A long title only one anime has ('Blumenkranz' -> Kill la Kill, also for its remixes) names the anime by
    itself, even when the credited artists differ (the singer vs. the composer). Never for short, common titles
    ('Koi no Uta' is in a dozen anime)."""
    wanted = [t for t in titles if romaji.is_latin(t) and len(re.sub(r"[^A-Za-z]", "", t)) >= 8]
    if not wanted:
        return None
    hits = []
    for body in queries:
        if "song_name_search_filter" not in body:
            continue
        for r in _anisong_cached(json.dumps(body, sort_keys=True)):
            name = re.sub(r"\s*[:(\[].*$", "", r.get("songName") or "")  # 'Blumenkranz:[nZk] ver.'
            # the same title, or nearly ('Fukashigi No Carte' / 'Fukashigi no Karte')
            if _anisong_rows_ok(r) and any(romaji.fold(name) == romaji.fold(t) or romaji.similarity(name, t) >= 88
                                           for t in wanted):
                hits.append(r)
    animes = {(r.get("animeENName") or r.get("animeJPName") or "").lower() for r in hits}
    if len(animes) != 1:
        return None
    t = _anisong_theme(hits[0])
    if series_hint and _name_score(clean_series_name(series_hint) or series_hint, [t.series, *t.series_aliases]) < 80:
        return None  # the video names another anime ('QUEENDOM' is also a Love Live! song)
    t.title_match = "exact"
    return (0, t)


def find_song(titles: list[str], artists: list[str], series_hint: str = "", kind_hint: str = "",
              language: str = "romaji", number_hint: int | None = None,
              season_hint: int | None = None) -> ThemeInfo | None:
    """Which anime is this song from? Searches AnisongDB by song title, then by artist.
    An entry counts only if two of these agree: its title, one of its artists, the series we already have
    (+ OP/ED kind). The Info field (kind, number, season: 'Season 2 OP1') prefers the theme it names.
    Returns None if nothing agrees (or the database is unreachable). Never raises."""
    titles = [t for t in dict.fromkeys(titles) if t and t.strip()]
    artists = [a for a in dict.fromkeys(_plain(a) for a in artists) if a and a.strip()]  # 'Yōko' -> 'Yoko'
    # Searched with: Latin titles, then the reading of a Japanese one ('恋のうた' -> 'koi no uta': the database
    # writes 'Koi no Uta', the store 'Koino Uta'). Readings are only searched with, never written.
    searches = [_plain(t) for t in titles if romaji.is_latin(t)][:2]
    searches += [r for r in (romaji.reading(t) for t in titles if romaji.has_japanese(t)) if r][:1]
    # 'Koino Uta' / reading 'koi nouta': the particle written apart, as the database does ('Koi no Uta')
    searches += [x for x in (_particles_apart(t) for t in searches) if x not in searches][:1]
    # 'Fukashigi No Carte' vs the database's 'Fukashigi no Karte': the title's longest word finds it
    longest = max((w for t in searches[:1] for w in re.findall(r"[A-Za-z]{7,}", t)), key=len, default="")
    if longest and longest.lower() not in {x.lower() for x in searches}:
        searches.append(longest)
    queries: list[dict] = []
    for t in dict.fromkeys(searches):
        queries.append({"song_name_search_filter": {"search": t, "partial_match": True}})
    for a in [a for a in artists if romaji.is_latin(a)][:2]:
        queries.append({"artist_search_filter": {"search": a, "partial_match": True, "group_granularity": 0,
                                                 "max_other_artist": 99}})
    best: tuple[float, ThemeInfo] | None = None
    loose: dict[str, tuple[float, ThemeInfo]] = {}  # artist agrees, title only roughly: {song title: (score, theme)}
    for body in queries:
        try:
            rows = _anisong_cached(json.dumps(body, sort_keys=True))
        except Exception:  # noqa: BLE001
            return None
        for r in rows:
            if not _anisong_rows_ok(r):
                continue
            t = _anisong_theme(r)
            song = re.sub(r"\s*[(\[]\s*(?:feat\.?|ft\.?)[^)\]]*[)\]]", "", t.song_title)  # '(feat. Tsukasa Yuzaki)'
            title_score = max((max(romaji.similarity(x, song),
                                   fuzz.token_set_ratio(x.lower(), song.lower()) - 5) for x in titles), default=0)
            # a Japanese title against the database's romaji ('残酷な天使のテーゼ' / 'Zankoku na Tenshi no Thesis')
            # is compared by machine reading, which is never exact: a little more leeway
            native_score = max((romaji.similarity(x, song) for x in titles if romaji.has_japanese(x)), default=0)
            title_ok = title_score >= 88 or native_score >= 85
            artist_names = [n for group in t.artist_names for n in group] + [r.get("songArtist") or ""]
            agreeing = sum(1 for a in artists if any(
                romaji.similarity(a, n) >= 85 or fuzz.token_set_ratio(a.lower(), n.lower()) >= 92
                for n in artist_names if n))
            artist_ok = agreeing > 0
            series_ok = bool(series_hint) and _name_score(
                clean_series_name(series_hint) or series_hint, [t.series, *t.series_aliases]) >= 80
            kind_ok = not kind_hint or kind_hint == t.kind
            if artist_ok and not title_ok and title_score >= 60:
                key = t.song_title.lower()
                if key not in loose or loose[key][0] < title_score:
                    loose[key] = (title_score, t)
            if not ((title_ok and (artist_ok or series_ok)) or (artist_ok and series_ok and kind_ok)):
                continue
            t.title_match = "exact" if title_ok else ""
            score = (title_ok + artist_ok + series_ok) * 10 + (3 if t.kind in ("OP", "ED") else 0) + kind_ok
            score += (number_hint is not None and t.number == number_hint) \
                + (season_hint is not None and (t.season or 1) == season_hint)
            # several versions of one song ('Fukashigi no Karte': six solo endings and the group one): the one
            # crediting more of our artists
            score += min(agreeing, 9) / 10
            if best is None or score > best[0]:
                best = (score, t)
        if best and best[0] >= 30:
            break
    if best is None and loose and not any(romaji.is_latin(t) for t in titles):
        # Kanji readings are often off ('紅蓮華' reads 'guren hana', the song is 'Gurenge'): accept the artist's
        # song whose title is clearly the closest one - nothing else of that artist comes near.
        ranked = sorted(loose.values(), key=lambda x: -x[0])
        others = [sc for sc, _t in ranked[1:]]
        all_scores = [max((romaji.similarity(x, row.get("songName") or "") for x in titles), default=0)
                      for body in queries for row in _anisong_cached(json.dumps(body, sort_keys=True))
                      if (row.get("songName") or "").lower() != ranked[0][1].song_title.lower()]
        runner_up = max([*others, *all_scores], default=0)
        if ranked[0][0] - runner_up >= 20:
            best = (0, ranked[0][1])
            best[1].title_match = "loose"
    if best is None:
        best = _unique_title(titles, queries, series_hint)
    if best is None:
        return None
    t = best[1]
    info = series_info(t.series, language, t.anilist_id)
    t.series_aliases = [*t.series_aliases, *info.aliases, t.series]
    t.series, t.season = info.name, info.season
    t.series_id, t.series_names, t.season_names = info.anilist_id, info.names, info.season_names
    return t


@lru_cache(maxsize=1024)
def _anisong_cached(body_json: str) -> tuple[dict, ...]:
    return tuple(_anisong_request(json.loads(body_json)))
