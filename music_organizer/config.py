r"""Settings and where things live.

- **This computer** (`%LOCALAPPDATA%\LibSync\settings.json`, `local_dir()`): where the library is, programs
  (ffmpeg, fpcalc), cookies, "Open LibSync in"... Plus logs, API usage, temporary downloads, the window's size.
- **The library** (`<library>\.libsync\`, `get_data_dir()`): the database, covers and the library's settings
  (file names, audio format, name detection, keys...). It goes wherever the library goes: another computer that
  opens the folder has everything.
`Config` is one object for the code; each field says where it is saved (`COMPUTER_FIELDS`).
"""
from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from music_organizer import safe_files

log = logging.getLogger("libsync")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

AUDIO_FORMATS = ("mp3", "opus")
OPEN_IN = ("window", "tab")
LIBRARY_DATA = ".libsync"  # the library's own folder inside the library folder
DEFAULT_LIBRARY = Path.home() / "Music" / "LibSync Library"

# The web server (music_organizer/server.py), started by the launcher (music_organizer/launcher.py).
HOST, PORT = "127.0.0.1", 8765
APP_URL = f"http://{HOST}:{PORT}"
LAUNCHER_ENV = "LIBSYNC_LAUNCHER"  # set by the launcher for its server: Restart is possible
EXIT_RESTART = 75  # the server's exit code for "start me again" (not 3: Windows ends a process with 3 on Ctrl+Break)

# Saved on this computer (all other fields are saved in the library).
COMPUTER_FIELDS = frozenset({"library_root", "fpcalc_location", "cookies_file", "cookies_from_browser",
                             "ffmpeg_location", "open_in", "setup_not_needed", "country"})
# The keys of services, saved in the library: a new library can take them over (start_library).
KEY_FIELDS = ("acoustid_api_key", "google_client_id", "google_client_secret")
# Were this computer's settings until 2027-01: move_keys puts them into the library.
MOVED_FIELDS = ("google_client_id", "google_client_secret")


def local_dir() -> Path:
    """This computer's own files: settings, logs, API usage, temporary downloads (override with LIBSYNC_LOCAL).
    With MUSIC_ORGANIZER_DATA (a database copy for a trial run) they are in its `local` folder, so a trial never
    reads this computer's real library folder."""
    if os.environ.get("LIBSYNC_LOCAL"):
        return Path(os.environ["LIBSYNC_LOCAL"])
    if os.environ.get("MUSIC_ORGANIZER_DATA"):
        return Path(os.environ["MUSIC_ORGANIZER_DATA"]) / "local"
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "LibSync"


def windows_country() -> str:
    """This computer's country as Windows has it (Settings → Time & language → Region), ISO 3166 two letters, e.g.
    "DE"; "" if it can't be read."""
    if sys.platform != "win32":
        return ""
    import ctypes  # noqa: PLC0415
    try:
        buf = ctypes.create_unicode_buffer(16)
        if ctypes.windll.kernel32.GetUserDefaultGeoName(buf, len(buf)) > 0 and len(buf.value) == 2 and buf.value.isalpha():
            return buf.value.upper()
    except (AttributeError, OSError):  # Windows before 10 (1709): the older two calls
        pass
    try:
        k = ctypes.windll.kernel32
        geo = k.GetUserGeoID(16)  # GEOCLASS_NATION
        buf = ctypes.create_unicode_buffer(16)
        if k.GetGeoInfoW(geo, 4, buf, len(buf), 0) > 0 and len(buf.value) == 2:  # GEO_ISO2
            return buf.value.upper()
    except (AttributeError, OSError):
        pass
    return ""


def local_settings_path() -> Path:
    return local_dir() / "settings.json"


def is_set_up() -> bool:
    """Has this computer been told where its library is? (No: the welcome page asks.)"""
    return _load(local_settings_path()) is not None or bool(os.environ.get("MUSIC_ORGANIZER_DATA"))


def _spare(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def _load(path: Path) -> dict | None:
    """A settings file; damaged: its spare copy (write_settings). None: there is none, or neither can be read."""
    if not path.exists():
        return None
    for p in (path, _spare(path)):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            continue
        except ValueError:
            pass
        log.warning("%s is damaged", p)
    return None


def _read(path: Path) -> dict:
    return _load(path) or {}


def library_root() -> Path:
    return Path(_read(local_settings_path()).get("library_root") or DEFAULT_LIBRARY)


def data_dir_of(library: Path) -> Path:
    return library / LIBRARY_DATA


def get_data_dir() -> Path:
    r"""The library's own folder (<library>\.libsync): database, covers, the library's settings.
    MUSIC_ORGANIZER_DATA overrides it (tests of old databases)."""
    if os.environ.get("MUSIC_ORGANIZER_DATA"):
        return Path(os.environ["MUSIC_ORGANIZER_DATA"])
    return data_dir_of(library_root())


def prepare_data_dir(path: Path) -> None:
    r"""Create <library>\.libsync: hidden, with .nomedia (Android media scanners skip it)."""
    new = not path.exists()
    path.mkdir(parents=True, exist_ok=True)
    (path / ".nomedia").touch(exist_ok=True)
    if new and sys.platform == "win32" and path.name == LIBRARY_DATA:
        import ctypes  # noqa: PLC0415
        ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x2)  # FILE_ATTRIBUTE_HIDDEN


@dataclass
class Config:
    # Where the one-copy-per-song library lives. Sync this folder to the phone.
    library_root: str = field(default_factory=lambda: str(DEFAULT_LIBRARY))
    # The type of the files LibSync makes: mp3 = V0 (plays everywhere), opus = YouTube's sound as it is.
    audio_format: str = "mp3"
    # All songs equally loud (services/normalize.py). On in a library LibSync starts (start_library), off in an older one.
    normalize: bool = False
    # Folder levels separated by "/" ({category} {group} {artist} {series} {variant} {year}). Empty = every file
    # directly in the library folder. Not on the Settings page: edit <library>/.libsync/settings.json.
    folder_template: str = "{category}/{group}"
    # Default file name. Remixes: "{main_artist}" leaves the remixer out (the title says "(Zedd Remix)").
    filename_template: str = "{main_artist} - {title}{variant_suffix}"
    # Per-category file names (empty = use the default above), e.g. Game: "{series|artist} - {title}",
    # Anime: "{main_artist} - {title} ({series} {theme})". Empty brackets/dashes are tidied away.
    filename_templates: dict[str, str] = field(default_factory=lambda: {"Game": "{series|main_artist} - {title}{variant_suffix}"})
    # Where .m3u files go, relative to library_root ("" = library root, most compatible).
    playlist_dir: str = ""
    # The categories the app knows (the parser and the databases give these three). Not on the Settings page.
    categories: list[str] = field(default_factory=lambda: ["Anime", "Game", "Music"])
    # Words removed from YouTube titles, on top of the built-in ones. Not on the Settings page (docs/plans/matching-rework.md, 4b).
    noise_words: list[str] = field(default_factory=list)
    # The three switches below are not on the Settings page (always on there); tests turn them off.
    music_db_lookup: bool = True  # check songs against Deezer / MusicBrainz (+ use their covers)
    use_descriptions: bool = True  # read "Song: / Artist:" hints from video descriptions
    # Audio fingerprinting: free key from https://acoustid.org/new-application + fpcalc (Chromaprint)
    acoustid_api_key: str = ""
    fpcalc_location: str = ""  # folder or file; empty = on PATH
    # What you said you don't need (services/setup.py: "sound", "cookies", "youtube"; "download": its Deno): the Library page stops asking.
    setup_not_needed: list[str] = field(default_factory=list)
    anime_lookup: bool = True  # look up anime OP/ED song + artist in online anime databases
    # "common" ("Same language as the video title": the name the song videos use, English when tied),
    # "romaji" (Shingeki no Kyojin), "english" (Attack on Titan) or "native" (進撃の巨人)
    anime_name_language: str = "common"
    # Netscape-format cookies.txt exported from your browser (used for playlists + downloads).
    cookies_file: str = ""
    # Alternative: "firefox" or "chrome" to read cookies straight from the browser.
    cookies_from_browser: str = ""
    # Your own Google app (OAuth client, "Desktop app"), to change your YouTube playlists (sources/youtube_account.py).
    # The sign-in itself is in local_dir()/youtube-account.json.
    google_client_id: str = ""
    google_client_secret: str = ""
    # Folder containing ffmpeg.exe if it is not on PATH.
    ffmpeg_location: str = ""
    # "window" (its own app window; needs Microsoft's WebView2, part of Windows) or "tab" (a tab in your browser).
    open_in: str = "window"
    # Where you are, ISO 3166 two letters ("DE", countries.py): which videos are blocked here (the YouTube account's video check).
    # Empty = this computer's country (windows_country()).
    country: str = ""

    def region(self) -> str:
        """The country videos are judged for: the setting, else this computer's ("" if neither is known)."""
        return (self.country.strip() or windows_country()).upper()

    @property
    def library_path(self) -> Path:
        return Path(self.library_root)

    def validate(self) -> list[str]:
        errors = []
        if self.audio_format not in AUDIO_FORMATS:
            errors.append(f"audio_format must be one of {AUDIO_FORMATS}")
        if not self.library_root.strip():
            errors.append("library_root is required")
        if self.open_in not in OPEN_IN:
            errors.append(f"open_in must be one of {OPEN_IN}")
        from music_organizer.countries import COUNTRIES  # noqa: PLC0415
        if self.country.strip() and self.country.strip().upper() not in COUNTRIES:
            errors.append(f"no such country: {self.country} (pick one from the list, or leave it empty for this computer's)")
        if self.cookies_file.strip() and not Path(self.cookies_file.strip()).is_file():
            errors.append(f"cookies_file not found: {self.cookies_file}")
        return errors


def library_settings_path() -> Path:
    return get_data_dir() / "settings.json"


def load_config() -> Config:
    local = _read(local_settings_path())
    library = _read(library_settings_path())
    known = {f.name for f in fields(Config)}
    raw = {**{k: v for k, v in library.items() if k not in COMPUTER_FIELDS},
           **{k: v for k, v in local.items() if k in COMPUTER_FIELDS}}
    if local.get("fpcalc_banner_hidden") and "setup_not_needed" not in local:  # (its name until 2027-01)
        raw["setup_not_needed"] = ["sound"]
    if raw.get("audio_format") == "m4a":  # (there was a third type)
        raw["audio_format"] = "opus"
    return Config(**{k: v for k, v in raw.items() if k in known})


def split(cfg: Config) -> tuple[dict, dict]:
    """(this computer's settings, the library's settings)."""
    data = asdict(cfg)
    return ({k: v for k, v in data.items() if k in COMPUTER_FIELDS},
            {k: v for k, v in data.items() if k not in COMPUTER_FIELDS})


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_files.write(path, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"), in_place=False)


def write_settings(path: Path, data: dict) -> None:
    """A settings.json and its spare copy, read when the file is damaged."""
    write_json(path, data)
    write_json(_spare(path), data)


def start_library(folder: Path, keys: dict[str, str] | None = None) -> None:
    """The settings of a new library that differ from those of one without the setting. keys: KEY_FIELDS of the
    library that is open now."""
    path = data_dir_of(folder) / "settings.json"
    if not path.exists():
        prepare_data_dir(path.parent)
        write_settings(path, {"normalize": True, **(keys or {})})


def keys_of(cfg: Config) -> dict[str, str]:
    """The keys that are filled in."""
    return {k: getattr(cfg, k) for k in KEY_FIELDS if getattr(cfg, k).strip()}


def move_keys() -> None:
    """Before the database is opened: MOVED_FIELDS still in this computer's settings go into the library (which keeps
    its own, if it has a Google client already). They leave this computer only once the library has them."""
    local = _read(local_settings_path())
    if not any(k in local for k in MOVED_FIELDS):
        return
    held = {k: local[k] for k in MOVED_FIELDS if local.get(k)}
    path = library_settings_path()
    if held:
        library = _load(path)
        if not get_data_dir().is_dir() or (library is None and path.exists()):
            return  # the library isn't there, or can't be read: at the next start
        library = library or {}
        if not any(library.get(k) for k in MOVED_FIELDS):
            write_settings(path, library | held)
    write_settings(local_settings_path(), {k: v for k, v in local.items() if k not in MOVED_FIELDS})


def save_config(cfg: Config) -> None:
    computer, library = split(cfg)
    computer |= {k: v for k, v in _read(local_settings_path()).items() if k in MOVED_FIELDS}  # until move_keys has moved them
    write_settings(local_settings_path(), computer)  # first: it says where the library is
    prepare_data_dir(get_data_dir())
    write_settings(library_settings_path(), library)
