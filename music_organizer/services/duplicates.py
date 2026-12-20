"""Possible duplicates: two songs of the library that are probably the same one (two uploads of it, usually).

Three signs, each enough on its own (docs/matching-rules.md, "Possible duplicates"):
  - sound: the two files sound the same (their stored fingerprints, compared on this computer)
  - entry: both are matched to the same database entry, with the same variant
  - names: the same title and variant, and an artist in common

Only a hint: nothing is changed on its own. "Merge" (merge) makes one song of two; "Not a duplicate" is remembered (DuplicatePair.different).
Names and entries are compared whenever songs are shown (find); the sound in the background (check_sound)."""
from __future__ import annotations

import logging
from array import array
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import combinations
from typing import Callable

from sqlmodel import Session, func, or_, select

from music_organizer.config import Config
from music_organizer.db.models import AudioFile, ChangeLog, DuplicatePair, PlaylistEntry, Source, Track
from music_organizer.metadata import fingerprint
from music_organizer.metadata.artists import split_artists
from music_organizer.metadata.romaji import fold
from music_organizer.services.library import absolute_path, delete_song, file_exists, preferred_source

log = logging.getLogger("libsync")


@dataclass
class Duplicate:
    other: int  # the other song
    sound: float | None = None  # how alike the files sound, if they sound the same
    entry: bool = False
    names: bool = False

    @property
    def why(self) -> str:
        signs = [(self.sound, f"the same sound ({(self.sound or 0) * 100:.0f} %)"), (self.entry, "the same database entry"),
                 (self.names, "the same names")]
        return ", ".join(text for there, text in signs if there)


Found = dict[int, list[Duplicate]]  # song id -> its possible duplicates
_last: tuple[int, Found] = (0, {})


def find(session: Session) -> Found:
    """The possible duplicates of every song that has some. Kept until a name, an entry or a pair changes."""
    global _last
    tracks = session.exec(select(Track.id, Track.title, Track.artist, Track.variant, Track.db_id, Track.db_status)).all()
    pairs = session.exec(select(DuplicatePair.a_id, DuplicatePair.b_id, DuplicatePair.sound, DuplicatePair.different)).all()
    key = hash((tuple(map(tuple, tracks)), tuple(map(tuple, pairs))))
    if _last[0] == key:
        return _last[1]
    by_entry, by_title = defaultdict(list), defaultdict(list)
    artists: dict[int, set[str]] = {}
    for t in tracks:
        if t.db_id and t.db_status == "matched":
            by_entry[t.db_id, t.variant].append(t.id)
        if title := fold(t.title):
            by_title[title, t.variant].append(t.id)
            artists[t.id] = {fold(a) for a in split_artists(t.artist)} - {""}
    signs: dict[tuple[int, int], dict] = defaultdict(dict)
    for ids in by_entry.values():
        for pair in combinations(sorted(ids), 2):
            signs[pair]["entry"] = True
    for ids in by_title.values():
        for a, b in combinations(sorted(ids), 2):
            if artists[a] & artists[b]:
                signs[a, b]["names"] = True
    known = {t.id for t in tracks}
    for p in pairs:
        if p.different:
            signs.pop((p.a_id, p.b_id), None)
        elif p.sound and p.a_id in known and p.b_id in known:
            signs[p.a_id, p.b_id]["sound"] = p.sound
    found: Found = defaultdict(list)
    for (a, b), why in sorted(signs.items()):
        found[a].append(Duplicate(b, **why))
        found[b].append(Duplicate(a, **why))
    _last = (key, dict(found))
    return _last[1]


def _pair(session: Session, a: int, b: int) -> DuplicatePair:
    a, b = sorted((a, b))
    return (session.exec(select(DuplicatePair).where(DuplicatePair.a_id == a, DuplicatePair.b_id == b)).first()
            or DuplicatePair(a_id=a, b_id=b))


def set_different(session: Session, a: int, b: int, different: bool) -> None:
    """"Not a duplicate", or taking that back. Commits nothing."""
    pair = _pair(session, a, b)
    pair.different = different
    session.add(pair)


def said_different(session: Session, track_id: int) -> list[Track]:
    """The songs you said are not a duplicate of this one."""
    pairs = session.exec(select(DuplicatePair).where(DuplicatePair.different == True,  # noqa: E712
                                                     or_(DuplicatePair.a_id == track_id, DuplicatePair.b_id == track_id)))
    return [t for p in pairs if (t := session.get(Track, p.b_id if p.a_id == track_id else p.a_id)) is not None]


def merge(session: Session, keep: Track, other: Track, use_other_file: bool = False) -> list[str]:
    """The other song becomes part of this one: its uploads and its places in playlists. The song keeps its names, its
    cover, its video (if it has one) and its file (unless it has none, or use_other_file). The other song is deleted.
    Returns the files (relative paths) that no song has now. Commits nothing."""
    video = preferred_source(session, other)
    label = f"{other.artist} - {other.title}".strip(" -") + (f" ({video.platform}:{video.external_id})" if video else "")
    if keep.preferred_source_id is None and preferred_source(session, keep) is None and video is not None:
        keep.preferred_source_id = video.id
    for src in session.exec(select(Source).where(Source.track_id == other.id)).all():
        if src.suggested:
            continue  # never its video: a search finds it again
        src.track_id, src.origin = keep.id, "merge"  # (not this song's own video: the names don't come from it)
        session.add(src)
    mine = set(session.exec(select(PlaylistEntry.playlist_id).where(PlaylistEntry.track_id == keep.id)))
    for entry in session.exec(select(PlaylistEntry).where(PlaylistEntry.track_id == other.id)).all():
        if entry.playlist_id not in mine:
            entry.track_id = keep.id
            session.add(entry)
    files = {f.track_id: f for f in session.exec(select(AudioFile).where(AudioFile.track_id.in_((keep.id, other.id))))}
    left = []
    if other.id in files:
        taken = keep.id not in files or use_other_file
        drop = files.get(keep.id) if taken else files[other.id]
        if drop is not None:
            left.append(drop.path)
            session.delete(drop)
            session.flush()
        if taken:
            files[other.id].track_id = keep.id
            session.add(files[other.id])
    session.add(keep)
    session.add(ChangeLog(track_id=keep.id, field="merged", new_value=label, origin="merge"))
    session.flush()
    from music_organizer.services import aliases  # noqa: PLC0415
    aliases.move_song(session, other.id, keep.id, keep.title)  # its titles are names of this song now
    delete_song(session, other)
    return left


# ---------- the sound ----------
# Comparing every file with every other one takes too long in a big library. Two files with the same sound share many
# exact fingerprint values, unrelated ones hardly any (measured on 183 songs: 118 against at most 2): only pairs that
# share some are compared, at the shift in time where those values line up (so a longer intro doesn't matter).

EVERY = 4        # one value in four is looked up (the same ones in every file)
MIN_SHARED = 5   # this many of them at about the same shift
MIN_FRAMES = 240  # at least 30 s of both files must overlap there
TOO_COMMON = 24  # a value this many places have (silence) says nothing

_sounds: dict[int, tuple[int, array]] = {}  # song id -> (hash of the stored fingerprint, its values)


@dataclass
class SoundReport:
    files: int = 0
    pairs: int = 0
    unreadable: list[str] = field(default_factory=list)


def without_sound(session: Session, cfg: Config) -> list[int]:
    """The songs whose file has no fingerprint yet (and could get one)."""
    if not fingerprint.fpcalc_path(cfg.fpcalc_location):
        return []
    files = session.exec(select(AudioFile).where(or_(AudioFile.fingerprint == None, AudioFile.fingerprint == "")))  # noqa: E711
    return [f.track_id for f in files if file_exists(cfg, f)]


def check_sound(session: Session, cfg: Config, progress: Callable[[int, int, str], None] = lambda *_: None) -> SoundReport:
    """Take the fingerprints that are missing, compare all of them and keep the pairs that sound the same. Commits."""
    report = SoundReport()
    missing = without_sound(session, cfg)
    for i, track_id in enumerate(missing, start=1):
        f = session.exec(select(AudioFile).where(AudioFile.track_id == track_id)).first()
        if f is None:
            continue
        path = f.path
        progress(i - 1, len(missing), path)
        try:
            duration, fp = fingerprint.fingerprint(absolute_path(cfg, f), fingerprint.fpcalc_path(cfg.fpcalc_location))
        except Exception as e:  # noqa: BLE001 - damaged or in use: the next check tries again
            log.warning("No fingerprint of %s: %s", path, e)
            report.unreadable.append(path)
            continue
        f.fingerprint = f"{duration:.0f}:{fp}"
        session.add(f)
        session.commit()
    now: dict[int, tuple[int, array]] = {}
    for track_id, text in session.exec(select(AudioFile.track_id, AudioFile.fingerprint)
                                       .where(func.instr(AudioFile.fingerprint, ":") > 0)):
        key, old = hash(text), _sounds.get(track_id)
        if old is not None and old[0] == key:
            now[track_id] = old
            continue
        try:
            now[track_id] = key, array("I", fingerprint.decode(text.partition(":")[2]))
        except Exception:  # noqa: BLE001 - not a fingerprint
            continue
    _sounds.clear()
    _sounds.update(now)
    same = _alike({track_id: values for track_id, (_key, values) in now.items()})
    for pair in session.exec(select(DuplicatePair)):
        pair.sound = same.pop((pair.a_id, pair.b_id), None)
        if pair.sound is None and not pair.different:
            session.delete(pair)
        else:
            session.add(pair)
    for (a, b), sound in same.items():
        session.add(DuplicatePair(a_id=a, b_id=b, sound=sound))
    session.commit()
    report.files = len(now)
    report.pairs = len(session.exec(select(DuplicatePair.id).where(DuplicatePair.sound != None)).all())  # noqa: E711
    return report


def _alike(sounds: dict[int, array]) -> dict[tuple[int, int], float]:
    """The pairs that sound the same: {(song, song): how alike}, smaller id first."""
    places: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for track_id in sorted(sounds):
        for at, value in enumerate(sounds[track_id]):
            if (value ^ value >> 16) % EVERY == 0 and len(places[value]) <= TOO_COMMON:
                places[value].append((track_id, at))
    shifts: dict[tuple[int, int], Counter] = defaultdict(Counter)
    for found in places.values():
        if 1 < len(found) <= TOO_COMMON:
            for (a, i), (b, j) in combinations(found, 2):
                if a != b:
                    shifts[a, b][j - i] += 1
    out = {}
    for (a, b), counted in shifts.items():
        shift, _n = counted.most_common(1)[0]
        if sum(counted[shift + d] for d in (-1, 0, 1)) < MIN_SHARED:
            continue
        sound = max(_equal_bits(sounds[a], sounds[b], shift + d) for d in (-1, 0, 1))
        if sound >= fingerprint.SAME_SOUND:
            out[a, b] = round(sound, 3)
    return out


def _equal_bits(a: array, b: array, shift: int) -> float:
    lo, hi = max(0, -shift), min(len(a), len(b) - shift)
    if hi - lo < MIN_FRAMES:
        return 0.0
    return 1 - sum((a[i] ^ b[i + shift]).bit_count() for i in range(lo, hi)) / (32 * (hi - lo))
