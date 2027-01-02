"""Tags written and read back, in each format LibSync keeps (tests/audio: half a second of silence)."""
import io
import shutil
from pathlib import Path

import os

import pytest
from PIL import Image

from conftest import make_mp3
from music_organizer import safe_files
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


@pytest.mark.parametrize("name", ["silence.flac", "silence.wav", "silence.aiff", "silence-alac.m4a", "silence.m4a", "silence.ogg", "silence.wma", "silence.aac"])
def test_read_only_types(name):
    """Files LibSync imports and converts: what their tags say (made by ffmpeg)."""
    tags = read_tags(DATA / name)
    assert tags.duration == pytest.approx(0.5, abs=0.2)
    if name not in ("silence.aac", "silence.m4a"):  # (without tags)
        assert (tags.title, tags.artist, tags.album, tags.genre, tags.year) == ("紅蓮華", "LiSA", "Demon Slayer", "Anime", "2019")
    assert read_cover(DATA / name) is None


def test_covers_of_read_only_types(tmp_path):
    import base64

    from mutagen.asf import ASF, ASFByteArrayAttribute
    from mutagen.flac import FLAC, Picture
    from mutagen.oggvorbis import OggVorbis
    picture = Picture()
    picture.data, picture.type, picture.mime = _jpeg(), 3, "image/jpeg"
    flac, ogg, wma = (Path(shutil.copy(DATA / f"silence{ext}", tmp_path)) for ext in (".flac", ".ogg", ".wma"))
    audio = FLAC(flac)
    audio.add_picture(picture)
    audio.save()
    audio = OggVorbis(ogg)
    audio["metadata_block_picture"] = [base64.b64encode(picture.write()).decode()]
    audio.save()
    audio = ASF(wma)
    data = b"\x03" + len(_jpeg()).to_bytes(4, "little") + "image/jpeg\0Cover Ā\0".encode("utf-16-le") + _jpeg()
    audio["WM/Picture"] = [ASFByteArrayAttribute(data)]
    audio.save()
    assert read_cover(flac) == read_cover(ogg) == read_cover(wma) == _jpeg()


def test_unknown_audio_type(tmp_path):
    path = _audio(tmp_path, ".flac")
    with pytest.raises(ValueError):
        write_tags(path, FULL)  # (imported, never written)
    path = path.rename(tmp_path / "song.mid")
    with pytest.raises(ValueError):
        read_tags(path)


@pytest.mark.parametrize("missing", [{}, {"variant": "", "album": "", "year": "", "playlists": []}])
@pytest.mark.parametrize("ext", [".mp3", ".m4a", ".opus"])
def test_right_tags_are_not_written_again(tmp_path, ext, missing, monkeypatch):
    path, data = _audio(tmp_path, ext), TagData(**{**FULL.__dict__, "cover_jpeg": _jpeg(), **missing})
    write_tags(path, data)
    written = []
    change = safe_files.change
    monkeypatch.setattr(safe_files, "change", lambda *a, **k: (written.append(1), change(*a, **k)))
    write_tags(path, data)
    assert not written
    write_tags(path, TagData(**{**data.__dict__, "title": "Other"}))
    assert written and read_tags(path).title == "Other"


@pytest.mark.parametrize("ext", [".mp3", ".m4a", ".opus"])
def test_a_write_cut_off_leaves_the_song_as_it_was(tmp_path, ext, monkeypatch):
    path = _audio(tmp_path, ext)
    before = path.read_bytes()

    def cut(_path):
        raise OSError("power cut")
    monkeypatch.setattr(safe_files, "force_to_disk", cut)
    with pytest.raises(OSError):
        write_tags(path, FULL)
    assert path.read_bytes() == before and list(path.parent.glob(".libsync-tmp-*")) == []


def test_a_song_being_played_is_still_tagged(tmp_path):
    path = _audio(tmp_path, ".mp3")
    with open(path, "rb"):  # (Windows doesn't swap an open file)
        write_tags(path, FULL)
    assert read_tags(path).title == FULL.title and list(tmp_path.rglob(".libsync-tmp-*")) == []


def test_only_old_copies_are_cleared(tmp_path):
    old, new, song = (tmp_path / n for n in (".libsync-tmp-1.mp3", ".libsync-tmp-2.mp3", "a.mp3"))
    for p in (old, new, song):
        p.write_bytes(b"x")
    for p in (old, song):
        os.utime(p, (1, 1))
    safe_files.remove_left_over(tmp_path)
    assert not old.exists() and new.exists() and song.exists()
