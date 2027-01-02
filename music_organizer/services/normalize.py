"""Normalizing: all songs equally loud, without encoding them again (docs/files.md, Normalizing).

`measure` asks ffmpeg how loud a file is, `steps_for` how far that is from TARGET, metadata/mp3_gain.py
and opus_gain.py change it.
What was changed is in AudioFile.gain and in the file itself (the LIBSYNC tag, file_info.take_gain), so it can be taken back.
A new file is normalized before it is in the library (`staged`), any other by app.job_normalize."""
from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlmodel import Session, select

from music_organizer import procs, safe_files
from music_organizer.config import Config
from music_organizer.db.models import AudioFile, Track
from music_organizer.metadata import tagger
from music_organizer.metadata.mp3_gain import GainError, Mp3
from music_organizer.metadata.opus_gain import Opus
from music_organizer.services import file_info
from music_organizer.services.library import file_exists, tag_data_for

log = logging.getLogger("libsync")

TARGET = -14.0      # LUFS: how loud a whole song sounds (streaming services use this level)
CLOSE_ENOUGH = 1.0  # dB: a song that near stays as it is, so a second run changes nothing
PEAK = -1.0         # dB: a quiet song is turned up until its loudest moment gets there,
MOST_UP = 12.0      # dB: and by no more than this (an almost silent one would only become noise)
SILENT = -69.0      # LUFS: nothing to hear
DONE = "ok"         # AudioFile.gain_state: looked at ("": not yet; anything else: why it can't be normalized)


class NotMeasured(RuntimeError):
    """ffmpeg didn't say how loud it is: tried again with the next songs."""


@dataclass
class Loudness:
    lufs: float
    peak: float  # dB, above 0: louder than the player can play


def measure(ffmpeg: str, path: Path) -> Loudness:
    """Only ffmpeg: may run beside a job. Raises NotMeasured."""
    result = procs.run_stoppable([ffmpeg, "-hide_banner", "-nostats", "-loglevel", "info", "-i", str(path), "-map", "0:a:0",
                                  "-af", "ebur128=peak=true:framelog=verbose", "-f", "null", "-"], timeout=600)
    said = (result.stderr or b"").decode(errors="replace")
    summary = said[said.rfind("Summary:"):] if "Summary:" in said else ""
    lufs, peak = re.search(r"I:\s*(-?[\d.]+|-?inf|nan) LUFS", summary), re.search(r"Peak:\s*(-?[\d.]+|-?inf|nan) dBFS", summary)
    if result.returncode or not lufs or not peak:
        raise NotMeasured("ffmpeg couldn't measure how loud it is")
    return Loudness(float(lufs[1]), float(peak[1]))


def read(path: Path) -> Mp3 | Opus:
    """A file whose loudness can be changed. Raises GainError."""
    kind = {".mp3": Mp3, ".opus": Opus}.get(path.suffix.lower())
    if kind is None:  # (an old m4a)
        raise GainError("only mp3 and opus files can be normalized")
    return kind(path.read_bytes())


def steps_for(loud: Loudness, step: float) -> int:
    """By how many steps (of so many dB) the song is changed."""
    if not loud.lufs > SILENT or not math.isfinite(loud.peak):
        return 0
    off = TARGET - loud.lufs
    if abs(off) <= CLOSE_ENOUGH:
        return 0
    steps = round(off / step)
    return steps if steps <= 0 else max(0, min(steps, math.floor((PEAK - loud.peak) / step), int(MOST_UP / step)))


def _looked(ffmpeg: str, path: Path) -> tuple[Mp3 | Opus, int]:
    """The file, and by how many steps it is to be changed (as far as its gain values go: taken back, it is the same again)."""
    song = read(path)
    down, up = song.room()
    return song, max(down, min(up, steps_for(measure(ffmpeg, path), song.step)))


def staged(ffmpeg: str, path: Path) -> None:
    """A new file, before it is in the library: normalized, and marked as such. Beside a job. One it doesn't work with stays as it
    is, without the mark: job_normalize tries again."""
    try:
        song, steps = _looked(ffmpeg, path)
        song.change(steps)
        path.write_bytes(song.data)
        tagger.write_mark(path, json.dumps({"v": file_info.VERSION, "gain": steps * song.step}))
    except (GainError, NotMeasured, OSError) as e:
        log.warning("%s isn't normalized: %s", path, e)


# ---------------- files in the library ----------------

def _files(session: Session, cfg: Config) -> list[AudioFile]:
    return [f for f in session.exec(select(AudioFile).order_by(AudioFile.track_id)) if f.path.lower().endswith((".mp3", ".opus")) and file_exists(cfg, f)]


def due(session: Session, cfg: Config) -> list[int]:
    """The songs whose file nobody has looked at yet."""
    return [f.track_id for f in _files(session, cfg) if not f.gain_state]


def is_changed(f: AudioFile) -> bool:
    """The file isn't as it came: louder or quieter, or with the volume tag of a normalized opus file (tagger.R128)."""
    return bool(f.gain) or f.gain_state == DONE and f.path.lower().endswith(".opus")


def changed(session: Session, cfg: Config) -> list[int]:
    return [f.track_id for f in _files(session, cfg) if is_changed(f)]


class Changed(RuntimeError):
    """It isn't the file any more that was measured."""


def change(session: Session, cfg: Config, track: Track, f: AudioFile, steps: int | None, state: str, sound: int | None = None) -> None:
    """The song's file by that many steps louder, with its tags (they say what was done), in one go; the caller commits. None: what
    was done is taken back. sound: that of the file that was measured (its .sound)."""
    path = cfg.library_path / f.path
    said, _known = file_info.said_gain(path)  # (a crash before the commit: the file knows better than the database)
    before = f.gain if said is None else said
    step = read(path).step
    if steps is None:
        steps = -round(before / step)
    f.gain, f.gain_state = before + steps * step, state
    data = tag_data_for(session, track)

    def edit(copy: Path) -> None:
        song = read(copy)
        if sound is not None and song.sound() != sound:
            raise Changed("its audio file was replaced meanwhile")
        song.change(steps)
        copy.write_bytes(song.data)
        if state == DONE:
            tagger.remove_volume_tags(copy)
        tagger.write_tags(copy, data)
    safe_files.change(path, edit)
    f.size = path.stat().st_size
    session.add(f)


def look(ffmpeg: str) -> Callable[[Path], tuple[int, int]]:
    """For the pool: (steps, sound) of a copy of a song's file."""
    def work(copy: Path) -> tuple[int, int]:
        song, steps = _looked(ffmpeg, copy)
        return steps, song.sound()
    return work
