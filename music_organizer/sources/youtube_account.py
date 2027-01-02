"""Signed in to your YouTube account, to change your playlists (yt-dlp can only read).

Google only lets a registered app do that. You register your own (Settings → Setup):
its client id and secret are in the settings; `auth_url()` sends your browser to Google's sign-in page, Google
sends it back to /app/youtube/callback with a code, `finish()` turns the code into a refresh token. LibSync never
sees your password. The token stays on this computer (`local_dir()/youtube-account.json`), encrypted by Windows
(`protect.py`), never in the library.

`call()` is the one door to the YouTube Data API.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
import urllib.error
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

from music_organizer.config import HOST, PORT, Config, local_dir, write_json
from music_organizer.metadata import http
from music_organizer.protect import protect, unprotect

log = logging.getLogger("libsync")

REDIRECT = f"http://{HOST}:{PORT}/app/youtube/callback"
AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REVOKE = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/youtube/v3/"
SCOPE = "https://www.googleapis.com/auth/youtube"  # Google has no narrower one that may change playlists
ENABLE_API = "https://console.cloud.google.com/apis/library/youtube.googleapis.com"
SIGN_IN_MINUTES = 15
TESTING_ENDS = timedelta(days=7, minutes=1)  # Google ends the sign-ins of an app in "Testing" after 7 days
WARN_BEFORE = timedelta(days=1)  # the banner that the sign-in is about to end (ends_soon)
READ, CHANGE = 1, 50  # units of the 10 000 a day: a request that reads, one that adds or removes a video

_lock = threading.Lock()
_file_lock = threading.Lock()  # reading the sign-in's file and writing it back
_waiting: dict[str, tuple[str, float]] = {}  # state -> (code verifier, when): sign-ins started, not finished
_access: tuple[str, float] = ("", 0.0)       # (access token, valid until)


LIMIT_USED_UP = "The YouTube Data API limit is used up for today."  # Google's, or our own (http.LIMITS)


class AccountError(RuntimeError):
    """What went wrong, in words for you. reason: YouTube's own name for it. passing: it says nothing about the sign-in
    (no connection, YouTube busy, the quota used up). refused: YouTube refused just this, another playlist may work."""

    def __init__(self, message: str, reason: str = "", passing: bool = False, refused: bool = False):
        super().__init__(message)
        self.reason, self.passing, self.refused = reason, passing, refused


def _file():
    return local_dir() / "youtube-account.json"


def account(cfg: Config) -> dict | None:
    """Who is signed in; None: nobody (or with another Google app than the one in the settings).
    {"channel", "channel_id", "problem": why the sign-in doesn't work, "ended": Google ended it, "notice_closed",
    "editable" / "foreign": the ids of the imported playlists of this channel / of other ones (in neither: not known
    yet), "signed_in": when, "ends": when Google said it ends, "outlived": it still worked after TESTING_ENDS,
    "lasts": one before it with this Google app did, "soon_closed": you closed the banner that it is about to end}"""
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
        if kept := data.pop(PROTECTED, ""):
            data["refresh_token"] = unprotect(kept)
    except (OSError, ValueError):  # (also: encrypted for another Windows account or computer)
        return None
    return data if data.get("refresh_token") and data.get("client_id") == cfg.google_client_id.strip() else None


def ready(cfg: Config) -> bool:
    """Are the client id and secret of your Google app filled in?"""
    return bool(cfg.google_client_id.strip() and cfg.google_client_secret.strip())


# ---------- signing in ----------

def auth_url(cfg: Config) -> str:
    if not ready(cfg):
        raise AccountError("Fill in the client ID and the client secret first (Settings → Setup).")
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    with _lock:
        now = time.time()
        for old in [s for s, (_v, at) in _waiting.items() if now - at > SIGN_IN_MINUTES * 60]:
            del _waiting[old]
        _waiting[state] = (verifier, now)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return f"{AUTH}?" + urlencode({
        "client_id": cfg.google_client_id.strip(), "redirect_uri": REDIRECT, "response_type": "code", "scope": SCOPE,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        "access_type": "offline", "prompt": "consent"})  # consent: else a second sign-in gives no refresh token


def finish(cfg: Config, code: str, state: str, error: str = "", playlists: list[str] = ()) -> dict:
    """Google sent the browser back. Returns the account, with which of `playlists` it may change (refresh_account);
    raises AccountError."""
    with _lock:
        verifier, at = _waiting.pop(state, ("", 0.0))
    if not verifier or time.time() - at > SIGN_IN_MINUTES * 60:
        raise AccountError("This sign-in wasn't started here or took too long. Start it again in LibSync's Settings.")
    if error or not code:
        raise AccountError("You didn't allow it on Google's page." if error == "access_denied"
                           else f"Google answered: {error or 'no code'}")
    tokens = _token(cfg, {"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                          "redirect_uri": REDIRECT})
    if not tokens.get("refresh_token"):
        raise AccountError("Google gave no lasting permission. Try the sign-in again.")
    if SCOPE not in (tokens.get("scope") or SCOPE).split():
        raise AccountError("The permission to manage your YouTube account wasn't ticked on Google's page.")
    ends = float(tokens.get("refresh_token_expires_in") or 0)  # (Google promises it only for time-limited access)
    now = datetime.now()
    with _file_lock:
        before = account(cfg) or {}
        lasts = not before.get("ended") and (before.get("outlived") or before.get("lasts"))
        _save({"client_id": cfg.google_client_id.strip(), "refresh_token": tokens["refresh_token"],
               "signed_in": _stamp(now)} | ({"lasts": True} if lasts else {}) | ({"ends": _stamp(now + timedelta(seconds=ends))} if ends else {}))
    return refresh_account(cfg, list(playlists))


def disconnect(cfg: Config) -> None:
    """Forget the sign-in here and tell Google that it is no longer valid."""
    global _access
    with _file_lock:
        who = account(cfg)
        _file().unlink(missing_ok=True)
    _access = ("", 0.0)
    if who:
        try:
            _post(REVOKE, {"token": who["refresh_token"]})
        except Exception:  # noqa: BLE001 - offline: the token is gone here anyway
            pass


PROTECTED = "refresh_token_protected"  # the refresh token as the file has it


def _save(data: dict) -> None:
    try:
        data = {k: v for k, v in data.items() if k != "refresh_token"} | {PROTECTED: protect(data["refresh_token"])}
    except OSError as e:  # better a sign-in that works than none
        log.warning("The YouTube sign-in is kept unencrypted: %s", e)
    write_json(_file(), data)


def protect_sign_in() -> None:
    """Before the app starts: a sign-in from before 2027-01, whose token is in the file as plain text."""
    with _file_lock:
        try:
            data = json.loads(_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("refresh_token"):
            _save(data)


def _update(cfg: Config, refresh_token: str, **changes) -> dict | None:
    """Note something about this sign-in. Signed out or in again meanwhile: nothing is written (None)."""
    with _file_lock:
        who = account(cfg)
        if who is None or who["refresh_token"] != refresh_token:
            return None
        who |= changes
        _save(who)
        return who


def _stamp(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


def _post(url: str, form: dict[str, str]) -> bytes:
    return http.get_bytes(url, "youtube_api", data=urlencode(form).encode(), breaker=False,
                          content_type="application/x-www-form-urlencoded", cost=0)  # (Google's sign-in, not the Data API)


def _token(cfg: Config, form: dict[str, str]) -> dict:
    """Ask Google for tokens; the access token is remembered until it runs out (an hour)."""
    global _access
    try:
        answer = json.loads(_post(TOKEN, {"client_id": cfg.google_client_id.strip(),
                                          "client_secret": cfg.google_client_secret.strip(), **form}))
    except urllib.error.HTTPError as e:
        code = _error(e)[0]
        if _busy(e):
            raise AccountError("Google can't be reached right now.", passing=True) from e
        ended = code == "invalid_grant" and form["grant_type"] == "refresh_token"
        error = AccountError({
            "invalid_client": "Google doesn't know this client ID and secret: check them in the settings.",
            "invalid_grant": "The sign-in is no longer valid: sign in again. (Google ends it after 7 days while your "
                             "Google app is in \"Testing\".)",
        }.get(code, f"Google refused the sign-in ({code or e.code})"), code)
        # whoever asked: the pages know it from now on, and an access token still kept isn't used any more
        if ended and _update(cfg, form["refresh_token"], problem=str(error), ended=True):
            _access = ("", 0.0)
        raise error from e
    except http.LimitReached as e:
        raise AccountError(LIMIT_USED_UP, passing=True) from e
    except (OSError, http.ProviderDown) as e:
        raise AccountError("Google can't be reached right now.", passing=True) from e
    _access = (answer["access_token"], time.time() + float(answer.get("expires_in") or 0) - 60)
    return answer


def _busy(e: urllib.error.HTTPError) -> bool:
    return e.code == 429 or e.code >= 500


def _error(e: urllib.error.HTTPError) -> tuple[str, str]:
    """(reason, message) of a Google error answer."""
    try:
        error = json.loads(e.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return "", ""
    if isinstance(error.get("error"), str):  # the token address
        return error["error"], error.get("error_description", "")
    error = error.get("error") or {}
    return ((error.get("errors") or [{}])[0].get("reason", ""), error.get("message", ""))


# ---------- the YouTube Data API ----------

def call(cfg: Config, what: str, params: dict[str, str], method: str = "GET", body: dict | None = None) -> dict:
    """Ask the API: `what` = "channels", "playlists", "playlistItems"... Raises AccountError."""
    global _access
    who = account(cfg)
    if who is None:
        raise AccountError("Not signed in to YouTube.")
    kept = _access[1] > time.time()
    token = _access[0] if kept else \
        _token(cfg, {"grant_type": "refresh_token", "refresh_token": who["refresh_token"]})["access_token"]
    try:
        answer = http.get_bytes(f"{API}{what}?{urlencode(params)}", "youtube_api", breaker=False, method=method,
                                data=json.dumps(body).encode() if body is not None else None,
                                accept="application/json", headers={"Authorization": f"Bearer {token}"},
                                cost=READ if method == "GET" else CHANGE)
        return json.loads(answer) if answer else {}  # (nothing after a DELETE)
    except urllib.error.HTTPError as e:
        if e.code == 401 and kept:  # the kept access token no longer counts: nothing was done, a new one tells why
            _access = ("", 0.0)
            return call(cfg, what, params, method, body)
        reason, message = _error(e)
        if reason == "accessNotConfigured" or "it is disabled" in message:
            raise AccountError("The YouTube Data API is still switched off in your Google project (step 3). "
                               "After switching it on, Google needs a few minutes.") from e
        if reason in ("quotaExceeded", "dailyLimitExceeded"):
            http.used_up("youtube_api")
            raise AccountError(LIMIT_USED_UP, passing=True) from e
        raise AccountError(f"YouTube answered: {message or e.code}", reason, passing=_busy(e),
                           refused=not _busy(e) and e.code != 401) from e
    except http.LimitReached as e:
        raise AccountError(LIMIT_USED_UP, passing=True) from e
    except (OSError, http.ProviderDown) as e:
        raise AccountError("YouTube can't be reached right now.", passing=True) from e


def playlist_id(url: str) -> str:
    """'https://www.youtube.com/playlist?list=PL…' -> 'PL…'"""
    return (parse_qs(urlsplit(url).query).get("list") or [""])[0]


def playlist_items(cfg: Config, url: str) -> dict[str, list[str]]:
    """Every video of a playlist with its places in it (the ids `remove_video` needs; a video can be in it twice)."""
    return {vid: [item_id for item_id, _at in places] for vid, places in playlist_places(cfg, url).items()}


def playlist_places(cfg: Config, url: str) -> dict[str, list[tuple[str, int]]]:
    """Every video of a playlist with its places in it: [(the id of the place, its position from 0)]."""
    places: dict[str, list[tuple[str, int]]] = {}
    page, n = "", 0
    while True:
        answer = call(cfg, "playlistItems", {"part": "snippet,contentDetails", "playlistId": playlist_id(url), "maxResults": "50"}
                      | ({"pageToken": page} if page else {}))
        for item in answer.get("items") or []:
            at = (item.get("snippet") or {}).get("position", n)
            places.setdefault(item["contentDetails"]["videoId"], []).append((item["id"], at))
            n += 1
        page = answer.get("nextPageToken") or ""
        if not page:
            return places


GONE_UPLOADS = ("deleted", "failed", "rejected")  # status.uploadStatus of a video YouTube doesn't play


def blocked_in(details: dict, country: str) -> bool:
    """contentDetails.regionRestriction: a list of the countries that may watch it, or of those that may not."""
    rule = details.get("regionRestriction") or {}
    if not country:
        return False
    if "allowed" in rule:
        return country not in rule["allowed"]
    return country in (rule.get("blocked") or [])


def video_states(cfg: Config, ids: list[str], country: str = "") -> dict[str, tuple[str, str]]:
    """What YouTube says about these videos, 50 per request (1 unit each): {id: (state, reason)} with state "" (fine),
    "age" (18+), "blocked" (not in `country`; only judged when it is known) or "gone". A video YouTube doesn't return
    is deleted or someone else's private one: "gone". The API doesn't show members-only videos. Raises AccountError
    (nothing is answered then)."""
    states: dict[str, tuple[str, str]] = {}
    for i in range(0, len(ids), 50):
        part = ids[i:i + 50]
        answer = call(cfg, "videos", {"part": "status,contentDetails", "id": ",".join(part), "maxResults": "50"})
        for item in answer.get("items") or []:
            status, details = item.get("status") or {}, item.get("contentDetails") or {}
            upload = status.get("uploadStatus", "")
            if upload in GONE_UPLOADS:
                why = status.get("rejectionReason") or status.get("failureReason") or upload
                states[item["id"]] = ("gone", f"YouTube: {upload} ({why})" if why != upload else f"YouTube: {upload}")
            elif status.get("privacyStatus") == "private":
                states[item["id"]] = ("gone", "YouTube: private video")
            elif blocked_in(details, country):
                states[item["id"]] = ("blocked", f"YouTube: not available in your country ({country})")
            elif (details.get("contentRating") or {}).get("ytRating") == "ytAgeRestricted":
                states[item["id"]] = ("age", "YouTube: age-restricted")
            else:
                states[item["id"]] = ("", "")
        for vid in part:
            states.setdefault(vid, ("gone", "YouTube: not found (deleted, or a private video)"))
    return states


def insert_video(cfg: Config, url: str, video_id: str, position: int | None = None) -> None:
    """Put a video into a playlist on YouTube at that position (None: at the end; 50 units). A playlist YouTube sorts itself (by date,
    by views) takes no position: YouTube puts it where it belongs."""
    snippet = {"playlistId": playlist_id(url), "resourceId": {"kind": "youtube#video", "videoId": video_id}}
    try:
        call(cfg, "playlistItems", {"part": "snippet"}, method="POST", body={
            "snippet": snippet | ({} if position is None else {"position": position})})
    except AccountError as e:
        if e.reason != "manualSortRequired" or position is None:
            raise
        call(cfg, "playlistItems", {"part": "snippet"}, method="POST", body={"snippet": snippet})


def remove_video(cfg: Config, places: list[str]) -> None:
    """Take a video out of a playlist on YouTube (50 units of the 10 000 a day for each place)."""
    for item_id in places:
        try:
            call(cfg, "playlistItems", {"id": item_id}, method="DELETE")
        except AccountError as e:
            if e.reason != "playlistItemNotFound":  # gone already: that is what was wanted
                raise


def refresh_account(cfg: Config, playlists: list[str], new_token: bool = False) -> dict:
    """Ask YouTube which channel this is and which of `playlists` (their links) belong to it: only those can be
    changed. The answer, or what is wrong with the sign-in, is kept. A passing problem changes nothing that is kept: it
    is only in the answer ("unchecked"). new_token: not with the access token still kept, so that a sign-in that ended
    shows now. Raises AccountError if nobody is signed in."""
    global _access
    who = account(cfg)
    if who is None:
        raise AccountError("Not signed in to YouTube.")
    if new_token:
        _access = ("", 0.0)
    try:
        mine = (call(cfg, "channels", {"part": "snippet", "mine": "true"}).get("items") or [None])[0]
        if mine is None:
            raise AccountError("This Google account has no YouTube channel: sign in with the one that owns the playlists.")
        ids = list(dict.fromkeys(pid for url in playlists if (pid := playlist_id(url))))
        owners: dict[str, str] = {}
        for i in range(0, len(ids), 50):
            found = call(cfg, "playlists", {"part": "snippet", "id": ",".join(ids[i:i + 50]), "maxResults": "50"})
            owners |= {p["id"]: p["snippet"]["channelId"] for p in found.get("items") or []}
        # someone else's private playlist isn't listed at all: not yours either
        news = {"channel_id": mine["id"], "channel": mine["snippet"]["title"], "problem": "", "ended": False,
                "editable": [pid for pid in ids if owners.get(pid) == mine["id"]],
                "foreign": [pid for pid in ids if owners.get(pid) != mine["id"]]}
    except AccountError as e:
        if e.passing:
            return (account(cfg) or who) | {"unchecked": str(e)}
        news = {"problem": str(e)}
    now = _update(cfg, who["refresh_token"], **news)
    if now is None:
        raise AccountError("Signed out of YouTube, or signed in again, meanwhile.")
    return now


def of_another_channel(cfg: Config, url: str) -> bool:
    """Is this playlist known to belong to another channel than the one signed in? Then it is never tried to change it."""
    return playlist_id(url) in ((account(cfg) or {}).get("foreign") or ())


def owners_unknown(cfg: Config, playlists: list[str]) -> bool:
    """Is there one of `playlists` (links) whose owner wasn't asked for yet, with a sign-in that can tell?"""
    who = account(cfg)
    if who is None or who.get("ended"):
        return False
    known = {*who.get("editable", ()), *who.get("foreign", ())}
    return any(pid not in known for url in playlists if (pid := playlist_id(url)))


def check_ended(cfg: Config) -> None:
    """Once the 7 days of an app in "Testing" are over (or the end Google named): does the sign-in still work? A new
    access token tells (no quota). LibSync can't know which kind of app it is, and needn't: a sign-in that still works is
    of the other kind. Google not reached: asked again at the next call."""
    who = account(cfg)
    if who is None or who.get("ended") or who.get("outlived"):
        return
    since = who.get("signed_in")  # none: signed in before this was noted, so it is asked now and in 7 days
    if since:
        due = datetime.fromisoformat(who["ends"]) if who.get("ends") else datetime.fromisoformat(since) + TESTING_ENDS
        if datetime.now() < due:
            return
    token = who["refresh_token"]
    try:
        _token(cfg, {"grant_type": "refresh_token", "refresh_token": token})
    except AccountError:
        return  # (ended: noted by _token)
    _update(cfg, token, **({"outlived": True} if since else {"signed_in": _stamp(datetime.now())}))


def ends_soon(who: dict | None) -> tuple[datetime, bool] | None:
    """(when, is that sure?) if the sign-in ends within WARN_BEFORE. Not sure: Google named no end, and it may be a lasting
    one; never said again once one of this Google app has outlived the 7 days."""
    if not who or who.get("ended") or who.get("problem"):
        return None
    if who.get("ends"):
        at, sure = datetime.fromisoformat(who["ends"]), True
    elif who.get("signed_in") and not who.get("outlived") and not who.get("lasts"):
        at, sure = datetime.fromisoformat(who["signed_in"]) + TESTING_ENDS, False
    else:
        return None
    return (at, sure) if timedelta(0) < at - datetime.now() <= WARN_BEFORE else None


def close_notice(cfg: Config, soon: bool = False) -> None:
    """You closed the notice that this sign-in has ended (soon: is about to end)."""
    if (who := account(cfg)) is not None:
        _update(cfg, who["refresh_token"], **{"soon_closed" if soon else "notice_closed": True})
