"""Consistent cover art: trim letterbox bars, square-crop, normalize to 1000x1000 JPEG."""
from __future__ import annotations

import io
import urllib.request
from pathlib import Path

from PIL import Image, ImageOps, ImageStat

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


def save_cover(data_dir: Path, track_id: int, jpeg: bytes) -> str:
    rel = f"covers/{track_id}.jpg"
    path = data_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    replay.keep_for_run(path)  # a replayed run that is thrown away puts the cover back
    path.write_bytes(jpeg)
    return rel
