"""Tags written and read back, in each format LibSync keeps (tests/audio: half a second of silence)."""
import io
import shutil
from pathlib import Path

import pytest
from PIL import Image

from conftest import make_mp3
from music_organizer.metadata.tagger import TagData, read_cover, read_tags, write_tags

DATA = Path(__file__).parent / "audio"


def _audio(tmp_path: Path, ext: str) -> Path:
    if ext == ".mp3":
        return make_mp3(tmp_path / "song.mp3")
    return Path(shutil.copy(DATA / f"silence{ext}", tmp_path / f"song{ext}"))


def _jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 40, 40)).save(out, "JPEG")
    return out.getvalue()


FULL = TagData(title="紅蓮華", artist="LiSA", album="Demon Slayer", genre="Anime", year="2019-07-03",
               variant="nightcore", source_url="https://www.youtube.com/watch?v=abc", source_id="youtube:abc",
               playlists=["Anime", "Mix: Best?"], info='{"v": 1}')


@pytest.mark.parametrize("ext", [".mp3", ".m4a", ".opus"])
def test_tags_round_trip(tmp_path, ext):
    path = _audio(tmp_path, ext)
    cover = _jpeg()
    write_tags(path, TagData(**{**FULL.__dict__, "cover_jpeg": cover}))
    tags = read_tags(path)
    assert (tags.title, tags.artist, tags.album, tags.genre, tags.variant, tags.source_id, tags.info) == (
        "紅蓮華", "LiSA", "Demon Slayer", "Anime", "nightcore", "youtube:abc", '{"v": 1}')
    assert tags.year == "2019"  # the year only
    assert "https://www.youtube.com/watch?v=abc" in tags.texts  # other programs read the link there
    assert read_cover(path) == cover
    if ext != ".mp3":  # (the test mp3 is a few frames of nothing: no length)
        assert tags.duration == pytest.approx(0.5, abs=0.1)


@pytest.mark.parametrize("ext", [".mp3", ".m4a", ".opus"])
def test_tags_written_again_leave_nothing_old(tmp_path, ext):
    path = _audio(tmp_path, ext)
    write_tags(path, TagData(**{**FULL.__dict__, "cover_jpeg": _jpeg()}))
    write_tags(path, TagData(title="Lemon", artist="Kenshi Yonezu", album="", genre="Music", year="", variant="",
                             source_url="", source_id="", playlists=[]))
    tags = read_tags(path)
    assert (tags.title, tags.artist, tags.album, tags.genre, tags.year, tags.variant, tags.source_id, tags.info) == (
        "Lemon", "Kenshi Yonezu", "", "Music", "", "", "", "")
    assert not any(tags.texts) and read_cover(path) is None


def test_unknown_audio_type(tmp_path):
    path = tmp_path / "song.flac"
    path.write_bytes(b"")
    with pytest.raises(ValueError):
        write_tags(path, FULL)
    with pytest.raises(ValueError):
        read_tags(path)
