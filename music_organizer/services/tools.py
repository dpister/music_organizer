r"""ffmpeg, fpcalc and Deno, downloaded on request (Settings → Setup, the "ffmpeg wasn't found" banner).

- From their official GitHub releases (through `metadata/http.py`, provider "github"):
  ffmpeg: yt-dlp's own builds (yt-dlp/FFmpeg-Builds, the build yt-dlp recommends), win64 or winarm64, "shared"
  (the exe files with their DLLs: about 90 MB instead of 200);
  fpcalc: Chromaprint's (acoustid/chromaprint), Windows x86_64 (also runs on ARM);
  Deno: the JavaScript runtime yt-dlp uses for YouTube's challenges when signed in with cookies (18+ videos)
  (denoland/deno), Windows x86_64.
- The zip is checked against the SHA-256 GitHub gives for the file; only the programs (and ffmpeg's DLLs) are
  taken out of it, into `%LOCALAPPDATA%\LibSync\tools\<tool>` (this computer's: `config.local_dir()`).
- Where a program is found (`ffmpeg_dir`, `fpcalc_path`): the folder set in Settings, else PATH, else the downloaded
  copy. A download needs no restart: the pages look again each time.
- Once a week LibSync asks GitHub whether there is a newer version of a downloaded copy (`look_for_updates`); it only
  says so, you download it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sys
import zipfile
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path, PurePosixPath

from music_organizer import procs
from music_organizer.config import Config, local_dir, write_json
from music_organizer.metadata import http
from music_organizer.services import jobs


log = logging.getLogger("libsync")


class ToolError(RuntimeError):
    pass


@dataclass(frozen=True)
class Tool:
    name: str
    repo: str                    # GitHub owner/name; its latest release is used
    exe: str                     # the program that must be there afterwards
    about: str                   # where it comes from, for the page
    version_arg: str = "-version"  # the argument that makes it say its version (does it start?)

    def asset_pattern(self) -> re.Pattern:
        if self.name == "ffmpeg":
            arch = "winarm64" if _arm64() else "win64"
            return re.compile(rf"ffmpeg-master-latest-{arch}-gpl-shared\.zip")
        if self.name == "deno":
            return re.compile(r"deno-x86_64-pc-windows-msvc\.zip")
        return re.compile(r"chromaprint-fpcalc-[\d.]+-windows-x86_64\.zip")

    def keep(self, member: str) -> bool:
        """Is this file in the zip one to take out? (Only by its name: nothing lands outside the tool's folder.)"""
        path = PurePosixPath(member)
        if self.name == "ffmpeg":
            return path.parent.name == "bin" and (path.suffix.lower() == ".dll"
                                                  or path.name.lower() in ("ffmpeg.exe", "ffprobe.exe"))
        return path.name.lower() == self.exe


TOOLS = {
    "ffmpeg": Tool("ffmpeg", "yt-dlp/FFmpeg-Builds", "ffmpeg.exe", "yt-dlp's ffmpeg builds on GitHub, about 90 MB"),
    "fpcalc": Tool("fpcalc", "acoustid/chromaprint", "fpcalc.exe", "Chromaprint on GitHub, about 2 MB"),
    "deno": Tool("deno", "denoland/deno", "deno.exe", "Deno on GitHub, about 45 MB", "--version"),
}
VERSION_FILE = "libsync-download.json"


def _arm64() -> bool:
    arch = os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or ""
    return arch.upper() == "ARM64"


def tools_dir() -> Path:
    return local_dir() / "tools"


def downloaded(name: str) -> Path | None:
    """The downloaded copy's program, if there is one."""
    exe = tools_dir() / name / TOOLS[name].exe
    return exe if exe.is_file() else None


def downloaded_info(name: str) -> dict:
    """What was downloaded: {"release", "file", "date"}, or {}."""
    try:
        return json.loads((tools_dir() / name / VERSION_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# ---- where the programs are ----

def ffmpeg_dir(cfg: Config) -> str | None:
    """Where yt-dlp finds ffmpeg: "" = on PATH, a folder, or None (not found)."""
    if cfg.ffmpeg_location.strip():
        loc = Path(cfg.ffmpeg_location.strip())
        if (loc / "ffmpeg.exe").exists() or (loc / "ffmpeg").exists() or loc.is_file():
            return str(loc)
        return None
    if shutil.which("ffmpeg"):
        return ""
    exe = downloaded("ffmpeg")
    return str(exe.parent) if exe else None


def ffmpeg_from_download(cfg: Config) -> bool:
    """Is the ffmpeg in use the downloaded copy? (Then the page offers an update.)"""
    return bool(ffmpeg_dir(cfg)) and ffmpeg_dir(cfg) == str(tools_dir() / "ffmpeg")


def fpcalc_path(configured: str = "") -> str | None:
    if configured.strip():
        p = Path(configured.strip())
        for candidate in (p, p / "fpcalc.exe", p / "fpcalc"):
            if candidate.is_file():
                return str(candidate)
        return None
    found = shutil.which("fpcalc") or downloaded("fpcalc")
    return str(found) if found else None


def deno_path() -> str | None:
    """Deno for yt-dlp: on PATH, else the downloaded copy."""
    found = shutil.which("deno") or downloaded("deno")
    return str(found) if found else None


def status(cfg: Config) -> dict:
    """For the pages: per tool, found or not, and whether the one in use is the downloaded copy."""
    fpcalc = fpcalc_path(cfg.fpcalc_location)
    known = _known()
    return {
        "ffmpeg": {"found": ffmpeg_dir(cfg) is not None, "downloaded": ffmpeg_from_download(cfg),
                   "info": downloaded_info("ffmpeg"), "newer": update_of("ffmpeg", known), "about": TOOLS["ffmpeg"].about},
        "fpcalc": {"found": fpcalc is not None, "path": fpcalc,
                   "downloaded": fpcalc is not None and fpcalc == str(downloaded("fpcalc") or ""),
                   "info": downloaded_info("fpcalc"), "newer": update_of("fpcalc", known), "about": TOOLS["fpcalc"].about},
        "deno": {"found": deno_path() is not None, "path": deno_path(),
                 "downloaded": deno_path() is not None and deno_path() == str(downloaded("deno") or ""),
                 "info": downloaded_info("deno"), "newer": update_of("deno", known), "about": TOOLS["deno"].about},
    }


# ---- is there a newer version? ----

LOOK_EVERY = timedelta(days=7)
FFMPEG_AGE = timedelta(days=90)  # its builds are made every day: a newer one is worth a download after that time


def _known_path() -> Path:
    return tools_dir() / "latest.json"


def _known() -> dict:
    """{"looked": the day of the last complete look, "latest": {tool: {"release", "date"}}}"""
    try:
        data = json.loads(_known_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat((text or "")[:10])
    except ValueError:
        return None


def update_of(name: str, known: dict | None = None) -> str:
    """The newer version of a downloaded copy, as far as the last look knows ("": none)."""
    known = _known() if known is None else known
    latest = (known.get("latest") or {}).get(name) or {}
    mine = downloaded_info(name) if downloaded(name) else {}
    if not latest.get("release") or not mine.get("release"):
        return ""
    if name == "ffmpeg":
        new, have = _day(latest.get("date")), _day(mine.get("date"))
        return latest["release"] if new and have and new - have >= FFMPEG_AGE else ""
    have = _day(mine.get("date"))
    if latest["release"] == mine["release"] or (have and have > (_day(known.get("looked")) or date.max)):
        return ""  # (downloaded after the look: it was the latest then)
    return latest["release"]


def updates_due() -> bool:
    """A week after the last look, if LibSync downloaded anything."""
    looked = _day(_known().get("looked"))
    return any(downloaded(n) for n in TOOLS) and (looked is None or not timedelta(0) <= date.today() - looked < LOOK_EVERY)


def look_for_updates() -> None:
    """Ask GitHub for the latest version of each downloaded copy. One that doesn't answer is asked again at the next look
    (app.watch_updates, an hour later)."""
    known = _known()
    latest, all_answered = dict(known.get("latest") or {}), True
    for name in TOOLS:
        if not downloaded(name):
            latest.pop(name, None)
            continue
        try:
            release, asset = latest_asset(TOOLS[name])
            latest[name] = {"release": release, "date": (asset.get("updated_at") or "")[:10]}
        except (ToolError, http.ProviderDown, OSError, ValueError) as e:  # offline, no file for this computer
            log.info("No answer about a newer %s: %s", name, e)
            all_answered = False
    write_json(_known_path(), {"looked": date.today().isoformat() if all_answered else known.get("looked", ""), "latest": latest})


# ---- the download ----

def latest_asset(tool: Tool) -> tuple[str, dict]:
    """(release name, the release file for this computer) from GitHub's latest release."""
    release = http.get_json(f"https://api.github.com/repos/{tool.repo}/releases/latest", "github")
    pattern = tool.asset_pattern()
    for asset in release.get("assets") or []:
        if pattern.fullmatch(asset.get("name", "")):
            return release.get("name") or release.get("tag_name") or "", asset
    raise ToolError(f"The latest release of {tool.repo} has no file for this computer ({pattern.pattern}).")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def unpack(tool: Tool, archive: Path, target: Path) -> list[str]:
    """Take the tool's files out of the zip into `target` (flat, by name). Returns their names."""
    names = []
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            if info.is_dir() or not tool.keep(info.filename):
                continue
            name = PurePosixPath(info.filename).name
            with z.open(info) as src, open(target / name, "wb") as dst:
                shutil.copyfileobj(src, dst)
            names.append(name)
    if tool.exe not in (n.lower() for n in names):
        raise ToolError(f"{tool.exe} is not in {archive.name}.")
    return names


def runs(exe: Path, version_arg: str = "-version") -> bool:
    """Does the program start? (It is asked for its version.)"""
    try:
        return procs.run([str(exe), version_arg], capture_output=True, timeout=30).returncode == 0
    except OSError:
        return False


def _rename(src: Path, dst: Path, tries: int = 20) -> None:
    """Rename a folder; Windows refuses for a moment while a virus scanner reads a new program in it."""
    for attempt in range(tries):
        try:
            src.rename(dst)
            return
        except PermissionError:
            if attempt == tries - 1:
                raise
            jobs.sleep(0.5)


def job_download_tool(ctx: jobs.JobContext, name: str) -> str:
    """Download the latest release of `name` and put it in tools/<name> (an older copy is replaced only once the
    new one works)."""
    if sys.platform != "win32":
        raise ToolError("Downloads of ffmpeg, fpcalc and Deno are for Windows; install them with your package manager.")
    tool = TOOLS[name]
    ctx.progress(0, 0, "Looking up the latest release")
    release, asset = latest_asset(tool)
    digest = (asset.get("digest") or "").removeprefix("sha256:").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ToolError(f"GitHub gives no SHA-256 for {asset['name']}: not downloaded (it can't be checked).")
    size_mb = max(1, round(asset.get("size", 0) / 1e6))
    base = tools_dir()
    base.mkdir(parents=True, exist_ok=True)
    part, new, old = base / f"{name}.zip.part", base / f"{name}.new", base / f"{name}.old"
    shown = [-1]

    def progress(done: int, total: int) -> None:
        mb = done // 1_000_000
        if mb != shown[0]:  # once per MB: each one is a database write
            shown[0] = mb
            ctx.progress(mb, size_mb, f"Downloading {asset['name']}")

    try:
        http.download(asset["browser_download_url"], "github", part, progress)
        ctx.progress(size_mb, size_mb, "Checking the file")
        if sha256(part) != digest:
            raise ToolError(f"{asset['name']} is not the file GitHub lists (SHA-256 differs): not used.")
        shutil.rmtree(new, ignore_errors=True)
        new.mkdir()
        unpack(tool, part, new)
        if not runs(new / tool.exe, tool.version_arg):
            raise ToolError(f"The downloaded {tool.exe} does not start.")
        (new / VERSION_FILE).write_text(json.dumps({"release": release, "file": asset["name"],
                                                    "date": date.today().isoformat()}), encoding="utf-8")
        final = base / name
        shutil.rmtree(old, ignore_errors=True)
        if final.exists():
            _rename(final, old)  # a program in use can't be deleted, but its folder can be renamed
        _rename(new, final)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        part.unlink(missing_ok=True)
        shutil.rmtree(new, ignore_errors=True)
    return f"{tool.exe} ({release}) downloaded to {base / name}."
