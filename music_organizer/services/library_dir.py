r"""The library's own folder (<library>\.libsync) and this computer's pointer to it.

- `migrate_legacy`: once, the old repo `data/` folder moves into the library (before the database is opened).
- `daily_backup`: a copy of the database each day, the last 7 kept.
- In use: `.libsync\in-use.json` says which computer has the library open, so a library synced to two
  computers is not opened on both at once by accident.
- Moving the library: `copy_library` copies everything to the new folder (a job, while LibSync runs);
  after the restart `finish_move` removes the old copy (before the database is opened).
- Two versions of the database (Syncthing's `library.sync-conflict-*.db`): every page says so (`db_conflicts`);
  "Keep this one" moves the other into backups, "Use the other one" swaps them at the next start (`finish_swap`).
- `notice` / `take_notice`: a message for the jobs panel at the next start.
All of it except the job runs in the server before the database is opened (server.main), never in tests of the app.
"""
from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import sqlite3
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from music_organizer.config import (
    COMPUTER_FIELDS, DEFAULT_LIBRARY, LEGACY_DATA_DIR, LIBRARY_DATA, Config, data_dir_of, get_data_dir,
    local_dir, local_settings_path, prepare_data_dir, split, write_json,
)

log = logging.getLogger("libsync")

DB = "library.db"
IN_USE = "in-use.json"
IN_USE_STALE = 180     # seconds without a heartbeat: the other computer is gone (crashed, asleep, closed)
HEARTBEAT = 60
BACKUPS_KEPT = 7

# Set by server.main when another computer has the library open: every page asks first (app.py, /in-use).
in_use_warning: str | None = None


class MoveError(RuntimeError):
    pass


def computer_name() -> str:
    return os.environ.get("COMPUTERNAME") or platform.node() or "this computer"


# ---- messages for the jobs panel ----

def notice(label: str, message: str, job: int | None = None) -> None:
    """Shown in the jobs panel at the next start (written before the database is open). With `job`: the message
    that job ends with (it was still running in the database copy the next start opens)."""
    path = local_dir() / "notices.json"
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        items = []
    items.append({"label": label, "message": message, "job": job})
    write_json(path, items)  # type: ignore[arg-type]


def take_notices() -> list[dict]:
    path = local_dir() / "notices.json"
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    path.unlink(missing_ok=True)
    return items


# ---- the database file ----

def copy_db(src: Path, dst: Path) -> None:
    """A consistent copy through SQLite's backup API (includes what is still in the -wal file), then checked."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".copying")
    tmp.unlink(missing_ok=True)
    with sqlite3.connect(src) as a, sqlite3.connect(tmp) as b:
        a.backup(b)
    a.close()
    b.close()
    check_copy(src, tmp)
    os.replace(tmp, dst)


def check_copy(src: Path, copy: Path) -> None:
    with sqlite3.connect(copy) as con:
        ok = con.execute("PRAGMA integrity_check").fetchone()[0]
        songs = _songs(con)
    con.close()
    if ok != "ok":
        raise MoveError(f"The copy of the database is damaged ({ok})")
    with sqlite3.connect(src) as con:
        before = _songs(con)
    con.close()
    if songs != before:
        raise MoveError(f"The copy of the database has {songs} songs instead of {before}")


def _songs(con: sqlite3.Connection) -> int:
    try:
        return con.execute("SELECT COUNT(*) FROM track").fetchone()[0]
    except sqlite3.OperationalError:  # no songs table (an empty or very old database)
        return 0


def _read_only(path: Path) -> sqlite3.Connection:
    """A database file only looked at: no lock, no -wal/-shm file made next to it (it may be in a synced folder)."""
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)


def db_check(path: Path) -> tuple[int, str]:
    """(songs, "ok" or what is wrong) of a database file that isn't open."""
    try:
        con = _read_only(path)
        try:
            ok = con.execute("PRAGMA quick_check").fetchone()[0]
            return _songs(con), ok
        finally:
            con.close()
    except sqlite3.Error as e:
        return 0, str(e)


# ---- two versions of the database (Syncthing) ----

# Syncthing keeps both versions when library.db changed on two computers: the other one is renamed to
# library.sync-conflict-<date>-<time>-<device>.db. Opening a library before it finished syncing does this too.
CONFLICT_GLOB = "library.sync-conflict-*.db"
_conflict_cache: dict[tuple[str, int, float], tuple[int, str]] = {}


def db_conflicts() -> list[dict]:
    """The other versions of the database in .libsync: name, songs, whether it is readable, when it changed."""
    out = []
    for path in sorted(get_data_dir().glob(CONFLICT_GLOB)):
        try:
            st = path.stat()
        except OSError:
            continue
        key = (str(path), st.st_size, st.st_mtime)
        if key not in _conflict_cache:
            _conflict_cache[key] = db_check(path)
        songs, ok = _conflict_cache[key]
        out.append({"name": path.name, "songs": songs, "ok": ok == "ok", "problem": "" if ok == "ok" else ok,
                    "changed": datetime.fromtimestamp(st.st_mtime).strftime("%d %b %Y, %H:%M")})
    return out


def keep_current_db(name: str) -> Path:
    """"Keep this one": the other version goes to .libsync\\backups (moved, never deleted). Returns where."""
    src = _conflict_path(name)
    target = get_data_dir() / "backups" / name.replace("library.sync-conflict-", "library-other-", 1)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, target)
    log.info("Kept this database; the other version is now %s", target)
    return target


def _conflict_path(name: str) -> Path:
    path = get_data_dir() / name
    if Path(name).name != name or not path.match(CONFLICT_GLOB) or not path.is_file():
        raise MoveError(f"There is no other version of the database called {name}.")
    return path


def _swap_path() -> Path:
    return local_dir() / "db-swap.json"


def request_swap(name: str) -> None:
    """"Use the other one": done at the next start, before the database is opened (finish_swap)."""
    _conflict_path(name)
    write_json(_swap_path(), {"data": str(get_data_dir()), "name": name})  # type: ignore[arg-type]


def finish_swap() -> None:
    """At start, before the database is opened: the other version becomes library.db; the one that was in use
    goes to .libsync\\backups\\library-replaced-<time>.db (with what was still in its -wal file)."""
    try:
        pending = json.loads(_swap_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    _swap_path().unlink(missing_ok=True)
    data = get_data_dir()
    if Path(pending.get("data", "")) != data:
        return  # asked in another library
    other = data / pending["name"]
    if not other.is_file():
        notice("Database not changed", f"{pending['name']} is gone (Syncthing may have removed it): nothing changed.")
        return
    songs, ok = db_check(other)
    if ok != "ok":
        notice("Database not changed", f"{other.name} is damaged ({ok}): the database in use stays.")
        return
    db = data / DB
    kept = data / "backups" / f"library-replaced-{datetime.now():%Y-%m-%d-%H%M%S}.db"
    if db.exists():
        copy_db(db, kept)
    for suffix in ("-wal", "-shm"):  # the old database's: SQLite would apply them to the other one
        (data / (DB + suffix)).unlink(missing_ok=True)
    os.replace(other, db)  # one step: library.db is never missing
    log.info("Database replaced by %s (%s songs); the old one is %s", other.name, songs, kept)
    notice("The other database is in use", f"LibSync now uses {other.name} ({songs} songs). The database it used "
           f"before is kept in {kept}." if kept.exists() else f"LibSync now uses {other.name} ({songs} songs).")


# ---- the old data/ folder (once) ----

def migrate_legacy(legacy: Path | None = None) -> bool:
    """Move the old `data/` folder (database, covers, settings) into <library>\\.libsync and this computer's
    folder. Only when this computer has no settings yet and `data/config.json` exists. Nothing is deleted: `data/`
    is renamed to `data.moved`. Raises MoveError (and changes nothing) if anything goes wrong. True if moved."""
    legacy = legacy or LEGACY_DATA_DIR
    if local_settings_path().exists() or not (legacy / "config.json").exists():
        return False
    raw = json.loads((legacy / "config.json").read_text(encoding="utf-8"))
    known = {f for f in Config.__dataclass_fields__}
    cfg = Config(**{k: v for k, v in raw.items() if k in known})
    root = Path(cfg.library_root or DEFAULT_LIBRARY)
    target = data_dir_of(root)
    if (target / DB).exists():
        raise MoveError(f"{target} already has a library database (opened on another computer?). Nothing was "
                        f"moved: your data is still in {legacy}.")
    written: list[Path] = []
    created = not target.exists()
    log.info("Moving %s into %s", legacy, target)
    try:
        prepare_data_dir(target)
        if (legacy / DB).exists():
            copy_db(legacy / DB, target / DB)
            written.append(target / DB)
        if (legacy / "covers").is_dir():
            shutil.copytree(legacy / "covers", target / "covers", dirs_exist_ok=True)
        computer, library = split(cfg)
        write_json(target / "settings.json", library)
        written.append(target / "settings.json")
        if (legacy / "api_usage.json").exists():
            local_dir().mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy / "api_usage.json", local_dir() / "api_usage.json")
        write_json(local_settings_path(), computer)  # last: from now on the app uses the new place
    except Exception as e:
        if created:
            shutil.rmtree(target, ignore_errors=True)
        else:
            for path in written:
                path.unlink(missing_ok=True)
        local_settings_path().unlink(missing_ok=True)
        raise MoveError(f"Your data could not be moved to {target}: {e}. Nothing was changed: your data is "
                        f"still in {legacy}.") from e
    moved_to = legacy.with_name("data.moved")
    n = 2
    while moved_to.exists():
        moved_to = legacy.with_name(f"data.moved{n}")
        n += 1
    try:
        legacy.rename(moved_to)
        old = f"The old copy is in {moved_to}: delete it when you're happy."
    except OSError as e:
        log.warning("Could not rename %s: %s", legacy, e)
        old = f"The old copy is still in {legacy}: delete it when you're happy."
    notice("Your data moved into the library",
           f"Your database, covers and settings now live in {target}, so they go wherever the library goes. "
           f"This computer's settings are in {local_dir()}. {old}")
    log.info("Data moved to %s", target)
    return True


# ---- backups ----

def daily_backup(keep: int = BACKUPS_KEPT) -> Path | None:
    """Once a day: .libsync\\backups\\library-YYYY-MM-DD.db. Only our own backups are deleted (the oldest)."""
    data = get_data_dir()
    db = data / DB
    if not db.exists():
        return None
    backups = data / "backups"
    target = backups / f"library-{date.today().isoformat()}.db"
    if target.exists():
        return None
    copy_db(db, target)
    ours = sorted(p for p in backups.glob("library-????-??-??.db"))
    for old in ours[:-keep]:
        old.unlink(missing_ok=True)
    log.info("Backup: %s", target)
    return target


# ---- in use on another computer ----

def _in_use_path() -> Path:
    return get_data_dir() / IN_USE


def in_use_by_other(now: float | None = None) -> str | None:
    """The other computer that has the library open (its heartbeat is recent), or None."""
    try:
        info = json.loads(_in_use_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if info.get("computer") == computer_name():
        return None  # ours (left over from a crash, or this computer's other start)
    if (now or time.time()) - float(info.get("last_seen", 0)) > IN_USE_STALE:
        return None
    return info.get("computer") or "another computer"


_heartbeat_stop = threading.Event()


def claim() -> None:
    """This computer has the library open now; a heartbeat says so every minute until release()."""
    since = time.time()

    def write() -> None:
        try:
            prepare_data_dir(get_data_dir())
            write_json(_in_use_path(), {"computer": computer_name(), "pid": os.getpid(), "since": since,
                                        "last_seen": time.time()})
        except OSError as e:
            log.warning("Could not write %s: %s", IN_USE, e)

    write()
    _heartbeat_stop.clear()

    def beat() -> None:
        while not _heartbeat_stop.wait(HEARTBEAT):
            write()
    threading.Thread(target=beat, name="in-use", daemon=True).start()


def release() -> None:
    _heartbeat_stop.set()
    try:
        info = json.loads(_in_use_path().read_text(encoding="utf-8"))
        if info.get("computer") == computer_name():
            _in_use_path().unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


# ---- opening another library, moving the library ----

def set_library_root(root: Path) -> None:
    """This computer's pointer to its library (the other computer settings stay). Takes effect at the next start."""
    try:
        computer = json.loads(local_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        computer = {}
    computer = {k: v for k, v in computer.items() if k in COMPUTER_FIELDS}
    computer["library_root"] = str(root)
    write_json(local_settings_path(), computer)


def is_library(folder: Path) -> bool:
    return (data_dir_of(folder) / DB).exists()


def check_new_place(old: Path, new: Path) -> str:
    """Why `new` can't take the library from `old` ('' if it can)."""
    if not new.is_absolute():
        return "Give the full path of the folder (e.g. D:\\Music\\LibSync)."
    old_r, new_r = old.resolve(), new.resolve()
    if new_r == old_r:
        return "That is the library folder already."
    if new_r.is_relative_to(old_r) or old_r.is_relative_to(new_r):
        return "The new folder can't be inside the library folder, or the other way round."
    if new.exists() and (not new.is_dir() or any(new.iterdir())):
        return "Choose an empty folder (or one that doesn't exist yet)."
    return ""


def _pending_path() -> Path:
    return local_dir() / "library-move.json"


# Files that belong to the folder, not to the library (Explorer's folder icon and name, thumbnails): not moved.
FOLDER_FILES = {"desktop.ini", "thumbs.db"}


def copy_library(old: Path, new: Path, live_db: Path, progress: Callable[[int, int, str], None],
                 job: int | None = None) -> int:
    """Copy everything in the library folder `old` to `new` (the database last, through the backup API), check
    every file, and remember to remove the old copy at the next start (finish_move). If anything goes wrong or
    the job is stopped, what was copied is removed again. Returns the number of files."""
    files = [p for p in old.rglob("*") if p.is_file() and LIBRARY_DATA not in p.relative_to(old).parts
             and p.name.lower() not in FOLDER_FILES]
    data_files = [p for p in data_dir_of(old).rglob("*") if p.is_file()
                  and p.name not in (DB, DB + "-wal", DB + "-shm", IN_USE)]
    need = sum(p.stat().st_size for p in files + data_files) + live_db.stat().st_size
    created = not new.exists()
    new.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(new).free < need * 1.05:
        if created:
            new.rmdir()
        raise MoveError(f"Not enough space in {new}: {need / 1e9:.1f} GB needed.")
    copied: list[Path] = []
    try:
        total = len(files) + len(data_files) + 1
        for i, src in enumerate(files + data_files):
            rel = src.relative_to(old)
            progress(i, total, rel.as_posix())
            dst = new / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied.append(dst)
            if dst.stat().st_size != src.stat().st_size:
                raise MoveError(f"{rel} was not copied completely")
        progress(total - 1, total, "the database")
        prepare_data_dir(data_dir_of(new))
        copy_db(live_db, data_dir_of(new) / DB)
        copied.append(data_dir_of(new) / DB)
    except BaseException:
        for path in copied:
            path.unlink(missing_ok=True)
        _remove_empty_dirs(new, keep_root=not created)
        raise
    write_json(_pending_path(), {"old": str(old), "new": str(new), "job": job,
                                 "files": [p.relative_to(old).as_posix() for p in files]})  # type: ignore[arg-type]
    set_library_root(new)
    return len(files)


def finish_move() -> None:
    """After a move (before the database is opened): remove the old copy. Only files that are in the new place
    with the same size are deleted, then the old .libsync and the folders left empty; the old library folder
    itself stays (it may be Windows' Music folder). Syncthing's folder marker goes first: Syncthing then stops
    syncing the old folder instead of sending the removals to your phone."""
    try:
        pending = json.loads(_pending_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    old, new = Path(pending["old"]), Path(pending["new"])
    if not is_library(new):
        log.error("The library move to %s is incomplete; the old copy in %s stays", new, old)
        _pending_path().unlink(missing_ok=True)
        return
    kept = 0
    for rel in sorted(pending["files"], key=lambda r: not r.startswith(".stfolder/")):
        src, dst = old / rel, new / rel
        if src.exists():
            if dst.exists() and dst.stat().st_size == src.stat().st_size:
                src.unlink()
            else:
                kept += 1
    shutil.rmtree(data_dir_of(old), ignore_errors=True)
    _remove_empty_dirs(old, keep_root=True)
    _pending_path().unlink(missing_ok=True)
    notice("The library moved", f"Your library now lives in {new}." + (
        f" {kept} files in {old} were not removed (they differ from the new copy)." if kept else
        f" The old folder {old} was emptied."), job=pending.get("job"))
    log.info("Library moved from %s to %s", old, new)


def _remove_empty_dirs(root: Path, keep_root: bool) -> None:
    if not root.exists():
        return
    for d in sorted((p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            d.rmdir()  # only if empty
        except OSError:
            pass
    if not keep_root:
        try:
            root.rmdir()
        except OSError:
            pass


AUDIO = {".mp3", ".m4a", ".opus", ".ogg", ".flac", ".wav", ".aac", ".webm"}


def music_files(folder: Path, limit: int = 5000) -> int:
    """How many music files the folder has (counted up to `limit`): a folder with music but no library.db may be a
    library still on its way from another computer."""
    n = 0
    for _root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        n += sum(1 for f in files if Path(f).suffix.lower() in AUDIO)
        if n >= limit:
            break
    return n


def new_library_question(folder: Path) -> dict:
    """What the "Create a new, empty library?" question says about the folder."""
    return {"folder": str(folder), "exists": folder.is_dir(), "has_data_dir": data_dir_of(folder).is_dir(),
            "music": music_files(folder) if folder.is_dir() else 0}


def welcome_choice(folder: Path) -> str:
    """For the welcome page / Open another library: 'existing' (it has .libsync), 'new' or a problem."""
    if not folder.is_absolute():
        return "Give the full path of the folder (e.g. D:\\Music\\LibSync)."
    if folder.exists() and not folder.is_dir():
        return "That is a file, not a folder."
    return "existing" if is_library(folder) else "new"

