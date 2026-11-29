"""Look up anime theme songs: 'Chobits Opening FULL' -> series, song title, artist.

Providers, tried in order (any of them can be down; we just fall through):
  1. AnimeThemes (api.animethemes.moe): anime -> OP/ED themes with song title + artists
  2. Jikan (api.jikan.moe, MyAnimeList data): same info as text lines
  3. AniList (graphql.anilist.co): official anime name only (no songs)
"""
from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import dataclass, field
from functools import lru_cache

from rapidfuzz import fuzz

import xml.etree.ElementTree as ET

from music_organizer.metadata.http import get_bytes as _get_bytes
from music_organizer.metadata.http import get_json as _get_json


@dataclass
class ThemeInfo:
    series: str
    song_title: str = ""
    artist: str = ""
    kind: str = ""  # OP / ED
    number: int | None = None
    provider: str = ""
    series_aliases: list[str] = field(default_factory=list)  # other names of the anime
    title_aliases: list[str] = field(default_factory=list)   # e.g. the Japanese song title
    artist_aliases: list[str] = field(default_factory=list)


class LookupUnavailable(RuntimeError):
    """All providers failed (network / outage) - different from 'not found'."""


def _name_score(query: str, names: list[str]) -> float:
    q = query.lower()
    return max((fuzz.token_sort_ratio(q, n.lower()) for n in names if n), default=0)


def _pick_theme(themes: list[ThemeInfo], kind: str, number: int | None, title_hint: str) -> ThemeInfo | None:
    if not themes:
        return None
    if title_hint:
        best = max(themes, key=lambda t: fuzz.token_set_ratio(title_hint.lower(), t.song_title.lower()))
        if fuzz.token_set_ratio(title_hint.lower(), best.song_title.lower()) >= 75:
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
        ))
    return best["name"], tuple(themes)


# '#1: "Pre-Parade" (プレパレード) by Rie Kugimiya (eps 1-16)' - MyAnimeList and Anime News Network format
_JIKAN_LINE = re.compile(r'^(?:#?(?P<num>\d+):?\s*)?"(?P<title>[^"]+)"(?P<native>\s*\([^)]*\))?\s+by\s+'
                         r'(?P<artist>.+?)\s*(?:\((?:eps?|episodes?)\b[^)]*\))?\s*$', re.IGNORECASE)
_CJK_PAREN = re.compile(r"\s*\([^)]*[぀-ヿ㐀-鿿][^)]*\)")


def _theme_artist(text: str) -> str:
    """'Taiga Aisaka and Ami Kawashima (Rie Kugimiya and Eri Kitamura)' -> 'Rie Kugimiya, Eri Kitamura':
    character songs list the characters with the real singers (voice actors) in parentheses."""
    m = re.match(r"^(?P<chars>[^()]+?)\s*\((?P<real>[^()]+)\)$", text.strip())
    if m and not re.match(r"(?:eps?|episodes?|cv)\b", m.group("real"), re.IGNORECASE):
        text = m.group("real")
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
                themes.append(t)
    return series, tuple(themes)


@lru_cache(maxsize=512)
def _anilist(query: str) -> dict | None:
    """{'romaji', 'english', 'native', 'synonyms'} for the best-matching anime, or None."""
    gql = {"query": "query($s:String){Page(perPage:5){media(search:$s,type:ANIME){title{romaji english native} synonyms}}}",
           "variables": {"s": query}}
    data = _get_json("https://graphql.anilist.co", "anilist", 0.7, data=json.dumps(gql).encode())
    best, best_score = None, 0.0
    for m in ((data.get("data") or {}).get("Page") or {}).get("media") or []:
        names = [m["title"].get("romaji") or "", m["title"].get("english") or "", *(m.get("synonyms") or [])]
        score = _name_score(query, names)
        if score > best_score:
            best, best_score = m, score
    if best is None or best_score < 70:
        return None
    t = best["title"]
    keep = [x for x in best.get("synonyms") or [] if _useful_alias(x)]  # skip Arabic/Thai/... translations
    return {"romaji": t.get("romaji") or "", "english": t.get("english") or "", "native": t.get("native") or "",
            "synonyms": keep}


def _useful_alias(name: str) -> bool:
    """Latin or Japanese script only."""
    return all(ord(c) < 0x250 or 0x3000 <= ord(c) <= 0x9FFF or 0xFF00 <= ord(c) <= 0xFFEF or not c.isalpha()
               for c in name)


def _preferred_name(names: dict, language: str) -> str:
    order = {"english": ("english", "romaji", "native"), "native": ("native", "romaji", "english")}.get(
        language, ("romaji", "english", "native"))
    return next((names[k] for k in order if names.get(k)), "")


def _all_names(names: dict) -> list[str]:
    return [n for n in (names.get("romaji"), names.get("english"), names.get("native"), *names.get("synonyms", []))
            if n]


def _localize(series: str, query: str, language: str) -> tuple[str, list[str]]:
    """Official name in the wanted language (+ every other known name) from AniList."""
    for q in (series, query):
        try:
            names = _anilist(q)
        except Exception:  # noqa: BLE001
            return series, []
        if names:
            return _preferred_name(names, language) or series, _all_names(names)
    return series, []


# ---------------- public ----------------

def anime_name(query: str, language: str = "romaji") -> tuple[str, list[str]] | None:
    """(official name, all other names) if `query` is an anime (AniList), else None. Never raises."""
    try:
        names = _anilist(query.strip())
    except Exception:  # noqa: BLE001
        return None
    return (_preferred_name(names, language), _all_names(names)) if names else None


def lookup_theme(series_query: str, kind: str = "", number: int | None = None, title_hint: str = "",
                 language: str = "romaji") -> ThemeInfo | None:
    """Best guess for this anime theme, or None if not found. Raises LookupUnavailable if every provider failed.
    language: "romaji", "english" or "native" for the anime name."""
    series_query = series_query.strip()
    if not series_query:
        return None
    failures = 0
    found_series = None
    for provider in (_animethemes, _ann, _jikan):
        try:
            result = provider(series_query)
            if result is None and provider is _ann:  # "Highschool DxD" -> ANN calls it "High School DxD"
                official = _anilist(series_query) or {}
                for name in (official.get("english"), official.get("romaji")):
                    if name and result is None and name.lower() != series_query.lower():
                        result = provider(name)
        except Exception:  # noqa: BLE001 - outage / timeout / bad JSON: try the next one
            failures += 1
            continue
        if result is None:
            continue
        found_series, themes = result
        theme = _pick_theme(list(themes), kind, number, title_hint)
        if theme:
            name, aliases = _localize(theme.series, series_query, language)
            theme.series_aliases = [*theme.series_aliases, *aliases, theme.series]
            theme.series = name
            return theme
    if found_series:
        name, aliases = _localize(found_series, series_query, language)
        return ThemeInfo(series=name, provider="anime database", series_aliases=[*aliases, found_series])
    try:
        names = _anilist(series_query)
    except Exception:  # noqa: BLE001
        names = None
        failures += 1
    if names:
        return ThemeInfo(series=_preferred_name(names, language), provider="AniList",
                         series_aliases=_all_names(names))
    if failures == 4:
        raise LookupUnavailable("Anime databases are unreachable right now")
    return None
