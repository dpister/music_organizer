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


def junk_artist_name(name: str) -> bool:
    """A piece of a badly parsed video title, not a name: '(Attack on Titan anime theme) - 進撃の巨人 YOSHIKI',
    '(フルver)「消滅都市」コラボソング'."""
    return bool(re.search(r"\s-\s|^[(（\[]|[「『」』]", name or ""))


def same_artist_name(name: str, other: str) -> bool:
    """Naming rule N4: a mixed name ('deadman 死人') may only become its own Latin part ('deadman'), never another
    name of the person ('Noah Ryan Murphy'). Other names: always fine."""
    if not (has_japanese(name) and re.search(r"[A-Za-z]", name)):
        return True
    latin = " ".join(w for w in name.split() if not has_japanese(w))
    return key(other) in (key(name), key(latin)) or has_japanese(other)


def add(session: Session, kind: str, canonical: str, names: list[str], source: str = "") -> int:
    """Record `names` as alternative names of `canonical`. Existing entries are not overwritten
    (the first canonical name wins, so a manual choice sticks). Returns how many were added."""
    canonical = canonical.strip()
    if not canonical or (kind == "artist" and source != "manual" and junk_artist_name(canonical)):
        return 0
    added = 0
    for name in [canonical, *names]:
        name = (name or "").strip()
        k = key(name)
        if not k or len(name) > 200:
            continue
        if kind == "artist" and source != "manual" and not same_artist_name(name, canonical):
            continue  # a mixed name never goes under another name of the person (N4)
        if session.exec(select(Alias).where(Alias.kind == kind, Alias.name_key == k)).first():
            continue
        session.add(Alias(kind=kind, canonical=canonical, name=name, name_key=k, source=source))
        session.flush()
        added += 1
    return added


def canonical(session: Session, kind: str, name: str, manual_only: bool = False) -> str | None:
    """The library's name for `name`. manual_only: only names you chose on the Names page count (for names that
    come from a database, which are already official)."""
    if not name:
        return None
    a = session.exec(select(Alias).where(Alias.kind == kind, Alias.name_key == key(name))).first()
    if a is None or (manual_only and a.source != "manual"):
        return None
    return a.canonical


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


def prefer(session: Session, alias_id: int) -> list:
    """Names page ★: this name becomes the library name of its group (your choice: it wins over automatic names).
    Songs that use any name of the group switch to it, unless the field is locked. Returns the changed songs."""
    from music_organizer.db.models import Track  # noqa: PLC0415
    from music_organizer.metadata.artists import join_artists, split_artists  # noqa: PLC0415
    from music_organizer.services.edits import set_field  # noqa: PLC0415
    chosen = session.get(Alias, alias_id)
    if chosen is None:
        return []
    group = list(session.exec(select(Alias).where(Alias.kind == chosen.kind, Alias.canonical == chosen.canonical)))
    new = chosen.name
    for a in group:
        a.canonical, a.source = new, "manual"
        session.add(a)
    keys = {key(a.name) for a in group} | {key(chosen.canonical)}
    changed = []
    for t in session.exec(select(Track)):
        if t.is_locked(chosen.kind):
            continue
        if chosen.kind == "artist":
            parts = split_artists(t.artist)
            value = join_artists([new if key(p) in keys else p for p in parts])
        else:
            value = new if key(getattr(t, chosen.kind)) in keys else getattr(t, chosen.kind)
        if value != getattr(t, chosen.kind) and set_field(session, t, chosen.kind, value, origin="cleanup"):
            changed.append(t)
    return changed


def remove(session: Session, alias_id: int) -> None:
    a = session.get(Alias, alias_id)
    if a:
        session.delete(a)


def canonical_artists(session: Session, artists: list[str]) -> list[str]:
    return [canonical(session, "artist", a) or a for a in artists]
