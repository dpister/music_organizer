r"""Shortcuts and removal (setup.bat, uninstall.bat, Settings → This computer).

    python -m music_organizer.install              create or repair the shortcuts (setup.bat)
    python -m music_organizer.install --remove     remove the shortcuts LibSync made
    python -m music_organizer.install --uninstall  remove LibSync from this computer (uninstall.bat)

Shortcuts: LibSync.lnk on the desktop and in the Start menu (Win key → "LibSync"), or in any folder you pick
(Settings → This computer: Make a shortcut here; remove the desktop one to "move" it), pointing at this repo's
`.venv\Scripts\pythonw.exe -m music_organizer`. They are made by Windows' own WScript.Shell (through PowerShell,
no extra package). An existing LibSync.lnk in those places is pointed here, never duplicated, so running setup.bat
again after moving the repo repairs them (every listed one, wherever it is). The shortcuts made are listed in %LOCALAPPDATA%\LibSync\shortcuts.json
and only those are ever removed. Uninstalling never touches the library or its .libsync folder."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

from music_organizer import procs
from music_organizer.config import PROJECT_ROOT, load_config, local_dir, local_settings_path, write_json

NAME = "LibSync.lnk"
ICON = PROJECT_ROOT / "music_organizer" / "static" / "libsync.ico"

# The folders are asked from Windows: the desktop is often not ~\Desktop (OneDrive moves it).
_FOLDERS = "[Environment]::GetFolderPath('Desktop'); [Environment]::GetFolderPath('Programs')"
# The paths come in through environment variables: no quoting of paths with spaces or quotes in a command line.
_MAKE = """$ws = New-Object -ComObject WScript.Shell
foreach ($p in ($env:LIBSYNC_LINKS -split '\\|')) {
  $s = $ws.CreateShortcut($p)
  $s.TargetPath = $env:LIBSYNC_TARGET
  $s.Arguments = '-m music_organizer'
  $s.WorkingDirectory = $env:LIBSYNC_REPO
  $s.IconLocation = $env:LIBSYNC_ICON + ',0'
  $s.Description = $env:LIBSYNC_DESC
  $s.Save()
}"""


class InstallError(RuntimeError):
    pass


def _powershell(script: str, env: dict[str, str] | None = None) -> str:
    r = procs.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                  capture_output=True, text=True, env={**os.environ, **(env or {})}, timeout=60)
    if r.returncode != 0:
        raise InstallError((r.stderr or r.stdout or "PowerShell failed").strip().splitlines()[-1])
    return r.stdout


def folders() -> list[Path]:
    """Where the shortcuts go: the desktop and the Start menu's Programs folder."""
    return [Path(line.strip()) for line in _powershell(_FOLDERS).splitlines() if line.strip()]


def target() -> Path:
    """pythonw.exe of this repo's venv: LibSync without a console window."""
    return PROJECT_ROOT / ".venv" / "Scripts" / "pythonw.exe"


def _make_links(paths: list[Path]) -> None:
    _powershell(_MAKE, {"LIBSYNC_LINKS": "|".join(str(p) for p in paths), "LIBSYNC_TARGET": str(target()),
                        "LIBSYNC_REPO": str(PROJECT_ROOT), "LIBSYNC_ICON": str(ICON),
                        "LIBSYNC_DESC": f"LibSync ({PROJECT_ROOT})"})


def _list_path() -> Path:
    return local_dir() / "shortcuts.json"


def made() -> list[Path]:
    """The shortcuts LibSync made that still exist."""
    try:
        listed = json.loads(_list_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [Path(p) for p in listed if Path(p).exists()]


def create_shortcuts(folder: Path | None = None) -> list[Path]:
    """Create or repair LibSync.lnk on the desktop and in the Start menu, plus every other one LibSync made
    (repaired: pointed at this repo). With a folder: only LibSync.lnk in that folder. Returns the ones made."""
    if not target().exists():
        raise InstallError(f"{target()} is missing: run setup.bat first")
    if folder is None:
        links = [f / NAME for f in folders()]
        links += [link for link in made() if link not in links]
    else:
        if not folder.is_absolute():
            raise InstallError(f"{folder} is not a full folder path (e.g. C:\\Users\\you\\Apps)")
        if not folder.is_dir():
            raise InstallError(f"{folder} is not a folder")
        links = [folder / NAME]
    for link in links:
        link.parent.mkdir(parents=True, exist_ok=True)
    _make_links(links)
    write_json(_list_path(), sorted({str(p) for p in made() + links}))  # type: ignore[arg-type]
    return links


def remove_shortcuts(only: Path | None = None) -> list[Path]:
    """Remove the shortcuts LibSync made (only those listed in shortcuts.json), or just `only` of them.
    Returns the ones removed."""
    listed = made()
    chosen = [link for link in listed if only is None or link == only]
    gone = []
    for link in chosen:
        if link.suffix.lower() == ".lnk":
            link.unlink(missing_ok=True)
            gone.append(link)
    rest = [link for link in listed if link not in gone]
    if rest:
        write_json(_list_path(), sorted(str(p) for p in rest))  # type: ignore[arg-type]
    else:
        _list_path().unlink(missing_ok=True)
    return gone


def unregister_app() -> None:
    """Remove the app id key that gives notifications LibSync's name and icon (desktop.register_app)."""
    if sys.platform != "win32":
        return
    import winreg  # noqa: PLC0415

    from music_organizer.desktop import APP_ID_KEY  # noqa: PLC0415
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, APP_ID_KEY)
    except FileNotFoundError:
        pass


def quit_running(wait: float = 60) -> bool:
    """Quit a running LibSync (as ⏻ Quit does) and wait until it is gone. False if it is still running."""
    from music_organizer.launcher import health, post_quit  # noqa: PLC0415
    if health() is None:
        return True
    print("LibSync is running: closing it first…")
    try:
        post_quit()
    except OSError:
        pass
    end = time.monotonic() + wait
    while time.monotonic() < end:
        if health() is None:
            time.sleep(2)  # the launcher (window, tray icon) ends right after the server
            return True
        time.sleep(0.5)
    return False


def _remove_tree(folder: Path, tries: int = 10) -> None:
    """WebView2 may hold its files for a moment after LibSync closed: try again for a few seconds."""
    for i in range(tries):
        if not folder.exists():
            return
        try:
            shutil.rmtree(folder)
            return
        except OSError:
            if i == tries - 1:
                raise
            time.sleep(1)


def uninstall() -> str:
    """Remove LibSync from this computer: the shortcuts it made, the notification registry key and this
    computer's folder (%LOCALAPPDATA%\\LibSync: settings, logs, window storage, unfinished downloads).
    The library and its .libsync folder stay. Returns what to tell the user."""
    if not quit_running():
        raise InstallError("LibSync didn't close. Close it (⏻ Quit) and run uninstall.bat again.")
    library = load_config().library_root if local_settings_path().exists() else ""
    links = remove_shortcuts()
    unregister_app()
    _remove_tree(local_dir())
    lines = [f"Removed {len(links)} shortcut(s) and {local_dir()}."]
    if library:
        lines.append(f"Your library and its data stay in {library}. Delete that folder yourself if you want them gone.")
    lines.append(f"Nothing of LibSync is left outside {PROJECT_ROOT}: you can delete that folder now.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        if "--uninstall" in args:
            print(uninstall())
        elif "--remove" in args:
            links = remove_shortcuts()
            print("Removed: " + (", ".join(map(str, links)) or "no shortcuts"))
        else:
            for link in create_shortcuts():
                print(f"Shortcut: {link}")
    except (InstallError, OSError) as e:
        print(f"Failed: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
