"""The library page and the other big pages: rows built in bulk, the light poll, rows while scrolling, buttons that
only start a job (docs/pages.md)."""
import time
from dataclasses import replace

from conftest import has_action, make_mp3, step
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlmodel import select

import music_organizer.app as app_module
from music_organizer.app import app
from music_organizer.config import load_config, save_config
from music_organizer.db.models import Action, AudioFile, DuplicatePair, Playlist, PlaylistEntry, Source, Track, Untracked, utcnow
from music_organizer.services import edits, history, jobs, rows, untracked, videos
from music_organizer.services.library import audio_file_for, playlists_of, preferred_source


def _library(session, lib):
    """Songs with every kind of source, file and playlist the rows show."""
    yt = Playlist(name="From YouTube", origin_url="https://www.youtube.com/playlist?list=PL1", video_count=3)
    mine = Playlist(name="Mine")
    session.add_all([yt, mine])
    session.commit()
    songs = []
    for i in range(8):
        t = Track(title=f"Song {0 if i == 1 else i}", artist="Artist", db_status="matched" if i % 2 else "")
        session.add(t)
        session.flush()
        a = Source(track_id=t.id, external_id=f"a{i}", url=f"https://youtu.be/a{i}", alive=i != 4)
        b = Source(track_id=t.id, external_id=f"b{i}", url=f"https://youtu.be/b{i}", suggested=i % 3 == 0)
        c = Source(track_id=t.id, external_id=f"c{i}", url=f"https://youtu.be/c{i}", rejected=i % 4 == 0)
        session.add_all([a, b, c])
        session.flush()
        t.preferred_source_id = {0: None, 1: a.id, 2: b.id}.get(i % 3)
        if i % 2 == 0:
            session.add(AudioFile(track_id=t.id, path=f"Artist/Song {i}.opus"))
            if i % 4 == 0:
                (lib / "Artist").mkdir(parents=True, exist_ok=True)
                (lib / f"Artist/Song {i}.opus").write_bytes(b"x")
        session.add(PlaylistEntry(playlist_id=yt.id if i < 5 else mine.id, track_id=t.id, position=i))
        if i == 2:
            session.add(PlaylistEntry(playlist_id=mine.id, track_id=t.id, position=10 + i))
        songs.append(t)
    session.add(Untracked(kind="video", key="a1", playlist_ids=[yt.id]))
    session.add(Untracked(kind="video", key="b2", playlist_ids=[yt.id, mine.id]))
    session.add(Untracked(kind="video", key="c4", playlist_ids=[yt.id]))  # (rejected: not the song's)
    session.add(DuplicatePair(a_id=songs[0].id, b_id=songs[1].id, sound=0.95))
    session.commit()
    return songs


def test_bulk_reads_are_those_of_each_song(env, session):
    songs = _library(session, load_config().library_path)
    pre = rows.prefetch(session, songs)
    for t in songs:
        src = pre.preferred_source(session, t)
        assert src == preferred_source(session, t)
        assert pre.files.get(t.id) == audio_file_for(session, t.id)
        assert pre.playlists[t.id] == playlists_of(session, t.id)
        assert pre.alternatives(t, src) == videos.alternatives(session, t)
        assert pre.places[t.id] == untracked.on_youtube(session, t)


def test_bulk_rows_are_the_rows_of_each_song(env, session):
    songs = _library(session, load_config().library_path)
    c = load_config()
    together = app_module.track_views(session, c, songs)
    assert together == [app_module.track_view(session, c, t) for t in songs]
    assert any(r["has_file"] for r in together) and any(r["dead"] for r in together)
    assert any(r["duplicates"] for r in together) and any(r["left"] or r["missing"] for r in together)


def test_changes_name_the_songs(env, session):
    a, b = Track(title="A", artist="X"), Track(title="B", artist="X")
    session.add_all([a, b])
    session.commit()
    seq = rows.changes.seq()
    edits.set_field(session, a, "title", "A2", origin="manual")
    session.commit()
    assert rows.changes.since(seq) == [a.id]
    seq = rows.changes.seq()
    session.add(Source(track_id=b.id, external_id="v", url="u"))
    session.commit()
    assert rows.changes.since(seq) == [b.id]
    seq = rows.changes.seq()
    jobs.submit_tracks("check", "nothing", lambda ctx, ids: "", [a.id])
    jobs.wait_idle()
    assert rows.changes.since(seq) == [a.id]
    seq = rows.changes.seq()
    session.exec(update(Track).values(db_dirty=True))  # (which songs: unknown)
    session.commit()
    assert rows.changes.since(seq) == "all"
    assert rows.changes.since(rows.changes.seq()) == []


def test_a_change_counts_once_it_is_committed(env, session):
    t = Track(title="A", artist="X")
    session.add(t)
    session.commit()
    seq, writes = rows.changes.seq(), rows.changes.version("track")
    t.title = "B"
    session.flush()  # (a page reading now still sees "A")
    assert rows.changes.since(seq) == [] and rows.changes.version("track") == writes
    session.rollback()
    session.commit()
    assert rows.changes.since(seq) == []  # rolled back: nothing changed
    t.title = "C"
    session.commit()
    assert rows.changes.since(seq) == [t.id] and rows.changes.version("track") > writes


def test_import_count_is_worked_out_again_only_after_a_write(env, session, monkeypatch):
    counted = []
    monkeypatch.setattr(untracked, "count", lambda s, c: counted.append(1) or 7)
    monkeypatch.setattr(app_module, "_untracked_kept", None)
    with TestClient(app):
        assert app_module.untracked_count() == 7
        assert app_module.untracked_count() == 7 and len(counted) == 1
        session.add(Untracked(kind="video", key="v1", playlist_ids=[]))
        session.commit()
        app_module.untracked_count()
        assert len(counted) == 2


def test_poll_sends_the_changed_song_and_builds_no_row(env, session, monkeypatch):
    a, b = Track(title="A", artist="X"), Track(title="B", artist="X")
    session.add_all([a, b])
    session.commit()
    built = []
    real = app_module._track_view
    monkeypatch.setattr(app_module, "_track_view", lambda *args: built.append(1) or real(*args))
    with TestClient(app) as client:
        first = client.get("/library-state?since=0").json()
        assert first["ids"] == [a.id, b.id] and first["counts"][""] == 2
        edits.set_field(session, b, "artist", "Y", origin="manual")
        session.commit()
        state = client.get(f"/library-state?since={first['seq']}").json()
        assert state["changed"] == [b.id] and state["seq"] > first["seq"]
        assert client.get(f"/library-state?since={state['seq']}").json()["changed"] == []
    assert built == []


def test_poll_works_nothing_out_again_while_nothing_changed(env, session, monkeypatch):
    session.add(Track(title="A", artist="X"))
    session.commit()
    lists = []
    real = app_module.library_list
    monkeypatch.setattr(app_module, "library_list", lambda *args: lists.append(1) or real(*args))
    with TestClient(app) as client:
        client.get("/library-state")
        client.get("/library-state")
        assert len(lists) == 1
        session.add(Track(title="B", artist="X"))
        session.commit()
        assert client.get("/library-state").json()["counts"][""] == 2 and len(lists) == 2


def test_rows_come_a_page_at_a_time(env, session, monkeypatch):
    monkeypatch.setattr(app_module, "PAGE_ROWS", 3)
    session.add_all([Track(title=f"Song {i:02}", artist="X") for i in range(8)])
    session.commit()
    with TestClient(app) as client:
        page = client.get("/?sort=title").text
        assert page.count('<tr id="track-') == 3 and 'class="more-rows"' in page
        assert 'hx-get="/library-rows?sort=title&amp;offset=3"' in page
        more = client.get("/library-rows?sort=title&dir=asc&offset=3").text
        assert more.count('<tr id="track-') == 3 and "offset=6" in more and "Song 03" in more
        rest = client.get("/library-rows?sort=title&dir=asc&offset=3&limit=0").text
        assert rest.count('<tr id="track-') == 5 and "more-rows" not in rest
        again = client.get("/?sort=title&limit=6").text  # the rows drawn again after a change: as many as shown
        assert again.count('<tr id="track-') == 6
        assert "Nothing here." in client.get("/?q=qqqqxxxx").text


def test_job_button_answers_without_a_new_page(env, session, monkeypatch):
    t = Track(title="A", artist="X")
    session.add(t)
    session.commit()
    queued = []
    monkeypatch.setattr(jobs, "submit_tracks", lambda kind, label, fn, ids, *a: queued.append((kind, ids)) or 1)
    with TestClient(app) as client:
        r = client.post("/tracks/bulk", data={"ids": [t.id], "action": "db_search"}, headers={"X-LibSync-Quiet": "1"},
                        follow_redirects=False)
        assert r.status_code == 204 and queued == [("check", [t.id])]
        r = client.post("/tracks/bulk", data={"ids": [t.id], "action": "download"}, follow_redirects=False)
        assert r.status_code == 303  # (sent as a form: the page again)
        page = client.get("/").text
    assert 'value="db_search" data-job' in page and 'value="song_delete" data-job' not in page


def test_playlists_overview_counts(env, session):
    songs = _library(session, load_config().library_path)
    with TestClient(app) as client:
        page = client.get("/playlists").text
    # From YouTube: songs 0-4, files on disk for 0 and 4; Mine: 5, 6, 7 and 2, none on disk
    assert "5 songs · 3 not downloaded" in page and "4 songs · 4 not downloaded" in page
    assert len(songs) == 8


def test_big_library_pages_stay_fast(env, session):
    """5000 generated songs: the pages and the poll stay below a set time (they took 20-30 s before)."""
    pl = Playlist(name="All")
    session.add(pl)
    session.commit()
    ids = range(1, 5001)  # (ids given: the songs, then their sources and places, each in one go)
    session.add_all([Track(id=i, title=f"Song {i}", artist=f"Artist {i % 700}", db_status="matched" if i % 3 else "",
                           preferred_source_id=i) for i in ids])
    session.flush()
    session.add_all([Source(id=i, track_id=i, external_id=f"v{i}", url=f"https://youtu.be/v{i}", alive=i % 17 != 0)
                     for i in ids])
    session.add_all([PlaylistEntry(playlist_id=pl.id, track_id=i, position=i) for i in ids])
    session.commit()
    with TestClient(app) as client:
        for url, limit in [("/", 3.0), ("/library-state?since=0", 2.0), ("/playlists", 1.0),
                           (f"/playlists/{pl.id}", 6.0), ("/names", 1.0)]:
            start = time.perf_counter()
            assert client.get(url).status_code == 200
            assert time.perf_counter() - start < limit, url
        start = time.perf_counter()
        client.get("/library-state?since=0")
        assert time.perf_counter() - start < 0.1  # nothing changed: the last answer


def test_names_page_hints_are_worked_out_again_only_after_a_change_of_names(env, session, monkeypatch):
    from music_organizer.services import aliases
    worked = []
    real = aliases.hints
    monkeypatch.setattr(aliases, "hints", lambda s, k: worked.append(k) or real(s, k))
    aliases.add(session, "artist", "Aoi Yuki", ["Yuki Aoi"], "manual")
    session.commit()
    with TestClient(app) as client:
        client.get("/names?kind=artist")
        client.get("/names?kind=artist")
        assert worked == ["artist"]
        aliases.add(session, "artist", "Aoi Yūki", ["悠木碧"], "manual")  # differs only in its long vowel: a hint
        session.commit()
        page = client.get("/names?kind=artist").text
    assert worked == ["artist", "artist"] and "spelled almost the same" in page


def _state(client, status=""):
    state = client.get(f"/library-state?status={status}").json()
    return state["ids"], state["counts"]


def test_filters_pick_the_songs_with_any_of_the_labels(env, session):
    fine = {"db_status": "matched", "data_status": "confident", "cover_path": "x.jpg", "cover_source": "database"}
    songs = {name: Track(title=name, **{**fine, **changed}) for name, changed in {
        "fine": {}, "gone": {}, "blocked": {}, "novideo": {}, "unsure": {"db_status": "doubt"}, "searched": {"db_dirty": True},
        "notindb": {"db_status": "not_found"}, "data": {"data_status": "conflict"},
        "nocover": {"cover_path": None, "cover_source": ""}, "chosen": {"cover_path": None, "cover_source": "none"},
        "unchecked": {}, "filecover": {"cover_source": "file"}, "thumbnail": {"cover_source": "youtube"},
        "kept": {"cover_source": "manual"},
        "notinpl": {}, "stillinpl": {}}.items()}
    session.add_all(songs.values())
    pl = Playlist(name="From YouTube", origin_url="https://www.youtube.com/playlist?list=PL1", video_count=3)
    session.add(pl)
    session.flush()
    for name, t in songs.items():
        if name != "novideo":
            state = name if name in ("gone", "blocked") else ""
            session.add(Source(track_id=t.id, external_id=name, url=f"https://youtu.be/{name}", video_state=state, alive=not state,
                               last_checked=None if name == "unchecked" else utcnow()))
    session.add(PlaylistEntry(playlist_id=pl.id, track_id=songs["notinpl"].id, position=0))
    session.add(Untracked(kind="video", key="stillinpl", playlist_ids=[pl.id]))
    session.commit()
    ids = {name: t.id for name, t in songs.items()}

    def shown(client, status):
        return {name for name, i in ids.items() if i in _state(client, status)[0]}

    with TestClient(app) as client:
        assert shown(client, "") == shown(client, "nonsense") == set(ids)
        assert shown(client, "fix") == {"gone", "blocked", "novideo", "unsure", "searched", "notindb", "data", "nocover",
                                         "notinpl", "stillinpl", "unchecked", "filecover"}
        assert shown(client, "rec") == {"notinpl", "stillinpl"}  # (a link from before)
        assert shown(client, "unsure") == {"unsure"} and shown(client, "unsure,data") == {"unsure", "data"}
        assert shown(client, "nodb") == {"unsure", "searched", "notindb"}
        assert shown(client, "dead") == {"gone", "blocked", "novideo"}  # (a link from before)
        assert shown(client, "nocover") == {"chosen"} and shown(client, "missingcover") == {"nocover"}
        assert shown(client, "thumbnail") == {"thumbnail"} and shown(client, "mycover") == {"kept"}
        assert shown(client, "unchecked") == {"unchecked"} and shown(client, "filecover") == {"filecover"}
        counts = _state(client, "unsure,data")[1]
        assert (counts["filter"], counts["nodb"], counts["inaccessible"], counts["notinpl"]) == (2, 3, 2, 1)
        # the button: its plain name, one label or a whole group by name, several as a number; lit when it filters
        page = client.get("/").text
        assert ">Filter\n" in page and 'summary class="tab "' in page
        assert "Filter: Unsure DB" in client.get("/?status=unsure").text
        assert "Filter: No confirmed DB entry" in client.get("/?status=nodb").text
        page = client.get("/?status=unsure,data").text
        assert "Filter: 2 labels" in page and 'summary class="tab on"' in page


def test_a_filter_group_is_listed_right_above_its_labels():
    """The dropdown indents them under it: another label in between would look like a part of the group."""
    from music_organizer.app import FILTER_GROUPS, FILTERS
    for name, group in FILTER_GROUPS.values():
        part = next(list(labels) for labels in FILTERS.values() if group[0] in labels)
        start = part.index(group[0])
        assert tuple(part[start:start + len(group)]) == group, name


def test_filters_for_hints_and_locks(env, session):
    songs = [Track(id=1, title="plain"), Track(id=2, title="locked", locked_fields=["year"]),
             Track(id=3, title="hinted", hinted_fields=["title"], db_edited=True),
             Track(id=4, title="both", locked_fields=["title"], hinted_fields=["artist"], db_edited=True),
             Track(id=5, title="approved", hinted_fields=["title"], db_edited=True, user_approved=True)]
    session.add_all(songs)
    session.commit()
    with TestClient(app) as client:
        assert set(_state(client, "locked")[0]) == {2, 4} and set(_state(client, "hinted")[0]) == {3, 4, 5}
        assert set(_state(client, "newmarks")[0]) == {3, 4}  # approved: no search would take it out again
        page = client.get("/?status=newmarks").text
        assert "Filter: Unsearched hints / locks" in page
        option = page.split('value="locked"')[1].split("</label>")[0]
        assert "Locked" in option and "#lock" in option


def test_age_restricted_needs_action_only_while_it_cant_be_downloaded(env, session):
    lib = load_config().library_path
    for i in (1, 2):
        session.add(Track(id=i, title=f"Song {i}", user_approved=True, data_approved=True, cover_source="none"))
        session.flush()
        session.add(Source(track_id=i, external_id=f"v{i}", url=f"https://youtu.be/v{i}", video_state="age"))
    session.add(AudioFile(track_id=2, path="Song 2.mp3"))
    lib.mkdir(parents=True, exist_ok=True)
    (lib / "Song 2.mp3").write_bytes(b"x")
    session.commit()
    with TestClient(app) as client:
        assert _state(client, "fix")[0] == _state(client, "age")[0] == [1]


def test_local_only_song_needs_no_video(env, session):
    """Marked by you: a song with its audio file. Nothing is asked of its video; without the file the mark says nothing.
    Undo takes it back."""
    lib = load_config().library_path
    lib.mkdir(parents=True, exist_ok=True)
    for i, name in enumerate(("no video", "gone", "no file", "plays"), start=1):
        session.add(Track(id=i, title=name, user_approved=True, data_approved=True, cover_source="none"))
        session.flush()
        if name != "no file":
            session.add(AudioFile(track_id=i, path=f"{i}.mp3"))
            make_mp3(lib / f"{i}.mp3")
        if name in ("gone", "plays"):
            session.add(Source(track_id=i, external_id=f"v{i}", url=f"https://youtu.be/v{i}", alive=name == "plays",
                               video_state="gone" if name == "gone" else "", last_checked=utcnow()))
    session.commit()
    with TestClient(app) as client:
        assert sorted(_state(client, "fix")[0]) == [1, 2, 3]
        assert has_action(client.get("/tracks/1/row").text, "local_only")
        assert not has_action(client.get("/tracks/3/row").text, "local_only")
        client.post("/tracks/bulk", data={"action": "local_only", "ids": [1, 2, 3, 4]})
        jobs.wait_idle()
        assert sorted(_state(client, "localonly")[0]) == [1, 2, 4] and _state(client, "fix")[0] == [3]
        row = client.get("/tracks/2/row").text
        assert step("Local only") in row and has_action(row, "local_only_off") and 'class="dead"' not in row
        client.post("/tracks/2/act/local_only_off")
        assert sorted(_state(client, "fix")[0]) == [2, 3]
        act = session.exec(select(Action).where(Action.track_id == 1, Action.key == "local_only")).one()
        history.undo(session, act)
        session.commit()
        assert sorted(_state(client, "fix")[0]) == [1, 2, 3]
        client.post("/tracks/1/act/local_only")
        jobs.wait_idle()
        path = session.exec(select(AudioFile.path).where(AudioFile.track_id == 1)).one()
        (lib / path).unlink()
        rows.changes.touch([1])
        assert sorted(_state(client, "fix")[0]) == [1, 2, 3]


def test_number_at_library_is_unresolved_or_not_downloaded(env, session, monkeypatch):
    monkeypatch.setattr(app_module, "_library_kept", None)
    session.add_all([Track(id=i, title=f"Song {i}", user_approved=True, data_approved=True, cover_source="none") for i in (1, 2)])
    session.commit()
    with TestClient(app) as client:
        assert client.get("/library-state").json()["counts"]["fix"] == app_module.library_count() == 2  # no video
        assert 'title="2 songs with an unresolved state or not downloaded">2<' in client.get("/names").text
        session.add(Source(track_id=1, external_id="v1", url="https://youtu.be/v1", last_checked=utcnow()))
        session.commit()  # (its state is fine now, but it isn't downloaded)
        app_module._library_kept = None
        assert client.get("/library-state").json()["counts"]["fix"] == 1 and app_module.library_count() == 2
        make_mp3(load_config().library_path / "1.mp3")
        session.add(AudioFile(track_id=1, path="1.mp3"))
        session.commit()
        app_module._library_kept = (*app_module._library_kept[:2], 0.0, app_module._library_kept[3])  # (worked out at once)
        page = client.get("/jobs").text  # the jobs panel keeps it up to date
        assert 'title="1 song with an unresolved state or not downloaded">1<' in page and 'id="library-badge" class="navcount" hx-swap-oob="true"' in page


def test_numbers_follow_the_file_type_setting_at_once(env, session, monkeypatch):
    """The Format label comes from a setting: changing it writes nothing to the database."""
    monkeypatch.setattr(app_module, "_library_kept", None)
    make_mp3(load_config().library_path / "1.mp3")
    session.add(Track(id=1, title="Song", user_approved=True, data_approved=True, cover_source="none"))
    session.flush()
    session.add_all([Source(track_id=1, external_id="v1", url="https://youtu.be/v1", last_checked=utcnow()),
                     AudioFile(track_id=1, path="1.mp3")])
    session.commit()
    with TestClient(app) as client:
        for file_type, n in (("mp3", 0), ("opus", 1), ("mp3", 0)):
            save_config(replace(load_config(), audio_format=file_type))
            assert app_module.library_count() == n
            assert client.get("/library-state").json()["counts"]["fix"] == n
