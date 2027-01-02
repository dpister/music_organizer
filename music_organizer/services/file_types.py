"""The types of audio files: the library keeps mp3 and opus (Config.audio_format is the one it makes), everything else is
converted to that one. An mp3 is never converted: the way to opus is downloading again, or the old file where it is
kept. docs/files.md (Audio files)."""
from __future__ import annotations

import functools
import shutil
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlmodel import Session, select

from music_organizer import procs
from music_organizer.config import AUDIO_FORMATS, Config, local_dir
from music_organizer.db.models import Action, AudioFile, ChangeLog
from music_organizer.metadata.tagger import read_tags
from music_organizer.services import beside, history, normalize
from music_organizer.services.tools import ffmpeg_dir

STAYS = tuple(f".{f}" for f in AUDIO_FORMATS)
NO_FFMPEG = "ffmpeg not found: download it (or set its folder) in Settings → This computer."
# The sound in at most two channels: libmp3lame and libopus refuse some others. opus: ffmpeg's default of 96 kbps is too little
_TWO = ["-af", "aformat=channel_layouts=stereo|mono"]
_ENCODE = {"mp3": ["-codec:a", "libmp3lame", "-q:a", "0", *_TWO], "opus": ["-codec:a", "libopus", "-b:a", "160k", *_TWO]}
SHORTER = 1.0  # s
_COPY = ["-codec:a", "copy"]


class ConversionError(RuntimeError):
    pass


def ffmpeg_path(cfg: Config) -> str:
    folder = ffmpeg_dir(cfg)
    if folder and Path(folder).is_file():
        return folder
    return str(Path(folder) / "ffmpeg") if folder else "ffmpeg"


def encode(ffmpeg: str, source: Path, target: Path, copy: bool = False) -> bool:
    """source as target (its ending says the type), without tags. copy: the sound has that type already, it is only put into the
    other file. Only ffmpeg: may run beside a job. True: it was copied, not encoded."""
    encode_ = _ENCODE[target.suffix[1:]]
    for codec in [_COPY, encode_] if copy else [encode_]:  # (not that type after all: encoded)
        result = procs.run_stoppable([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source), "-vn", "-map_metadata", "-1",
                                      *codec, str(target)], timeout=600)
        if result.returncode == 0 and target.is_file() and not (codec is _COPY and _other_sound(target)):
            return codec is _COPY
    raise ConversionError(f"ffmpeg couldn't convert the audio: {(result.stderr or b'').decode(errors='replace')[-300:].strip()}")


def _other_sound(path: Path) -> bool:
    """An .opus file with something else in it: ffmpeg copies other types into one too, and says that all is well."""
    with path.open("rb") as f:
        start = f.read(512)
    return start.startswith(b"OggS") and b"OpusHead" not in start


def convert(ffmpeg: str, source: Path, target: Path, normalized: bool = False) -> Path:
    """encode, of a file that will be replaced by it. normalized: the setting. A damaged one, of which ffmpeg only got the start: ConversionError."""
    encode(ffmpeg, source, target)
    if source.suffix.lower() != ".aac":  # (its length is only a guess)
        before, after = read_tags(source).duration or 0, read_tags(target).duration or 0
        if after < before - SHORTER:
            raise ConversionError(f"only {after:.0f} of its {before:.0f} seconds could be read: it is damaged")
    if normalized:
        normalize.staged(ffmpeg, target)
    return target


def convertible(format: str, cfg: Config) -> bool:
    """A song's file that *Convert to …* makes one of the chosen type of."""
    return format not in (cfg.audio_format, "mp3")


def type_of(f: AudioFile) -> str:
    return f.format or Path(f.path).suffix.lower().lstrip(".")


@contextmanager
def conversions(cfg: Config, paths: Iterable[Path]) -> Iterator[Callable[[Path], Callable[[], Path] | None]]:
    """For an import: conversion(path) is None for a file that stays as it is, else what gives its converted copy (or raises
    ConversionError). They are made ahead, beside the job; the files themselves aren't touched."""
    todo = [p for p in paths if p.suffix.lower() not in STAYS]
    if not todo:
        yield lambda _path: None
        return
    folder, ffmpeg = local_dir() / "staging" / "import" / uuid.uuid4().hex, ffmpeg_path(cfg)
    folder.mkdir(parents=True)
    names = {p: folder / f"{n}.{cfg.audio_format}" for n, p in enumerate(todo)}

    def work(path: Path) -> Path:
        if ffmpeg_dir(cfg) is None:
            raise ConversionError(NO_FFMPEG)
        return convert(ffmpeg, path, names[path], cfg.normalize)
    try:
        with beside.Ahead(work, todo) as ahead:
            yield lambda path: functools.partial(ahead.result, path) if path in names else None
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def restorable(session: Session, cfg: Config) -> dict[int, int]:
    """{song: the History entry whose Undo brings back its file of the chosen type}: songs whose file has the other type and
    whose old one is kept."""
    others = {f.track_id: f for f in session.exec(select(AudioFile).where(AudioFile.format != cfg.audio_format))}
    out: dict[int, int] = {}
    if not others:
        return out
    newest: dict[int, ChangeLog] = {}
    for row in session.exec(select(ChangeLog).where(ChangeLog.kind == "file", ChangeLog.action_id != None)  # noqa: E711
                            .order_by(ChangeLog.id)):
        if row.track_id in others:
            newest[row.track_id] = row
    for track_id, row in newest.items():
        old, new, f = row.old_data or {}, row.new_data or {}, others[track_id]
        if old.get("format") != cfg.audio_format or not old.get("kept") or not Path(old["kept"]).is_file() \
                or (new.get("format"), new.get("source_id")) != (f.format, f.source_id):
            continue
        act = session.get(Action, row.action_id)
        if act is not None and not act.undone_by and not act.merged_into and history.only_file(session, act):
            out[track_id] = act.id
    return out
