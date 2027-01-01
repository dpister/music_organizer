"""Files changed so that a power cut leaves the old or the new version, never half of one: written to a copy beside it,
forced to the disk (fsync), then swapped in (docs/files.md#power-cuts). And several files changed together, or none of them
(docs/files.md#all-or-nothing)."""
from __future__ import annotations

import errno
import logging
import os
import shutil
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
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


# ---------------- all or nothing ----------------

_under_way = threading.local()  # .steps: how to take back what this thread did so far


@contextmanager
def all_or_nothing() -> Iterator[None]:
    """An exception inside takes back what `move` did and runs the on_failure steps, the newest first. Nested: the outer one takes
    back the inner one's too. The session's commit belongs inside, its rollback is the caller's."""
    outer = getattr(_under_way, "steps", None)
    steps = _under_way.steps = []
    try:
        yield
    except BaseException:
        _under_way.steps = None
        for step in reversed(steps):
            try:
                step()
            except Exception:  # noqa: BLE001 - the others still go back
                log.exception("Taking back a file")
        raise
    else:
        if outer is not None:
            outer += steps
    finally:
        _under_way.steps = outer


def on_failure(step: Callable[[], object]) -> None:
    """Run if the all_or_nothing under way fails (outside of one: never)."""
    steps = getattr(_under_way, "steps", None)
    if steps is not None:
        steps.append(step)


def move(src: Path, dst: Path) -> None:
    """Also to another drive. Open in another program: PermissionError, and it stays where it is, without a copy at dst."""
    _move(src, dst)
    on_failure(lambda: _move(dst, src))


def _move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, SWAP_TRIES + 1):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == SWAP_TRIES:
                raise
            time.sleep(0.05)
        except OSError as e:
            if e.errno != errno.EXDEV and getattr(e, "winerror", 0) != 17:  # (17: another drive)
                raise
            break
    try:
        shutil.copy2(src, dst)
        src.unlink()
    except BaseException:
        if src.exists():
            dst.unlink(missing_ok=True)
        raise


def in_use(path: Path) -> bool:
    """Open in another program that doesn't let it be renamed (it is being played)."""
    try:
        os.rename(path, path)
        return False
    except PermissionError:
        return True
    except OSError:
        return False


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
