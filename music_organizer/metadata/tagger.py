"""File naming from templates + writing tags into the audio files."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from mutagen import MutagenError
from mutagen.aac import AAC
from mutagen.aiff import AIFF
from mutagen.apev2 import APENoHeaderError, APEv2
from mutagen.asf import ASF
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, COMM, ID3, TALB, TCON, TDRC, TIT1, TIT2, TPE1, TXXX, ID3NoHeaderError
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.oggflac import OggFLAC
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE

from music_organizer import safe_files
from music_organizer.config import Config
from music_organizer.metadata.artists import join_artists, remixers_from_title, split_artists
from music_organizer.metadata.title_parser import VARIANT_LABELS, variant_suffix

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
MAX_COMPONENT = 100
PLAYLIST_SEP = "; "


def sanitize_component(name: str, fallback: str = "Unknown") -> str:
    """Make one path component safe on Windows and Android."""
    s = _ILLEGAL.sub("_", name)
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    if len(s) > MAX_COMPONENT:
        s = s[:MAX_COMPONENT].rstrip(". ")
    if not s:
        s = fallback
    if s.split(".")[0].upper() in _RESERVED:
        s = f"_{s}"
    return s


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:
        return ""


def template_fields(track) -> dict[str, str]:
    artist = track.artist.strip() or "Unknown Artist"
    # Remixes: "Porter Robinson - Shelter (Zedd Remix)" - the remixer is in the title, not twice in the name
    remixers = {r.lower() for r in remixers_from_title(track.title)} if track.variant == "remix" else set()
    main = join_artists([a for a in split_artists(track.artist) if a.lower() not in remixers]) or artist
    return {
        "title": track.title.strip() or "Untitled",
        "artist": artist,
        "main_artist": main,
        "theme": (getattr(track, "theme", "") or "").strip(),
        "series": track.series.strip(),
        "group": track.series.strip() or artist,
        "category": track.category.strip() or "Music",
        "variant": VARIANT_LABELS.get(track.variant, track.variant),
        "variant_suffix": variant_suffix(track.variant, track.title),
        "year": track.year.strip(),
    }


_FALLBACK = re.compile(r"\{([a-z_]+(?:\|[a-z_]+)+)\}")


def render_template(template: str, values: dict[str, str]) -> str:
    """'{series|artist} - {title} ({series} {theme})': {a|b} = first non-empty field; empty brackets, dangling
    dashes and double spaces left by empty fields are tidied away."""
    text = _FALLBACK.sub(lambda m: next((values.get(k, "") for k in m.group(1).split("|") if values.get(k)), ""),
                         template)
    text = text.format_map(_SafeDict(values))
    prev = None
    while prev != text:
        prev = text
        text = re.sub(r"\(\s*\)|\[\s*\]", "", text)
        text = re.sub(r"\(\s+|\s+\)", lambda m: m.group(0).strip(), text)
        text = re.sub(r"\s{2,}", " ", text)
        text = re.sub(r"^\s*[-–—]\s*|\s*[-–—]\s*$", "", text)
    return text.strip()


def filename_template_for(cfg: Config, category: str) -> str:
    return (cfg.filename_templates or {}).get(category, "").strip() or cfg.filename_template


def render_relative_path(track, cfg: Config, ext: str) -> PurePosixPath:
    values = template_fields(track)
    folders = [sanitize_component(render_template(part, values))
               for part in (cfg.folder_template or "").split("/") if part.strip()]
    stem = sanitize_component(render_template(filename_template_for(cfg, track.category), values),
                              fallback=f"Track {track.id}")
    return PurePosixPath(*folders, f"{stem}.{ext.lstrip('.')}")


def unique_relative_path(desired: PurePosixPath, taken: set[str], track_id: int) -> PurePosixPath:
    """Avoid two tracks rendering to the same file name."""
    if desired.as_posix().lower() not in taken:
        return desired
    return desired.with_name(f"{desired.stem} [{track_id}]{desired.suffix}")


def move_file(library: Path, old_rel: str, new_rel: str) -> None:
    if old_rel == new_rel:
        return
    src, dst = library / old_rel, library / new_rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() != dst.resolve():
        safe_files.move(src, dst)
    elif old_rel != new_rel:  # case-only rename on Windows
        tmp = dst.with_name(dst.name + ".tmp-rename")
        safe_files.move(src, tmp)
        safe_files.move(tmp, dst)
    remove_empty_dirs(src.parent, stop=library)


def remove_empty_dirs(folder: Path, stop: Path) -> None:
    stop = stop.resolve()
    folder = folder.resolve()
    while folder != stop and stop in folder.parents:
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


# The files LibSync can import. The library keeps mp3 and opus, the others are converted (services/file_types.py).
AUDIO_EXTENSIONS = (".mp3", ".opus", ".flac", ".wav", ".aiff", ".aif", ".m4a", ".aac", ".ogg", ".wma")


@dataclass
class FileTags:
    """What an audio file says about itself."""
    title: str = ""
    artist: str = ""
    album: str = ""
    genre: str = ""
    year: str = ""
    variant: str = ""      # LibSync's own tag
    source_id: str = ""    # LibSync's own tag: "youtube:<id>"
    texts: list[str] = field(default_factory=list)  # comment, web addresses: other programs put the link there
    duration: float | None = None
    info: str = ""         # LibSync's own tag: what else it knows about the song (services/file_info.py)


def read_tags(path: Path) -> FileTags:
    """Raises an exception when the file is no audio file of its type."""
    ext = path.suffix.lower()
    if ext in (".mp3", ".wav", ".aiff", ".aif", ".aac"):
        audio, tags = _with_id3(path)

        def get(key: str) -> str:
            return str(tags[key].text[0]) if key in tags and tags[key].text else ""
        texts = [str(f.text[0] if getattr(f, "text", None) else getattr(f, "url", "")) for key, f in tags.items()
                 if key.startswith(("COMM", "WXXX", "WOAS", "WOAF", "TXXX:")) and key not in ("TXXX:SOURCE_ID", "TXXX:LIBSYNC")]
        out = FileTags(get("TIT2"), get("TPE1"), get("TALB"), get("TCON"), get("TDRC"), get("TXXX:VARIANT"),
                       get("TXXX:SOURCE_ID"), texts, info=get("TXXX:LIBSYNC"))
        if ext == ".wav" and not out.title:
            out = _wav_info(path) or out
    elif ext == ".m4a":
        audio = MP4(path)
        tags = audio.tags or {}

        def get(key: str) -> str:
            value = (tags.get(key) or [""])[0]
            return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
        own = "----:com.musicorganizer:"
        out = FileTags(get("\xa9nam"), get("\xa9ART"), get("\xa9alb"), get("\xa9gen"), get("\xa9day"),
                       get(f"{own}VARIANT"), get(f"{own}SOURCE_ID"), [get("\xa9cmt"), get("purl")],
                       info=get(f"{own}LIBSYNC"))
    elif ext == ".wma":
        audio = ASF(path)

        def get(key: str) -> str:
            return str((audio.get(key) or [""])[0])
        out = FileTags(get("Title"), get("Author"), get("WM/AlbumTitle"), get("WM/Genre"), get("WM/Year") or get("date"),
                       texts=[get("Description"), get("WM/AuthorURL"), get("WM/AudioFileURL")])
    elif ext in (".opus", ".flac", ".ogg"):
        audio = _vorbis(path)

        def get(key: str) -> str:
            return (audio.get(key) or [""])[0]
        out = FileTags(get("title"), get("artist"), get("album"), get("genre"), get("date"), get("variant"),
                       get("source_id"), [get("comment"), get("purl"), get("description")],
                       info=get("libsync"))
    else:
        raise ValueError(f"Unsupported audio type: {ext}")
    out.year = out.year[:4]
    out.duration = audio.info.length or None
    return out


def _with_id3(path: Path) -> tuple[Any, Any]:
    """(the audio, its ID3 tags) of a file that has such tags."""
    ext = path.suffix.lower()
    if ext == ".aac":  # (raw AAC has no tags of its own; some programs put these before it)
        try:
            return AAC(path), ID3(path)
        except ID3NoHeaderError:
            return AAC(path), {}
    audio = {".mp3": MP3, ".wav": WAVE}.get(ext, AIFF)(path)
    return audio, audio.tags or {}


def _wav_info(path: Path) -> FileTags | None:
    """What a wav's own LIST INFO part says (many programs write only that, no ID3)."""
    with path.open("rb") as f:
        f.seek(12)
        while len(head := f.read(8)) == 8:
            size = int.from_bytes(head[4:], "little")
            if head[:4] != b"LIST" or f.read(4) != b"INFO":
                f.seek(size + size % 2 - (4 if head[:4] == b"LIST" else 0), 1)
                continue
            data, at, found = f.read(min(size - 4, 1 << 20)), 0, {}
            while at + 8 <= len(data):
                n = int.from_bytes(data[at + 4:at + 8], "little")
                raw = data[at + 8:at + 8 + n].split(b"\0")[0]
                try:
                    found[data[at:at + 4]] = raw.decode("utf-8").strip()
                except UnicodeDecodeError:
                    found[data[at:at + 4]] = raw.decode("cp1252", "replace").strip()
                at += 8 + n + n % 2
            get = lambda key: found.get(key, "")  # noqa: E731
            return FileTags(get(b"INAM"), get(b"IART"), get(b"IPRD"), get(b"IGNR"), get(b"ICRD"), texts=[get(b"ICMT")])
    return None


def _vorbis(path: Path) -> Any:
    """A file with Vorbis comments. An .ogg can have Vorbis, Opus or FLAC in it."""
    ext = path.suffix.lower()
    if ext == ".ogg":
        for kind in (OggVorbis, OggOpus, OggFLAC):
            try:
                return kind(path)
            except MutagenError:
                continue
        raise ValueError("No ogg file LibSync can read")
    return (FLAC if ext == ".flac" else OggOpus)(path)


def read_cover(path: Path) -> bytes | None:
    """The picture inside an audio file."""
    import base64  # noqa: PLC0415

    ext = path.suffix.lower()
    if ext in (".mp3", ".wav", ".aiff", ".aif", ".aac"):
        tags = _with_id3(path)[1]
        pictures = tags.getall("APIC") if tags else []
        return pictures[0].data if pictures else None
    if ext == ".m4a":
        covers = (MP4(path).tags or {}).get("covr")
        return bytes(covers[0]) if covers else None
    if ext == ".wma":
        return _wma_picture((ASF(path).get("WM/Picture") or [None])[0])
    audio = _vorbis(path)
    if ext == ".flac":
        return audio.pictures[0].data if audio.pictures else None
    blocks = audio.get("metadata_block_picture")
    return Picture(base64.b64decode(blocks[0])).data if blocks else None


def _wma_picture(value: Any) -> bytes | None:
    """WM/Picture: one byte for the kind, four for the size, two texts (UTF-16, ended by a zero), the image."""
    if value is None:
        return None
    data = value.value
    size, at = int.from_bytes(data[1:5], "little"), 5
    for _text in range(2):
        while data[at:at + 2] not in (b"\0\0", b""):
            at += 2
        at += 2
    return data[at:at + size] or None


@dataclass
class TagData:
    title: str
    artist: str
    album: str
    genre: str
    year: str
    variant: str
    source_url: str
    source_id: str
    playlists: list[str]
    cover_jpeg: bytes | None = None
    info: str = ""  # services/file_info.py
    normalized: bool = False  # services/normalize.py


# The volume tag of a normalized opus file, in 1/256 dB: -5 dB. MusicBee follows the gain in an opus header only with such a tag, and adds
# 5 dB to what the tag says, as Poweramp does (docs/files.md, Normalizing).
R128 = "-1280"


def write_mark(path: Path, info: str) -> None:
    """Only the LIBSYNC tag, into a file that isn't in the library yet."""
    if path.suffix == ".opus":
        audio = OggOpus(path)
        audio["libsync"] = info
        audio.save()
        return
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    tags.add(TXXX(encoding=3, desc="LIBSYNC", text=info))
    tags.save(path, v2_version=3)


_VOLUME = re.compile(r"(?i)(replaygain|mp3gain)_")


def remove_volume_tags(path: Path) -> None:
    """What other programs wrote about an mp3's loudness: wrong once it is normalized, and players add it to the sound.
    (write_tags takes out those in TXXX and in an opus file.)"""
    if path.suffix.lower() != ".mp3":
        return
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = None
    if tags is not None and any(tags.getall(key) for key in ("RVA2", "RVAD", "RGAD")):
        for key in ("RVA2", "RVAD", "RGAD"):
            tags.delall(key)
        tags.save(path, v2_version=3)
    try:
        ape = APEv2(path)
    except APENoHeaderError:
        return
    wrong = [key for key in ape.keys() if _VOLUME.match(key)]
    for key in wrong:
        del ape[key]
    if wrong:
        ape.save(path) if len(ape) else ape.delete(path)


Save = Callable[[Path], Any]  # writes the prepared tags into a file


def write_tags(path: Path, t: TagData) -> None:
    """Into a copy that then takes the file's place (safe_files). Tags that are right already: nothing is written."""
    ext = path.suffix.lower()
    if ext == ".mp3":
        save = _id3(path, t)
    elif ext == ".m4a":  # (a library from when LibSync made them)
        save = _mp4(path, t)
    elif ext == ".opus":
        save = _opus(path, t)
    else:
        raise ValueError(f"Unsupported audio type for tagging: {ext}")
    if save is not None:
        safe_files.change(path, save)


def _id3_content(tags: ID3) -> dict[str, Any]:
    """What the frames say, whatever their text encoding. Without empty ones (no version): a file doesn't keep them."""
    out = {key: (f.mime, f.type, f.data) if isinstance(f, APIC) else [str(x) for x in f.text if str(x)]
           if hasattr(f, "text") else repr(f) for key, f in tags.items()}
    return {key: content for key, content in out.items() if content}


def _id3(path: Path, t: TagData) -> Save | None:
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    before = _id3_content(tags) if tags.version == (2, 3, 0) else None
    for key in ("TIT2", "TPE1", "TALB", "TCON", "TDRC", "TIT1", "APIC", "COMM", "TXXX"):
        tags.delall(key)
    tags.add(TIT2(encoding=3, text=t.title))
    tags.add(TPE1(encoding=3, text=t.artist))
    if t.album:
        tags.add(TALB(encoding=3, text=t.album))
    tags.add(TCON(encoding=3, text=t.genre))
    if t.year:
        tags.add(TDRC(encoding=3, text=t.year))
    playlists = PLAYLIST_SEP.join(t.playlists)
    if playlists:
        tags.add(TIT1(encoding=3, text=playlists))  # "Grouping" in most players
        tags.add(TXXX(encoding=3, desc="PLAYLISTS", text=playlists))
    tags.add(TXXX(encoding=3, desc="VARIANT", text=t.variant))
    if t.source_id:
        tags.add(TXXX(encoding=3, desc="SOURCE_ID", text=t.source_id))
    if t.info:
        tags.add(TXXX(encoding=3, desc="LIBSYNC", text=t.info))
    if t.source_url:
        tags.add(COMM(encoding=3, lang="eng", desc="", text=t.source_url))
    if t.cover_jpeg:
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=t.cover_jpeg))
    if _id3_content(tags) == before:
        return None
    return lambda file: tags.save(file, v2_version=3)  # ID3v2.3: best compatibility (Windows, Android, car stereos)


def _mp4_content(tags: Any) -> dict[str, list]:
    return {key: list(v) if isinstance(v, list) else [v] for key, v in tags.items()}


def _mp4(path: Path, t: TagData) -> Save | None:
    audio = MP4(path)
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    before = _mp4_content(tags)
    for key in list(tags.keys()):
        if key.startswith("----:com.musicorganizer") or key in ("\xa9nam", "\xa9ART", "\xa9alb", "\xa9gen",
                                                                "\xa9day", "\xa9grp", "\xa9cmt", "covr"):
            del tags[key]
    tags["\xa9nam"] = t.title
    tags["\xa9ART"] = t.artist
    if t.album:
        tags["\xa9alb"] = t.album
    tags["\xa9gen"] = t.genre
    if t.year:
        tags["\xa9day"] = t.year
    playlists = PLAYLIST_SEP.join(t.playlists)
    if playlists:
        tags["\xa9grp"] = playlists
        tags["----:com.musicorganizer:PLAYLISTS"] = MP4FreeForm(playlists.encode())
    tags["----:com.musicorganizer:VARIANT"] = MP4FreeForm(t.variant.encode())
    if t.source_id:
        tags["----:com.musicorganizer:SOURCE_ID"] = MP4FreeForm(t.source_id.encode())
    if t.info:
        tags["----:com.musicorganizer:LIBSYNC"] = MP4FreeForm(t.info.encode())
    if t.source_url:
        tags["\xa9cmt"] = t.source_url
    if t.cover_jpeg:
        tags["covr"] = [MP4Cover(t.cover_jpeg, imageformat=MP4Cover.FORMAT_JPEG)]
    return None if _mp4_content(tags) == before else audio.save


def _opus(path: Path, t: TagData) -> Save | None:
    import base64

    audio = OggOpus(path)
    before = audio.tags.as_dict()
    audio.tags.clear()
    audio["title"] = t.title
    audio["artist"] = t.artist
    if t.album:
        audio["album"] = t.album
    audio["genre"] = t.genre
    if t.year:
        audio["date"] = t.year
    if t.playlists:
        audio["grouping"] = PLAYLIST_SEP.join(t.playlists)
        audio["playlists"] = PLAYLIST_SEP.join(t.playlists)
    audio["variant"] = t.variant
    if t.source_id:
        audio["source_id"] = t.source_id
    if t.info:
        audio["libsync"] = t.info
    if t.normalized:
        audio["r128_track_gain"] = audio["r128_album_gain"] = R128
    if t.source_url:
        audio["comment"] = t.source_url
    if t.cover_jpeg:
        pic = Picture()
        pic.type, pic.mime, pic.desc, pic.data = 3, "image/jpeg", "Cover", t.cover_jpeg
        audio["metadata_block_picture"] = base64.b64encode(pic.write()).decode()
    return None if audio.tags.as_dict() == before else audio.save
