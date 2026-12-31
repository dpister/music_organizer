"""Actions with YouTube ticked: first YouTube, then LibSync. What YouTube doesn't do leaves the song as it is here."""
import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from music_organizer import app as app_module
from music_organizer.app import app
from music_organizer.db.models import Action, AudioFile, Playlist, PlaylistEntry, Source, Track
from music_organizer.services import duplicates, history, jobs, outages, sign_in, untracked
from music_organizer.services.library import add_to_playlist, create_playlist, playlist_names_for
from music_organizer.sources import youtube_account
from test_other_channels import text
from test_untracked import A, B, FakeYouTube, entry, linked, signed_in, song  # noqa: F401 - linked is a fixture


def everything(session, env):
    """The songs, their playlists, files, sources and History."""
    session.expire_all()
    rows = {m.__name__: sorted(str(sorted(r.model_dump().items())) for r in session.exec(select(m)))
            for m in (Track, PlaylistEntry, AudioFile, Source, Action)}
    return rows | {"files": sorted(str(p) for p in env.library_path.rglob("*.mp3"))}


def no_connection(yt, monkeypatch):
    def down(url, *a, **kw):
        raise OSError("offline")
    monkeypatch.setattr(youtube_account.http, "get_bytes", down)


def quota(yt, monkeypatch):
    yt.refuse |= dict.fromkeys(("GET", "POST", "DELETE"), "quotaExceeded")


def refused(yt, monkeypatch):
    yt.refuse |= dict.fromkeys(("POST", "DELETE"), "forbidden")


def sign_in_ended(yt, monkeypatch):  # nobody answers the sign-in window (tests/test_sign_in_window.py)
    yt.ended = True
    monkeypatch.setattr(outages, "ASK_FOR", 0.05)
    monkeypatch.setattr(outages, "TICK", 0.01)


def act_on(client, session, what, t, pl):
    if what == "remove":
        client.post(f"/tracks/{t.id}/playlist/{pl.id}", data={"youtube": "true"})
    elif what == "delete":
        client.post(f"/tracks/{t.id}/delete", data={"keep_file": "false", "keep_video": "false"})
    elif what == "local_only":
        client.post(f"/tracks/{t.id}/act/local_only", data={"youtube": "true"})
    elif what == "merge":
        other = session.exec(select(Track).where(Track.id != t.id)).one()
        client.post(f"/tracks/{other.id}/merge/{t.id}", data={"youtube": "true"})
    elif what == "undo":
        act = session.exec(select(Action).order_by(Action.id.desc())).first()
        client.post(f"/tracks/{t.id}/history/{act.id}/undo", data={"youtube": "true"})
    jobs.wait_idle()


WHY = {no_connection: "can't be reached right now", quota: "The YouTube Data API limit is used up for today",
       refused: "“Mine”: YouTube answered: forbidden", sign_in_ended: sign_in.CANCELLED}


@pytest.mark.parametrize("trouble", WHY)
@pytest.mark.parametrize("what", ["remove", "add", "delete", "local_only", "local_only_off", "merge", "undo"])
def test_youtube_fails_nothing_changes(env, session, linked, monkeypatch, what, trouble):  # noqa: F811
    t, pl, yt = linked
    if what == "merge":
        song(session, env, B, "Somebody - Something Else")
        session.commit()
    with TestClient(app) as client:
        if what in ("add", "undo"):
            act_on(client, session, "remove", t, pl)
        elif what == "local_only_off":
            act_on(client, session, "local_only", t, pl)
        jobs.wait_idle()
        client.post("/jobs/clear")
        before, there = everything(session, env), yt.videos()
        trouble(yt, monkeypatch)
        if what == "add":
            client.post(f"/tracks/{t.id}/playlist/{pl.id}", data={"member": "true", "youtube": "true"})
        elif what == "local_only_off":
            client.post(f"/tracks/{t.id}/act/local_only_off", data={"youtube": "true"})
        else:
            act_on(client, session, what, t, pl)
        jobs.wait_idle()
        panel = text(client, "/jobs")
    assert everything(session, env) == before and yt.videos() == there
    assert WHY[trouble] in panel
    if trouble is sign_in_ended:
        assert "1 song not done, unchanged" in panel and 'class="job cancelled"' in panel
    else:
        assert "Nothing changed for “" in panel and 'class="job failed"' in panel


@pytest.mark.parametrize("what", ["remove", "delete", "local_only"])
def test_the_song_waits_for_youtube(env, session, linked, monkeypatch, what):  # noqa: F811
    """While YouTube is asked, the song is as before and shows that a job works on it."""
    t, pl, _yt = linked
    seen, real = [], untracked.change_on_youtube

    def look(s, *a, **kw):
        with TestClient(app) as inner:
            seen.append((playlist_names_for(s, t.id), "Working…" in inner.get(f"/tracks/{t.id}/row").text,
                         "Working…" in inner.get(f"/playlists/{pl.id}").text))
        return real(s, *a, **kw)
    monkeypatch.setattr(untracked, "change_on_youtube", look)
    with TestClient(app) as client:
        act_on(client, session, what, t, pl)
    assert seen == [(["Mine"], True, True)]


def test_half_done(env, session, linked):  # noqa: F811
    """In two playlists, the second one refuses: LibSync keeps the song, says which playlist changed, and the History
    has the step. Again, when YouTube works: the rest."""
    t, mine, yt = linked
    more = create_playlist(session, "More", "https://www.youtube.com/playlist?list=PL2")
    add_to_playlist(session, more.id, t.id)
    untracked.compare(session, more, [entry(A, "LiSA - Gurenge")])
    session.commit()
    yt.playlists["PL2"] = [("m1", A)]
    real, tried = yt.get_bytes, []

    def second_refused(url, *a, **kw):
        if kw.get("method") == "DELETE":
            tried.append(url)
            if len(tried) == 2:
                yt.refuse["DELETE"] = "forbidden"
        return real(url, *a, **kw)
    youtube_account.http.get_bytes, kept = second_refused, youtube_account.http.get_bytes
    try:
        with TestClient(app) as client:
            act_on(client, session, "local_only", t, mine)
            assert "Only partly done, unchanged in LibSync: “Gurenge”: changed in “Mine”, not in “More”" in text(client, "/jobs")
            session.expire_all()
            assert not session.get(Track, t.id).local_only and (yt.videos("PL1"), yt.videos("PL2")) == (["x1"], [A])
            act = session.exec(select(Action).where(Action.key == "local_only")).one()
            assert [s["playlist_id"] for s in history.youtube_steps(session, act)] == [mine.id]
            yt.refuse.clear()
            act_on(client, session, "local_only", t, mine)
    finally:
        youtube_account.http.get_bytes = kept
    session.expire_all()
    assert session.get(Track, t.id).local_only and yt.videos("PL2") == []


def test_what_youtube_need_not_do_is_done_all_the_same(env, session, linked):  # noqa: F811
    """Selected songs, one without a video on YouTube: it is added here, the others aren't when YouTube refuses."""
    t, pl, yt = linked
    here = create_playlist(session, "Another", "https://www.youtube.com/playlist?list=PL2")
    src = Source(track_id=0, platform="soundcloud", external_id="sc1", url="https://soundcloud.com/x/y", title="Only here")
    other = Track(title="Only here")
    session.add(other)
    session.flush()
    src.track_id = other.id
    session.add(src)
    session.commit()
    yt.playlists["PL2"] = []
    yt.refuse["POST"] = "forbidden"
    with TestClient(app) as client:
        client.post("/tracks/bulk-playlist", data={"playlist_id": here.id, "ids": [t.id, other.id], "member": "true", "youtube": "true"})
        jobs.wait_idle()
        panel = text(client, "/jobs")
    assert "1 song added to “Another”." in panel and "Nothing changed for “Gurenge”" in panel
    session.expire_all()
    assert playlist_names_for(session, t.id) == ["Mine"] and playlist_names_for(session, other.id) == ["Another"]


def test_an_undo_that_is_no_longer_possible_leaves_youtube_alone(env, session, linked):  # noqa: F811
    t, pl, yt = linked
    with TestClient(app) as client:
        act_on(client, session, "remove", t, pl)
        act = session.exec(select(Action).where(Action.key == "playlist_remove")).one()
        client.post(f"/tracks/{t.id}/playlist/{pl.id}", data={"member": "true", "youtube": "false"})  # by hand since
        calls = len(yt.calls)
        r = client.post(f"/tracks/{t.id}/history/{act.id}/undo", data={"youtube": "true"}, follow_redirects=False)
        jobs.wait_idle()
    assert "error=" in r.headers["location"] and len(yt.calls) == calls and yt.videos() == ["x1"]


def test_a_merge_changed_meanwhile(env, session, linked, monkeypatch):  # noqa: F811
    """The other song is gone when the job runs: nothing is done."""
    t, _pl, yt = linked
    other = song(session, env, B, "Somebody - Something Else")
    session.commit()
    submit = jobs.submit_tracks

    def late(*a, **kw):
        with app_module._session() as s:
            app_module.delete_song(s, s.get(Track, t.id))
            s.commit()
        return submit(*a, **kw)
    monkeypatch.setattr(jobs, "submit_tracks", late)
    with TestClient(app) as client:
        client.post(f"/tracks/{other.id}/merge/{t.id}", data={"youtube": "true"})
        jobs.wait_idle()
        assert "the other song is gone" in text(client, "/jobs")
    assert yt.calls == [] and session.exec(select(Action).where(Action.key == "dup_merge")).all() == []
