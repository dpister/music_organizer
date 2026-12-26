# The YouTube account (optional)

Needed to **change** YouTube playlists, and used for the daily check of every video ([sources.md](sources.md#how-a-video-is-checked)).
Playlists are read with yt-dlp (no sign-in for public and unlisted, cookies for
your private ones). `sources/youtube_account.py`: `call()` is the only door to the YouTube Data API. What it reads,
stores and changes is promised in [PRIVACY.md](../PRIVACY.md): update it with any change.

## What changes YouTube
Only these, each after a confirmation:
- *Delete* on an untracked video (Import page, `untracked.delete_video`): removed from the playlists it is listed for.
  YouTube has no undo. If YouTube refuses one (not your playlist, quota), the remaining videos aren't tried.
- *Replace Video on YouTube* (source window, a row's Video menu, Actions box: `app.job_replace_on_youtube`, stops when the
  quota is used up; `untracked.replace_on_youtube`).
- Adding / removing / deleting songs with YouTube ticked in the confirmation (`app.change_playlist`, `app._delete` →
  `app.job_change_youtube` → `untracked.change_on_youtube`): reads the playlist, changes only what isn't so yet, notes
  every step at once; if YouTube refuses one, the rest of that playlist isn't tried.
- Marking songs as local only, or removing the mark, with the YouTube box ticked (`app.local_only_on_youtube` →
  `app.job_change_youtube`).
- Merging two songs with *Also on YouTube* ticked (`app.job_merge_youtube`,
  [duplicates.md](duplicates.md#youtube-also-on-youtube-youtubetrue)).
- Undo of an entry with YouTube steps, with *Also undo on YouTube* ticked (unticked by default; `app.job_undo_youtube`,
  [history.md](history.md#youtube)).

Every step is noted in the song's History entry too (playlist, video, insert or remove, position).

Changes to one YouTube playlist run one after another (`untracked.playlist_lock`, from reading the playlist until its
changes are done): two at once could add a video twice or reinsert at a moved position. Other playlists and database
checks don't wait; a button (*Replace Video on YouTube*) waits for a job on the same playlist.

Each of these is offered whether you are signed in or not. Without a sign-in, with one that doesn't work (the last
check in Settings found a problem), or for a playlist of another channel, it is greyed out and says why
(`app.youtube_access`).

What is done only locally shows in the song's Video as *Not in playlist* / *Still in playlist* (`untracked.mismatch`).

## Replacing a video
- **Locally** (*Replace source link locally*): LibSync only. The old video becomes untracked; the song *Not in playlist*.
- **On YouTube:** in every playlist the song is in that still has one of its old videos, the new video is inserted at
  the old one's position, then the old one removed (never missing). A playlist YouTube sorts itself takes no position.
  Already there: only the old one is removed. Steps are noted at once.
- YouTube refuses everything: nothing changes in LibSync. Partly done: the song has its new video and a message says
  what is left. Undo changes YouTube only when you tick *Also undo on YouTube*; a dead video can't go back in.

## Signing in
Settings → This computer → YouTube playlists (shows the channel and which imported playlists it owns). You register
your own Google app (steps in Settings); quota (10 000 units/day) and limits are per project, and no secret is in the repo.
- **Personal mode** ([Google](https://support.google.com/cloud/answer/15544987#personal-mode-onboarding)): only the
  account that made it, no verification, no warning page, sign-in doesn't expire. Other accounts (also a Brand Account
  channel of the same person): "403 client_user_mismatch". Can't be changed into External.
- **External** (for a Brand Account channel): in "Testing" the managing account must be a test user (else "403
  access_denied") and sign-ins end after 7 days. "In production" no limit, but a warning page; Google may require a home
  page and privacy policy (PRIVACY.md) and some people can't publish at all (December 2026).
- OAuth for desktop apps in the browser (Google refuses app windows), PKCE and a one-time `state`; redirect
  `http://127.0.0.1:8765/app/youtube/callback`. Scope `https://www.googleapis.com/auth/youtube` (no narrower one can edit playlists).
- Client ID and secret: this computer's `settings.json`; refresh token: `local_dir()\youtube-account.json`; never in the
  library. *Sign out* deletes and revokes it.
- Cost: reading 1 unit per 50 entries or videos, insert/delete 50 each: about 100 replaced songs a day ([apis.md](apis.md#limits)).
  The daily video check of a library of 1000 songs costs about 20 units.
