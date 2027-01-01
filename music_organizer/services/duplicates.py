"""Possible duplicates: two songs of the library that are probably the same one (two sources of it, usually).

Three signs, each enough on its own (docs/duplicates.md):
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
from typing import Any, Callable, NamedTuple

from sqlmodel import Session, func, or_, select

from music_organizer import safe_files
from music_organizer.config import Config, get_data_dir
from music_organizer.db.models import AudioFile, DuplicatePair, PlaylistEntry, Source, Track
from music_organizer.metadata import fingerprint
from music_organizer.metadata.artists import split_artists
from music_organizer.metadata.romaji import fold
from music_organizer.services import beside
from music_organizer.services.library import delete_song, file_exists, names_source, preferred_source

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


class Names(NamedTuple):
    """What the "names" sign compares: the same title and variant, and an artist in common (folded)."""
    title: str
    variant: str
    artists: frozenset[str]

    @classmethod
    def of(cls, title: str, variant: str, *artists: str) -> Names:
        return cls(fold(title), variant or "", frozenset(fold(a) for s in artists for a in split_artists(s)) - {""})

    @property
    def key(self) -> tuple[str, str] | None:
        """Songs with the same names have the same key (nothing to compare without a title: None)."""
        return (self.title, self.variant) if self.title else None

    def alike(self, other: Names) -> bool:
        return self.key is not None and self.key == other.key and bool(self.artists & other.artists)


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
    names: dict[int, Names] = {}
    for t in tracks:
        if t.db_id and t.db_status == "matched":
            by_entry[t.db_id, t.variant].append(t.id)
        names[t.id] = Names.of(t.title, t.variant, t.artist)
        if names[t.id].key:
            by_title[names[t.id].key].append(t.id)
    signs: dict[tuple[int, int], dict] = defaultdict(dict)
    for ids in by_entry.values():
        for pair in combinations(sorted(ids), 2):
            signs[pair]["entry"] = True
    for ids in by_title.values():
        for a, b in combinations(sorted(ids), 2):
            if names[a].alike(names[b]):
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


# ---------- merging two songs (docs/duplicates.md#merging-two-songs-duplicatesmerge) ----------

# The parts that make a song complete (completeness), and what a song lacking one has as an issue.
ISSUES = {"video": "no video", "database": "no DB entry", "data": "unconfirmed Data", "cover": "no cover",
          "file": "no file"}
COMPARED = {"title": "Title", "artist": "Artist", "series": "Series", "theme": "Info", "variant": "Version",
            "year": "Year"}


def completeness(session: Session, cfg: Config, track: Track) -> dict[str, int]:
    """How complete each part of the song is (0: not). The database: 2 matched, 1 approved without an entry."""
    src = preferred_source(session, track)
    f = session.exec(select(AudioFile).where(AudioFile.track_id == track.id)).first()
    return {
        "video": int(src is not None and src.alive),  # (18+ plays: alive)
        "database": 2 if track.db_status == "matched" and not track.db_dirty else int(track.user_approved),
        "data": int(not track.data_conflict),
        "cover": int(bool(track.cover_path) or track.cover_source == "none"),
        "file": int(file_exists(cfg, f)),
    }


def issues(session: Session, cfg: Config, track: Track) -> list[str]:
    """What the song lacks ("no DB entry", "no file"): the note under it among possible duplicates."""
    have = completeness(session, cfg, track)
    gone = preferred_source(session, track) is not None
    return [("video gone" if p == "video" and gone else ISSUES[p]) for p in ISSUES if not have[p]]


def entry_words(track: Track) -> str:
    """The song's database entry in a few words ("" without one)."""
    if track.db_status != "matched" or not track.db_id:
        return ""
    return f"{track.db_source or track.db_id.partition(':')[0]}: {track.title} · {track.artist}".strip(" ·")


def entry_state(track: Track) -> str:
    return entry_words(track) or ("DB approved" if track.user_approved else "none")


def differs(a: Track, b: Track) -> list[tuple[str, str, str]]:
    """What differs between two songs: (what, a's, b's), the names and the database entry."""
    out = [(label, str(getattr(a, f) or "none"), str(getattr(b, f) or "none")) for f, label in COMPARED.items()
           if (getattr(a, f) or "") != (getattr(b, f) or "")]
    if entry_state(a) != entry_state(b):
        out.append(("DB entry", entry_state(a), entry_state(b)))
    return out


FILLED = ("artist", "series", "theme", "year")  # names a merge fills in where the kept song has none


def filled_names(keep: Track, other: Track) -> list[str]:
    """The names the kept song takes from the other one: empty (and not locked empty) on it, filled in on the other."""
    return [f for f in FILLED if not getattr(keep, f) and not keep.is_locked(f) and getattr(other, f)]


def taken_parts(session: Session, keep: Track, other: Track) -> list[str]:
    """What the kept song takes from the other one because it lacks it: video (as a replacement), database (its
    entry), cover, file."""
    mine, theirs = preferred_source(session, keep), preferred_source(session, other)
    files = {f.track_id for f in session.exec(select(AudioFile).where(AudioFile.track_id.in_((keep.id, other.id))))}
    out = []
    if theirs is not None and (mine is None or (theirs.alive and not mine.alive)):
        out.append("video")
    if keep.db_status != "matched" and other.db_status == "matched" and other.db_id not in (keep.db_rejected or []):
        out.append("database")
    if not keep.cover_path and keep.cover_source != "none" and other.cover_path:
        out.append("cover")
    if other.id in files and keep.id not in files:
        out.append("file")
    return out


def youtube_plan(new: str, can_insert: bool, old: dict[str, list[int]], there: set[int],
                 playlists: set[int]) -> dict[int, dict]:
    """The YouTube part of a merge: the kept song's video `new` in every YouTube playlist that has one of the `old`
    videos (the other song's, and the kept song's own if the merge gave it another one). old: {video: playlist ids};
    there: the playlists that have `new` already; playlists: the song's LibSync playlists (where you took it out,
    nothing changes). Returns {playlist id: {"insert": video or "", "remove": [videos]}}: insert at the place of the
    old ones, then remove them. Where `new` can't go in (gone, not a YouTube video), the old one stays."""
    plan: dict[int, dict] = {}
    for pid in sorted({p for ids in old.values() for p in ids} & playlists):
        remove = [v for v, ids in old.items() if pid in ids and v != new]
        if not remove or (pid not in there and not can_insert):
            continue
        plan[pid] = {"insert": "" if pid in there else new, "remove": remove}
    return plan


def merge(session: Session, keep: Track, other: Track, use_other_file: bool = False) -> list[str]:
    """The other song becomes part of this one: its sources, its places in playlists, its History. The song keeps
    its names, its cover, its video, its DB entry and its file; what it lacks it takes from the other one: its video
    as a replacement (only if the song's own doesn't play), names it has none of (filled_names: as hints, locked
    where the other song had them locked), its DB entry, its cover, its file (also with use_other_file). The other song
    is deleted. Inside history.action of `keep` (the merge entry). Returns the files (relative paths) that no song has
    now. Commits nothing."""
    from music_organizer.services import aliases, edits, history, videos  # noqa: PLC0415
    rec = history.current(keep.id)
    video = preferred_source(session, other)
    label = f"{other.artist} - {other.title}".strip(" -") + (f" ({video.platform}:{video.external_id})" if video else "")
    taken = taken_parts(session, keep, other)
    for f in filled_names(keep, other):  # yours now: a hint, so the next check keeps it (the video may not say it)
        edits.set_field(session, keep, f, getattr(other, f), lock=other.is_locked(f))
    for src in session.exec(select(Source).where(Source.track_id == other.id)).all():
        if src.suggested:
            continue  # never its video: a search finds it again
        src.track_id, src.origin = keep.id, "merge"  # (not this song's own video: the names don't come from it)
        session.add(src)
    if "video" in taken:
        session.flush()
        videos.use_source(session, keep, video)
        video.replacement = True  # it stands in: the names stay the song's own
        keep.preferred_source_id = video.id  # (without a video of its own, the song already fell back on it)
        session.add(video)
    _join_playlists(session, keep, other)
    files = {f.track_id: f for f in session.exec(select(AudioFile).where(AudioFile.track_id.in_((keep.id, other.id))))}
    left = []
    if other.id in files:
        take = keep.id not in files or use_other_file
        drop = files.get(keep.id) if take else files[other.id]
        if drop is not None:
            left.append(drop.path)
            session.delete(drop)
            session.flush()
        if take:
            files[other.id].track_id = keep.id
            session.add(files[other.id])
    if "database" in taken:
        _take_entry(session, keep, other)
    if "cover" in taken:
        _take_cover(keep, other)
    session.add(keep)
    history.note(session, keep, "merge", label)
    if rec is not None:
        history.move_entries(session, other.id, keep.id, rec.action_id())
    session.flush()
    aliases.move_song(session, other.id, keep.id, keep.title)  # its titles are names of this song now
    delete_song(session, other)
    return left


def _join_playlists(session: Session, keep: Track, other: Track) -> None:
    """The kept song is in every playlist either song was in: at its own place where both were, else at the other's."""
    mine = set(session.exec(select(PlaylistEntry.playlist_id).where(PlaylistEntry.track_id == keep.id)))
    for entry in session.exec(select(PlaylistEntry).where(PlaylistEntry.track_id == other.id)).all():
        if entry.playlist_id in mine:
            session.delete(entry)
        else:
            entry.track_id = keep.id
            session.add(entry)
    session.flush()


ENTRY_FIELDS = ("db_status", "db_source", "db_id", "db_url", "db_note", "db_cover_url", "db_checked_at", "db_dirty",
                "db_stale", "incomplete")


def _take_entry(session: Session, keep: Track, other: Track) -> None:
    """The other song's database entry becomes the kept song's (it has none); the names stay, the Data is judged
    again against the kept song's own video (matching.judge_data, offline)."""
    from music_organizer.services import matching  # noqa: PLC0415
    for f in ENTRY_FIELDS:
        setattr(keep, f, getattr(other, f))
    keep.data_open = {f: why for f, why in (other.data_open or {}).items() if f in ("series", "theme")}
    keep.user_approved = False  # (as after a check that finds one)
    keep.db_previews = {**(other.db_previews or {}), **(keep.db_previews or {})}
    keep.db_rejected = list(dict.fromkeys([*(keep.db_rejected or []), *(other.db_rejected or [])]))
    matching.judge_data(session, keep, names_source(session, keep))


def _take_cover(keep: Track, other: Track) -> None:
    """The other song's cover becomes the kept song's (it has none)."""
    data = get_data_dir()
    if not (data / other.cover_path).is_file():
        return
    rel = f"covers/{keep.id}.jpg"
    (data / rel).parent.mkdir(parents=True, exist_ok=True)
    safe_files.write(data / rel, (data / other.cover_path).read_bytes())
    keep.cover_path, keep.cover_source = rel, other.cover_source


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


LISTENED_AT_ONCE = 4  # 0.05 s per song instead of 0.15


def _listen(session: Session, cfg: Config, ctx: Any, track_ids: list[int], report: SoundReport) -> None:
    """The fingerprints of these songs' files, several at once (services/beside.py). Read where they are: a song is the job's
    own meanwhile, so no other job renames its file."""
    fpcalc = fingerprint.fpcalc_path(cfg.fpcalc_location)

    def file_of(track_id: int) -> AudioFile | None:
        return session.exec(select(AudioFile).where(AudioFile.track_id == track_id)).first()

    def finish(track_id: int, path: str, heard: Callable[[], tuple[float, str]]) -> None:
        try:
            duration, fp = heard()
        except Exception as e:  # noqa: BLE001 - damaged or in use: the next check tries again
            log.warning("No fingerprint of %s: %s", path, e)
            report.unreadable.append(path)
            return
        f = file_of(track_id)
        if f is not None and f.path == path:  # (else changed meanwhile: the next check)
            f.fingerprint = f"{duration:.0f}:{fp}"
            session.add(f)
            session.commit()

    with beside.Work(ctx, lambda path: fingerprint.fingerprint(cfg.library_path / path, fpcalc), finish,
                     at_once=LISTENED_AT_ONCE, ahead=2 * LISTENED_AT_ONCE) as work:
        for i, track_id in enumerate(track_ids):
            with work.opening("duplicates", track_id) as song:
                f = file_of(track_id)
                if f is not None:
                    work.at(i, len(track_ids), f.path)
                    song.give(f.path)
                session.rollback()  # (nothing stays open while it waits)


def check_sound(session: Session, cfg: Config, ctx: Any = None) -> SoundReport:
    """Take the fingerprints that are missing, compare all of them and keep the pairs that sound the same. Commits.
    ctx: the job it runs in (None: none)."""
    report = SoundReport()
    missing = without_sound(session, cfg)
    if missing:
        _listen(session, cfg, ctx, missing, report)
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
