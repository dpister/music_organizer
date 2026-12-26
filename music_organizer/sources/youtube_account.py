"""Signed in to your YouTube account, to change your playlists (yt-dlp can only read).

Google only lets a registered app do that. You register your own (Settings → This computer → YouTube playlists):
its client id and secret are in the settings; `auth_url()` sends your browser to Google's sign-in page, Google
sends it back to /app/youtube/callback with a code, `finish()` turns the code into a refresh token. LibSync never
sees your password. The token stays on this computer (`local_dir()/youtube-account.json`), never in the library.

`call()` is the one door to the YouTube Data API.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
import urllib.error
from urllib.parse import parse_qs, urlencode, urlsplit

from music_organizer.config import HOST, PORT, Config, local_dir, write_json
from music_organizer.metadata import http

REDIRECT = f"http://{HOST}:{PORT}/app/youtube/callback"
AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REVOKE = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/youtube/v3/"
SCOPE = "https://www.googleapis.com/auth/youtube"  # Google has no narrower one that may change playlists
ENABLE_API = "https://console.cloud.google.com/apis/library/youtube.googleapis.com"
SIGN_IN_MINUTES = 15

_lock = threading.Lock()
_waiting: dict[str, tuple[str, float]] = {}  # state -> (code verifier, when): sign-ins started, not finished
_access: tuple[str, float] = ("", 0.0)       # (access token, valid until)


QUOTA_USED_UP = "Today's YouTube quota of your Google project is used up."


class AccountError(RuntimeError):
    """What went wrong, in words for you. reason: YouTube's own name for it."""

    def __init__(self, message: str, reason: str = ""):
        super().__init__(message)
        self.reason = reason


def _file():
    return local_dir() / "youtube-account.json"


def account(cfg: Config) -> dict | None:
    """Who is signed in: {"channel", "channel_id", "problem", "editable": [...], "foreign": [...]}; None: nobody (or
    with another Google app than the one in the settings)."""
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if data.get("refresh_token") and data.get("client_id") == cfg.google_client_id.strip() else None


def ready(cfg: Config) -> bool:
    """Are the client id and secret of your Google app filled in?"""
    return bool(cfg.google_client_id.strip() and cfg.google_client_secret.strip())


# ---------- signing in ----------

def auth_url(cfg: Config) -> str:
    if not ready(cfg):
        raise AccountError("Fill in the client ID and the client secret first (Settings → This computer).")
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


def finish(cfg: Config, code: str, state: str, error: str = "", playlists: list[tuple[str, str]] = ()) -> dict:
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
    _save({"client_id": cfg.google_client_id.strip(), "refresh_token": tokens["refresh_token"]})
    return refresh_account(cfg, list(playlists))


def disconnect(cfg: Config) -> None:
    """Forget the sign-in here and tell Google that it is no longer valid."""
    global _access
    who = account(cfg)
    _file().unlink(missing_ok=True)
    _access = ("", 0.0)
    if who:
        try:
            _post(REVOKE, {"token": who["refresh_token"]})
        except Exception:  # noqa: BLE001 - offline: the token is gone here anyway
            pass


def _save(data: dict) -> None:
    write_json(_file(), data)


def _post(url: str, form: dict[str, str]) -> bytes:
    return http.get_bytes(url, "youtube_api", data=urlencode(form).encode(), breaker=False,
                          content_type="application/x-www-form-urlencoded")


def _token(cfg: Config, form: dict[str, str]) -> dict:
    """Ask Google for tokens; the access token is remembered until it runs out (an hour)."""
    global _access
    try:
        answer = json.loads(_post(TOKEN, {"client_id": cfg.google_client_id.strip(),
                                          "client_secret": cfg.google_client_secret.strip(), **form}))
    except urllib.error.HTTPError as e:
        code = _error(e)[0]
        raise AccountError({
            "invalid_client": "Google doesn't know this client ID and secret: check them in the settings.",
            "invalid_grant": "The sign-in is no longer valid: sign in again. (Google ends it after 7 days while your "
                             "Google app is in \"Testing\".)",
        }.get(code, f"Google refused the sign-in ({code or e.code})")) from e
    except (OSError, http.ProviderDown) as e:
        raise AccountError("Google can't be reached right now.") from e
    _access = (answer["access_token"], time.time() + float(answer.get("expires_in") or 0) - 60)
    return answer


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
    who = account(cfg)
    if who is None:
        raise AccountError("Not signed in to YouTube.")
    token = _access[0] if _access[1] > time.time() else \
        _token(cfg, {"grant_type": "refresh_token", "refresh_token": who["refresh_token"]})["access_token"]
    try:
        answer = http.get_bytes(f"{API}{what}?{urlencode(params)}", "youtube_api", breaker=False, method=method,
                                data=json.dumps(body).encode() if body is not None else None,
                                accept="application/json", headers={"Authorization": f"Bearer {token}"})
        return json.loads(answer) if answer else {}  # (nothing after a DELETE)
    except urllib.error.HTTPError as e:
        reason, message = _error(e)
        if reason == "accessNotConfigured" or "it is disabled" in message:
            raise AccountError("The YouTube Data API is still switched off in your Google project (step 3). "
                               "After switching it on, Google needs a few minutes.") from e
        if reason in ("quotaExceeded", "dailyLimitExceeded"):
            raise AccountError(QUOTA_USED_UP) from e
        raise AccountError(f"YouTube answered: {message or e.code}", reason) from e
    except (OSError, http.ProviderDown) as e:
        raise AccountError("YouTube can't be reached right now.") from e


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


def refresh_account(cfg: Config, playlists: list[tuple[str, str]]) -> dict:
    """Ask YouTube which channel this is and which of `playlists` [(name, url)] belong to it: only those can be
    changed. The answer (or what is wrong) is kept for the Settings page."""
    who = account(cfg)
    if who is None:
        raise AccountError("Not signed in to YouTube.")
    who = {k: who[k] for k in ("client_id", "refresh_token")} | {"channel": who.get("channel", ""), "problem": "",
                                                               "editable": [], "foreign": []}
    try:
        mine = (call(cfg, "channels", {"part": "snippet", "mine": "true"}).get("items") or [None])[0]
        if mine is None:
            raise AccountError("This Google account has no YouTube channel: sign in with the one that owns the playlists.")
        who["channel_id"], who["channel"] = mine["id"], mine["snippet"]["title"]
        ids = {playlist_id(url): name for name, url in playlists if playlist_id(url)}
        owners: dict[str, str] = {}
        for i in range(0, len(ids), 50):
            found = call(cfg, "playlists", {"part": "snippet", "id": ",".join(list(ids)[i:i + 50]), "maxResults": "50"})
            owners |= {p["id"]: p["snippet"]["channelId"] for p in found.get("items") or []}
        for pid, name in ids.items():  # someone else's private playlist isn't listed at all: not yours either
            who["editable" if owners.get(pid) == who["channel_id"] else "foreign"].append(name)
    except AccountError as e:
        who["problem"] = str(e)
    _save(who)
    return who
