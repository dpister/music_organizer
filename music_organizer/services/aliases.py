"""Alternative names for artists, song titles and series (anime/game names).

Filled automatically from databases (AniList titles + synonyms, MusicBrainz artist aliases, matches across
scripts) and by hand on the Names page. Used to
  - turn any known spelling into the library's canonical name (romaji preferred), and
  - search databases with other spellings (e.g. the Japanese title in the iTunes Japan store).

A group = the names with the same `canonical` (the library name). A name belongs to one group of its kind.
Artists and series are shared by all songs. Song titles belong to their song (`title_kind`: 'title:52'): two
songs called 'Again' have a group each, and what you change in one never touches the other. Groups are joined
(`merge`, ★ keeps them) and taken apart (`split`, `remove`) on the Names page; what you take apart is remembered
(`AliasPair` 'different') and never joined automatically again.
"""
from __future__ import annotations

import re
import unicodedata

from sqlmodel import Session, select

from music_organizer.db.models import Alias, AliasPair
from music_organizer.metadata.artists import core_tokens, join_artists, split_artists

KINDS = ("artist", "title", "series")  # the Names page tabs; song titles are stored per song (title_kind)


def title_kind(track) -> str:
    """The kind under which the titles of this song (a Track or its id) are stored."""
    return f"title:{track if isinstance(track, int) else track.id}"


def song_id(kind: str) -> int | None:
    """The song a title kind belongs to ('title:52' -> 52); None for artists and series."""
    rest = kind[6:] if kind.startswith("title:") else ""
    return int(rest) if rest.isdigit() else None


def is_title(kind: str) -> bool:
    return kind == "title" or song_id(kind) is not None


def field(kind: str) -> str:
    """The Track field the names of this kind are written in."""
    return "title" if is_title(kind) else kind


def valid_kind(kind: str) -> bool:
    """A kind names are stored under: artist, series or one song's titles (never plain 'title')."""
    return kind in ("artist", "series") or song_id(kind) is not None


def kinds(session: Session) -> list[str]:
    """Every kind with names: artist, series and the songs that have title names."""
    songs = session.exec(select(Alias.kind).where(Alias.kind.startswith("title:")).distinct())
    return ["artist", "series", *sorted(songs, key=lambda k: song_id(k) or 0)]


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
    """A mixed name ('deadman 死人') may only become its own Latin part ('deadman'), never another
    name of the person ('Noah Ryan Murphy'). Other names: always fine."""
    if not (has_japanese(name) and re.search(r"[A-Za-z]", name)):
        return True
    latin = " ".join(w for w in name.split() if not has_japanese(w))
    return key(other) in (key(name), key(latin)) or has_japanese(other)


def loose_key(name: str) -> str:
    """key() that also reads the long vowels of a Latin spelling the same: 'Nichijō' = 'Nichijou' = 'Nichijo'.
    Nothing else: no readings of kana or kanji, no l = r (too much overlap to store as "the same name")."""
    k = key(name)
    if not is_latin(name):
        return k
    k = "".join(unicodedata.normalize("NFKD", c)[0] if ord(c) < 0x250 else c for c in k)  # 'ō' -> 'o'
    return re.sub(r"uu", "u", re.sub(r"ou|oo", "o", k))


def single_artist(name: str) -> bool:
    """One name, not a credit of several ('SawanoHiroyuki[nZk]:Tielle & Gemie', 'X featuring Y', 'A(CV:B)/C(CV:D)')."""
    return len(split_artists(name)) <= 1


def _group(session: Session, kind: str, canon: str) -> list[Alias]:
    return list(session.exec(select(Alias).where(Alias.kind == kind, Alias.canonical == canon)))


def _keys(rows: list[Alias], canon: str) -> set[str]:
    return {a.name_key for a in rows} | {key(canon)}


def _names(rows: list[Alias], canon: str) -> list[str]:
    return [a.name for a in rows] + ([] if any(a.name_key == key(canon) for a in rows) else [canon])


def _row(session: Session, kind: str, name: str) -> Alias | None:
    return session.exec(select(Alias).where(Alias.kind == kind, Alias.name_key == key(name))).first()


def _owner(session: Session, kind: str, name: str, loose: bool) -> Alias | None:
    """The stored name that `name` is; for series and titles also one that differs only in its long vowels."""
    a = _row(session, kind, name)
    if a is not None or not loose or kind == "artist":  # artists: 'Yuki' and 'Yuuki' are different names
        return a
    want = loose_key(name)
    return next((r for r in session.exec(select(Alias).where(Alias.kind == kind)) if loose_key(r.name) == want), None)


# ---------------- what is known about two names of different groups ----------------

def _pairs(session: Session, kind: str, verdict: str) -> set[tuple[str, str]]:
    return {(p.a_key, p.b_key) for p in session.exec(
        select(AliasPair).where(AliasPair.kind == kind, AliasPair.verdict == verdict))}


def different(session: Session, kind: str, keys_a, keys_b) -> bool:
    """Did you say that a name of the one side is not a name of the other?"""
    pairs = _pairs(session, kind, "different")
    return bool(pairs) and any((min(a, b), max(a, b)) in pairs for a in keys_a for b in keys_b)


def _note(session: Session, kind: str, one: str, other: str, verdict: str) -> None:
    """Remember the verdict about two names (as written)."""
    (a, a_name), (b, b_name) = sorted(((key(one), one), (key(other), other)))
    if not a or a == b:
        return
    row = session.exec(select(AliasPair).where(AliasPair.kind == kind, AliasPair.a_key == a,
                                               AliasPair.b_key == b)).first()
    if row is None:
        session.add(AliasPair(kind=kind, a_key=a, b_key=b, verdict=verdict, a_name=a_name, b_name=b_name))
        session.flush()
    elif verdict == "different" and row.verdict != verdict:  # a hint never undoes your "not the same"
        row.verdict, row.a_name, row.b_name = verdict, a_name, b_name
        session.add(row)


def _forget_pairs(session: Session, kind: str, keys_a, keys_b) -> None:
    keys_a, keys_b = set(keys_a), set(keys_b)
    for p in session.exec(select(AliasPair).where(AliasPair.kind == kind)):
        if (p.a_key in keys_a and p.b_key in keys_b) or (p.a_key in keys_b and p.b_key in keys_a):
            session.delete(p)
    session.flush()


def add(session: Session, kind: str, canonical: str, names: list[str], source: str = "", guess: bool = False) -> int:
    """Record `names` as alternative names of `canonical`. Returns how many were added.
    - A `canonical` that is already a name of a group means that group: the names join it (no second group).
    - A name that already belongs to a group stays there (the first canonical name wins, so a manual choice
      sticks); the two groups become a "possibly the same" hint on the Names page.
    - Artists: one name each. A credit of several artists is never an alternative name of one of them.
    - A name you took out of the group (Names page) is not added again.
    - Song titles: `canonical` is the title the song has (or gets in a moment). It becomes the library name of
      the group, also when the group is only known by the song's former title ('うっせぇわ' -> 'Usseewa').
    - A library name alone is not stored: when none of the names is new, nothing is learned. Unless one belongs
      to another group (kept for the hint), or is the artist / series in another case or spacing ('REOL' ->
      'Reol': new songs get the library's spelling).
    guess: the app concluded it; no database lists the names together."""
    if kind == "title":
        raise ValueError("song titles belong to their song: aliases.title_kind(track)")
    canonical = canonical.strip()
    manual = source == "manual"
    if not canonical:
        return 0
    if kind == "artist" and not manual and (junk_artist_name(canonical) or not single_artist(canonical)):
        return 0
    if kind == "series" and not manual and _row(session, kind, canonical) is None:
        from music_organizer.metadata.anime import series_display  # noqa: PLC0415
        clean = series_display(canonical)  # a new group is named as the series is shown; the spelling stays a name
        if clean and clean != canonical:
            canonical, names = clean, [canonical, *names]
    canonical, members, renamed = _group_for(session, kind, canonical, names, manual)
    return _add_to_group(session, kind, canonical, members, names, source, guess, manual, renamed)


def _group_for(session: Session, kind: str, given: str, names: list[str], manual: bool) -> tuple[str, set[str], bool]:
    """The group `add` puts the names in: (its library name, the keys of its names, renamed). The group `given` is a
    name of, else for a song title the group of its former title; a new group named `given` if none. A title group
    found by another name gets `given` as its library name (renamed), unless you chose its names or said `given`
    isn't one of them."""
    owner = _owner(session, kind, given, loose=not manual)
    if is_title(kind) and not manual and owner is None:
        # The title a song had before (the library name of its group) is among the names: the same song
        former = [_row(session, kind, (n or "").strip()) for n in names]
        owner = next((r for r in former if r is not None and r.name_key == key(r.canonical)), None)
    canonical = owner.canonical if owner is not None else given
    members = _keys(_group(session, kind, canonical), canonical)
    if is_title(kind) and not manual and canonical != given:
        # Titles: the library name is what the song is called, and that is `given` (now, or in a moment)
        rows = _group(session, kind, canonical)
        if not any(a.source == "manual" for a in rows) and not different(session, kind, [key(given)], members):
            for a in rows:
                a.canonical = given
                session.add(a)
            session.flush()
            return given, members, True
    return canonical, members, False


def _bad_artist_name(name: str, canonical: str) -> bool:
    """An artist name that never goes in the group `canonical`: a group named after a badly parsed piece ('(Attack on
    Titan anime theme) - 進撃の巨人 YOSHIKI'), a name that isn't the group's artist ('deadman 死人' filed under 'Noah
    Ryan Murphy'), or a credit of several artists. (Yours: always fine.)"""
    return (junk_artist_name(canonical) or not same_artist_name(name, canonical)
            or not (single_artist(name) and single_artist(canonical)))


def _usable(name: str) -> bool:
    return bool(key(name)) and len(name) <= 200


def _may_join(session: Session, kind: str, canonical: str, members: set[str], name: str,
              manual: bool) -> tuple[bool, bool]:
    """(join, hint): `name` is new and may join the group. A name of another group stays there (hint: the two groups
    become a "possibly the same" hint, unless the name is yours); one you took out of the group doesn't come back
    (yours: it does, and your "not the same" ends)."""
    other = _row(session, kind, name)
    if other is not None:
        hint = other.canonical != canonical and not manual
        if hint:
            _note(session, kind, name, canonical, "maybe")
        return False, hint
    if manual:
        _forget_pairs(session, kind, [key(name)], members)
    elif different(session, kind, [key(name)], members):
        return False, False
    return True, False


def _add_to_group(session: Session, kind: str, canonical: str, members: set[str], names: list[str], source: str,
                  guess: bool, manual: bool, hinted: bool) -> int:
    """`add`'s names stored in the group `canonical`. Returns how many rows were stored.
    The library name's own row (`own`) is held back: stored with the first other name, or alone if there is a reason
    (hinted: a hint was noted, the group was renamed, or an artist / series name came in another spelling). Yours
    is stored at once."""
    added = 0
    own: Alias | None = None
    if _usable(canonical):
        join, hint = _may_join(session, kind, canonical, members, canonical, manual)
        hinted = hinted or hint
        if join:
            own = Alias(kind=kind, canonical=canonical, name=canonical, name_key=key(canonical), source=source)
            members.add(own.name_key)
            if manual:
                session.add(own)
                session.flush()
                own, added = None, 1
    for name in names:
        name = (name or "").strip()
        if not _usable(name):
            continue
        if kind == "artist" and not manual and not (same_artist_name(name, canonical) and single_artist(name)):
            continue  # a mixed name never goes under another name of the person
        if own is not None and key(name) == own.name_key:
            # the library name in another case or spacing: artists and series get that spelling at import
            hinted = hinted or (name != own.name and not is_title(kind))
            continue
        join, hint = _may_join(session, kind, canonical, members, name, manual)
        hinted = hinted or hint
        if not join:
            continue
        row = Alias(kind=kind, canonical=canonical, name=name, name_key=key(name), source=source, guess=guess)
        members.add(row.name_key)
        for r in filter(None, (own, row)):
            session.add(r)
            added += 1
        own = None
        session.flush()
    if own is not None and hinted:
        session.add(own)
        session.flush()
        added += 1
    return added


def canonical(session: Session, kind: str, name: str, manual_only: bool = False) -> str | None:
    """The library's name for `name`. manual_only: only names you chose on the Names page count (for names that
    come from a database, which are already official)."""
    if not name:
        return None
    a = _row(session, kind, name)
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


def _switch_songs(session: Session, kind: str, keys: set[str], new: str) -> list:
    """Songs that use one of the names switch to `new`, unless the field is locked. Returns the changed songs."""
    from music_organizer.services.edits import set_field  # noqa: PLC0415
    changed, f = [], field(kind)
    for t in _songs(session, kind):
        if t.is_locked(f):
            continue
        if kind == "artist":
            value = join_artists([new if key(p) in keys else p for p in split_artists(t.artist)])
        else:
            value = new if key(getattr(t, f)) in keys else getattr(t, f)
        if value != getattr(t, f):
            from music_organizer.services import history  # noqa: PLC0415
            with history.action(session, t, "names"):
                if set_field(session, t, f, value, origin="cleanup"):
                    changed.append(t)
    return changed


def _songs(session: Session, kind: str) -> list:
    """The songs names of this kind can be the names of: all of them, or the one song of a title kind."""
    from music_organizer.db.models import Track  # noqa: PLC0415
    sid = song_id(kind)
    if sid is None:
        return list(session.exec(select(Track)))
    track = session.get(Track, sid)
    return [track] if track is not None else []


def prefer(session: Session, alias_id: int) -> list:
    """Names page ★: this name becomes the library name of its group (your choice: it wins over automatic names).
    Songs that use any name of the group switch to it, unless the field is locked. Returns the changed songs."""
    chosen = session.get(Alias, alias_id)
    if chosen is None:
        return []
    group = _group(session, chosen.kind, chosen.canonical)
    keys = _keys(group, chosen.canonical)
    for a in group:
        a.canonical, a.source = chosen.name, "manual"
        session.add(a)
    return _switch_songs(session, chosen.kind, keys, chosen.name)


def merge(session: Session, kind: str, source: str, target: str) -> list | None:
    """Names page "Merge into": the group of `source` becomes part of the group of `target` (any of its names).
    Your choice: it ends an earlier "not the same", and the songs of the merged group switch to the library name
    (locked fields stay). Returns the changed songs; None if there is no such other group."""
    src = canonical(session, kind, source) or source
    tgt = canonical(session, kind, target)
    rows = _group(session, kind, src)
    if tgt is None or tgt == src or not rows:
        return None
    keys = _keys(rows, src)
    _forget_pairs(session, kind, keys, _keys(_group(session, kind, tgt), tgt))
    for a in rows:
        a.canonical, a.source = tgt, "manual"
        session.add(a)
    session.flush()
    return _switch_songs(session, kind, keys, tgt)


def other_group(session: Session, kind: str, canon: str, name: str) -> str | None:
    """The library name of another group that `name` already belongs to (changing the spelling of `canon` to it
    would merge the two: the Names page asks first)."""
    row = _row(session, kind, name.strip())
    mine = canonical(session, kind, canon) or canon
    other = row.canonical if row is not None else next(  # (a library name stored without a row of its own)
        (c for c in session.exec(select(Alias.canonical).where(Alias.kind == kind).distinct())
         if key(c) == key(name)), None)
    return other if other is not None and other != mine else None


def respell(session: Session, kind: str, canon: str, new: str) -> list:
    """Names page "Change spelling": the library name of the group becomes `new` (your choice).
    - Another capitalization, spacing or punctuation of a name of the group: that name is now written this way.
    - A different name: it is added to the group. One that belongs to another group brings that group along.
    Songs that use a name of the group switch to it, unless the field is locked. Returns the changed songs."""
    new = new.strip()
    canon = canonical(session, kind, canon) or canon
    if not key(new) or len(new) > 200 or new == canon:
        return []
    row = _row(session, kind, new)
    if row is not None and row.canonical != canon:
        merge(session, kind, row.canonical, canon)  # the name of another group: they are the same
    if row is None:
        _forget_pairs(session, kind, [key(new)], _keys(_group(session, kind, canon), canon))
        row = Alias(kind=kind, canonical=canon, name=new, name_key=key(new), source="manual")
    row.name = new
    session.add(row)
    session.flush()
    return prefer(session, row.id)


def allow(session: Session, kind: str, one: str, other: str) -> None:
    """Names page, My corrections tab: forget that you said the two are not the same. They may be suggested or joined
    again, and a removed name may be learned again."""
    def keys(name: str) -> set[str]:
        canon = canonical(session, kind, name)
        return _keys(_group(session, kind, canon), canon) if canon else {key(name)}
    _forget_pairs(session, kind, keys(one), keys(other))


def corrections(session: Session) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """What you decided on the Names page, for its My corrections tab:
    - kept apart: (kind, library name, other library name): two groups that are never joined automatically;
    - forbidden: (kind, name, library name): a name you removed, never added to that group automatically."""
    kept: set[tuple[str, str, str]] = set()
    forbidden: set[tuple[str, str, str]] = set()
    owner: dict[tuple[str, str], str] = {}
    for a in session.exec(select(Alias)):
        owner[a.kind, a.name_key] = a.canonical
        owner.setdefault((a.kind, key(a.canonical)), a.canonical)
    for p in session.exec(select(AliasPair).where(AliasPair.verdict == "different")):
        a, b = owner.get((p.kind, p.a_key)), owner.get((p.kind, p.b_key))
        if a and b and a != b:
            kept.add((p.kind, *sorted((a, b))))
        elif a and not b:
            forbidden.add((p.kind, p.b_name or p.b_key, a))
        elif b and not a:
            forbidden.add((p.kind, p.a_name or p.a_key, b))
    return sorted(kept), sorted(forbidden)


def not_same(session: Session, kind: str, one: str, other: str) -> None:
    """Names page "Not the same" on a hint: the two groups are never joined automatically, nor suggested again."""
    a, b = canonical(session, kind, one) or one, canonical(session, kind, other) or other
    if a == b:
        return
    for x in _names(_group(session, kind, a), a):
        for y in _names(_group(session, kind, b), b):
            _note(session, kind, x, y, "different")


def follow(session: Session, kind: str, name: str) -> bool:
    """A song is now called `name`: if that is a name of a group, it becomes the group's library name, so the
    Names page shows what the songs show (song titles: the library name is whatever the song is called).
    Not for groups with your own choices. True if the library name changed."""
    row = _row(session, kind, name)
    if row is None or (row.canonical == name and row.name == name):
        return False
    group = _group(session, kind, row.canonical)
    if any(a.source == "manual" for a in group):
        return False
    row.name = name
    for a in group:
        a.canonical = name
        session.add(a)
    session.flush()
    return True


def _take_out(session: Session, a: Alias) -> None:
    """Remember that this name is not a name of its group."""
    for other in _names(_group(session, a.kind, a.canonical), a.canonical):
        _note(session, a.kind, a.name, other, "different")


def remove(session: Session, alias_id: int) -> None:
    """Names page ✕: the name is forgotten, and never added to this group automatically again."""
    a = session.get(Alias, alias_id)
    if a:
        for p in session.exec(select(AliasPair).where(AliasPair.kind == a.kind)):
            if a.name_key in (p.a_key, p.b_key):
                session.delete(p)  # what was known about the name and other groups ends with it
        session.flush()
        _take_out(session, a)
        session.delete(a)


def leave_group(session: Session, kind: str, name: str) -> None:
    """The name leaves the group it is in, to join another one (Names page: you added it to that one)."""
    for a in session.exec(select(Alias).where(Alias.kind == kind, Alias.name_key == key(name))):
        session.delete(a)
    session.flush()


def remove_group(session: Session, kind: str, canon: str) -> None:
    """Names page ✕ on a library name: the whole group is forgotten (it may be learned again)."""
    for a in _group(session, kind, canon):
        session.delete(a)


def split(session: Session, alias_id: int) -> list[int]:
    """Names page ⤴: this name is somebody / something else. It becomes its own library name (still used for
    searching) and never joins the group automatically again. Returns the songs to check again: those that use
    the group's library name and got it through this name (it is in their video's title or in their history)."""
    a = session.get(Alias, alias_id)
    if a is None or a.name_key == key(a.canonical):
        return []
    old = a.canonical
    _take_out(session, a)
    a.canonical, a.source, a.guess = a.name, "manual", False
    a.series_id = a.season = None  # it is not that anime
    session.add(a)
    session.flush()
    return _songs_named_through(session, a.kind, old, a.name)


def _songs_named_through(session: Session, kind: str, library_name: str, name: str) -> list[int]:
    from music_organizer.db.models import ChangeLog, Source  # noqa: PLC0415
    k, lib, f = key(name), key(library_name), field(kind)
    if len(k) < 2:
        return []
    out = []
    for t in _songs(session, kind):
        used = [key(p) for p in split_artists(t.artist)] if kind == "artist" else [key(getattr(t, f))]
        if lib not in used or t.is_locked(f) or t.user_approved:
            continue
        texts = [x for s in session.exec(select(Source).where(Source.track_id == t.id)) for x in (s.title, s.uploader)]
        texts += [x for c in session.exec(select(ChangeLog).where(ChangeLog.track_id == t.id, ChangeLog.field == f))
                  for x in (c.old_value, c.new_value)]
        if any(k in key(x or "") for x in texts):
            out.append(t.id)
    return out


def join(session: Session, kind: str, library_name: str, name: str, source: str = "", guess: bool = False) -> bool:
    """The app found that `name` is `library_name` written another way: remember it, so the Names page shows it
    and new songs get the library name at once. The whole group of `name` joins; `library_name` becomes the
    group's library name. Nothing happens to names you chose yourself or said are not the same. True if joined."""
    target = canonical(session, kind, library_name)
    cur = canonical(session, kind, name)
    if cur is None:
        add(session, kind, target or library_name, [name], source, guess)
        return canonical(session, kind, name) is not None
    if cur == target:
        return True
    mine = _group(session, kind, cur)
    theirs = _group(session, kind, target) if target else []
    if any(a.source == "manual" for a in mine) or different(
            session, kind, _keys(mine, cur), _keys(theirs, target or library_name)):
        return False
    new = target if any(a.source == "manual" for a in theirs) else library_name
    if kind == "artist" and (junk_artist_name(new) or any(_bad_artist_name(a.name, new) for a in mine)):
        return False  # the checks of add: never a credit of several, a junk name or a mixed name under another name
    for a in [*mine, *theirs]:
        a.canonical = new
        if a.name_key == key(name):
            a.guess = guess
        session.add(a)
    session.flush()
    if _row(session, kind, new) is None:
        session.add(Alias(kind=kind, canonical=new, name=new, name_key=key(new), source=source))
        session.flush()
    return True


def tie_series(session: Session, name: str, series_id: int | None, season_names: list[str] = (),
               season: int | None = None) -> str | None:
    """AniList says the series `name` is the anime `series_id` (its first season's id), and `season_names` are the
    names of its season `season` ('Noragami Aragoto' -> 2). The group of `name` is tied to that anime, and every
    other group tied to it joins it, as does a group of a season's name that no other anime has (one group per
    anime: 'Noragami Aragoto' learned on its own goes under 'Noragami'), unless you said they are not the same.
    A group with your own choice keeps its library name. The season names remember their season.
    Returns the library name of the group."""
    canon = canonical(session, "series", name)
    if not series_id or canon is None:
        return canon
    season_keys = {key(n) for n in season_names}
    others = {a.canonical for a in session.exec(select(Alias).where(
        Alias.kind == "series", Alias.series_id == series_id, Alias.canonical != canon))}
    for k in season_keys:  # a group of its own for a season's name ('Noragami Aragoto'), no other anime's
        a = session.exec(select(Alias).where(Alias.kind == "series", Alias.name_key == k)).first()
        if a is not None and a.canonical != canon and not any(
                r.series_id not in (None, series_id) for r in _group(session, "series", a.canonical)):
            others.add(a.canonical)
    for other in sorted(others):
        theirs = _group(session, "series", other)
        mine = _group(session, "series", canon)
        if different(session, "series", _keys(mine, canon), _keys(theirs, other)):
            continue
        keep = other if any(a.source == "manual" for a in theirs) and not any(a.source == "manual" for a in mine) \
            else canon
        for a in [*mine, *theirs]:
            a.canonical = keep
            session.add(a)
        session.flush()
        canon = keep
    for a in _group(session, "series", canon):
        if a.series_id is None:
            a.series_id = series_id
            session.add(a)
    session.flush()
    if season:
        for n in season_names:
            row = _row(session, "series", n)
            if row is not None and row.canonical == canon and row.season != season:
                row.season = season
                session.add(row)
        session.flush()
    return canon


def season_of_name(session: Session, name: str) -> int | None:
    """The season a series name stands for ('Noragami Aragoto' -> 2), if AniList said so (tie_series)."""
    row = _row(session, "series", name) if name else None
    return row.season if row is not None else None


def hints(session: Session, kind: str) -> list[tuple[str, str, str]]:
    """Groups that are possibly the same, for the Names page: (library name, other library name, why).
    - a database listed a name of the one under the other, or
    - two of their names differ only in their long vowels ('Aoi Yuki' / 'Aoi Yūki'), or
    - artists: two of their names have the same words in another order ('Hatsune Miku' / 'Miku Hatsune').
    Not the ones you said are not the same."""
    rows = list(session.exec(select(Alias).where(Alias.kind == kind)))
    owner = {a.name_key: (a.canonical, a.name) for a in rows}
    groups: dict[str, set[str]] = {}
    for a in rows:
        groups.setdefault(a.canonical, {key(a.canonical)}).add(a.name_key)
        owner.setdefault(key(a.canonical), (a.canonical, a.canonical))  # a group without a row for its own name
    found: dict[tuple[str, str], str] = {}
    for x, y in _pairs(session, kind, "maybe"):
        a, b = owner.get(x), owner.get(y)
        if a is not None and b is not None and a[0] != b[0]:
            found.setdefault(tuple(sorted((a[0], b[0]))), f"a database lists “{a[1]}” and “{b[1]}” as the same")
    loose: dict[str, Alias] = {}
    for a in rows:
        first = loose.setdefault(loose_key(a.name), a)
        if first.canonical != a.canonical:
            found.setdefault(tuple(sorted((first.canonical, a.canonical))),
                             f"“{first.name}” and “{a.name}” are spelled almost the same")
    words: dict[frozenset, Alias] = {}
    for a in rows if kind == "artist" else []:
        tokens = core_tokens(a.name)
        first = words.setdefault(tokens, a) if tokens else a
        if first.canonical != a.canonical:
            found.setdefault(tuple(sorted((first.canonical, a.canonical))),
                             f"“{first.name}” and “{a.name}” are the same words")
    no = _pairs(session, kind, "different")
    return sorted((a, b, why) for (a, b), why in found.items()
                  if not any((min(x, y), max(x, y)) in no for x in groups[a] for y in groups[b]))


def tidy(session: Session) -> int:
    """At app start: names that learning or your changes left untidy. Returns how many names changed. (Names saved
    by older versions are fixed once: db/migrations.py.)
    - The titles of a song that is gone are forgotten.
    - A title group is named after the title its song shows ("'サイサキ / Saisaki' Music Video" -> 'SAISAKI').
    - A song title without any other name says nothing and is forgotten (not your own, not one in a hint).
      An artist or series alone stays: it is the spelling new songs get ('REOL' -> 'Reol').
    - Two groups for one name are joined: a library name that is itself a name of another group ('Black Butler'
      under 'Kuroshitsuji'), and for series and titles names that differ only in their long vowels. The library
      name your songs use more stays. Never what you said is not the same.
    - Series: two groups of one anime are joined."""
    from music_organizer.db.models import Track  # noqa: PLC0415
    changed = 0
    tracks = list(session.exec(select(Track)))
    ids = {t.id for t in tracks}
    for kind in kinds(session):
        if song_id(kind) is not None and song_id(kind) not in ids:
            changed += forget_song(session, song_id(kind))
    session.flush()
    for kind in kinds(session):
        used: dict[str, int] = {}
        sid = song_id(kind)
        for value in (getattr(t, field(kind)) for t in tracks if sid is None or t.id == sid):
            for n in (split_artists(value) if kind == "artist" else [value or ""]):
                used[key(n)] = used.get(key(n), 0) + 1
                used[n] = used.get(n, 0) + 1  # the very spelling
        skip: set[tuple[str, str]] = set()
        while True:
            rows = list(session.exec(select(Alias).where(Alias.kind == kind).order_by(Alias.id)))
            owner = {a.name_key: a.canonical for a in rows}
            groups: dict[str, list[Alias]] = {}
            for a in rows:
                groups.setdefault(a.canonical, []).append(a)
            pair = next(((c, owner[key(c)]) for c in groups
                         if owner.get(key(c), c) != c and (c, owner[key(c)]) not in skip), None)
            if pair is None and kind == "series":  # two groups tied to one anime
                anime: dict[int, str] = {}
                for a in rows:
                    first = anime.setdefault(a.series_id, a.canonical) if a.series_id else a.canonical
                    if first != a.canonical and (a.canonical, first) not in skip:
                        pair = (a.canonical, first)
                        break
            if pair is None and kind != "artist":
                loose: dict[str, str] = {}
                for a in rows:
                    first = loose.setdefault(loose_key(a.name), a.canonical)
                    if first != a.canonical and (a.canonical, first) not in skip:
                        pair = (a.canonical, first)
                        break
            if pair is None:
                break
            skip.add(pair)
            one, other = pair
            if different(session, kind, _keys(groups[one], one), _keys(groups[other], other)):
                continue

            def rank(c: str) -> tuple:
                return (any(a.source == "manual" for a in groups[c]), used.get(key(c), 0), used.get(c, 0),
                        len(groups[c]), c == other)
            keep = max((one, other), key=rank)
            for a in groups[one if keep == other else other]:
                a.canonical = keep
                session.add(a)
                changed += 1
            session.flush()
    for t in tracks:  # the library name of a title is what the song is called
        if t.title:
            changed += follow(session, title_kind(t), t.title)
    for kind in kinds(session):  # every group has a row for its own library name ("is also called" looks names up by row)
        rows = list(session.exec(select(Alias).where(Alias.kind == kind)))
        have = {a.name_key for a in rows}
        for canon in sorted({a.canonical for a in rows if key(a.canonical) not in have}):
            session.add(Alias(kind=kind, canonical=canon, name=canon, name_key=key(canon),
                              source=next(a.source for a in rows if a.canonical == canon)))
            changed += 1
        session.flush()
    for kind in [k for k in kinds(session) if is_title(k)]:
        rows = list(session.exec(select(Alias).where(Alias.kind == kind)))
        size: dict[str, int] = {}
        for a in rows:
            size[a.canonical] = size.get(a.canonical, 0) + 1
        hinted = {k for pair in _pairs(session, kind, "maybe") for k in pair}
        for a in rows:
            if size[a.canonical] == 1 and a.name_key == key(a.canonical) and a.source != "manual" \
                    and a.name_key not in hinted:
                session.delete(a)
                changed += 1
    session.flush()
    return changed




def mark_guesses(session: Session) -> int:
    """Once (db/migrations.py): names learned by comparing how names read, before `guess` was recorded."""
    rows = list(session.exec(select(Alias).where(Alias.guess == False,  # noqa: E712
                                                 Alias.source.in_(("library", "YouTube title")))))
    for a in rows:
        a.guess = True
        session.add(a)
    session.flush()
    return len(rows)


def clean_series_names(session: Session) -> int:
    """Once (db/migrations.py): series groups learned before their library names were cleaned when learned
    ('OVERLORD III ED/' -> 'Overlord', `anime.series_display`)."""
    from music_organizer.metadata.anime import series_display  # noqa: PLC0415
    changed = 0
    for a in session.exec(select(Alias).where(Alias.kind == "series")):
        clean = series_display(a.canonical)
        if clean and clean != a.canonical:
            a.canonical = clean
            session.add(a)
            changed += 1
    session.flush()
    return changed


def forget_bad_artist_names(session: Session) -> int:
    """Once (db/migrations.py): artist names learned before add / join checked them (`_bad_artist_name`), not
    yours. The real name is learned again."""
    changed = 0
    for a in session.exec(select(Alias).where(Alias.kind == "artist", Alias.source != "manual")):
        if _bad_artist_name(a.name, a.canonical):
            session.delete(a)
            changed += 1
    session.flush()
    return changed


def tie_series_groups(session: Session) -> int:
    """Once (db/migrations.py): a series group gets the anime its songs are filed under (their AniList id), for
    groups learned before the series a song gets was tied (anime_info)."""
    from music_organizer.db.models import Track  # noqa: PLC0415
    changed = 0
    for name, series_id in set(session.exec(select(Track.series, Track.series_id).where(
            Track.series_id != None))):  # noqa: E711
        canon = canonical(session, "series", name or "")
        for a in _group(session, "series", canon) if canon else []:
            if a.series_id is None:
                a.series_id = series_id
                session.add(a)
                changed += 1
    session.flush()
    return changed


def titles_to_songs(session: Session) -> int:
    """Song titles learned before they belonged to their song (kind 'title', shared by every song of that name):
    each song gets the groups its title or its former titles are in, as one group named after its title (groups
    you kept apart stay apart). Of a group shared by two songs ('Again', 'again'), a song gets the names it was
    called or uploaded as, and the names neither was ('アゲイン' goes to the song once called that).
    What you decided about two names goes with them. Returns how many names were given to songs."""
    from music_organizer.db.models import ChangeLog, Source, Track  # noqa: PLC0415
    rows = list(session.exec(select(Alias).where(Alias.kind == "title")))
    pairs = list(session.exec(select(AliasPair).where(AliasPair.kind == "title")))
    if not rows and not pairs:
        return 0
    titles = {t.id: t.title or "" for t in session.exec(select(Track))}
    called = {tid: {key(title)} for tid, title in titles.items()}
    for c in session.exec(select(ChangeLog).where(ChangeLog.field == "title")):
        if c.track_id in called:
            called[c.track_id] |= {key(c.old_value or ""), key(c.new_value or "")}
    uploaded: dict[int, list[str]] = {}
    for s in session.exec(select(Source)):
        if s.track_id in called:
            uploaded.setdefault(s.track_id, []).append(key(s.title or ""))

    def theirs(tid: int, a: Alias) -> bool:
        return a.name_key in called[tid] or (len(a.name_key) >= 2 and any(a.name_key in u for u in uploaded.get(tid, [])))

    groups: dict[str, list[Alias]] = {}
    for a in rows:
        groups.setdefault(a.canonical, []).append(a)
    given = 0
    stored: dict[str, dict[str, Alias]] = {}  # song kind -> name key -> its row
    for canon, group in groups.items():
        keys = _keys(group, canon)
        songs = [tid for tid, ks in called.items() if ks & keys]
        for tid in songs:
            kind, mine = title_kind(tid), stored.setdefault(title_kind(tid), {})
            names = [a for a in group if theirs(tid, a) or not any(theirs(o, a) for o in songs)]
            apart = different(session, "title", {a.name_key for a in names}, set(mine) | {key(titles[tid])})
            new_canon = canon if apart or not titles[tid] else titles[tid]
            for a in names:
                if a.name_key not in mine:
                    name = titles[tid] if a.name_key == key(titles[tid]) else a.name  # as the song writes it
                    mine[a.name_key] = Alias(kind=kind, canonical=new_canon, name=name, name_key=a.name_key,
                                             source=a.source, guess=a.guess, created_at=a.created_at)
                    session.add(mine[a.name_key])
                    given += 1
    for p in pairs:
        for kind, mine in stored.items():
            if p.a_key in mine or p.b_key in mine:
                session.add(AliasPair(kind=kind, a_key=p.a_key, b_key=p.b_key, verdict=p.verdict, a_name=p.a_name,
                                      b_name=p.b_name))
        session.delete(p)
    for a in rows:
        session.delete(a)
    session.flush()
    return given + len(rows)


def forget_song(session: Session, track_id: int) -> int:
    """The song is deleted: its titles and what you decided about them go with it. Returns how many names."""
    kind = title_kind(track_id)
    for p in session.exec(select(AliasPair).where(AliasPair.kind == kind)):
        session.delete(p)
    rows = list(session.exec(select(Alias).where(Alias.kind == kind)))
    for a in rows:
        session.delete(a)
    session.flush()
    return len(rows)


def move_song(session: Session, from_id: int, to_id: int, title: str) -> None:
    """Two songs merged into one (`to_id`, called `title`): the titles of the other become its names too, in the
    group of its title. Names it already has, and your decisions about them, stay as they are."""
    src, dst = title_kind(from_id), title_kind(to_id)
    have = {a.name_key for a in session.exec(select(Alias).where(Alias.kind == dst))}
    canon = canonical(session, dst, title) or title
    for a in session.exec(select(Alias).where(Alias.kind == src)):
        if a.name_key in have:
            session.delete(a)
        else:
            a.kind, a.canonical = dst, canon
            session.add(a)
    known = {(p.a_key, p.b_key) for p in session.exec(select(AliasPair).where(AliasPair.kind == dst))}
    for p in session.exec(select(AliasPair).where(AliasPair.kind == src)):
        if (p.a_key, p.b_key) in known:
            session.delete(p)
        else:
            p.kind = dst
            session.add(p)
    session.flush()


def canonical_artists(session: Session, artists: list[str]) -> list[str]:
    return [canonical(session, "artist", a) or a for a in artists]
