"""Normalizing (services/normalize.py, metadata/mp3_gain.py): all songs equally loud, and back. Real small mp3s, no ffmpeg, no network."""
import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mutagen.apev2 import APEv2
from mutagen.id3 import ID3, RVA2, TXXX
from mutagen.oggopus import OggOpus
from sqlmodel import select

from music_organizer import app as app_module
from music_organizer.config import load_config, local_dir, save_config, start_library
from music_organizer.db.models import Action, AudioFile, Job, Source, Track
from music_organizer.importers.files import import_file
from music_organizer.importers.youtube_playlist import ImportReport
from music_organizer.metadata.mp3_gain import GainError, Mp3
from music_organizer.metadata.opus_gain import Opus
from music_organizer.metadata.tagger import R128, read_tags
from music_organizer.services import file_info, file_types, jobs, normalize
from music_organizer.sources import download

DATA = Path(__file__).parent / "audio"
TONES = ["tone-stereo", "tone-mono", "tone-mpeg2", "tone-vbr"]
AS_MADE = Mp3((DATA / "tone-stereo.mp3").read_bytes())
BATCH = "0123456789abcdef"


def _mean(song):
    return sum(song._get(p) for p in song.places) / len(song.places)


@pytest.fixture
def loud(monkeypatch):
    """ffmpeg, faked: the tone as it was made is .lufs loud with its peak at .peak; what its gain values say comes on top."""
    class Fake:
        lufs, peak, measured, fails, meanwhile = -7.0, 0.0, 0, False, None
    fake = Fake()

    def measure(ffmpeg, path):
        fake.measured += 1
        if fake.meanwhile:
            fake.meanwhile()
        if fake.fails:
            raise normalize.NotMeasured("ffmpeg couldn't measure how loud it is")
        louder = Opus(path.read_bytes())._get() / 256 if path.suffix == ".opus" else (_mean(Mp3(path.read_bytes())) - _mean(AS_MADE)) * 1.5
        return normalize.Loudness(fake.lufs + louder, fake.peak + louder)
    monkeypatch.setattr(normalize, "measure", measure)
    monkeypatch.setattr(file_types, "ffmpeg_dir", lambda cfg: "C:/ffmpeg")
    for module in (download, app_module):
        monkeypatch.setattr(module, "ffmpeg_available", lambda cfg: True)
    return fake


def _song(session, env, data=None, name="", video=""):
    n = len(session.exec(select(Track)).all()) + 1
    t = Track(title=f"Song {n}", artist="A", user_approved=True, data_approved=True, cover_source="none")
    session.add(t)
    session.flush()
    src = Source(track_id=t.id, external_id=video, url=f"https://youtu.be/{video}", duration=1) if video else None
    if src:
        session.add(src)
        session.flush()
        t.preferred_source_id = src.id
    path = env.library_path / (name or f"{n}.mp3")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((DATA / "tone-stereo.mp3").read_bytes() if data is None else data)
    session.add(AudioFile(track_id=t.id, path=path.name, format=path.suffix[1:], source_id=src.id if src else None))
    session.commit()
    return t


def _set(on, take_back=False):
    with TestClient(app_module.app) as client:
        html = client.post("/settings/normalize", data={"on": on, "take_back": take_back}).text
        jobs.wait_idle()
    return html


def _file(session, t):
    session.expire_all()
    f = session.exec(select(AudioFile).where(AudioFile.track_id == t.id)).one()
    return f, load_config().library_path / f.path


def _sound(path):
    return normalize.read(path).sound()


def _mark(path):
    return json.loads(read_tags(path).info or "{}").get("gain")


def _messages(session):
    session.expire_all()
    return session.exec(select(Job.message).where(Job.kind == "normalize").order_by(Job.id)).all()


# ---------------- the file ----------------

@pytest.mark.parametrize("name", TONES)
def test_changed_and_back_byte_for_byte(name):
    data = (DATA / f"{name}.mp3").read_bytes()
    song = Mp3(data)
    values = [song._get(p) for p in song.places]
    song.change(-5)
    assert [song._get(p) for p in song.places] == [v - 5 for v in values] and len(song.data) == len(data) and song.frames > 5
    again = Mp3(bytes(song.data))
    assert again.sound() != Mp3(data).sound()
    again.change(5)
    assert bytes(again.data) == data


def _crc16(data):
    """Written apart from mp3_gain._crc: a division of the whole number."""
    n = int.from_bytes(data, "big") << 16 ^ 0xFFFF << 8 * len(data)
    for bit in range(8 * len(data) + 15, 15, -1):
        if n >> bit & 1:
            n ^= 0x18005 << bit - 16
    return n.to_bytes(2, "big")


def _with_checksum(gain=180):
    header, bits = b"\xFF\xFA\x90\xC0", ["0" * 18]  # MPEG 1, mono, 128 kbit/s
    for _part in range(2):
        bits.append(f"{100:012b}{20:09b}{gain:08b}" + "0" * 30)
    side = int("".join(bits), 2).to_bytes(17, "big")
    return (header + _crc16(header[2:] + side) + side).ljust(417, b"\x55")


def test_the_checksum_is_written_anew():
    song = Mp3(_with_checksum() * 4)
    song.change(-4)
    assert bytes(song.data) == _with_checksum(176) * 4
    wrong = bytearray(_with_checksum() * 4)
    wrong[4] ^= 1
    with pytest.raises(GainError, match="checksum"):
        Mp3(bytes(wrong))


def test_no_further_than_its_values_go():
    song = Mp3(_with_checksum(3) * 4)
    assert song.room() == (-3, 252)
    with pytest.raises(GainError):
        song.change(-4)
    assert bytes(song.data) == _with_checksum(3) * 4


@pytest.mark.parametrize("damage", [lambda d: d[:len(d) // 2] + b"\x01\x02\x03" + d[len(d) // 2:], lambda d: b"no mp3 at all" * 50, lambda d: b""])
def test_what_is_not_understood_is_refused(damage):
    with pytest.raises(GainError):
        Mp3(damage((DATA / "tone-stereo.mp3").read_bytes()))


@pytest.mark.parametrize("lufs, peak, steps", [
    (-7, 1, -5), (-14.9, 0, 0), (-13.1, 0, 0), (-12.9, 0, -1), (-20, -10, 4),
    (-20, -4, 2), (-20, 0, 0),       # its peak comes first
    (-50, -40, 8),                   # 12 dB at most
    (-70, -60, 0), (float("-inf"), float("-inf"), 0), (float("nan"), 0, 0)])  # silence
def test_how_far(lufs, peak, steps):
    assert normalize.steps_for(normalize.Loudness(lufs, peak), 1.5) == steps


@pytest.mark.parametrize("text, said", [
    (b"I: -99.0 LUFS\nSummary:\n  Integrated loudness:\n    I:  -7.2 LUFS\n  True peak:\n    Peak:  1.3 dBFS\n", (-7.2, 1.3)),
    (b"Summary:\n I: -70.0 LUFS\n Peak: -inf dBFS\n", (-70.0, float("-inf"))), (b"Invalid data", None)])
def test_what_ffmpeg_says(monkeypatch, text, said):
    done = normalize.procs.subprocess.CompletedProcess([], 0, None, text)
    monkeypatch.setattr(normalize.procs, "run_stoppable", lambda args, timeout: done)
    if said is None:
        with pytest.raises(normalize.NotMeasured):
            normalize.measure("ffmpeg", Path("x.mp3"))
    else:
        loud = normalize.measure("ffmpeg", Path("x.mp3"))
        assert (loud.lufs, loud.peak) == said


# ---------------- the setting ----------------

def test_on_again_and_off(env, session, loud):
    t, old = _song(session, env), _song(session, env, b"x", "2.m4a")
    before = _sound(_file(session, t)[1])
    _set(True)
    f, path = _file(session, t)
    assert (f.gain, f.gain_state, _mark(path)) == (-7.5, "ok", -7.5) and f.size == path.stat().st_size
    assert read_tags(path).title == "Song 1" and _messages(session) == ["1 normalized."]
    assert _file(session, old)[0].gain_state == "" and not session.exec(select(Action)).all()  # no History entry
    after = path.read_bytes()
    f.gain_state = ""
    session.add(f)
    session.commit()
    _set(True)  # looked at again: it fits
    assert _messages(session)[-1] == "1 fit already." and path.read_bytes() == after and _file(session, t)[0].gain == -7.5
    _set(True)
    assert len(_messages(session)) == 2  # nothing left to look at: no job
    _set(False)  # only the setting
    assert not load_config().normalize and path.read_bytes() == after
    _set(True)
    _set(False, take_back=True)
    f, path = _file(session, t)
    assert (f.gain, f.gain_state, _mark(path)) == (0.0, "", None) and _sound(path) == before
    assert _messages(session)[-1] == "1 song as loud as before."


def test_what_the_box_shows(env, session, loud):
    _song(session, env), _song(session, env)
    with TestClient(app_module.app) as client:
        assert "Normalize 2 songs?" in client.get("/settings/normalize").text
    _set(True)
    with TestClient(app_module.app) as client:
        html = client.get("/settings/normalize").text
        assert "checked" in html and "Also take it back for 2 songs" in html and "<button" not in html
        _song(session, env)
        assert "<button" in client.get("/settings/normalize").text


def test_a_new_library_has_it_on(env, tmp_path, monkeypatch):
    assert not load_config().normalize
    start_library(tmp_path / "New")
    monkeypatch.setattr(app_module.library_dir, "set_library_root", lambda path: None)
    with TestClient(app_module.app) as client:
        client.post("/library/open", data={"folder": str(tmp_path / "Other"), "new": "yes"}, follow_redirects=False)
    for name in ("New", "Other"):
        env.library_root = str(tmp_path / name)
        assert json.loads((tmp_path / name / ".libsync" / "settings.json").read_text("utf-8")) == {"normalize": True}
    start_library(env.library_path)  # one that is there keeps its settings
    (env.library_path / ".libsync" / "settings.json").write_text("{}", "utf-8")
    start_library(env.library_path)
    assert (env.library_path / ".libsync" / "settings.json").read_text("utf-8") == "{}"


def test_nothing_happens_at_app_start(env, session, loud):
    t = _song(session, env)
    env.normalize = True
    save_config(env)
    with TestClient(app_module.app) as client:
        client.get("/")
        jobs.wait_idle()
    assert _file(session, t)[0].gain_state == "" and not loud.measured


# ---------------- songs it doesn't work with ----------------

def test_one_that_is_not_understood_stays(env, session, loud):
    bad, good = _song(session, env, (DATA / "tone-stereo.mp3").read_bytes() + b"\x01\x02" * 300), _song(session, env)
    before = _file(session, bad)[1].read_bytes()
    _set(True)
    assert _messages(session)[0].startswith("1 normalized. Failed: Song 1: it isn't understood")
    f, path = _file(session, bad)
    assert path.read_bytes() == before and f.gain == 0 and "understood" in f.gain_state and _file(session, good)[0].gain == -7.5
    _set(True)
    assert len(_messages(session)) == 1  # not tried again


def test_one_that_was_not_measured_is_tried_again(env, session, loud):
    t, loud.fails = _song(session, env), True
    _set(True)
    assert "couldn't measure" in _messages(session)[0] and _file(session, t)[0].gain_state == ""
    loud.fails = False
    _set(True)
    assert _file(session, t)[0].gain == -7.5 and not list((local_dir() / "staging").rglob("*.mp3"))


def test_a_file_replaced_meanwhile_stays(env, session, loud):
    t = _song(session, env)
    path = _file(session, t)[1]
    other = (DATA / "tone-mono.mp3").read_bytes()
    loud.meanwhile = lambda: path.write_bytes(other)
    _set(True)
    assert "replaced meanwhile" in _messages(session)[0] and path.read_bytes() == other and _file(session, t)[0].gain == 0


def test_turned_off_meanwhile(env, session, loud):
    t = _song(session, env)

    def off():
        c = load_config()
        c.normalize = False
        save_config(c)
    loud.meanwhile = off
    _set(True)
    assert _file(session, t)[0].gain_state == ""


def test_a_crash_before_the_commit(env, session, loud):
    """The file was changed, the database doesn't know: the file is believed."""
    t = _song(session, env)
    before = _sound(_file(session, t)[1])
    _set(True)
    f, path = _file(session, t)
    f.gain, f.gain_state = 0.0, ""
    session.add(f)
    session.commit()
    _set(True)
    assert _file(session, t)[0].gain == -7.5
    _set(False, take_back=True)
    assert _sound(path) == before


def test_volume_tags_are_taken_out(env, session, loud):
    t = _song(session, env)
    path = _file(session, t)[1]
    tags = ID3()
    tags.add(RVA2(desc="track", channel=1, gain=-6, peak=1))
    tags.add(TXXX(encoding=3, desc="REPLAYGAIN_TRACK_GAIN", text="-6 dB"))
    tags.save(path)
    ape = APEv2()
    ape["REPLAYGAIN_TRACK_GAIN"], ape["MP3GAIN_UNDO"], ape["Mood"] = "-6 dB", "+1,+1,N", "calm"
    ape.save(path)
    _set(True)
    assert not ID3(path).getall("RVA2") and "REPLAYGAIN" not in str(ID3(path).keys()) and list(APEv2(path).keys()) == ["Mood"]
    assert _file(session, t)[0].gain == -7.5


# ---------------- opus ----------------

OPUS = (DATA / "silence.opus").read_bytes()


def _volume_tags(path):
    return {k: v for k, v in OggOpus(path).tags if "GAIN" in k.upper()}


def test_an_opus_file_changed_and_back_byte_for_byte(tmp_path):
    song = Opus(OPUS)
    song.change(-1920)
    path = tmp_path / "x.opus"
    path.write_bytes(song.data)
    again = Opus(path.read_bytes())  # (its checksum is right)
    assert again._get() == -1920 and again.sound() != Opus(OPUS).sound() and len(again.data) == len(OPUS)
    audio = OggOpus(path)
    audio["title"] = "long " * 20000  # the tags take more pages: the same sound
    audio.save()
    assert Opus(path.read_bytes()).sound() == again.sound()
    again.change(1920)
    assert bytes(again.data) == OPUS
    with pytest.raises(GainError):
        again.change(40000)


@pytest.mark.parametrize("data", [b"", b"x" * 500, OPUS[:60], OPUS[:30] + b"\x09" + OPUS[31:], OPUS + OPUS, (DATA / "silence.ogg").read_bytes()])
def test_an_opus_file_that_is_refused(data):
    with pytest.raises(GainError):
        Opus(data)


def test_opus_on_again_and_off(env, session, loud):
    """Exactly on the target, with the volume tag players need (tagger.R128); taken back, both are gone."""
    t = _song(session, env, OPUS, "1.opus")
    path = _file(session, t)[1]
    audio = OggOpus(path)
    audio["REPLAYGAIN_TRACK_GAIN"], audio["R128_TRACK_GAIN"] = "-3 dB", "99"  # another program's
    audio.save()
    before = _sound(path)
    _set(True)
    f, path = _file(session, t)
    assert (f.gain, f.gain_state, _mark(path), Opus(path.read_bytes())._get()) == (-7.0, "ok", -7.0, -1792)
    assert {k.upper(): v for k, v in _volume_tags(path).items()} == {"R128_TRACK_GAIN": R128, "R128_ALBUM_GAIN": R128}
    f.gain_state = ""
    session.add(f)
    session.commit()
    _set(True)
    assert _messages(session)[-1] == "1 fit already." and _file(session, t)[0].gain == -7.0
    with TestClient(app_module.app) as client:  # its tags are written anew: the volume tag stays
        client.post(f"/tracks/{t.id}/field/title", data={"value": "Other"})
        jobs.wait_idle()
    path = _file(session, t)[1]
    assert read_tags(path).title == "Other" and len(_volume_tags(path)) == 2
    _set(False, take_back=True)
    f, path = _file(session, t)
    assert (f.gain, f.gain_state, _mark(path), _volume_tags(path)) == (0.0, "", None, {}) and _sound(path) == before


def test_an_opus_file_that_fits_has_the_tag_too(env, session, loud):
    """One whose header was set by another program: a player that needs the tag wouldn't follow it."""
    loud.lufs = -14.0
    t = _song(session, env, OPUS, "1.opus")
    _set(True)
    f, path = _file(session, t)
    assert f.gain == 0 and len(_volume_tags(path)) == 2
    _set(False, take_back=True)
    assert not _volume_tags(_file(session, t)[1])


def test_an_opus_download(env, session, loud, monkeypatch):
    _youtube(monkeypatch, "silence.opus")
    t = _song(session, env, video="v1")
    env.normalize, env.audio_format = True, "opus"
    save_config(env)
    with TestClient(app_module.app) as client:
        client.post(f"/tracks/{t.id}/act/redownload")
        jobs.wait_idle()
    f, path = _file(session, t)
    assert f.format == "opus" and (f.gain, f.gain_state, _mark(path)) == (-7.0, "ok", -7.0) and loud.measured == 1
    assert len(_volume_tags(path)) == 2 and not _messages(session)


# ---------------- new files ----------------

def _youtube(monkeypatch, made="tone-stereo.mp3"):
    def run(args, timeout):
        shutil.copyfile(DATA / made, args[-1])
        return file_types.procs.subprocess.CompletedProcess(args, 0, None, b"")

    def fetch(url, cfg, outtmpl="", **kw):
        vid = url.rsplit("/", 1)[1]
        Path(outtmpl % {"id": vid, "ext": "webm"}).write_bytes(b"x")
        return {"id": vid, "title": vid, "acodec": "opus", "duration": 1}
    monkeypatch.setattr(file_types.procs, "run_stoppable", run)
    monkeypatch.setattr(download, "download", fetch)
    monkeypatch.setattr(download, "fetch_image", lambda urls: None)


@pytest.mark.parametrize("on", [True, False])
def test_a_download(env, session, loud, monkeypatch, on):
    """Normalized before it is in the library."""
    _youtube(monkeypatch)
    t = _song(session, env, (DATA / "silence.opus").read_bytes(), "1.opus", video="v1")
    env.normalize = on
    save_config(env)
    with TestClient(app_module.app) as client:
        client.post(f"/tracks/{t.id}/act/redownload")
        jobs.wait_idle()
        f, path = _file(session, t)
        assert f.format == "mp3" and (f.gain, f.gain_state) == ((-7.5, "ok") if on else (0.0, ""))
        assert _mark(path) == (-7.5 if on else None) and loud.measured == on and not _messages(session)


def test_a_conversion(env, session, loud, monkeypatch):
    _youtube(monkeypatch)
    t = _song(session, env, (DATA / "silence.opus").read_bytes(), "1.opus")
    env.normalize = True
    save_config(env)
    with TestClient(app_module.app) as client:
        client.post(f"/tracks/{t.id}/act/convert")
        jobs.wait_idle()
    assert _file(session, t)[0].gain == -7.5 and loud.measured == 1


def test_the_kept_file_comes_back_as_it_was(env, session, loud, monkeypatch):
    """A file from before the setting, replaced and brought back by Undo: its loudness is the file's own, then it is looked at."""
    _youtube(monkeypatch)
    t = _song(session, env, video="v1")
    before = _sound(_file(session, t)[1])
    f = _file(session, t)[0]
    f.source_id = None  # (not from the video: kept for Undo)
    session.add(f)
    session.commit()
    _set(True)
    _set(False)
    with TestClient(app_module.app) as client:
        client.post(f"/tracks/{t.id}/act/redownload")
        jobs.wait_idle()
        new, path = _file(session, t)
        assert new.source_id and new.gain == 0 and _mark(path) is None
        act = session.exec(select(Action).order_by(Action.id.desc())).first()
        client.post(f"/tracks/{t.id}/history/{act.id}/undo")
        jobs.wait_idle()
    f, path = _file(session, t)
    assert f.source_id is None and (f.gain, f.gain_state, _mark(path)) == (-7.5, "ok", -7.5)
    _set(False, take_back=True)
    assert _sound(_file(session, t)[1]) == before


@pytest.mark.parametrize("mark", [None, -7.5])
def test_an_imported_mp3(env, session, loud, mark):
    """With the mark of another library it is measured too: another program may have changed it since."""
    path = env.library_path / "mine.mp3"
    path.parent.mkdir(parents=True, exist_ok=True)
    song = Mp3((DATA / "tone-stereo.mp3").read_bytes())
    song.change(round((mark or 0) / 1.5))
    path.write_bytes(song.data)
    if mark:
        normalize.tagger.write_mark(path, json.dumps({"v": file_info.VERSION, "gain": mark}))
    t = import_file(session, env, path, ImportReport())
    session.commit()
    f = _file(session, t)[0]
    assert (f.gain, f.gain_state) == (mark or 0.0, "")
    _set(True)
    assert _file(session, t)[0].gain == -7.5 and _messages(session) == ["1 fit already." if mark else "1 normalized."]
    _set(False, take_back=True)
    assert _sound(_file(session, t)[1]) == AS_MADE.sound()


def test_an_import_starts_it(env, session, loud):
    env.normalize = True
    save_config(env)
    with TestClient(app_module.app) as client:
        client.post("/import/upload", params={"batch": BATCH, "n": 1, "name": "mine.mp3"}, content=(DATA / "tone-stereo.mp3").read_bytes())
        client.post("/import/files", data={"batch": BATCH})
        jobs.wait_idle()
    assert session.exec(select(AudioFile)).one().gain == -7.5


def test_without_ffmpeg(env, session, loud, monkeypatch):
    monkeypatch.setattr(app_module, "ffmpeg_available", lambda cfg: False)
    _song(session, env)
    _set(True)
    assert session.exec(select(Job).where(Job.kind == "normalize")).one().status == "failed"
    app_module.request_normalize()  # after an import: not one failed job after the other
    jobs.wait_idle()
    assert len(session.exec(select(Job).where(Job.kind == "normalize")).all()) == 1
