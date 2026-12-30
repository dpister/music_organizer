"""Files changed so that a power cut leaves the old or the new version, never half of one: written to a copy beside it,
forced to the disk (fsync), then swapped in (docs/files.md#power-cuts)."""
from __future__ import annotations

import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Callable

log = logging.getLogger("libsync")

PREFIX = ".libsync-tmp-"  # hidden: never listed as a song (untracked.audio_files)
LEFT_OVER = 3600          # seconds: an older copy was left behind by a power cut
SWAP_TRIES = 4            # a virus scanner or Syncthing holds a new file for a moment


def force_to_disk(path: Path) -> None:
    with open(path, "rb+") as f:
        os.fsync(f.fileno())


def change(path: Path, edit: Callable[[Path], None], in_place: bool = True) -> None:
    """edit(copy) changes or writes the copy, which then takes the place of `path`. in_place: a file that can't be
    swapped because it is being played is written directly (else: PermissionError)."""
    tmp = path.with_name(f"{PREFIX}{uuid.uuid4().hex[:8]}{path.suffix}")
    try:
        if path.is_file():
            shutil.copyfile(path, tmp)  # (not copy2: its age says when it was made)
        edit(tmp)
        force_to_disk(tmp)
        for attempt in range(1, SWAP_TRIES + 1):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt < SWAP_TRIES:
                    time.sleep(0.05)
                elif not in_place:
                    raise
        log.info("%s is open in another program: written directly", path.name)
        shutil.copyfile(tmp, path)
        force_to_disk(path)
    finally:
        tmp.unlink(missing_ok=True)


def write(path: Path, data: bytes, in_place: bool = True) -> None:
    change(path, lambda tmp: _write(tmp, data), in_place)


def _write(path: Path, data: bytes) -> None:
    path.write_bytes(data)


def remove_left_over(root: Path) -> None:
    """The copies a power cut left behind in a folder and its subfolders."""
    for folder, _dirs, names in os.walk(root):
        for name in names:
            if name.startswith(PREFIX):
                p = Path(folder, name)
                try:
                    if time.time() - p.stat().st_mtime > LEFT_OVER:
                        p.unlink()
                except OSError:
                    pass
