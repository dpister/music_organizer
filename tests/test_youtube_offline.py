"""Changes in your YouTube playlists without an internet connection: one song isn't started, several wait
(docs/connection.md, docs/youtube-account.md)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select
from test_connection import net  # noqa: F401 - a fixture
from test_other_channels import text
from test_outage_window import Ctx, asked, down  # noqa: F401 - asked, down: fixtures
from test_untracked import A, B, C, entry, gone, linked, signed_in, song  # noqa: F401 - gone, linked: fixtures
from test_youtube_first import act_on, everything

from music_organizer import app as app_module
from music_organizer.db.models import Action, Playlist, Untracked
from music_organizer.services import connection, history, jobs, outages, untracked
from music_organizer.services.library import playlist_names_for
from music_organizer.sources import youtube_account


@pytest.fixture
def line(linked, net, monkeypatch):  # noqa: F811
    """cut(): the connection is lost; back(): it is there again. lose: methods whose next change is made, but its answer
    gets lost with the connection."""
    _t, _pl, yt = linked

    class Line:
        dead, lose = False, set()

        def cut(self):
            self.dead, net.up = True, False

        def back(self):
            self.dead, net.up = False, True
    self, real = Line(), yt.get_bytes

    def get_bytes(url, *a, **kw):
        if self.dead:
            raise OSError("offline")
        answer = real(url, *a, **kw)
        if (method := kw.get("method")) in self.lose:
            self.lose = self.lose - {method}
            self.cut()
            raise OSError("offline")
        return answer
    monkeypatch.setattr(youtube_account.http, "get_bytes", get_bytes)
    return self


@pytest.fixture
def two(session, env, linked):  # noqa: F811
    """Two songs in the YouTube playlist."""
    t, pl, yt = linked
    other = song(session, env, B, "Somebody - Something Else")
    yt.playlists["PL1"].append(("i3", B))
    untracked.compare(session, pl, [entry("x1", "One - Uno"), entry(A, "LiSA - Gurenge"), entry(B, "Somebody - Something Else")])
    session.commit()
    return [t, other], pl, yt


@pytest.mark.parametrize("what", ["remove", "delete", "local_only"])
def test_one_song_is_refused(env, session, linked, line, what):  # noqa: F811
    t, pl, yt = linked
    before = everything(session, env)
    line.cut()
    with TestClient(app_module.app) as client:
        act_on(client, session, what, t, pl)
        panel = text(client, "/jobs")
    assert connection.MESSAGE in panel and everything(session, env) == before and yt.calls == []


def _remove(client, songs, pl):
    client.post("/tracks/bulk-playlist", data={"playlist_id": pl.id, "ids": [t.id for t in songs], "member": "false",
                                               "youtube": "true"})
    jobs.wait_idle()


def _wait(line, monkeypatch):  # noqa: F811
    """You choose Wait; the connection is back a moment later."""
    questions = []

    def decide(self, trouble):
        questions.append(set(trouble))
        line.back()
        return True
    monkeypatch.setattr(outages.Watch, "decide", decide)
    return questions


def test_several_wait_and_go_on(env, session, two, line, monkeypatch):  # noqa: F811
    songs, pl, yt = two
    questions = _wait(line, monkeypatch)
    line.cut()
    with TestClient(app_module.app) as client:
        _remove(client, songs, pl)
    session.expire_all()
    assert questions == [{outages.OFFLINE}] and yt.videos() == ["x1"]
    assert [playlist_names_for(session, t.id) for t in songs] == [[], []]


def test_several_are_stopped(env, session, two, line, monkeypatch):  # noqa: F811
    songs, pl, yt = two
    before, there = everything(session, env), yt.videos()

    def stop(self, trouble):
        self.ctx.status = "cancelled"
        return False
    monkeypatch.setattr(outages.Watch, "decide", stop)
    line.cut()
    with TestClient(app_module.app) as client:
        _remove(client, songs, pl)
        assert 'class="job cancelled"' in text(client, "/jobs")
    assert everything(session, env) == before and yt.videos() == there


def test_a_change_whose_answer_got_lost(env, session, two, line, monkeypatch):  # noqa: F811
    """YouTube made it: it isn't made twice, and the History knows it (an Undo puts it back)."""
    songs, pl, yt = two
    questions = _wait(line, monkeypatch)
    line.lose = {"DELETE"}
    with TestClient(app_module.app) as client:
        _remove(client, songs, pl)
    session.expire_all()
    assert len(questions) == 1 and yt.videos() == ["x1"] and yt.calls.count("DELETE") == 2
    acts = session.exec(select(Action).where(Action.key == "playlist_remove")).all()
    assert len(acts) == 2 and all(len(history.youtube_steps(session, a)) == 1 for a in acts)


def _still_there(session, pl, *vids):
    """Videos of the YouTube playlist that LibSync has no song for."""
    rows = [Untracked(kind="video", key=v, title=v, playlist_ids=[pl.id]) for v in vids]
    session.add_all(rows)
    session.commit()
    return [r.id for r in rows]


def test_delete_from_untracked(env, session, linked, line, monkeypatch):  # noqa: F811
    _t, pl, yt = linked
    yt.playlists["PL1"] += [("i8", C), ("i9", B)]
    ids = _still_there(session, pl, C, B)
    line.cut()
    with pytest.raises(jobs.JobRefused, match="No internet connection"):
        app_module.job_delete_untracked(Ctx(), ids[:1])
    questions = _wait(line, monkeypatch)
    app_module.job_delete_untracked(Ctx(), ids)
    assert questions == [{outages.OFFLINE}] and yt.videos() == ["x1", A]


def test_replace_on_youtube(env, session, gone, net, monkeypatch):  # noqa: F811
    t, found, yt = gone
    signed_in(env, monkeypatch)
    net.up = False
    with TestClient(app_module.app) as client:
        window = client.post(f"/tracks/{t.id}/picker/{found.id}/youtube")
        assert connection.MESSAGE in window.text
    assert app_module.run_song_action("video_youtube", t) == connection.MESSAGE
    with pytest.raises(jobs.JobRefused):
        app_module.job_replace_on_youtube(Ctx(), [t.id])
    session.expire_all()
    assert t.preferred_source_id != found.id and yt.calls == []
    assert session.exec(select(Playlist)).one()
