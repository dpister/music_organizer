"""Consistent cover art: trim letterbox bars, square-crop, normalize to 1000x1000 JPEG."""
from __future__ import annotations

import hashlib
import io
import re
import time
import urllib.request
from pathlib import Path

from PIL import Image, ImageOps, ImageStat

from music_organizer import safe_files
from music_organizer.metadata.http import LimitReached, get_bytes
from music_organizer.services import replay

COVER_SIZE = 1000
_DARK = 18  # mean brightness below this = black bar
_FLAT = 10  # and nearly no variation


def _is_bar(img: Image.Image, box: tuple[int, int, int, int]) -> bool:
    stat = ImageStat.Stat(img.crop(box))
    return stat.mean[0] < _DARK and stat.stddev[0] < _FLAT


def trim_letterbox(img: Image.Image) -> Image.Image:
    gray = img.convert("L")
    w, h = gray.size
    top, bottom, left, right = 0, h, 0, w
    while top < h // 3 and _is_bar(gray, (0, top, w, top + 1)):
        top += 1
    while bottom > h - h // 3 and _is_bar(gray, (0, bottom - 1, w, bottom)):
        bottom -= 1
    while left < w // 3 and _is_bar(gray, (left, top, left + 1, bottom)):
        left += 1
    while right > w - w // 3 and _is_bar(gray, (right - 1, top, right, bottom)):
        right -= 1
    return img.crop((left, top, right, bottom))


def normalize_cover(data: bytes) -> bytes:
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img).convert("RGB")
    img = trim_letterbox(img)
    img = ImageOps.fit(img, (COVER_SIZE, COVER_SIZE), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=90, optimize=True)
    return out.getvalue()


def youtube_thumbnail_urls(video_id: str) -> list[str]:
    base = f"https://i.ytimg.com/vi/{video_id}"
    return [f"{base}/maxresdefault.jpg", f"{base}/sddefault.jpg", f"{base}/hqdefault.jpg"]


def fetch_image(urls: list[str], timeout: float = 15) -> bytes | None:
    for url in urls:
        if not url:
            continue
        try:  # counted + rate limited like every other online call; a missing size isn't an outage
            data = get_bytes(url, "images", accept="image/*", breaker=False)
            if len(data) > 2000:  # YouTube serves a tiny placeholder for missing sizes
                return data
        except LimitReached:
            return None
        except Exception:
            continue
    return None


def source_thumbnails(src) -> list[str]:
    """The thumbnail of a source (Source), best size first."""
    urls = [*youtube_thumbnail_urls(src.external_id), src.thumbnail_url] if src.platform == "youtube" else [src.thumbnail_url]
    return [u for u in urls if u]


# The thumbnails of the sources found for a song (services/videos.py), saved as they came: the cover is there at once when
# you choose one, also without an internet connection. Per computer; the first address names the file.

def _saved_path(urls: list[str]) -> Path:
    from music_organizer.config import local_dir  # noqa: PLC0415
    return local_dir() / "cache" / "thumbnails" / f"{hashlib.sha1(next((u for u in urls if u), '').encode()).hexdigest()}.jpg"


def saved_thumbnail(urls: list[str]) -> Path | None:
    path = _saved_path(urls)
    return path if path.is_file() else None


def save_thumbnail(urls: list[str]) -> None:
    """Load it now, unless it is there."""
    if saved_thumbnail(urls) or not (img := fetch_image(urls)):
        return
    path = _saved_path(urls)
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_files.write(path, img)


def forget_thumbnails(keep: list[list[str]]) -> int:
    """Delete the saved ones but these (the addresses of each) and those of the last day (one you chose just now). How many."""
    n = 0
    names = {_saved_path(urls).name for urls in keep}
    for path in _saved_path([]).parent.glob("*.jpg"):
        if path.name not in names and time.time() - path.stat().st_mtime > 86400:
            path.unlink(missing_ok=True)
            n += 1
    return n


# An automatic cover knows where it came from (a JPEG comment): when another one takes its place it is kept, once per
# kind (the entry's, the thumbnail), and "Automatic Cover" or a removed entry brings it back without loading it.
_MARK = b"libsync-cover:"


def cover_origin(source: str, urls: list[str]) -> str:
    """source: database | youtube; the first address says which picture it is."""
    return f"{source} {next((u for u in urls if u), '')}"


def load_origin(origin: str) -> bytes | None:
    """An automatic cover loaded again from where it came from."""
    kind, _, url = origin.partition(" ")
    video = re.search(r"ytimg\.com/vi/([\w-]{11})/", url)
    img = fetch_image(youtube_thumbnail_urls(video[1]) if kind == "youtube" and video else [url])
    try:
        return _marked(normalize_cover(img), origin) if img else None
    except Exception:  # noqa: BLE001 - no picture any more
        return None


def origin_of(jpeg: bytes) -> str:
    """Where an automatic cover came from ("": not one)."""
    at = jpeg[:65536].find(_MARK)
    if at < 4 or jpeg[at - 4:at - 2] != b"\xff\xfe":
        return ""
    return jpeg[at + len(_MARK):at - 2 + int.from_bytes(jpeg[at - 2:at], "big")].decode("utf-8", "replace")


def _marked(jpeg: bytes, origin: str) -> bytes:
    note = _MARK + origin.encode()[:2000]
    at = 4 + int.from_bytes(jpeg[4:6], "big") if jpeg[2:4] == b"\xff\xe0" else 2  # after the JFIF header
    return jpeg[:at] + b"\xff\xfe" + (len(note) + 2).to_bytes(2, "big") + note + jpeg[at:]


def _kept_path(data_dir: Path, track_id: int, origin: str) -> Path:
    return data_dir / "covers" / "kept" / f"{track_id}-{'database' if origin.startswith('database') else 'youtube'}.jpg"


def kept_cover(data_dir: Path, track_id: int, origin: str) -> bytes | None:
    """The song's picture from there, if LibSync still has it."""
    for path in (data_dir / "covers" / f"{track_id}.jpg", _kept_path(data_dir, track_id, origin)):
        if path.is_file() and origin_of(jpeg := path.read_bytes()) == origin:
            return jpeg
    return None


def forget_kept(data_dir: Path, track_id: int) -> None:
    for origin in ("database", "youtube"):
        _kept_path(data_dir, track_id, origin).unlink(missing_ok=True)


def save_cover(data_dir: Path, track_id: int, jpeg: bytes, origin: str = "") -> str:
    """origin (cover_origin): an automatic cover."""
    rel = f"covers/{track_id}.jpg"
    path = data_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and (old := origin_of(before := path.read_bytes())) and old != origin:
        kept = _kept_path(data_dir, track_id, old)
        kept.parent.mkdir(exist_ok=True)
        replay.keep_for_run(kept)
        safe_files.write(kept, before)
    if origin and origin_of(jpeg) != origin:
        jpeg = _marked(jpeg, origin)
    replay.keep_for_run(path)  # a replayed run that is thrown away puts the cover back
    safe_files.write(path, jpeg)
    return rel
