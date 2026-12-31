"""The sign-in ends while a job changes YouTube: LibSync asks you to sign in again (services/sign_in.py)."""
import time
import urllib.error

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from music_organizer.app import app
from music_organizer.db.models import Action, Job, Track
from music_organizer.services import history, jobs, outages, sign_in, untracked
from music_organizer.services.library import add_to_playlist, create_playlist, playlist_names_for
from music_organizer.sources import youtube_account
from test_other_channels import listed_in, other_video, text
from test_untracked import A, FakeYouTube, entry, linked, signed_in, song  # noqa: F401 - linked is a fixture
from test_youtube_first import everything


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(outages, "TICK", 0.01)
    monkeypatch.setattr(sign_in, "_cancelled_up_to", 0)
    yield
    assert sign_in._open is None


def waiting(n=1):
    """Until n jobs wait for the answer: their ids."""
    end = time.monotonic() + 20
    while time.monotonic() < end:
        if (q := sign_in._open) is not None and len(q.jobs) >= n:
            return list(q.jobs)
        time.sleep(0.01)
    raise TimeoutError("no job asked")


def sign_in_again(yt, foreign=()):
    """What Google's page and youtube_account.finish leave behind."""
    yt.ended = False
    youtube_account._save({"client_id": "one", "refresh_token": "RT2", "foreign": list(foreign)})



def test_sign_in_again_goes_on(env, session, linked):  # noqa: F811
    t, pl, yt = linked
    yt.ended = True
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/playlist/{pl.id}", data={"youtube": "true"})
        job_id, = waiting()
        window = text(client, f"/sign-in-window/{job_id}")
        assert "Your YouTube sign-in has ended" in window and "1 song left" in window and "Sign in again" in window
        assert f'data-window="/sign-in-window/{job_id}"' in client.get("/jobs").text
        asked = client.get("/app/health").json()["question"]
        assert asked["title"] == sign_in.TITLE and "cancelled in 2 minutes" in asked["text"]
        assert 0 < sign_in.state(job_id)["seconds"] <= 120
        client.post(f"/sign-in-window/{job_id}", data={"choice": "sign_in"})
        assert sign_in.state(job_id)["seconds"] > 14 * 60 and "Sign in on Google's page" in text(client, f"/sign-in-window/{job_id}")
        client.get("/app/youtube/callback?error=access_denied&state=x")  # it didn't work: the window stays and says so
        assert "The sign-in didn't work" in text(client, f"/sign-in-window/{job_id}")
        assert playlist_names_for(session, t.id) == ["Mine"] and yt.videos() == ["x1", A]
        sign_in_again(yt)
        jobs.wait_idle()
        assert client.get(f"/sign-in-window/{job_id}").text == "" and client.get("/app/health").json()["question"] is None
        assert "1 song removed from “Mine”" in text(client, "/jobs")
    session.expire_all()
    assert playlist_names_for(session, t.id) == [] and yt.videos() == ["x1"]


@pytest.mark.parametrize("timer", [True, False])
@pytest.mark.parametrize("what", ["playlist", "delete", "replace", "untracked"])
def test_cancel_changes_nothing(env, session, linked, monkeypatch, what, timer):  # noqa: F811
    t, pl, yt = linked
    if what == "replace":
        other_video(session, t)
    if what == "untracked":
        row = listed_in(session, pl.id)
        yt.playlists["PL1"].append(("z", "zzzzzzzzzz9"))
    yt.ended = True
    monkeypatch.setattr(youtube_account, "_access", ("", 0.0))
    if timer:
        monkeypatch.setattr(outages, "ASK_FOR", 0.1)
    before, there = everything(session, env), yt.videos()
    with TestClient(app) as client:
        path, data = {"playlist": (f"/tracks/{t.id}/playlist/{pl.id}", {"youtube": "true"}),
                      "delete": (f"/tracks/{t.id}/delete", {"keep_file": "false", "keep_video": "false"}),
                      "replace": ("/tracks/bulk", {"action": "video_youtube", "ids": [t.id]}),
                      "untracked": ("/import/untracked/delete", {"ids": [row]} if what == "untracked" else {})}[what]
        client.post(path, data=data)
        if not timer:
            job_id, = waiting()
            client.post(f"/sign-in-window/{job_id}", data={"choice": "cancel"})
        jobs.wait_idle()
        panel = text(client, "/jobs")
    assert everything(session, env) == before and yt.videos() == there
    assert 'class="job cancelled"' in panel and sign_in.CANCELLED in panel
    assert ("1 song not done, unchanged in LibSync and on YouTube." in panel) == (what != "untracked")


def test_ended_between_two_playlists(env, session, linked):  # noqa: F811
    """Signed in again: the rest, as one History entry. The sign-in is another channel's now: its playlists only."""
    t, mine, yt = linked
    for n, name in ((2, "More"), (3, "Others")):
        pl = create_playlist(session, name, f"https://www.youtube.com/playlist?list=PL{n}")
        add_to_playlist(session, pl.id, t.id)
        untracked.compare(session, pl, [entry(A, "LiSA - Gurenge")])
        yt.playlists[f"PL{n}"] = [(f"m{n}", A)]
    session.commit()
    real, removed = yt.get_bytes, []

    def ends(url, *a, **kw):
        if kw.get("method") == "DELETE":
            removed.append(url)
            if len(removed) == 2:
                yt.ended = True
                raise urllib.error.HTTPError(url, 401, "no", None, None)
        return real(url, *a, **kw)
    kept = youtube_account.http.get_bytes
    youtube_account.http.get_bytes = ends
    try:
        with TestClient(app) as client:
            client.post(f"/tracks/{t.id}/act/local_only", data={"youtube": "true"})
            waiting()
            assert (yt.videos("PL1"), yt.videos("PL2")) == (["x1"], [A])
            with untracked.playlist_lock(mine.id):  # not held while it waits
                pass
            sign_in_again(yt, foreign=["PL3"])
            jobs.wait_idle()
            assert "“Others”" in text(client, "/jobs")
    finally:
        youtube_account.http.get_bytes = kept
    session.expire_all()
    assert session.get(Track, t.id).local_only and (yt.videos("PL2"), yt.videos("PL3")) == ([], [A])
    act = session.exec(select(Action).where(Action.key == "local_only")).one()
    assert len(history.youtube_steps(session, act)) == 2


def test_one_answer_for_all_jobs(env, session, linked):  # noqa: F811
    """Two jobs wait, a third is behind them: Cancel ends all three, asked once. A later job asks again."""
    t, pl, yt = linked
    songs = [song(session, env, f"bbbbbbbbbb{n}", f"Band - Song {n}", with_file=False) for n in range(1, 5)]
    session.commit()
    yt.ended = True
    off = {"playlist_id": pl.id, "youtube": "true"}
    with TestClient(app) as client:
        client.post("/tracks/bulk-playlist", data=off | {"ids": [songs[0].id, songs[1].id]})  # long lane
        client.post("/tracks/bulk-playlist", data=off | {"ids": [songs[2].id]})  # quick lane
        client.post("/tracks/bulk-playlist", data=off | {"ids": [songs[3].id]})  # behind it
        first = waiting(2)
        client.post(f"/sign-in-window/{first[0]}", data={"choice": "cancel"})
        jobs.wait_idle()
        session.expire_all()
        assert [j.status for j in session.exec(select(Job).where(Job.kind == "youtube"))] == ["cancelled"] * 3
        assert all(playlist_names_for(session, s.id) == ["Mine"] for s in songs)
        client.post("/tracks/bulk-playlist", data=off | {"ids": [songs[3].id]})
        waiting()
        sign_in_again(yt)
        jobs.wait_idle()
    assert playlist_names_for(session, songs[3].id) == []


def test_stopped_while_it_waits(env, session, linked):  # noqa: F811
    t, pl, yt = linked
    yt.ended = True
    before = everything(session, env)
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/playlist/{pl.id}", data={"youtube": "true"})
        job_id, = waiting()
        window = client.get(f"/sign-in-window/{job_id}").text
        assert "data-must" in window and "Close" not in window  # only an answer closes it
        client.post(f"/jobs/{job_id}/stop")
        jobs.wait_idle()
    assert everything(session, env) == before
