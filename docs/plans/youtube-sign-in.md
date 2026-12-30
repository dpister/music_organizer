# YouTube sign-in and playlists of other channels (planned 2026-12-30, nothing built)

Goals: LibSync knows when the sign-in has ended and says so; it never tries to change a playlist of another channel; an
action with YouTube ticked happens in LibSync and on YouTube, or in neither; a job that finds the sign-in ended asks
you to sign in again and goes on. How it works today: [youtube-account.md](../youtube-account.md).

Four steps in this order, each with its tests, docs and commit. When all are built: delete this file.

## Today's gaps
- `refresh_account` (who is signed in, `editable` / `foreign`) runs only at sign-in and with the test button in Settings.
- `invalid_grant` in any other call isn't saved: Settings still says "Signed in as ...", the options stay enabled. The
  automatic check (`auto_check`) is quiet, so its error is never seen.
- "Google can't be reached" during `refresh_account` is saved as `problem` and greys out everything until the next test.
- `foreign` holds playlist names: a rename loses the mark; a playlist imported or linked later counts as yours.
- Only `yt.why`, not the owner, is checked by: *Replace Video on YouTube*, *Delete Song*, *Delete* on an untracked
  video, Undo with *Also undo on YouTube*.
- `job_delete_untracked` stops at the first refusal: if a video's first playlist is another channel's, yours isn't
  changed and the other videos aren't tried.
- *Mark as local only* / *Remove local only mark* leave out other channels' playlists without saying so.
- `job_replace_on_youtube` counts a song as not done if only another channel's playlist refused.
- Adding, removing, deleting, merging and local only change LibSync first and YouTube later in a job: a failure leaves
  a mismatch.

## 1. Sign-in status and owners
- `invalid_grant` is saved as `problem` wherever `_token` meets it (one place), with a visible notice, once per sign-in.
- A connection failure is never saved as `problem`; the last known answer stays.
- `editable` / `foreign` by playlist ID. An old `youtube-account.json` with names: owners unknown until the next check.
- **Unknown owner:** the options stay enabled; the check at the start of the job decides.
- `refresh_account` runs also: after importing a playlist or changing its link, when Settings opens (in the background,
  the page doesn't wait), in the daily account check, and at the start of every YouTube job (step 3). Cost: 1 unit + 1 per
  50 playlists.
- **7 days:** Google ends sign-ins of apps in "Testing" after 7 days; those in personal mode or production don't end
  that way. LibSync needn't know which one it is: save when you signed in, and once 7 days have passed ask Google for
  a new access token (no quota), at that moment or at the next app start. Refused: `problem` + notice. Accepted: no further
  special check. Only the sign-in's status changes, no song (the rule "nothing changes at app start" holds).
- `refresh_token_expires_in`: documented only for time-limited access. Look whether a "Testing" sign-in gets it too; if
  so, Settings says "Sign-in ends on ...". Nothing depends on it.

## 2. Only your own playlists
One function splits the playlists of an action into yours and other channels'; every action uses it, for the
confirmation and in the job. *Merge* (`merge_youtube`) works like this already.

| Playlists of the action | Confirmation | Job |
|---|---|---|
| all yours | as now | changes all |
| some yours | "Not changed: “X” (another channel)" | changes yours, never tries the others |
| none yours | YouTube option greyed out with the reason | nothing on YouTube |

- Actions: add to / remove from a playlist, *Replace Video on YouTube*, *Delete Song*, *Delete* on an untracked video,
  *Mark as local only* / *Remove local only mark*, *Merge*, Undo.
- Selected songs: where the confirmation can't know the names, it says that playlists of other channels are left out; the
  job's result names them. A skipped playlist is not a failure ("Not done").
- *Delete* on an untracked video: possible if one of its playlists is yours; it stays listed for the others. One refusal no
  longer stops the other playlists or videos, unless it holds for all (sign-in, quota, no connection).
- **What stays different:** a skipped playlist keeps the old or deleted video. The song shows *Not in playlist* there,
  or the video is listed on the Import page. That is accurate and expected; the confirmation said so.

## 3. YouTube first, then LibSync
Only with YouTube ticked; without it everything stays as it is now (at once, in LibSync only).

1. The job asks for a new access token (valid about an hour) and the owners (`refresh_account`).
2. Per song: the changes in your YouTube playlists.
3. Only when they are done: the change in LibSync, in the same History entry as the YouTube steps.

- For: add / remove, *Delete Song*, *Merge*, *Mark as local only* / *Remove local only mark*, Undo with *Also undo on
  YouTube*. *Replace Video on YouTube* and *Delete* on an untracked video work in this order already.
- YouTube fails (quota, no connection, refusal): that song stays unchanged in LibSync, the job's result names it.
- *Delete Song* and *Merge* have no Undo: this order is what makes Cancel possible for them.
- The page shows the change when the job is done, a moment later than now; until then the song shows that a job works on it.
- The confirmation was answered before the job ran: the job works out the changes again from the current state (a merge
  above all) and does nothing if the song is gone.
- Online calls outside the write lock ([replay.md](../replay.md)); `untracked.playlist_lock` as now.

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
1. `invalid_grant` saved and shown; no connection keeps the status; rename keeps the owner; import and new link read the
   owners; the 7-day check once, refused and accepted.
2. Every action with all / some / none of the playlists yours: no call for another channel's; the Import page with the other
   channel's playlist first.
3. Every action with YouTube failing: song, playlists, file and History unchanged. Without YouTube ticked: as now.
4. Sign in again → goes on; Cancel and timer → nothing changed; another channel; ended partway through.

## Docs and promises to update
[youtube-account.md](../youtube-account.md), [history.md](../history.md), [sync.md](../sync.md),
[duplicates.md](../duplicates.md), [actions.md](../actions.md), [jobs.md](../jobs.md), [ui.md](../ui.md),
[apis.md](../apis.md) (units), `PRIVACY.md` (the time of the sign-in and the owners by ID are stored; read more often).

## Not planned
Retrying failed YouTube changes automatically; the outage window for YouTube account jobs.
