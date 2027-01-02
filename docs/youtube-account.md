# The YouTube account (optional)

Needed to **change** YouTube playlists, and used for the daily check of every video ([sources.md](sources.md#how-a-video-is-checked)).
Playlists are read with yt-dlp (no sign-in for public and unlisted, cookies for
your private ones). `sources/youtube_account.py`: `call()` is the only door to the YouTube Data API. What it reads,
stores and changes is promised in [PRIVACY.md](../PRIVACY.md): update it with any change.

## What changes YouTube
Only these, each after a confirmation:
- *Delete* on an untracked video (Import page, `untracked.delete_video`): removed from the playlists it is listed for.
  YouTube has no undo. A playlist YouTube refuses isn't tried again, the others are; what holds for all (quota, no
  connection, sign-in: not `AccountError.refused`) stops the job.
- *Replace Video on YouTube* (source window, a row's Video menu, Actions box: `app.job_replace_on_youtube`, stops when the
  quota is used up; `untracked.replace_on_youtube`).
- With YouTube ticked in the confirmation, in the [order below](#order-youtube-first-then-libsync):
  - adding / removing songs (`app.job_change_playlist`), *Delete Song* (`app.job_delete`)
  - *Mark as local only* / *Remove local only mark* (`app.job_local_only`)
  - merging two songs (`app.job_merge`, [duplicates.md](duplicates.md#youtube-also-on-youtube-youtubetrue))
  - Undo of an entry with YouTube steps (`app.job_undo`, [history.md](history.md#youtube))

## Order: YouTube first, then LibSync
`services/youtube_first.YouTubeFirst`, one job per action; with YouTube unticked, or nothing to change there, LibSync
changes at once.
1. Before the first change: a new access token (about an hour) and the owners (`refresh_account(new_token=True)`).
2. Per song: its steps on YouTube, worked out from how things are now (`plan`). All its playlists are read before the
   first one is changed; only what isn't so yet is changed (`untracked.change_on_youtube`).
3. Only when all steps are done: the change in LibSync (`change`), in one History entry with the steps.

- **YouTube doesn't do it:** the song stays as it is in LibSync, the job's message names it and why; nothing done at all:
  the job failed. A refusal (`AccountError.refused`) holds for that playlist (`videoNotFound`: for that video), anything else
  (quota, no connection, sign-in) for all songs that are left. Songs with nothing to change on YouTube are changed all the same.
- **Half done** (a song in several playlists, or a stopped job): unchanged in LibSync, the message names the playlists, the
  steps are an entry of its History. The same action again does the rest.
- Meanwhile the song shows *Working…* (Video) and is as before; the song and playlist pages look again until it is done.
- **No internet connection** ([connection.md](connection.md#jobs)): a change whose answer got lost on the way may be done: it is
  looked up in the playlist read again, not made twice, and noted in the History (`YouTubeFirst._sent`).
- **The sign-in has ended:** the [sign-in window](#the-sign-in-window).
- Not in this order's jobs, but the same order: *Replace Video on YouTube*.

Every step is noted in the song's History entry too (playlist, video, insert or remove, position).

Changes to one YouTube playlist run one after another (`untracked.playlist_lock`, from reading the playlist until its
changes are done): two at once could add a video twice or reinsert at a moved position. Other playlists and database
checks don't wait; a button (*Replace Video on YouTube*) waits for a job on the same playlist.

Each of these is offered whether you are signed in or not. Without a sign-in, with one that doesn't work (the last
check found a problem), or for a playlist of another channel, it is greyed out and says why
(`app.youtube_access`).

**Playlists of another channel** are never tried (`youtube_account.of_another_channel`, in every job). An action with some
of them changes yours; its window names the others (`YouTubeAccess.split` / `left_out`, `app.swap_help`; for selected
songs only that they are left out), the job's result too (`app.left_alone`: not a failure). With none of yours it is greyed
out (`why_none`). They keep what they had: the song shows *Not in playlist* there, or the video stays on the Import page.
*Replace Video on YouTube* of one song asks only when a playlist is left out.

What is done only locally shows in the song's Video as *Not in playlist* / *Still in playlist* (`untracked.mismatch`).

## The sign-in window
`services/sign_in.py`, `_sign_in_window.html`. A job that changes YouTube finds that Google ended the sign-in, at its start or
between two changes: it waits and asks. Opened and notified like the [outage window](outages.md#the-outage-window),
but also for a job of one song, and without *Close* or Esc (`data-must`): it stays until the job goes on or ends. In the jobs above, *Replace Video on YouTube* (Actions box) and *Delete* on untracked videos.

| | |
|---|---|
| **Sign in again** | Google's page in the browser. Signed in (from here, Settings or the banner): the owners are read again, as it may be another channel, and the job goes on where it stopped. |
| **Cancel** (preselected) | The job ends (`cancelled`). Songs not done stay unchanged in LibSync and on YouTube. |

- **Timer:** 2 minutes (`outages.ASK_FOR`), then Cancel; after *Sign in again* 15 minutes (`SIGN_IN_MINUTES`). A sign-in that
  fails on Google's page leaves the window open with the reason.
- One question for all jobs that wait. Cancel also ends the jobs behind them; one you start later asks again.
- It waits without the write lock or a `playlist_lock`. The access token lasts about an hour, so ending between two changes is
  rare: a song in several playlists can then be half done (above).
- Not asked: signed out by you, limit used up, no connection, a refusal; and buttons that don't start a job (*Replace Video on
  YouTube* of one song says that you have to sign in again).

## Units
Google allows 10 000 units a day ([apis.md](apis.md#limits)). The confirmation of an action that changes YouTube says what it
needs, once the answers say that YouTube changes too (`data-confirm-cost` → `/youtube-cost`, `services/youtube_units.py`):
- **Enough:** a grey line for several songs, nothing for one.
- **Not enough:** a yellow line: what is left, until when, and for about how many songs it is enough. The action can be
  started all the same; the songs it isn't enough for stay as they are.
- An estimate: the job's own steps, without what is so already by the last check of the playlists, and the reading of the playlists.
- Not in it: *Undo for all* (LibSync only) and *Replace Video on YouTube* of one song, unless it asks for another reason.

## Replacing a video
- **Locally** (*Replace source link locally*): LibSync only. The old video becomes untracked; the song *Not in playlist*.
- **On YouTube:** in every playlist the song is in that still has one of its old videos, the new video is inserted at
  the old one's position, then the old one removed (never missing). A playlist YouTube sorts itself takes no position.
  Already there: only the old one is removed. Steps are noted at once.
- YouTube refuses everything: nothing changes in LibSync. Partly done: the song has its new video and a message says
  what is left. Undo changes YouTube only when you tick *Also undo on YouTube*; a dead video can't go back in.

## Signing in
Settings → Setup → *Change your YouTube playlists* (shows the channel and which imported playlists it owns). You register
your own Google app (steps in Settings); quota (10 000 units/day) and limits are per project, and no secret is in the repo.
- **Personal mode** ([Google](https://support.google.com/cloud/answer/15544987#personal-mode-onboarding)): only the
  account that made it, no verification, no warning page, sign-in doesn't expire. Other accounts (also a Brand Account
  channel of the same person): "403 client_user_mismatch". Can't be changed into External.
- **External** (for a Brand Account channel): in "Testing" the managing account must be a test user (else "403
  access_denied") and sign-ins end after 7 days. "In production" no limit, but a warning page; Google may require a home
  page and privacy policy (PRIVACY.md) and some people can't publish at all (December 2026).
- OAuth for desktop apps in the browser (Google refuses app windows), PKCE and a one-time `state`; redirect
  `http://127.0.0.1:8765/app/youtube/callback`. Scope `https://www.googleapis.com/auth/youtube` (no narrower one can edit playlists).
- **Does it still work?** (`refresh_account`: which channel, which imported playlists are its own, by YouTube's playlist id)
  is asked at sign-in, when Settings opens, by *Test again*, in the daily account check and on *Check now*, and when the
  owner of a playlist isn't known yet (after an import or a new link: `app.read_owners`). An unknown owner greys out
  nothing.
- **Ended** (`invalid_grant`): noted by whatever call finds it (`_token`); every page shows a banner (`_youtube_notice.html`)
  until you sign in again or close it. No connection, a busy Google or a used-up quota (`AccountError.passing`) change
  nothing that is known.
- **About to end** (`ends_soon`, a day before): the same banner says when, on every page, with *Sign in again* (the 7 days
  start again) and *Close* (for this sign-in; the banner that it has ended still comes). "Ends" if Google named the end, else
  "may end", and that never again once a sign-in with this Google app outlived the 7 days (`outlived`, then `lasts`).
- **7 days:** LibSync can't tell a "Testing" sign-in from a lasting one, so it asks once when 7 days are over
  (`check_ended`, `app.watch_sign_in` looks every 10 minutes and at app start; a new access token, no quota). Still valid:
  not asked again. If Google names an end (`refresh_token_expires_in`), that counts, and Settings shows it.
- Client ID and secret: the library's `settings.json` ([data-locations.md](data-locations.md)); refresh token: `local_dir()\youtube-account.json`, encrypted by
  Windows for your Windows account on this computer (`protect.py`, DPAPI; one from before 2027-01 at the next start, `protect_sign_in`), never
  in the library, so each computer signs in by itself. *Sign out* deletes and revokes it.
- Cost: reading 1 unit per 50 entries or videos, insert/delete 50 each: about 100 replaced songs a day ([apis.md](apis.md#limits)).
  The channel and the owners: 1 unit + 1 per 50 playlists.
  The daily video check of a library of 1000 songs costs about 20 units.
