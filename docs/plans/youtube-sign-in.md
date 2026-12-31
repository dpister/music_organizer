# YouTube sign-in and playlists of other channels (planned 2026-12-30; steps 1 to 3 are built)

Goals: LibSync knows when the sign-in has ended and says so; it never tries to change a playlist of another channel; an
action with YouTube ticked happens in LibSync and on YouTube, or in neither; a job that finds the sign-in ended asks
you to sign in again and goes on. How it works today: [youtube-account.md](../youtube-account.md).

Four steps in this order, each with its tests, docs and commit. When all are built: delete this file.

## Today's gap
- The sign-in ends while a job runs: the songs left stay as they are, and you start the action again after signing in.

## 1. Sign-in status and owners (built)
How it works: [youtube-account.md](../youtube-account.md#signing-in).

## 2. Only your own playlists (built)
How it works: [youtube-account.md](../youtube-account.md#what-changes-youtube).

## 3. YouTube first, then LibSync (built)
[youtube-account.md](../youtube-account.md#order-youtube-first-then-libsync).

## 4. The sign-in window
Like the [outage window](../outages.md#the-outage-window): opened from the jobs panel, notification with sound, one
question at a time, never with the write lock or a playlist lock held. Unlike it, also for a job of one song.

Opens when a YouTube job finds the sign-in ended, at its start or between two YouTube changes. (Known before: the options
are greyed out, no job starts.) Quota, no connection and refusals don't open it.

| | |
|---|---|
| **Sign in again** | Google's page in the browser. Signed in: the window closes, the owners are read again (it may be another channel), the job goes on where it stopped. |
| **Cancel** (preselected) | The job ends. Songs not done stay unchanged in LibSync and on YouTube. |

- **Timer:** 2 minutes (`outages.ASK_FOR`), then Cancel. After **Sign in again**: 15 minutes (`SIGN_IN_MINUTES`).
- A sign-in that fails on Google's page leaves the window open with the reason.
- Signing in from Settings meanwhile answers the window too. Other YouTube jobs that wait go on or are cancelled with it.
- **Ended partway through** (rare: the access token from the start lasts about an hour): changes already made on YouTube
  can't be taken back without a sign-in. Finished songs stay finished, the others stay as they were. A song in several
  playlists can be half done: the result names it and its playlists, and its YouTube steps are in the History where
  the song still has one.
- New row in [vocabulary.md](../vocabulary.md) first: **sign-in window**.

## Tests
No network; Google's answers monkeypatched as in `tests/test_youtube_account.py`.
4. Sign in again → goes on; Cancel and timer → nothing changed; another channel; ended partway through.

## Docs and promises to update
[youtube-account.md](../youtube-account.md), [history.md](../history.md), [sync.md](../sync.md),
[duplicates.md](../duplicates.md), [actions.md](../actions.md), [jobs.md](../jobs.md), [ui.md](../ui.md),
[apis.md](../apis.md) (units), `PRIVACY.md`.

## Not planned
Retrying failed YouTube changes automatically; the outage window for YouTube account jobs.
