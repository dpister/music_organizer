"""Playlists of another channel than the one signed in: every action on YouTube leaves them alone, says so before and after,
and changes yours all the same."""
import html

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from music_organizer import app as app_module
from music_organizer.app import app
from music_organizer.config import load_config
from music_organizer.db.models import Action, Playlist, Source, Track, Untracked
from music_organizer.services import jobs, untracked
from music_organizer.services.library import add_to_playlist, create_playlist
from music_organizer.sources import youtube_account
from test_untracked import A, B, FakeYouTube, entry, signed_in, song


@pytest.fixture
def two(session, env, monkeypatch):
    """A song in a playlist of another channel and in yours; its video is in both on YouTube."""
    t = song(session, env)
    theirs = create_playlist(session, "Theirs", "https://www.youtube.com/playlist?list=PL2")
    session.commit()
    mine = session.exec(select(Playlist).where(Playlist.name == "Mine")).one()
    add_to_playlist(session, theirs.id, t.id)
    for pl in (theirs, mine):
        untracked.compare(session, pl, [entry(A, "LiSA - Gurenge")])
    session.commit()
    yt = FakeYouTube(PL1=[("m1", A)], PL2=[("t1", A)])
    monkeypatch.setattr(youtube_account.http, "get_bytes", yt.get_bytes)
    signed_in(env, monkeypatch)
    only(["PL2"])
    return t, mine, theirs, yt


def only(foreign, editable=("PL1",)):
    youtube_account._save({"client_id": "one", "refresh_token": "RT", "problem": "", "editable": list(editable),
                           "foreign": list(foreign)})


def other_video(session, t):
    """The song has another video now; both playlists still have the old one."""
    new = Source(track_id=t.id, external_id=B, url="https://www.youtube.com/watch?v=" + B, title="Gurenge (Audio)")
    session.add(new)
    session.flush()
    t.preferred_source_id = new.id
    session.commit()


def text(client, path):
    return html.unescape(html.unescape(client.get(path).text))


LEFT = "Not changed, because it doesn't belong to your channel: “Theirs”."


def test_local_only_and_back(session, two):
    t, _mine, _theirs, yt = two
    with TestClient(app) as client:
        assert "It doesn't belong to your channel." in text(client, f"/tracks/{t.id}/row")
        client.post(f"/tracks/{t.id}/act/local_only", data={"youtube": "true"})
        jobs.wait_idle()
        assert (yt.videos("PL1"), yt.videos("PL2")) == ([], [A])
        assert "1 video removed from" in text(client, "/jobs") and LEFT in text(client, "/jobs")


@pytest.mark.parametrize("bulk", [False, True])
def test_delete_song(session, two, bulk):
    t, _mine, theirs, yt = two
    drop = {"keep_file": "true", "keep_video": "false"}
    with TestClient(app) as client:
        assert "Always kept in" in text(client, f"/tracks/{t.id}") and "Always kept in playlists" in text(client, "/")
        client.post(*(("/tracks/bulk",) if bulk else (f"/tracks/{t.id}/delete",)),
                    data=drop | ({"action": "song_delete", "ids": [t.id]} if bulk else {}))
        jobs.wait_idle()
        assert (yt.videos("PL1"), yt.videos("PL2")) == ([], [A]) and LEFT in text(client, "/jobs")
    session.expire_all()
    assert session.exec(select(Untracked)).one().playlist_ids == [theirs.id]  # still listed for it


@pytest.mark.parametrize("bulk", [False, True])
def test_replace_video(env, session, two, bulk):
    t, _mine, _theirs, yt = two
    other_video(session, t)
    with TestClient(app) as client:
        assert "Not changed: “Theirs”. It doesn't belong to your channel." in text(client, f"/tracks/{t.id}")
        assert "Playlists that don't belong to your channel aren't changed." in text(client, "/")
        if bulk:
            client.post("/tracks/bulk", data={"action": "video_youtube", "ids": [t.id]})
            jobs.wait_idle()
            page = text(client, "/jobs")
            assert "Replaced the videos of 1/1 songs" in page and LEFT in page and "Not done" not in page
        else:
            assert "error=" not in client.post(f"/tracks/{t.id}/do/video_youtube", follow_redirects=False).headers["location"]
        assert (yt.videos("PL1"), yt.videos("PL2")) == ([B], [A])
        # now only theirs has the old video: greyed out, and nothing is tried
        assert "Not possible now: it isn't a playlist of the channel" in text(client, f"/tracks/{t.id}")
        yt.calls.clear()
        client.post("/tracks/bulk", data={"action": "video_youtube", "ids": [t.id]})
        jobs.wait_idle()
        assert yt.calls == []


def test_undo_on_youtube(session, two):
    """Signed in with another channel since: what was done in the other one's playlist isn't undone there."""
    t, _mine, _theirs, yt = two
    only([], ["PL1", "PL2"])
    with TestClient(app) as client:
        client.post(f"/tracks/{t.id}/act/local_only", data={"youtube": "true"})
        jobs.wait_idle()
        assert (yt.videos("PL1"), yt.videos("PL2")) == ([], [])
        act = session.exec(select(Action).where(Action.key == "local_only")).one()
        only(["PL2"])
        e = {"youtube": [r for r in app_module.history.rows_of(session, act) if r.kind == "youtube"], "label": "x", "loads": {}, "a": act}
        ask = html.unescape(str(app_module.ask_undo(e, app_module.youtube_access(load_config()))))
        assert "(1 change to your playlists)" in ask and "Theirs" in ask
        client.post(f"/tracks/{t.id}/history/{act.id}/undo", data={"youtube": "true"})
        jobs.wait_idle()
        assert (yt.videos("PL1"), yt.videos("PL2")) == ([A], []) and LEFT in text(client, "/jobs")
        session.expire_all()
        assert not session.get(Track, t.id).local_only
        only(["PL1", "PL2"], [])
        ask = html.unescape(str(app_module.ask_undo(e, app_module.youtube_access(load_config()))))
        assert "they aren't playlists of the channel" in ask


def listed_in(session, *ids, key="zzzzzzzzzz9"):
    row = Untracked(kind="video", key=key, title="Some Song " + key[0], playlist_ids=list(ids), entry={})
    session.add(row)
    session.commit()
    return row.id


def test_delete_an_untracked_video(session, two):
    """The other channel's playlist comes first: yours is changed all the same, and so are the videos after it."""
    _t, mine, theirs, yt = two
    yt.playlists["PL1"] += [("m2", "zzzzzzzzzz9"), ("m3", "yyyyyyyyyy8")]
    yt.playlists["PL2"] += [("t2", "zzzzzzzzzz9"), ("t3", "xxxxxxxxxx7")]
    both = listed_in(session, theirs.id, mine.id)
    own, others = listed_in(session, mine.id, key="yyyyyyyyyy8"), listed_in(session, theirs.id, key="xxxxxxxxxx7")
    with TestClient(app) as client:
        page = text(client, "/import/untracked")
        assert page.count('data-off="it isn') == 1 and "Not changed: “Theirs”. It doesn't belong to your channel." in page
        client.post("/import/untracked/delete", data={"ids": [both, own, others]})
        jobs.wait_idle()
        page = text(client, "/jobs")
        assert "2 videos removed from YouTube playlists." in page and LEFT in page and "Not deleted" not in page
    assert yt.videos("PL1") == [A] and len(yt.videos("PL2")) == 3
    session.expire_all()
    assert session.get(Untracked, both).playlist_ids == [theirs.id] and session.get(Untracked, own) is None


def test_one_refused_playlist_does_not_stop_the_others(session, two, monkeypatch):
    _t, mine, theirs, yt = two
    only([], [])  # not known yet that it is another channel's
    yt.playlists["PL1"] += [("m2", "zzzzzzzzzz9"), ("m3", "yyyyyyyyyy8")]
    yt.playlists["PL2"] += [("t2", "zzzzzzzzzz9"), ("t3", "yyyyyyyyyy8")]
    ids = [listed_in(session, theirs.id, mine.id), listed_in(session, theirs.id, mine.id, key="yyyyyyyyyy8")]
    tried, real = [], youtube_account.remove_video

    def remove(cfg, places):
        tried.append(places)
        if places[0].startswith("t"):
            raise youtube_account.AccountError("YouTube answered: Forbidden", "forbidden", refused=True)
        real(cfg, places)
    monkeypatch.setattr(youtube_account, "remove_video", remove)
    with TestClient(app) as client:
        client.post("/import/untracked/delete", data={"ids": ids})
        jobs.wait_idle()
        assert "2 videos removed" in text(client, "/jobs") and "Not deleted (2)" in text(client, "/jobs")
    assert yt.videos("PL1") == [A] and sum(p[0].startswith("t") for p in tried) == 1  # refused once, not tried again


def test_what_only_another_channel_has_is_greyed_out(env, session, two):
    t, _mine, _theirs, _yt = two
    only(["PL1", "PL2"], [])
    access = app_module.youtube_access(load_config())
    r = app_module.track_view(session, env, session.get(Track, t.id))
    for ask in (app_module.ask_delete_song(access, r), app_module.ask_local_only(access, True, r)):
        assert "they aren't playlists of the channel" in html.unescape(str(ask)).replace("\\u2019", "'")


def test_many_playlists_are_cut_short(env, session, two):
    """Three names, then how many more: in the tick boxes and on the Import page."""
    t, mine, theirs, _yt = two
    more = [create_playlist(session, f"Mix {n}", f"https://www.youtube.com/playlist?list=PLx{n}") for n in range(1, 5)]
    session.commit()
    for pl in more:
        untracked.compare(session, pl, [entry(A, "LiSA - Gurenge")])
    session.commit()
    only(["PL2", *(f"PLx{n}" for n in range(1, 5))])
    listed_in(session, mine.id, theirs.id, *(pl.id for pl in more))
    access = app_module.youtube_access(load_config())
    r = app_module.track_view(session, env, session.get(Track, t.id))
    assert " and 2 more. They don't belong to your channel." in html.unescape(str(app_module.ask_delete_song(access, r))).encode().decode("unicode_escape", "ignore")
    with TestClient(app) as client:
        assert 'data-playlists="“Mine”" data-theirs="“Theirs”, “Mix 1”, “Mix 2” and 2 more" data-several' in text(client, "/import/untracked")
