"""App configuration, stored as JSON in the data directory."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

AUDIO_FORMATS = ("mp3", "m4a", "opus")


def get_data_dir() -> Path:
    """Where the database, covers and config live (override with MUSIC_ORGANIZER_DATA)."""
    return Path(os.environ.get("MUSIC_ORGANIZER_DATA", PROJECT_ROOT / "data"))


@dataclass
class Config:
    # Where the one-copy-per-song library lives. Sync this folder to the phone.
    library_root: str = str(Path.home() / "Music" / "Music Organizer Library")
    # mp3 = V0 transcode (max compatibility); m4a/opus = keep YouTube's original audio.
    audio_format: str = "mp3"
    # Folder parts separated by "/". Fields: {category} {group} {artist} {series} {variant} {year}
    folder_template: str = "{category}/{group}"
    filename_template: str = "{artist} - {title}{variant_suffix}"
    # Where .m3u8 files go, relative to library_root ("" = library root, most compatible).
    playlist_dir: str = ""
    # Optional: folder (OUTSIDE the library, same drive) filled with hardlinked playlist folders
    # for players that only understand folders. Empty = disabled.
    folder_view_root: str = ""
    categories: list[str] = field(default_factory=lambda: ["Anime", "Game", "Music"])
    # Name-cleanup rules you can extend (Settings page):
    noise_words: list[str] = field(default_factory=list)  # removed from YouTube titles
    title_replacements: list[str] = field(default_factory=list)  # lines like "AoT => Attack on Titan"
    music_db_lookup: bool = True  # check songs against Deezer / MusicBrainz (+ use their covers)
    anime_lookup: bool = True  # look up anime OP/ED song + artist in online anime databases
    anime_name_language: str = "english"  # "english" (Attack on Titan) or "romaji" (Shingeki no Kyojin)
    # Netscape-format cookies.txt exported from your browser (used for playlists + downloads).
    cookies_file: str = ""
    # Alternative: "firefox" or "chrome" to read cookies straight from the browser.
    cookies_from_browser: str = ""
    # Folder containing ffmpeg.exe if it is not on PATH.
    ffmpeg_location: str = ""

    @property
    def library_path(self) -> Path:
        return Path(self.library_root)

    @property
    def folder_view_path(self) -> Path | None:
        return Path(self.folder_view_root) if self.folder_view_root.strip() else None

    def validate(self) -> list[str]:
        errors = []
        if self.audio_format not in AUDIO_FORMATS:
            errors.append(f"audio_format must be one of {AUDIO_FORMATS}")
        if not self.library_root.strip():
            errors.append("library_root is required")
        if self.cookies_file.strip() and not Path(self.cookies_file.strip()).is_file():
            errors.append(f"cookies_file not found: {self.cookies_file}")
        fv = self.folder_view_path
        if fv is not None:
            lib = self.library_path.resolve()
            fvr = fv.resolve()
            if fvr == lib or lib in fvr.parents:
                errors.append("folder_view_root must be outside the library (otherwise players see duplicates)")
            if fvr.drive.lower() != lib.drive.lower():
                errors.append("folder_view_root must be on the same drive as the library (hardlinks)")
        return errors


def config_path() -> Path:
    return get_data_dir() / "config.json"


def load_config() -> Config:
    path = config_path()
    if not path.exists():
        return Config()
    raw = json.loads(path.read_text(encoding="utf-8"))
    known = {f.name for f in fields(Config)}
    return Config(**{k: v for k, v in raw.items() if k in known})


def save_config(cfg: Config) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(cfg), indent=2, ensure_ascii=False), encoding="utf-8")
