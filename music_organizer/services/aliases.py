"""Alternative names for artists, song titles and series (anime/game names).

Filled automatically from databases (AniList titles + synonyms, MusicBrainz artist aliases, matches across
scripts) and by hand on the Names page. Used to
  - turn any known spelling into the library's canonical name (romaji preferred), and
  - search databases with other spellings (e.g. the Japanese title in the iTunes Japan store).
"""
from __future__ import annotations

import re
import unicodedata

from sqlmodel import Session, select

from music_organizer.db.models import Alias

KINDS = ("artist", "title", "series")


def key(name: str) -> str:
    s = unicodedata.normalize("NFKC", name or "").lower()
    s = re.sub(r"[\s\-_.・:;!?'\"’“”()\[\]【】「」『』~～☆★♪]+", "", s)
    return s


def is_latin(name: str) -> bool:
    letters = [c for c in name if c.isalpha()]
    return bool(letters) and sum(1 for c in letters if ord(c) < 0x250) / len(letters) > 0.8


def has_japanese(name: str) -> bool:
    return any(0x3040 <= ord(c) <= 0x30FF or 0x4E00 <= ord(c) <= 0x9FFF for c in name)


def add(session: Session, kind: str, canonical: str, names: list[str], source: str = "") -> int:
    """Record `names` as alternative names of `canonical`. Existing entries are not overwritten
    (the first canonical name wins, so a manual choice sticks). Returns how many were added."""
    canonical = canonical.strip()
    if not canonical:
        return 0
    added = 0
    for name in [canonical, *names]:
        name = (name or "").strip()
        k = key(name)
        if not k or len(name) > 200:
            continue
        if session.exec(select(Alias).where(Alias.kind == kind, Alias.name_key == k)).first():
            continue
        session.add(Alias(kind=kind, canonical=canonical, name=name, name_key=k, source=source))
        session.flush()
        added += 1
    return added


def canonical(session: Session, kind: str, name: str) -> str | None:
    if not name:
        return None
    a = session.exec(select(Alias).where(Alias.kind == kind, Alias.name_key == key(name))).first()
    return a.canonical if a else None


def names(session: Session, kind: str, name: str) -> list[str]:
    """All known spellings of `name` (including itself), canonical first."""
    canon = canonical(session, kind, name) or name
    rows = session.exec(select(Alias.name).where(Alias.kind == kind, Alias.canonical == canon))
    out = [canon]
    for n in [name, *rows]:
        if n and key(n) not in {key(o) for o in out}:
            out.append(n)
    return out


def rename_canonical(session: Session, kind: str, old: str, new: str) -> None:
    for a in session.exec(select(Alias).where(Alias.kind == kind, Alias.canonical == old)):
        a.canonical = new
        session.add(a)
    add(session, kind, new, [old], "manual")


def remove(session: Session, alias_id: int) -> None:
    a = session.get(Alias, alias_id)
    if a:
        session.delete(a)


def canonical_artists(session: Session, artists: list[str]) -> list[str]:
    return [canonical(session, "artist", a) or a for a in artists]
