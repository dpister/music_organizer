"""The YouTube sign-in and the YouTube Data API (sources/youtube_account.py), with Google's answers served by a fake
http.get_bytes: no network. The sign-in file is in this test's computer folder (conftest: LIBSYNC_LOCAL)."""
import base64
import hashlib
import io
import json
import urllib.error
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from music_organizer.config import Config
from music_organizer.metadata import http
from music_organizer.sources import youtube_account as yt

CFG = Config(google_client_id="id.apps.googleusercontent.com", google_client_secret="secret")
PLAYLIST = "https://www.youtube.com/playlist?list=PLmine"


def _http_error(status: int, body: dict) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x", status, "error", {}, io.BytesIO(json.dumps(body).encode()))


def _api_error(reason: str, message: str = "") -> urllib.error.HTTPError:
    """An error answer of the Data API ({"error": {"errors": [{"reason"}], "message"}})."""
    return _http_error(403, {"error": {"errors": [{"reason": reason}], "message": message or reason}})


@pytest.fixture
def google(monkeypatch):
    """Google's side: `answers` maps "TOKEN" / "REVOKE" / "<method> <API resource>" to an answer (a dict, an
    exception, or a list of them in turn). `asked` keeps every request: (method, url, form or body, headers)."""
    monkeypatch.setattr(yt, "_access", ("", 0.0))
    answers: dict = {}
    asked: list[tuple] = []

    def get_bytes(url, provider, min_interval=0.0, data=None, accept="*/*", breaker=True,
                  content_type="application/json", headers=None, method=None, cost=1):
        assert provider == "youtube_api"
        method = method or ("POST" if data is not None else "GET")
        if url in (yt.TOKEN, yt.REVOKE):
            key, sent = ("TOKEN" if url == yt.TOKEN else "REVOKE"), {k: v[0] for k, v in parse_qs(data.decode()).items()}
        else:
            key = f"{method} {urlsplit(url).path.rsplit('/', 1)[-1]}"
            sent = json.loads(data) if data else dict(parse_qs(urlsplit(url).query))
        asked.append((key, url, sent, headers or {}))
        answer = answers[key]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return json.dumps(answer).encode() if answer is not None else b""
    monkeypatch.setattr(http, "get_bytes", get_bytes)
    return answers, asked


def _signed_in(**more):
    yt._save({"client_id": CFG.google_client_id, "refresh_token": "refresh-1"} | more)


ENDED = {"error": "invalid_grant", "error_description": "Token has been expired"}


# ---------- signing in ----------

def test_sign_in_with_pkce_keeps_the_refresh_token_and_finds_your_playlists(google):
    answers, asked = google
    url = yt.auth_url(CFG)
    q = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert (q["client_id"], q["redirect_uri"], q["scope"], q["code_challenge_method"]) == (
        CFG.google_client_id, yt.REDIRECT, yt.SCOPE, "S256")
    answers["TOKEN"] = {"access_token": "access-1", "expires_in": 3599, "refresh_token": "refresh-1", "scope": yt.SCOPE}
    answers["GET channels"] = {"items": [{"id": "UCme", "snippet": {"title": "My Channel"}}]}
    answers["GET playlists"] = {"items": [{"id": "PLmine", "snippet": {"channelId": "UCme"}},
                                          {"id": "PLother", "snippet": {"channelId": "UCsomeone"}}]}
    who = yt.finish(CFG, "the-code", q["state"], playlists=[
        PLAYLIST, "https://www.youtube.com/playlist?list=PLother",
        "https://www.youtube.com/playlist?list=PLhidden"])  # (someone's private one: YouTube doesn't list it)
    token_form = asked[0][2]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(token_form["code_verifier"].encode()).digest()).rstrip(b"=")
    assert challenge.decode() == q["code_challenge"]  # the verifier that belongs to this sign-in
    assert (token_form["code"], token_form["grant_type"], token_form["client_secret"]) == (
        "the-code", "authorization_code", "secret")
    assert (who["channel"], who["editable"], who["foreign"], who["problem"]) == (
        "My Channel", ["PLmine"], ["PLother", "PLhidden"], "")
    assert yt.account(CFG)["refresh_token"] == "refresh-1"
    assert yt.account(Config(google_client_id="another app")) is None  # signed in with another Google app
    with pytest.raises(yt.AccountError, match="wasn't started here"):
        yt.finish(CFG, "the-code", q["state"])  # a state is used once


@pytest.mark.parametrize("error, token, message", [
    ("access_denied", None, "didn't allow it"),
    ("", {"access_token": "a", "expires_in": 3599}, "no lasting permission"),
    ("", {"access_token": "a", "expires_in": 3599, "refresh_token": "r", "scope": "openid"}, "wasn't ticked"),
    ("", _http_error(401, {"error": "invalid_client"}), "doesn't know this client ID"),
])
def test_a_sign_in_that_fails_says_why_and_keeps_nothing(google, error, token, message):
    answers, _asked = google
    answers["TOKEN"] = token
    state = parse_qs(urlsplit(yt.auth_url(CFG)).query)["state"][0]
    with pytest.raises(yt.AccountError, match=message):
        yt.finish(CFG, "code", state, error=error)
    assert yt.account(CFG) is None


def test_no_sign_in_without_client_id_and_secret():
    with pytest.raises(yt.AccountError, match="client ID"):
        yt.auth_url(Config())


def test_sign_out_forgets_it_here_and_tells_google(google):
    answers, asked = google
    _signed_in()
    answers["REVOKE"] = OSError("offline")  # gone here all the same
    yt.disconnect(CFG)
    assert yt.account(CFG) is None and asked[0][2] == {"token": "refresh-1"}


# ---------- the API ----------

def test_call_uses_the_access_token_until_it_runs_out(google, monkeypatch):
    answers, asked = google
    _signed_in()
    answers["TOKEN"] = [{"access_token": "access-1", "expires_in": 3599}, {"access_token": "access-2", "expires_in": 3599}]
    answers["GET channels"] = {"items": []}
    yt.call(CFG, "channels", {"part": "snippet", "mine": "true"})
    yt.call(CFG, "channels", {"part": "snippet", "mine": "true"})
    assert [a[0] for a in asked] == ["TOKEN", "GET channels", "GET channels"]  # asked for once
    assert asked[0][2]["grant_type"] == "refresh_token" and asked[0][2]["refresh_token"] == "refresh-1"
    assert asked[2][3]["Authorization"] == "Bearer access-1"
    monkeypatch.setattr(yt, "_access", ("access-1", 0.0))  # an hour later
    yt.call(CFG, "channels", {"part": "snippet", "mine": "true"})
    assert asked[-1][3]["Authorization"] == "Bearer access-2"


@pytest.mark.parametrize("answer, message, reason", [
    (_api_error("quotaExceeded"), "The YouTube Data API limit is used up for today", ""),
    (http.LimitReached("youtube_api: daily budget used"), "The YouTube Data API limit is used up for today", ""),
    (_api_error("accessNotConfigured"), "still switched off", ""),
    (_api_error("playlistNotFound", "Playlist not found."), "YouTube answered: Playlist not found.", "playlistNotFound"),
    (OSError("offline"), "can't be reached", ""),
])
def test_what_youtube_refuses_is_said_in_words(google, answer, message, reason):
    answers, _asked = google
    _signed_in()
    answers["TOKEN"] = {"access_token": "a", "expires_in": 3599}
    answers["GET playlistItems"] = answer
    with pytest.raises(yt.AccountError, match=message) as e:
        yt.playlist_items(CFG, PLAYLIST)
    assert e.value.reason == reason  # YouTube's own name, for the callers that act on it


def test_an_ended_sign_in_asks_to_sign_in_again(google):
    answers, _asked = google
    _signed_in()
    answers["TOKEN"] = _http_error(400, ENDED)
    with pytest.raises(yt.AccountError, match="sign in again"):
        yt.call(CFG, "channels", {})
    who = yt.account(CFG)
    assert who["ended"] and "sign in again" in who["problem"]  # noted, whatever call found it
    with pytest.raises(yt.AccountError, match="Not signed in"):
        yt.call(Config(google_client_id="another app"), "channels", {})


def test_playlist_places_reads_every_page(google):
    answers, asked = google
    _signed_in()
    answers["TOKEN"] = {"access_token": "a", "expires_in": 3599}
    answers["GET playlistItems"] = [
        {"items": [{"id": "i1", "snippet": {"position": 0}, "contentDetails": {"videoId": "v1"}},
                   {"id": "i2", "snippet": {"position": 1}, "contentDetails": {"videoId": "v2"}}],
         "nextPageToken": "page2"},
        {"items": [{"id": "i3", "snippet": {"position": 2}, "contentDetails": {"videoId": "v1"}}]}]
    assert yt.playlist_places(CFG, PLAYLIST) == {"v1": [("i1", 0), ("i3", 2)], "v2": [("i2", 1)]}
    assert asked[2][2]["playlistId"] == ["PLmine"] and asked[2][2]["pageToken"] == ["page2"]


def test_video_states(google):
    answers, _asked = google
    _signed_in()
    answers["TOKEN"] = {"access_token": "a", "expires_in": 3599}
    answers["GET videos"] = {"items": [
        {"id": "fine", "status": {"uploadStatus": "processed", "privacyStatus": "public"}, "contentDetails": {}},
        {"id": "removed", "status": {"uploadStatus": "rejected", "rejectionReason": "copyright"}},
        {"id": "private", "status": {"uploadStatus": "processed", "privacyStatus": "private"}},
        {"id": "elsewhere", "status": {}, "contentDetails": {"regionRestriction": {"allowed": ["JP"]}}},
        {"id": "adult", "status": {}, "contentDetails": {"contentRating": {"ytRating": "ytAgeRestricted"}}}]}
    states = yt.video_states(CFG, ["fine", "removed", "private", "elsewhere", "adult", "deleted"], "DE")
    assert {v: s for v, (s, _why) in states.items()} == {
        "fine": "", "removed": "gone", "private": "gone", "elsewhere": "blocked", "adult": "age", "deleted": "gone"}
    assert states["removed"][1] == "YouTube: rejected (copyright)"
    assert yt.video_states(CFG, ["elsewhere"])["elsewhere"][0] == ""  # the country unknown: not judged


def test_insert_at_a_place_and_remove(google):
    answers, asked = google
    _signed_in()
    answers["TOKEN"] = {"access_token": "a", "expires_in": 3599}
    # a playlist YouTube sorts itself refuses a position: put in without one
    answers["POST playlistItems"] = [_api_error("manualSortRequired"), {"id": "new"}]
    yt.insert_video(CFG, PLAYLIST, "v9", position=3)
    first, again = asked[1][2]["snippet"], asked[2][2]["snippet"]
    assert (first["position"], first["resourceId"]["videoId"], first["playlistId"]) == (3, "v9", "PLmine")
    assert "position" not in again
    answers["DELETE playlistItems"] = [None, _api_error("playlistItemNotFound")]  # the second was gone already
    yt.remove_video(CFG, ["i1", "i2"])
    answers["DELETE playlistItems"] = [_api_error("forbidden")]
    with pytest.raises(yt.AccountError):
        yt.remove_video(CFG, ["i3"])


def test_an_account_without_channel_is_kept_with_the_problem(google):
    answers, _asked = google
    _signed_in()
    answers["TOKEN"] = {"access_token": "a", "expires_in": 3599}
    answers["GET channels"] = {"items": []}
    who = yt.refresh_account(CFG, [PLAYLIST])
    assert "no YouTube channel" in who["problem"] and yt.account(CFG)["problem"] == who["problem"]


# ---------- does the sign-in still work? ----------

def test_a_kept_access_token_that_no_longer_counts_is_replaced(google, monkeypatch):
    answers, asked = google
    _signed_in()
    monkeypatch.setattr(yt, "_access", ("old", 9e12))
    answers["GET channels"] = [_http_error(401, {"error": {"message": "Invalid Credentials"}}), {"items": []}]
    answers["TOKEN"] = {"access_token": "new", "expires_in": 3599}
    assert yt.call(CFG, "channels", {}) == {"items": []}
    assert [a[0] for a in asked] == ["GET channels", "TOKEN", "GET channels"]
    # access taken back at Google: the sign-in has ended
    answers["GET channels"], answers["TOKEN"] = _http_error(401, {}), _http_error(400, ENDED)
    with pytest.raises(yt.AccountError, match="sign in again"):
        yt.call(CFG, "channels", {})
    assert yt.account(CFG)["ended"]


@pytest.mark.parametrize("answer", [OSError("offline"), _http_error(503, {}), _api_error("quotaExceeded")])
def test_a_passing_problem_keeps_what_was_known(google, answer):
    answers, _asked = google
    _signed_in(channel="Me", problem="", editable=["PLmine"], foreign=["PLother"])
    before = yt.account(CFG)
    answers["TOKEN"] = {"access_token": "a", "expires_in": 3599}
    answers["GET channels"] = {"items": [{"id": "UCme", "snippet": {"title": "Me"}}]}
    answers["GET playlists"] = answer
    who = yt.refresh_account(CFG, [PLAYLIST])
    assert who["unchecked"] and who["problem"] == "" and yt.account(CFG) == before


def test_signed_out_during_a_check_stays_signed_out(google, monkeypatch):
    _signed_in()
    monkeypatch.setattr(yt, "call", lambda *_a, **_k: yt._file().unlink(missing_ok=True) or {
        "items": [{"id": "UCme", "snippet": {"title": "Me", "channelId": "UCme"}}]})
    with pytest.raises(yt.AccountError, match="meanwhile"):
        yt.refresh_account(CFG, [PLAYLIST])
    assert yt.account(CFG) is None


def _days_ago(n: float) -> str:
    return yt._stamp(datetime.now() - timedelta(days=n))


def test_after_seven_days_the_sign_in_is_checked_once(google):
    answers, asked = google
    _signed_in(signed_in=_days_ago(6.9))
    yt.check_ended(CFG)
    assert asked == []  # too early
    _signed_in(signed_in=_days_ago(7.1))
    answers["TOKEN"] = [OSError("offline"), {"access_token": "a", "expires_in": 3599}]
    yt.check_ended(CFG)
    assert not yt.account(CFG).get("ended")  # not reached: asked again
    yt.check_ended(CFG)
    yt.check_ended(CFG)
    assert len(asked) == 2 and yt.account(CFG)["outlived"]  # it isn't one of the 7-day kind


def test_a_sign_in_that_ended_after_seven_days_is_noticed(google, monkeypatch):
    answers, asked = google
    monkeypatch.setattr(yt, "_access", ("kept", 9e12))  # an access token still kept doesn't hide it
    _signed_in(signed_in=_days_ago(7.1))
    answers["TOKEN"] = _http_error(400, ENDED)
    yt.check_ended(CFG)
    yt.check_ended(CFG)
    assert yt.account(CFG)["ended"] and len(asked) == 1 and yt._access[0] == ""


def test_the_end_google_names_counts_and_an_old_sign_in_is_asked_at_once(google):
    answers, asked = google
    _signed_in(signed_in=_days_ago(8), ends=_days_ago(-1))
    yt.check_ended(CFG)
    assert asked == []
    _signed_in()  # from before the time of the sign-in was noted
    answers["TOKEN"] = {"access_token": "a", "expires_in": 3599}
    yt.check_ended(CFG)
    yt.check_ended(CFG)
    who = yt.account(CFG)
    assert len(asked) == 1 and who["signed_in"] and not who.get("outlived")


def test_the_sign_in_is_encrypted_by_windows(monkeypatch):
    """The refresh token is never in the file as plain text; one from before is encrypted at the next start."""
    def text():
        return yt._file().read_text("utf-8")
    yt._save({"client_id": CFG.google_client_id, "refresh_token": "refresh-1", "channel": "Mine"})
    assert "refresh-1" not in text() and "Mine" in text()
    who = yt.account(CFG)
    assert who["refresh_token"] == "refresh-1" and yt.PROTECTED not in who
    assert yt._update(CFG, "refresh-1", channel="Other") and yt.account(CFG)["channel"] == "Other" and "refresh-1" not in text()

    yt.write_json(yt._file(), {"client_id": CFG.google_client_id, "refresh_token": "refresh-2", "channel": "Old"})
    assert yt.account(CFG)["refresh_token"] == "refresh-2"
    yt.protect_sign_in()
    assert "refresh-2" not in text() and yt.account(CFG)["refresh_token"] == "refresh-2" and yt.account(CFG)["channel"] == "Old"
    yt.protect_sign_in()  # nothing to do
    assert yt.account(CFG)["refresh_token"] == "refresh-2"

    for kept in ("not base64!", "AAAA"):  # damaged, or another computer's: not signed in
        yt.write_json(yt._file(), {"client_id": CFG.google_client_id, yt.PROTECTED: kept})
        assert yt.account(CFG) is None

    def cannot(_text):
        raise OSError("no")
    monkeypatch.setattr(yt, "protect", cannot)
    yt._save({"client_id": CFG.google_client_id, "refresh_token": "refresh-3"})
    assert yt.account(CFG)["refresh_token"] == "refresh-3"  # still signed in
