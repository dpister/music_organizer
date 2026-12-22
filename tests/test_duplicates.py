"""Possible duplicates (services/duplicates.py)."""
import base64
import random
from array import array

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from conftest import make_mp3
from music_organizer.app import app
from music_organizer.db.models import AudioFile, ChangeLog, DuplicatePair, Playlist, PlaylistEntry, Source, Track, Untracked
from music_organizer.metadata import fingerprint
from music_organizer.services import duplicates, jobs
from music_organizer.services import untracked
from music_organizer.services.library import audio_file_for, create_playlist, delete_song, names_source, playlist_names_for


def song(session, title, artist="MYTH & ROID", **kw):
    t = Track(title=title, artist=artist, **kw)
    session.add(t)
    session.flush()
    return t


def compress(values):
    """Chromaprint's text of these numbers (what fpcalc prints), the other way round of fingerprint.decode."""
    small, big, before = [], [], 0
    for v in values:
        last, changed = 0, v ^ before
        before = v
        for bit in range(1, 33):
            if changed >> (bit - 1) & 1:
                small.append(min(bit - last, 7))
                big += [bit - last - 7] if bit - last >= 7 else []
                last = bit
        small.append(0)

    def pack(numbers, bits):
        n = sum(x << (i * bits) for i, x in enumerate(numbers))
        return n.to_bytes((len(numbers) * bits + 7) // 8, "little")
    data = bytes([1]) + len(values).to_bytes(3, "big") + pack(small, 3) + pack(big, 5)
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def noise(seed, n=900):
    r = random.Random(seed)
    return [r.getrandbits(32) for _ in range(n)]


def test_decode():
    values = noise(1) + [0, 0, 0xFFFFFFFF, 1 << 31]
    assert fingerprint.decode(compress(values)) == values
    with pytest.raises(ValueError):
        fingerprint.decode(compress(values)[:200])


def test_same_names_or_entry(session):
    a = song(session, "Paradisus‐Paradoxum", db_id="musicbrainz:1", db_status="matched")
    b = song(session, "Paradisus-Paradoxum")
    live = song(session, "Paradisus-Paradoxum", variant="live", db_id="musicbrainz:1", db_status="matched")
    entry = song(session, "Other title", "Someone", db_id="musicbrainz:1", db_status="matched")
    song(session, "Other", "Someone", db_id="musicbrainz:2", db_status="doubt")
    song(session, "Third", "X", db_id="musicbrainz:2", db_status="doubt")  # only unsure entries say nothing
    song(session, "Again", "YUI"), song(session, "Again", "Masaru Yokoyama")  # the same title isn't the same song
    session.commit()
    found = duplicates.find(session)
    assert {k: [(d.other, d.why) for d in v] for k, v in found.items()} == {
        a.id: [(b.id, "the same names"), (entry.id, "the same database entry")], b.id: [(a.id, "the same names")],
        entry.id: [(a.id, "the same database entry")]}
    assert live.id not in found and duplicates.find(session) is found  # nothing changed: kept
    b.title = "Renamed"
    session.commit()
    assert b.id not in duplicates.find(session)


def test_same_sound(env, session, monkeypatch):
    """Different names, another start, other files: found by what is stored; a new file is listened to."""
    r = random.Random(5)
    original = noise(2)
    other_upload = noise(3, 200) + [v ^ (1 << r.randrange(32) if r.random() < 0.6 else 0) for v in original[:700]]
    sounds = {"A": original, "B": other_upload, "C": noise(4), "D": original[:100]}
    tracks = {name: song(session, f"Song {name}", name) for name in sounds}
    for name, t in tracks.items():
        make_mp3(env.library_path / f"{name}.mp3")
        session.add(AudioFile(track_id=t.id, path=f"{name}.mp3", format="mp3",
                              fingerprint=None if name == "B" else "200:" + compress(sounds[name])))
    session.commit()
    monkeypatch.setattr(duplicates.fingerprint, "fpcalc_path", lambda configured="": "fpcalc")
    monkeypatch.setattr(duplicates.fingerprint, "fingerprint", lambda path, fpcalc: (200.0, compress(sounds[path.stem])))
    assert duplicates.without_sound(session, env) == [tracks["B"].id]
    report = duplicates.check_sound(session, env)
    assert (report.files, report.pairs, duplicates.without_sound(session, env)) == (4, 1, [])
    a, b = tracks["A"].id, tracks["B"].id
    dup, = duplicates.find(session)[a]
    assert dup.other == b and dup.sound > 0.95 and dup.why.startswith("the same sound (9")
    # not a duplicate: stays so after the next check, and can be taken back
    with TestClient(app) as client:
        assert "Possible duplicate" in client.get(f"/tracks/{a}/row").text
        assert 'data-tab="dup">2<' in client.get("/?status=dup").text
        page = client.get(f"/tracks/{b}").text
        assert 'id="duplicates"' in page and "The same sound" in page and "Not a duplicate" in page
        client.post(f"/tracks/{b}/duplicate/{a}/different")
        session.expire_all()
        duplicates.check_sound(session, env)
        assert duplicates.find(session) == {}
        page = client.get(f"/tracks/{a}").text
        assert "You said it isn't" in page and "Might be a duplicate" in page
        client.post(f"/tracks/{a}/duplicate/{b}/forget")
        assert "Possible duplicate" in client.get(f"/tracks/{a}/row").text
        assert client.post(f"/tracks/{a}/duplicate/{a}/different").status_code == 404
        jobs.wait_idle()
    session.expire_all()
    # another file, or the song is deleted: the pair is gone
    f = session.exec(select(AudioFile).where(AudioFile.track_id == b)).one()
    f.fingerprint = "200:" + compress(noise(9))
    session.commit()
    assert duplicates.check_sound(session, env).pairs == 0 and session.exec(select(DuplicatePair)).all() == []
    duplicates.set_different(session, a, b, True)
    session.commit()
    delete_song(session, tracks["B"])
    session.commit()
    assert session.exec(select(DuplicatePair)).all() == []


def test_silence_is_not_a_sound():
    assert duplicates._alike({1: array("I", [0] * 900), 2: array("I", [0] * 900), 3: array("I", noise(1))}) == {}


def two_uploads(session, env, first_file=True):
    """The same song twice: two uploads in one YouTube playlist, the second one in another playlist too."""
    pl, more = create_playlist(session, "Anime", "https://www.youtube.com/playlist?list=PL1"), create_playlist(session, "More")
    out = []
    for n, vid in enumerate(("aaaaaaaaaa1", "bbbbbbbbbb2")):
        t = song(session, "Paradisus-Paradoxum")
        src = Source(track_id=t.id, external_id=vid, url="u", title=f"Upload {n}")
        session.add(src)
        session.flush()
        t.preferred_source_id = src.id
        session.add(PlaylistEntry(playlist_id=pl.id, track_id=t.id, position=n + 1))
        if n or first_file:
            make_mp3(env.library_path / f"{n}.mp3", 40 + n)
            session.add(AudioFile(track_id=t.id, path=f"{n}.mp3", format="mp3", source_id=src.id))
        out.append(t)
    session.add(PlaylistEntry(playlist_id=more.id, track_id=out[1].id, position=1))
    untracked.compare(session, pl, [{"id": v, "title": "MYTH & ROID - Paradisus-Paradoxum"} for v in ("aaaaaaaaaa1", "bbbbbbbbbb2")])
    session.commit()
    return out


@pytest.mark.parametrize("other_file", [False, True])
@pytest.mark.parametrize("into_second", [False, True])
def test_merge(env, session, other_file, into_second):
    keep, other = reversed(two_uploads(session, env)) if into_second else two_uploads(session, env)
    own, theirs, other_id = keep.preferred_source_id, other.preferred_source_id, other.id
    sizes = {t.id: (env.library_path / audio_file_for(session, t.id).path).stat().st_size for t in (keep, other)}
    with TestClient(app) as client:
        page = client.get(f"/tracks/{keep.id}").text
        assert "Merge into this song" in page and "Use the other song" in page and page.index('id="sources"') < page.index('id="duplicates"')
        client.post(f"/tracks/{keep.id}/merge/{other.id}", data={"use_other_file": str(other_file).lower()})
        jobs.wait_idle()
        session.expire_all()
        assert session.exec(select(Track)).one().id == keep.id and playlist_names_for(session, keep.id) == ["Anime", "More"]
        page = client.get(f"/tracks/{keep.id}").text
        assert "from a merged song" in page and 'id="duplicates"' not in page and "merged" in page
        change = session.exec(select(ChangeLog).where(ChangeLog.field == "merged")).one()
        assert "can&#39;t be undone" in client.post(f"/tracks/{keep.id}/history/{change.action_id}/undo").text
    assert keep.preferred_source_id == own and names_source(session, keep).id == own
    f = audio_file_for(session, keep.id)
    assert f.source_id == (theirs if other_file else own)
    files = [p for p in env.library_path.rglob("*.mp3")]
    assert files == [env.library_path / f.path]
    bigger = files[0].stat().st_size  # (tags were added)
    assert bigger >= sizes[other_id if other_file else keep.id]
    # the other video is still in the YouTube playlist: not offered as a new song
    item, = untracked.listed(session, env)
    assert (item.what, item.song.id, untracked.count(session, env)) == ("replaced", keep.id, 0)


def test_merge_takes_what_is_missing(env, session, monkeypatch):
    """No file: the other one's. unlist: the other video leaves the YouTube playlist that has both. Not while a job runs."""
    from music_organizer import app as app_module
    keep, other = two_uploads(session, env, first_file=False)
    theirs = other.preferred_source_id
    asked = []
    monkeypatch.setattr(app_module, "job_change_youtube", lambda ctx, ids, add, changes: asked.append((add, changes)) or "")
    with TestClient(app) as client:
        monkeypatch.setattr(jobs, "pending_for", lambda tid: {"check"})
        assert "still being worked on" in client.post(f"/tracks/{keep.id}/merge/{other.id}").text
        monkeypatch.undo()
        monkeypatch.setattr(app_module, "job_change_youtube", lambda ctx, ids, add, changes: asked.append((add, changes)) or "")
        client.post(f"/tracks/{keep.id}/merge/{other.id}", data={"unlist": "true"})
        jobs.wait_idle()
    session.expire_all()
    pl = session.exec(select(Playlist).where(Playlist.name == "Anime")).one()
    assert asked == [(False, {pl.id: ["bbbbbbbbbb2"]})] and audio_file_for(session, keep.id).source_id == theirs
