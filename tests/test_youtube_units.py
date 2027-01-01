"""YouTube's daily limit in units, the marks and lines that warn before it is used up, and the banner before the sign-in
ends (docs/youtube-account.md, docs/apis.md)."""
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from music_organizer.app import app
from music_organizer.config import load_config
from music_organizer.db.models import Action, Playlist, Untracked
from music_organizer.metadata import http
from music_organizer.services import history, untracked, youtube_units
from music_organizer.services.library import create_playlist
from music_organizer.sources import youtube_account
from test_untracked import A, B, C, entry, gone, linked, signed_in, song  # noqa: F401 - fixtures


def spend(units):
    with http._lock:
        http._load_usage()
        http._spend("youtube_api", units)


def cost(client, action, *ids, **more):
    return client.post("/youtube-cost", data={"action": action, "ids": ",".join(map(str, ids))} | more).json()


# ---------- counting ----------

@pytest.mark.parametrize("utc, california", [
    ("2026-01-15T07:59", "2026-01-14"), ("2026-01-15T08:00", "2026-01-15"),
    ("2026-07-15T06:59", "2026-07-14"), ("2026-07-15T07:00", "2026-07-15"),
    ("2026-03-08T09:59", "2026-03-08"), ("2026-03-09T07:00", "2026-03-09"),  # summer time since the 8th, 10:00 UTC
    ("2026-11-01T07:00", "2026-11-01"), ("2026-11-02T07:59", "2026-11-01"),  # until November 1st, 9:00 UTC
])
def test_googles_day_begins_at_midnight_in_california(utc, california):
    assert http._pacific(datetime.fromisoformat(utc).replace(tzinfo=UTC)).date().isoformat() == california


def test_units_are_counted_not_calls(env, monkeypatch):
    monkeypatch.setattr(http.jobs, "sleep", lambda _s: None)
    now = [datetime(2026, 1, 15, 12, tzinfo=UTC)]
    monkeypatch.setattr(http, "_now", lambda: now[0])
    http.acquire("youtube_api")
    http.acquire("youtube_api", cost=50)
    http.acquire("youtube_api", cost=0)
    assert http.left_today("youtube_api") == 10000 - 51
    spend(9960)
    with pytest.raises(http.LimitReached):
        http.acquire("youtube_api", cost=50)
    http.acquire("youtube_api")  # reading still fits
    http.used_up("youtube_api")
    assert http.budget_used("youtube_api") and http.left_today("youtube_api") == 0
    assert http.resets_at("youtube_api").astimezone(UTC) == datetime(2026, 1, 16, 8, tzinfo=UTC)
    now[0] = datetime(2026, 1, 16, 8, tzinfo=UTC)
    assert http.left_today("youtube_api") == 10000


def test_reading_costs_1_unit_a_change_50_the_sign_in_nothing(env, monkeypatch):
    signed_in(env, monkeypatch)
    costs = []

    def get_bytes(url, provider, *a, cost=1, **kw):
        costs.append(cost)
        return json.dumps({"access_token": "AT", "expires_in": 3600}).encode()
    monkeypatch.setattr(http, "get_bytes", get_bytes)
    c, url = load_config(), "https://www.youtube.com/playlist?list=PL1"
    youtube_account.playlist_places(c, url)
    youtube_account.insert_video(c, url, A)
    youtube_account.remove_video(c, ["i1"])
    youtube_account._token(c, {"grant_type": "refresh_token", "refresh_token": "RT"})
    assert costs == [1, 50, 50, 0]


# ---------- the mark at "Services" ----------

def test_services_are_marked_when_a_budget_is_nearly_used_up(env):
    with TestClient(app) as client:
        spend(7999)
        assert http.near_limit() == []
        spend(8000)
        assert [s["name"] for s in http.near_limit()] == ["YouTube Data API"]
        for page in ("/playlists", "/jobs"):
            assert "YouTube Data API: 8,000 of 10,000 units used today" in client.get(page).text
        assert "Nearly used up" in client.get("/services").text


# ---------- before the sign-in ends ----------

def sign_in(**who):
    youtube_account._save({"client_id": "one", "refresh_token": "RT"} | who)


def ago(**time):
    return youtube_account._stamp(datetime.now() - timedelta(**time))


def test_the_banner_before_the_sign_in_ends(env, monkeypatch):
    signed_in(env, monkeypatch)
    with TestClient(app) as client:
        def banner():
            return client.get("/app/youtube/notice").text
        sign_in(signed_in=ago(days=5))
        assert "Your YouTube sign-in" not in banner()
        sign_in(signed_in=ago(days=6, hours=2))
        assert "sign-in may end to" in banner()
        sign_in(signed_in=ago(days=6, hours=2), ends=ago(hours=-3))
        assert "sign-in ends to" in banner() and "sign-in ends to" in client.get("/playlists").text
        client.post("/app/youtube/notice/close", data={"soon": "true"})
        assert "Your YouTube sign-in" not in banner()
        who = youtube_account.account(load_config())
        sign_in(**who | {"ended": True, "problem": "over"})
        assert "sign-in has ended" in banner()  # closing the first one didn't close this one
        for lasting in ({"outlived": True}, {"lasts": True}):
            sign_in(signed_in=ago(days=6, hours=2), **lasting)
            assert "Your YouTube sign-in" not in banner()


# ---------- what an action needs, in its confirmation ----------

def test_what_replacing_a_video_needs(env, session, gone, monkeypatch):  # noqa: F811
    t, found, yt = gone
    signed_in(env, monkeypatch)
    pl = session.exec(select(Playlist)).one()
    untracked.compare(session, pl, [entry("x1", "One - Uno"), entry(A, "[Deleted video]"), entry("x2", "Two - Dos")])
    t.preferred_source_id, found.suggested = found.id, False
    session.commit()
    with TestClient(app) as client:
        assert cost(client, "video_youtube", t.id) == {"text": "", "short": False}  # one song, and it is enough
        spend(9950)
        r = cost(client, "video_youtube", t.id)
        assert r["short"] and "needs about 110 units, and 50 are left until" in r["text"]
        youtube_account._file().unlink()
        assert cost(client, "video_youtube", t.id)["text"] == ""  # not signed in: the option is greyed out anyway


def test_what_several_songs_need_and_for_how_many_it_is_enough(env, session, linked, monkeypatch):  # noqa: F811
    signed_in(env, monkeypatch)
    pl = session.exec(select(Playlist).where(Playlist.origin_url != "")).first()
    songs = [song(session, env, v, f"Artist {v[0]} - Title {v[0]}", with_file=False) for v in (B, C)]
    for v in (B, C):
        row = session.exec(select(Untracked).where(Untracked.key == v)).first() or Untracked(kind="video", key=v)
        row.playlist_ids = [pl.id]
        session.add(row)
    session.commit()
    ids = [t.id for t in songs]
    with TestClient(app) as client:
        assert "Needs about 110 of the 10,000 units" in cost(client, "song_delete", *ids)["text"]
        assert cost(client, "playlist_add", *ids, playlist_id=pl.id)["text"] == ""  # they are in it already
        spend(9940)
        for action in ("song_delete", "playlist_remove"):
            r = cost(client, action, *ids, playlist_id=pl.id)
            assert r["short"] and "enough for about 1 of 2 songs" in r["text"]
        spend(10000)
        text = cost(client, "song_delete", *ids)["text"]
        assert text.startswith("The YouTube Data API's limit isn't enough") and "enough for about" not in text
        who = youtube_account.account(load_config())
        sign_in(**who | {"foreign": [youtube_account.playlist_id(pl.origin_url)]})
        assert cost(client, "song_delete", *ids)["text"] == ""  # another channel's playlist is left alone


def test_what_an_undo_and_untracked_videos_need(env, session, linked, monkeypatch):  # noqa: F811
    signed_in(env, monkeypatch)
    pl = session.exec(select(Playlist).where(Playlist.origin_url != "")).first()
    t = song(session, env, B, "Artist - Title", with_file=False)
    with history.action(session, t, "playlist_remove"):
        history.youtube_step(session, t.id, pl.id, B, "remove", 0)
        t.title = "changed"
    rows = [Untracked(kind="video", key=k, title=k, playlist_ids=[pl.id], entry=entry(k, k)) for k in ("new1", "new2")]
    session.add_all(rows)
    session.commit()
    act = session.exec(select(Action).order_by(Action.id.desc())).first()
    spend(9999)
    with TestClient(app) as client:
        assert "needs about 60 units" in cost(client, "undo", act.id)["text"]
        assert "needs about 110 units" in cost(client, "untracked_delete", *[r.id for r in rows])["text"]
        assert client.post("/youtube-cost", data={"action": "nonsense"}).status_code == 404


def test_a_playlist_is_read_once_or_for_every_song(env):
    pl = Playlist(id=1, name="x", origin_url="https://www.youtube.com/playlist?list=PL1", video_count=120)
    songs = [{1: 2}, {1: 2}, {9: 1}, {}]  # 9: not yours
    assert youtube_units.estimate(songs, {1: pl}).units == 2 + 3 + 200
    each = youtube_units.estimate(songs, {1: pl}, read_each=True)
    assert (each.units, each.songs, each.enough) == (2 + 6 + 200, 2, 2)


def test_the_confirmations_ask_what_they_need(env, session, linked, monkeypatch):  # noqa: F811
    signed_in(env, monkeypatch)
    create_playlist(session, "Local")
    with TestClient(app) as client:
        page = client.get("/").text
    for action in ("video_youtube", "song_delete", "playlist_add", "playlist_remove"):
        assert action in page and f"&#34;action&#34;: &#34;{action}&#34;" in page
