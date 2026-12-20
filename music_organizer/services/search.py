"""The search boxes (library, Names page): find names that are not typed exactly as they are stored.

Every word of the search must be found in one of the texts of a song (title, artist, series and their alternative
names from the Names page), in any order. A word is found, best first:
  - EXACT:    as it is written, ignoring case and accents ('yonezu' in 'Kenshi Yonezu', 'pokemon' in 'Pokémon')
  - SPELLING: as the same name spelled another way: romaji variants, punctuation and spaces, another script
              ('kyoran' / '狂乱' in 'Kyouran Hey Kids!!', 'heykids' in 'Hey Kids')
  - TYPO:     with a letter or two wrong ('yoasbi' in 'YOASOBI'); only for words of 5+ letters
Results are ordered by the weakest of their words, so exact matches come first.
"""
from __future__ import annotations

import unicodedata
from functools import lru_cache

from rapidfuzz import fuzz
from sqlmodel import Session, select

from music_organizer.db.models import Alias, Track
from music_organizer.metadata import romaji
from music_organizer.metadata.artists import split_artists
from music_organizer.services import aliases

EXACT, SPELLING, TYPO = 3, 2, 1
_TYPO_MIN_LETTERS = 5
_TYPO_THRESHOLD = 80


def _plain(text: str) -> str:
    """Lower case, without accents on Latin letters (Japanese is kept as it is: が is not か)."""
    out = []
    for c in unicodedata.normalize("NFKC", text or "").casefold():
        if ord(c) < 0x250:
            c = "".join(d for d in unicodedata.normalize("NFKD", c) if not unicodedata.combining(d))
        out.append(c)
    return "".join(out)


@lru_cache(maxsize=65536)
def _forms(text: str) -> tuple[str, str, str]:
    return _plain(text), romaji.fold(text), romaji.loose_fold(text)


def _word_score(word: tuple[str, str, str], text: tuple[str, str, str]) -> int:
    plain, folded, loose = word
    t_plain, t_folded, t_loose = text
    if plain in t_plain:
        return EXACT
    if (len(folded) >= 2 and folded in t_folded) or (len(loose) >= 3 and loose in t_loose):
        return SPELLING
    if len(folded) >= _TYPO_MIN_LETTERS and len(t_folded) >= len(folded) - 1 \
            and fuzz.partial_ratio(folded, t_folded) >= _TYPO_THRESHOLD:
        return TYPO
    return 0


def score(query: str, texts: list[str]) -> int:
    """How well `texts` answer the search: EXACT > SPELLING > TYPO > 0 (not found)."""
    forms = [_forms(t) for t in texts if t]
    total = EXACT
    for word in query.split():
        best = max((_word_score(_forms(word), f) for f in forms), default=0)
        if not best:
            return 0
        total = min(total, best)
    return total


def alias_index(session: Session) -> dict[tuple[str, str], list[str]]:
    """(kind, key of the library name) -> its alternative names."""
    index: dict[tuple[str, str], list[str]] = {}
    for kind, canonical, name in session.exec(select(Alias.kind, Alias.canonical, Alias.name)):
        index.setdefault((kind, aliases.key(canonical)), []).append(name)
    return index


def track_texts(track: Track, index: dict[tuple[str, str], list[str]]) -> list[str]:
    texts = [track.title, track.artist, track.series]
    for kind, names in ((aliases.title_kind(track), [track.title]), ("series", [track.series]), ("artist", split_artists(track.artist))):
        for name in names:
            texts += index.get((kind, aliases.key(name)), [])
    return texts


def filter_tracks(session: Session, query: str, tracks: list[Track]) -> list[Track]:
    """The songs that answer the search, best matches first (their order is kept otherwise)."""
    if not query.strip():
        return tracks
    index = alias_index(session)
    scored = [(score(query, track_texts(t, index)), t) for t in tracks]
    return [t for s, t in sorted(scored, key=lambda x: -x[0]) if s]
