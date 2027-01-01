"""Possible duplicates (services/duplicates.py)."""
import base64
import html
import json
import re
import random
import threading
from array import array

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from conftest import make_mp3
from music_organizer.app import app, job_duplicates
from music_organizer.db.session import get_engine
from music_organizer.db.models import AudioFile, ChangeLog, DuplicatePair, Job, Playlist, PlaylistEntry, Source, Track, Untracked
from music_organizer.metadata import fingerprint
from music_organizer.services import beside, duplicates, jobs
from music_organizer.services import untracked
from music_organizer.sources import youtube_account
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


def test_files_are_listened_to_several_at_once(env, session, monkeypatch):
    """One can't be read, one is renamed on a page meanwhile: the next check tries them again."""
    ids, all_in, threads = {}, threading.Barrier(duplicates.LISTENED_AT_ONCE), set()
    for n in range(6):
        t = song(session, f"Song {n}", "A")
        make_mp3(env.library_path / f"{n}.mp3")
        session.add(AudioFile(track_id=t.id, path=f"{n}.mp3", format="mp3"))
        ids[n] = t.id
    session.commit()

    def listen(path, fpcalc):
        threads.add(threading.current_thread().name)
        if int(path.stem) < duplicates.LISTENED_AT_ONCE:
            all_in.wait(5)  # only together
        if path.stem == "1":
            raise ValueError("damaged")
        if path.stem == "2":
            path.rename(path.with_name("renamed.mp3"))
            with Session(get_engine()) as s:
                s.exec(select(AudioFile).where(AudioFile.track_id == ids[2])).one().path = "renamed.mp3"
                s.commit()
        return 200.0, compress(noise(10 + int(path.stem)))
    monkeypatch.setattr(duplicates.fingerprint, "fpcalc_path", lambda configured="": "fpcalc")
    monkeypatch.setattr(duplicates.fingerprint, "fingerprint", listen)
    monkeypatch.setattr(beside.os, "cpu_count", lambda: 16)
    job = jobs.submit("duplicates", "Listen", job_duplicates)
    jobs.wait_idle(20)
    session.expire_all()
    done = session.get(Job, job)
    assert done.status == "done" and done.message == "4 audio files compared: no pairs with the same sound. Couldn't be read: 1.mp3."
    assert sorted(duplicates.without_sound(session, env)) == sorted([ids[1], ids[2]]) and len(threads) == duplicates.LISTENED_AT_ONCE
    assert not jobs._songs_at_work


def test_same_sound(env, session, monkeypatch):
    """Different names, another start, other files: found by what is stored; a new file is listened to."""
    r = random.Random(5)
    original = noise(2)
    other_source = noise(3, 200) + [v ^ (1 << r.randrange(32) if r.random() < 0.6 else 0) for v in original[:700]]
    sounds = {"A": original, "B": other_source, "C": noise(4), "D": original[:100]}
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
        assert 'id="duplicates"' in page and "Not a duplicate" in page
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


def two_sources(session, env, first_file=True):
    """The same song twice: two sources in one YouTube playlist, the second one in another playlist too."""
    pl, more = create_playlist(session, "Anime", "https://www.youtube.com/playlist?list=PL1"), create_playlist(session, "More")
    out = []
    for n, vid in enumerate(("aaaaaaaaaa1", "bbbbbbbbbb2")):
        t = song(session, "Paradisus-Paradoxum")
        src = Source(track_id=t.id, external_id=vid, url="u", title=f"Source {n}")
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
    keep, other = reversed(two_sources(session, env)) if into_second else two_sources(session, env)
    own, theirs, other_id = keep.preferred_source_id, other.preferred_source_id, other.id
    sizes = {t.id: (env.library_path / audio_file_for(session, t.id).path).stat().st_size for t in (keep, other)}
    with TestClient(app) as client:
        page = client.get(f"/tracks/{keep.id}").text
        assert "Merge Duplicate 1 into this Song" in page and "Merge this Song into Duplicate 1" in page
        dups = page[page.index('id="duplicates"'):page.index("<h3>History</h3>")]
        assert "Use the file of Duplicate 1 instead of the file of this song" in dups and 'class="danger"' not in dups
        assert dups.count("Issues: no DB entry, unconfirmed Data, no cover<") == 2 and "<dt>DB entry:</dt><dd class=\"wide\">none" in dups and page.index('id="sources"') < page.index('id="duplicates"')
        assert "Duplicate 1 becomes part of this song. This song stays in the playlists of both songs. There is no undo." in dups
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
    assert (item.what, item.song.id, untracked.count(session, env)) == ("merged", keep.id, 0)


def test_merge_takes_what_is_missing(env, session, monkeypatch):
    """No Audio File: the song says so in orange, the confirmation shows the file coming from the other one; then it is taken.
    youtube: the other video leaves the YouTube playlist that has both (signed in). Not while a job runs."""
    from music_organizer import app as app_module
    from test_untracked import FakeYouTube, signed_in
    keep, other = two_sources(session, env, first_file=False)
    theirs = other.preferred_source_id
    asked = []
    signed_in(env, monkeypatch)
    with TestClient(app) as client:
        page = client.get(f"/tracks/{keep.id}").text
        dups = page[page.index('id="duplicates"'):page.index("<h3>History</h3>")]
        assert dups.count("Issues: no DB entry, unconfirmed Data, no cover, no file<") == 1 and 'class="danger"' not in dups
        this_way = dups[dups.index(f'action="/tracks/{keep.id}/merge/{other.id}"'):]
        changes = json.loads(html.unescape(re.search(r'data-confirm-changes="([^"]*)"', this_way).group(1)))
        assert changes["cols"] == ["Duplicate 1", "This song"]
        assert ["Audio File", "1.mp3", "none", "1.mp3", None] in changes["rows"]
        sources = next(row for row in changes["rows"] if row[0] == "Sources")
        assert sources[3] == sources[2] + sources[1] == ["MYTH & ROID - Paradisus-Paradoxum"] * 2  # the titles, one each
        pending_for = jobs.pending_for
        monkeypatch.setattr(jobs, "pending_for", lambda tid: {"check"})
        assert "still being worked on" in client.post(f"/tracks/{keep.id}/merge/{other.id}").text
        monkeypatch.setattr(jobs, "pending_for", pending_for)  # (not monkeypatch.undo(): that undoes the temp folders too)
        monkeypatch.setattr(app_module.untracked, "change_on_youtube",
                            lambda s, c, pl, video, add, here, at=None: asked.append((pl.id, video, add)))
        monkeypatch.setattr(youtube_account.http, "get_bytes", FakeYouTube(PL1=[("i1", "aaaaaaaaaa1"), ("i2", "bbbbbbbbbb2")]).get_bytes)
        client.post(f"/tracks/{keep.id}/merge/{other.id}", data={"youtube": "true"})
        jobs.wait_idle()
    session.expire_all()
    pl = session.exec(select(Playlist).where(Playlist.name == "Anime")).one()
    entries = session.exec(select(ChangeLog).where(ChangeLog.field.in_(("merged", f"youtube:{pl.id}:bbbbbbbbbb2")))).all()
    assert asked == [(pl.id, "bbbbbbbbbb2", False)] and len(entries) == 2 and len({e.action_id for e in entries}) == 1
    assert audio_file_for(session, keep.id).source_id == theirs


def test_missing_and_differs(env, session):
    """What the table says about each song: what it lacks, and what differs between two."""
    a, b = two_sources(session, env)
    assert duplicates.issues(session, env, a) == ["no DB entry", "unconfirmed Data", "no cover"]
    assert duplicates.differs(a, b) == []
    b.db_status, b.db_id, b.db_source, b.data_status, b.theme = "matched", "deezer:1", "Deezer", "confident", "OP"
    assert duplicates.issues(session, env, b) == ["no cover"]
    assert duplicates.differs(a, b) == [("Info", "none", "OP"), ("DB entry", "none", "Deezer: Paradisus-Paradoxum · MYTH & ROID")]
    a.user_approved = a.data_approved = True  # nothing missing in the database, nor in the Data
    assert duplicates.issues(session, env, a) == ["no cover"]
    session.rollback()


def test_youtube_plan():
    plan = duplicates.youtube_plan
    # other's video only in P2: the song's video takes its place; both in P1: the other one leaves; P3: you took it out
    assert plan("new", True, {"old": [1, 2, 3]}, {1}, {1, 2}) == {1: {"insert": "", "remove": ["old"]},
                                                                2: {"insert": "new", "remove": ["old"]}}
    assert plan("new", False, {"old": [1, 2]}, {1}, {1, 2}) == {1: {"insert": "", "remove": ["old"]}}  # it can't go in
    assert plan("old", True, {"old": [1]}, {1}, {1}) == {}  # the other's video is the song's now


def test_merge_on_youtube(env, session, monkeypatch):
    """Different YouTube playlists (case 1): the song's video takes the other's place in P2, P1 stays; every step is
    in the merge entry, and the other song's History is under it."""
    from test_untracked import FakeYouTube, signed_in
    keep, other = two_sources(session, env)
    p1 = session.exec(select(Playlist).where(Playlist.name == "Anime")).one()
    p2 = session.exec(select(Playlist).where(Playlist.name == "More")).one()
    p2.origin_url = "https://www.youtube.com/playlist?list=PL2"
    session.delete(session.exec(select(PlaylistEntry).where(PlaylistEntry.track_id == other.id,
                                                            PlaylistEntry.playlist_id == p1.id)).one())
    untracked.compare(session, p1, [{"id": "aaaaaaaaaa1", "title": "x"}])
    untracked.compare(session, p2, [{"id": "x1", "title": "x"}, {"id": "bbbbbbbbbb2", "title": "x"}])
    from music_organizer.services import history
    with history.action(session, other, "edit"):
        other.theme = "OP 1"
    session.commit()
    yt = FakeYouTube(PL1=[("i1", "aaaaaaaaaa1")], PL2=[("i2", "x1"), ("i3", "bbbbbbbbbb2")])
    monkeypatch.setattr(youtube_account.http, "get_bytes", yt.get_bytes)
    signed_in(env, monkeypatch)
    with TestClient(app) as client:
        client.post(f"/tracks/{keep.id}/merge/{other.id}", data={"youtube": "true"})
        jobs.wait_idle()
        page = client.get(f"/tracks/{keep.id}").text
    assert yt.videos("PL1") == ["aaaaaaaaaa1"] and yt.videos("PL2") == ["x1", "aaaaaaaaaa1"]
    session.expire_all()
    rows = session.exec(select(ChangeLog).where(ChangeLog.kind == "youtube")).all()
    assert [(r.new_data["op"], r.new_data["video_id"], r.new_data["position"]) for r in rows] == [
        ("insert", "aaaaaaaaaa1", 1), ("remove", "bbbbbbbbbb2", 1)]
    assert 'From the merged song' in page and "OP 1" in page
    assert [i.row.key for i in untracked.listed(session, env)] == ["x1"] and playlist_names_for(session, keep.id) == ["Anime", "More"]


def test_merge_takes_video_and_cover(env, session):
    """The kept song's video is gone, the other's plays (case 4): it stands in, the names stay. No Cover: the other's."""
    from music_organizer.config import get_data_dir
    keep, other = two_sources(session, env)
    mine = session.get(Source, keep.preferred_source_id)
    mine.alive, mine.video_state = False, "gone"
    (get_data_dir() / "covers").mkdir(parents=True, exist_ok=True)
    (get_data_dir() / f"covers/{other.id}.jpg").write_bytes(b"jpg")
    other.cover_path, other.cover_source = f"covers/{other.id}.jpg", "youtube"
    keep.db_status = other.db_status = "matched"
    keep.db_id = other.db_id = "deezer:1"
    keep.data_status = other.data_status = "confident"
    keep.hinted_fields = ["title"]  # your hints: both songs lack something (rule 2)
    session.commit()
    theirs = other.preferred_source_id
    with TestClient(app) as client:
        client.post(f"/tracks/{keep.id}/merge/{other.id}", data={})
        jobs.wait_idle()
    session.expire_all()
    keep = session.get(Track, keep.id)
    src = session.get(Source, theirs)
    assert keep.preferred_source_id == theirs and src.replacement and names_source(session, keep).id == mine.id
    assert keep.cover_path == f"covers/{keep.id}.jpg" and (get_data_dir() / keep.cover_path).read_bytes() == b"jpg"


def test_merge_takes_the_db_entry(env, session):
    """The kept song has no DB entry, the other one has: it takes it (the confirmation says so); the names stay and
    the Data is judged again. Not one you marked wrong on the kept song."""
    keep, other = two_sources(session, env)
    keep.title, keep.user_approved = "Paradisus Paradoxum", True
    other.db_status, other.db_source, other.db_id, other.db_url = "matched", "Deezer", "deezer:7", "https://deezer/7"
    other.db_previews, other.data_status = {"deezer:7": "Paradisus-Paradoxum · MYTH & ROID"}, "confident"
    keep.db_rejected = ["deezer:7"]  # marked wrong on the kept song: not taken
    assert duplicates.taken_parts(session, keep, other) == []
    keep.db_rejected = []
    session.commit()
    assert duplicates.taken_parts(session, keep, other) == ["database"]
    with TestClient(app) as client:
        page = client.get(f"/tracks/{keep.id}").text
        dups = page[page.index('id="duplicates"'):page.index("<h3>History</h3>")]
        this_way = dups[dups.index(f'action="/tracks/{keep.id}/merge/{other.id}"'):]
        changes = json.loads(html.unescape(re.search(r'data-confirm-changes="([^"]*)"', this_way).group(1)))
        entry = next(row for row in changes["rows"] if row[0] == "DB entry")
        assert entry[2] == "DB approved" and entry[3] == entry[1] != entry[2]
        client.post(f"/tracks/{keep.id}/merge/{other.id}", data={})
        jobs.wait_idle()
    session.expire_all()
    keep = session.get(Track, keep.id)
    assert (keep.db_status, keep.db_id, keep.db_url, keep.user_approved) == ("matched", "deezer:7", "https://deezer/7", False)
    assert keep.title == "Paradisus Paradoxum" and keep.db_previews["deezer:7"] and keep.data_status


def test_merge_fills_in_empty_names(env, session):
    """Names the kept song has none of come from the other one, as hints (locked where the other had them locked);
    its own names stay, and one you locked empty stays empty. The confirmation shows it."""
    keep, other = two_sources(session, env)
    keep.theme, other.theme, keep.locked_fields = "", "ED", ["theme"]  # you said: no Info
    other.series, other.year, other.locked_fields = "Re:ZERO -Starting Life in Another World-", "2016", ["year"]
    session.commit()
    assert duplicates.filled_names(keep, other) == ["series", "year"]
    with TestClient(app) as client:
        page = client.get(f"/tracks/{keep.id}").text
        dups = page[page.index('id="duplicates"'):page.index("<h3>History</h3>")]
        this_way = dups[dups.index(f'action="/tracks/{keep.id}/merge/{other.id}"'):]
        rows = {row[0]: row for row in json.loads(html.unescape(re.search(r'data-confirm-changes="([^"]*)"', this_way).group(1)))["rows"]}
        assert rows["Series"][2:4] == ["none", "Re:ZERO -Starting Life in Another World-"]
        assert rows["Info"][2:4] == ["none", "none"] and rows["Year"][3] == "2016"
        client.post(f"/tracks/{keep.id}/merge/{other.id}", data={})
        jobs.wait_idle()
    session.expire_all()
    keep = session.get(Track, keep.id)
    assert (keep.series, keep.theme, keep.year) == ("Re:ZERO -Starting Life in Another World-", "", "2016")
    assert keep.is_hinted("series") and keep.is_locked("year") and keep.is_locked("theme")


def test_song_from_a_file_keeps_its_names(env, session):
    """The kept song has no video (imported from a file, case 5): the other's stands in for it, and its names still
    come from its file tags, not from the other video's title."""
    from music_organizer.services import naming
    keep, other = two_sources(session, env)
    own = session.get(Source, keep.preferred_source_id)
    keep.preferred_source_id = audio_file_for(session, keep.id).source_id = None
    session.flush()
    session.delete(own)
    keep.file_tags = {"title": "Paradisus-Paradoxum", "artist": "MYTH & ROID"}
    other_video = session.get(Source, other.preferred_source_id)
    other_video.title = "Completely Different - Video Title"
    session.commit()
    with TestClient(app) as client:
        client.post(f"/tracks/{keep.id}/merge/{other.id}", data={})
        jobs.wait_idle()
    session.expire_all()
    keep = session.get(Track, keep.id)
    assert keep.preferred_source_id == other_video.id and session.get(Source, other_video.id).replacement
    d = naming.video_detection(session, keep, env)
    assert (d.source, d.values["title"], d.values["artist"]) == ("file tags", "Paradisus-Paradoxum", "MYTH & ROID")


def test_several_duplicates_are_numbered(env, session):
    """Two duplicates: Duplicate 1 and 2, each with its own buttons; this song picks which one it takes in."""
    a, b = two_sources(session, env)
    c = song(session, "Paradisus-Paradoxum")
    session.commit()
    with TestClient(app) as client:
        page = client.get(f"/tracks/{a.id}").text
    assert ">Duplicate 1</a></strong>" in page and ">Duplicate 2</a></strong>" in page
    assert 'id="mergepick"' in page and 'data-pick="2" hidden' in page
    assert "Merge this Song into Duplicate 2" in page and f'action="/tracks/{c.id}/merge/{a.id}"' in page
    assert "Issues: no video, no DB entry, unconfirmed Data, no cover, no file" in page  # Duplicate 2
