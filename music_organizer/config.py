"""App configuration, stored as JSON in the data directory."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

AUDIO_FORMATS = ("mp3", "m4a", "opus")
OPEN_IN = ("window", "tab")

# The web server (music_organizer/server.py), started by the launcher (music_organizer/__main__.py).
HOST, PORT = "127.0.0.1", 8765
APP_URL = f"http://{HOST}:{PORT}"
LAUNCHER_ENV = "LIBSYNC_LAUNCHER"  # set by the launcher for its server: Restart is possible
EXIT_RESTART = 75  # the server's exit code for "start me again" (not 3: Windows ends a process with 3 on Ctrl+Break)


def get_data_dir() -> Path:
    """Where the database, covers and config live (override with MUSIC_ORGANIZER_DATA)."""
    return Path(os.environ.get("MUSIC_ORGANIZER_DATA", PROJECT_ROOT / "data"))


def local_dir() -> Path:
    """This computer's own files: logs, the date of the last yt-dlp update (override with LIBSYNC_LOCAL)."""
    if os.environ.get("LIBSYNC_LOCAL"):
        return Path(os.environ["LIBSYNC_LOCAL"])
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "LibSync"


@dataclass
class Config:
    # Where the one-copy-per-song library lives. Sync this folder to the phone.
    library_root: str = str(Path.home() / "Music" / "LibSync Library")
    # mp3 = V0 transcode (max compatibility); m4a/opus = keep YouTube's original audio.
    audio_format: str = "mp3"
    # Folder levels separated by "/" ({category} {group} {artist} {series} {variant} {year}). Empty = every file
    # directly in the library folder. Not on the Settings page: edit data/config.json to change it.
    folder_template: str = "{category}/{group}"
    # Default file name. Remixes: "{main_artist}" leaves the remixer out (the title says "(Zedd Remix)").
    filename_template: str = "{main_artist} - {title}{variant_suffix}"
    # Per-category file names (empty = use the default above), e.g. Game: "{series|artist} - {title}",
    # Anime: "{main_artist} - {title} ({series} {theme})". Empty brackets/dashes are tidied away.
    filename_templates: dict[str, str] = field(default_factory=lambda: {"Game": "{series|main_artist} - {title}{variant_suffix}"})
    # Where .m3u8 files go, relative to library_root ("" = library root, most compatible).
    playlist_dir: str = ""
    # The categories the app knows (the parser and the databases give these three). Not on the Settings page.
    categories: list[str] = field(default_factory=lambda: ["Anime", "Game", "Music"])
    # Words removed from YouTube titles, on top of the built-in ones (Settings page).
    noise_words: list[str] = field(default_factory=list)
    # The three switches below are not on the Settings page (always on there); tests turn them off.
    music_db_lookup: bool = True  # check songs against Deezer / MusicBrainz (+ use their covers)
    use_descriptions: bool = True  # read "Song: / Artist:" hints from video descriptions
    # Audio fingerprinting: free key from https://acoustid.org/new-application + fpcalc (Chromaprint)
    acoustid_api_key: str = ""
    fpcalc_location: str = ""  # folder or file; empty = on PATH
    anime_lookup: bool = True  # look up anime OP/ED song + artist in online anime databases
    # "common" ("Same as the video title": the name the song videos use, English when tied),
    # "romaji" (Shingeki no Kyojin), "english" (Attack on Titan) or "native" (進撃の巨人)
    anime_name_language: str = "common"
    name_rules_version: int = 2
    # Netscape-format cookies.txt exported from your browser (used for playlists + downloads).
    cookies_file: str = ""
    # Alternative: "firefox" or "chrome" to read cookies straight from the browser.
    cookies_from_browser: str = ""
    # Folder containing ffmpeg.exe if it is not on PATH.
    ffmpeg_location: str = ""
    # "window" (its own app window; needs Microsoft's WebView2, part of Windows) or "tab" (a tab in your browser).
    open_in: str = "window"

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
        if self.cookies_file.strip() and not Path(self.cookies_file.strip()).is_file():
            errors.append(f"cookies_file not found: {self.cookies_file}")
        return errors


def config_path() -> Path:
    return get_data_dir() / "config.json"


def load_config() -> Config:
    path = config_path()
    if not path.exists():
        return Config()
    raw = json.loads(path.read_text(encoding="utf-8"))
    known = {f.name for f in fields(Config)}
    if raw.get("name_rules_version", 1) < 2:  # anime names: "the more common name" replaced the romaji default
        if raw.get("anime_name_language", "romaji") == "romaji":
            raw["anime_name_language"] = "common"
        raw["name_rules_version"] = 2
    return Config(**{k: v for k, v in raw.items() if k in known})


def save_config(cfg: Config) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(cfg), indent=2, ensure_ascii=False), encoding="utf-8")
