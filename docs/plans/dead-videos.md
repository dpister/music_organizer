# Plan: dead videos, replacements and 18+ videos

Status (2026-12-14): **steps 1a–1d and 2 are built**, without the daily schedule of 1b and without the "Dead videos"
tab of 1c (the existing **Video gone** tab is used); **step 4 is built** (cookies only where needed, Deno as a
downloaded program, `yt-dlp[default]` for yt-dlp-ejs; song #92 downloaded in a trial run), without a separate *Test
cookies* button; step 3 (YouTube playlist edits): see there. Goal: LibSync notices when a song's video is gone (deleted,
private, blocked), finds another upload of the **same recording**, uses it, and (optionally) swaps it in the
YouTube playlist itself. Videos that are only age-restricted (18+) are not dead: they can be read and
downloaded with the cookies of an age-verified account.

What was built, and how it differs from the plan below:
- One classifier for YouTube's answers (`sources/ytdlp.classify_error`, `read_video`), `Source.video_state`
  (gone, blocked, members, age). yt-dlp only *warns* about an unplayable video when formats are optional: the
  warnings are judged too.
- *Check Video* (row menu, song page, Actions box), *Find another Upload*, *Search on YouTube*, *Add another
  Upload*, *Use this Upload* / *Not this Song* (docs/song-states.md, Video actions).
- The Wayback Machine (`metadata/archive.py`): instead of "the newest copies", a binary search for the newest copy
  that still shows the video (the newest copies were saved after it died). archive.org's certificate chain needs
  Python's strict check relaxed for that one service (docs/apis.md).
- A replacement is marked on the upload (`Source.replacement`) instead of a `names_source_id` on the song:
  `library.names_source` finds the song's own video from it.
- Sound threshold 90 %, measured on the library (docs/matching-rules.md, Replacing a dead video).
- A video found gone at import is checked at once (Wayback Machine, then the databases).
- Choosing an upload is in the History (field "video", Undo) and is followed by the same steps as an import
  (database search, automatic cover from the thumbnail); found uploads are listed under **Suggestions** on the song
  page and the rest are discarded when one is chosen.
- Found on the way: the title parser read "【手描き】ワールドイズマイン【PV】~ Hatsune Miku - World is Mine" as artist
  "ワールドイズマイン"; a Japanese title followed by "Artist - Title" in Latin letters is now read as that.

**Cookies, checked 2026-12-14:** the cookies.txt given belongs to the account that owns the
imported playlist. With it, YouTube no longer asks for the age of song #92, but
then offers only images: signed-in requests need yt-dlp's JavaScript challenge solver (a JavaScript runtime such as
Deno, plus the `yt-dlp-ejs` package), which isn't installed. Setting the cookies in Settings now would break *every*
download, not only the 18+ one. So step 4 needs: the runtime (downloaded like ffmpeg and fpcalc, `services/tools.py`),
`yt-dlp[default]` instead of `yt-dlp` (and in the launcher's daily update), and cookies only for the calls that
need them (4b). One cookies file, one account: the YouTube limits are counted per computer (`http.LIMITS`); more
accounts only if those limits turn out to be the bottleneck.

## What the library looks like today (checked 2026-12-14)

One playlist. 183 songs in the database, one upload each,
none marked dead (`Source.alive` is true for all; last checked 2026-11-29, at import).

- **YouTube now lists 184 videos.** The extra one, `EuJ6UR_pD5s`, comes back with no title, channel or length:
  its channel was terminated (the video check below confirms it). It was added after the import, so LibSync knows
  nothing about it: what it was can only be found in an archive (step 1d).
- **182 of 183 songs are downloaded, and all 182 have a fingerprint.** So for almost every song a replacement
  can be checked against the sound of the file you already have: the strongest check there is (step 2c).
- **The one song that isn't downloaded:** #92, Camellia, Nanahira "NANI THE FUCK!!" (`lQzu4721Cvw`): it is
  age-restricted.
- **Full check of every video:** see [Results of the video check](#results-of-the-video-check) below.

## The short answers

| Question | Answer |
|---|---|
| Is it possible? | Yes, all of it. Only a deleted video's *audio* can't be brought back, and the app doesn't need it: you have the file, and another upload replaces the video. |
| Recognize dead videos | No login. yt-dlp reads public playlists and videos anonymously. |
| Find and check a replacement | No login. YouTube search through yt-dlp, the sound compared with your file. |
| Use the replacement in LibSync (song page, download, tags) | No login. |
| Swap the video **in the YouTube playlist** | Needs permission to edit your YouTube playlists: a Google sign-in **once**, on Google's own page (OAuth). LibSync gets a token that can manage your YouTube account, never your password. yt-dlp can't write to YouTube at all. |
| 18+ videos | Needs the **cookies** of a Google account that YouTube has age-verified (a browser session, not the password). Settings already has the fields. |

**I never need your password**, and you should never type it into LibSync. The two things that act as a login
(the OAuth token and the cookies) stay on this computer in `%LOCALAPPDATA%\LibSync` (never in the library folder,
which Syncthing copies) and are only ever sent to Google/YouTube.

### What I need from you

1. **Decisions** (each one changes what gets built):
   - Should LibSync change the YouTube playlist at all, or only the library (step 3 is optional)?
   - If yes: change it **automatically** when the sound matches, or collect the changes in a list you confirm
     with one click? (My recommendation: a list. It is outward-facing and other people may see the playlist.)
   - Replace in place (remove the dead entry, insert the new video at the same position), or keep the dead entry
     and add the new one after it?
   - What counts as a replacement: only the **same recording** (sound matches), or also "the same song" when no
     same-recording upload exists (e.g. a TV-size or a different MV cut)? The second only as a suggestion?
2. **For playlist edits (step 3):** a Google Cloud project of your own with the YouTube Data API switched on and an
   OAuth client of type "Desktop app". Free, about 10 minutes; the app will show the steps. You download the
   client's JSON file and give it to LibSync in Settings. Then one sign-in in the browser.
   Do you own the playlist with the account you'd sign in with? (The API only edits your own playlists.)
3. **For 18+ videos (step 4):**
   - Which browser you use day to day. Firefox works best (yt-dlp reads its cookies directly, even while it is
     open). Chrome and Edge on Windows encrypt cookies so that other programs usually can't read them any more; with
     those, a `cookies.txt` export is the way (from a private window, see step 4).
   - Whether your Google account is age-verified (YouTube shows 18+ videos to it in the browser). In the EU and
     the UK YouTube may ask for an ID or a card first.
   - Whether you'd rather use a second Google account for this (see the risk in step 4).

---

## Kinds of "dead"

Not every failure means the video is gone. Today `sources/download.py` decides by keywords in yt-dlp's error
("unavailable", "private", ...), which can mark a video dead after a **temporary** problem: "Video unavailable.
This content isn't available, try again later" is how YouTube answers when it is throttling. That is fixed first.

| State | yt-dlp says (error or info) | Gone for good? | What LibSync does |
|---|---|---|---|
| Video | info, `availability` public / unlisted | | nothing |
| Video gone | "[Deleted video]", "[Private video]", "This video has been removed", "account ... terminated", "copyright claim", empty playlist entry | yes | find a replacement |
| Blocked here | "not available in your country", "blocked it on copyright grounds" | for you, yes | find a replacement |
| 18+ | "Sign in to confirm your age", or `age_limit: 18` | no | use cookies (step 4); without them, a replacement |
| Members only | "members-only content", `availability: subscriber_only / premium_only` | for you, yes | find a replacement |
| Try again later | "confirm you're not a bot", "try again later", HTTP 429, timeouts | no | change nothing; the provider pauses (`http.py`) |

`Source.alive` stays "can LibSync use this upload"; a new `Source.video_state` keeps which of the above it is, so
the Video part of the State can say *why* (Video gone / Blocked here / 18+ / Members only).

## Step 1: Recognize dead videos

### 1a. One place that decides
`sources/ytdlp.classify(error_or_info) -> (state, reason)`, used by the playlist import (`entry_is_dead` becomes a
part of it), the download, "Add another upload" and the new video check. Tests with the real error texts.

### 1b. Two ways to look
- **Playlist re-sync** (exists): one call per ~100 videos. Finds deleted, private and terminated videos, nothing
  else: a flat playlist listing doesn't show blocks or age limits.
- **Check videos** (new): one yt-dlp call per video, without downloading. Finds every state in the table. 184
  videos at the YouTube limit (2 s gap, 25 a minute) take about 8 minutes and use 184 of the 3 000 calls a day.
  - An action on the selection and on a playlist page ("Check videos").
  - A slow schedule, which is the TODO "scheduled checks of video ... whether it is still up": each day a small
    batch of the videos checked longest ago (e.g. 30 a day, so every video about once a week), as a normal job
    that ✕ Stop ends. Setting: on/off and how many a day.
  - Uses `Source.last_checked` (exists).

### 1c. Showing it
- The Video part of the State: Video gone / Blocked here / 18+ / Members only, with the reason and the date it
  was found (docs/song-states.md, Video, and "When a green part can turn orange": the video check).
- A library tab "Dead videos" (gone, blocked, members only), and "18+" only when no cookies are set.
- Song page: the dead upload stays listed with its snapshot (title, channel, length, thumbnail if the cover was
  saved), so you always see what it was.

### 1d. A video LibSync never saw
Like `EuJ6UR_pD5s`: dead before the import, so there is no snapshot. The playlist import already makes an
"Unavailable video (id)" song for it. New: ask the Internet Archive's Wayback Machine whether it saved the video's
page (`archive.org/wayback/available?url=youtube.com/watch?v=<id>`, then the saved page's title). If it did, the
title fills the snapshot (as a hint, not a fact) and step 2 can search with it. If not, the song stays
"Unavailable video" and you name it yourself, after which step 2 works as usual. New provider `archive` in
`http.LIMITS` (e.g. 1 s gap, 15 a minute, 500 a day), a row in docs/apis.md. Sends only the video id.

## Step 2: Find a replacement

Runs for every song whose upload is gone, blocked or members only, and on request ("Find another upload") for
any song (also an 18+ one, when you have no cookies: an official audio upload is often not age-restricted).

### 2a. Search
- yt-dlp search, flat (one call per query): `ytsearch15:<query>`, and YouTube Music's song search
  (`music.youtube.com/search?q=...`, songs only), which finds the "Artist - Topic" uploads: official audio from
  the label, the most stable kind of upload there is.
- Queries, at most three per song, the first that gives a good candidate wins:
  1. the song's names: `<artist> <title>` (+ the variant: "nightcore", "TV size", ...);
  2. the dead video's snapshot title, cleaned the way the title parser cleans it;
  3. for anime songs: `<series> <OP/ED n> <title>`.

### 2b. Narrow down (no more calls)
- Not: an upload already rejected for this song (`Source.rejected`), an upload of another song in the library,
  a dead or members-only search result.
- Length: within 3 s of the dead video's length (the snapshot has it for every imported video) or of your file's
  length. A full version isn't replaced by a TV size and the other way round.
- Variant: the candidate's title must give the same variant through the title parser (`detect`). A nightcore song
  is only replaced by a nightcore upload.
- Names: the matching code that compares a video to a database entry (`matching`, "fits the video") compares the
  candidate's title and channel to the song's names, Japanese readings included.
- Order: Topic channel / the artist's own channel / a label > others; "cover", "live", "reaction", "8D",
  "slowed" etc. only when the song is one; more views first among equals.

### 2c. Check by sound
For the best three candidates: download the audio (staging, as a download does), run `fpcalc -raw` on it and on
your file, and compare the two fingerprints directly on this computer: the share of matching bits at the best
time offset (the usual Chromaprint comparison; no AcoustID call, no key needed).
- **Same sound** (e.g. ≥ 90 % at the best offset over the first two minutes): it is the same recording.
  Thresholds tuned on your library: songs whose two uploads are known to be the same / different.
- **Different**: dropped (a re-recording, a different mix, a nightcore).
- **No file** (like song #92): if the song has a MusicBrainz recording, the candidate's fingerprint goes to AcoustID
  (exists, `metadata/fingerprint.py`) and must give that recording; otherwise names and length only, so it is a
  suggestion, never automatic.

Costs per dead song: one to three searches and up to three short downloads, all on the YouTube budget.

### 2d. Use it in LibSync
- **Same sound:** done automatically. The new upload becomes a `Source` of the song and its preferred upload; the
  dead one stays (marked, with its snapshot). Your file is kept (it is the same recording). If the new upload has
  clearly better audio (`best_abr`), "Download again" is offered, never done on its own.
- **Only names and length fit:** "Possible replacement" on the song page and in the Dead videos tab:
  "Use this upload" / "Not this one" (= reject, the existing `source_action`).
- **Nothing found:** "No replacement found", with the queries it tried; "Add another upload" (exists) for a link
  you found yourself, which then goes through 2c too.

**Names stay as they are.** Today a song's automatic names are rebuilt from its *preferred* upload
(`naming.video_detection` → `preferred_source`). A Topic upload called just "Magia" would then lose
"Madoka Magica, ED" from the names at the next database check. So the song gets a separate `names_source_id`:
the upload its names come from (the one it was imported from, kept with its snapshot even when the video is
gone). The replacement only gives the audio and the playlist slot. `video_detection` reads `names_source_id`;
"Use this upload for the names" on the song page switches it (and runs a check, as choosing another upload does
today). docs/song-states.md and docs/naming-rules.md say so.

## Step 3: Swap it in the YouTube playlist (optional)

yt-dlp only reads. Writing needs the **YouTube Data API v3** with an OAuth sign-in.

### 3a. Signing in
**Built** (Settings → This computer → YouTube playlists; [../sync.md](../sync.md)), simpler than planned below:
Google's new "Personal mode" needs no publishing, shows no warning page and never ends the sign-in after 7 days.
The ID and secret are pasted instead of a JSON file. 3b is built as *Replace song on Youtube*, one song
at a time from the upload window ([../sync.md](../sync.md#replacing-a-video)); the collected list and "Undo on YouTube" of 3c aren't.

- Settings → YouTube → "Connect YouTube account": you pick the client JSON from your Google Cloud project
  (copied to `%LOCALAPPDATA%\LibSync\youtube_client.json`), the browser opens Google's sign-in page, Google sends
  LibSync back a token (loopback redirect to `127.0.0.1`), which is saved in
  `%LOCALAPPDATA%\LibSync\youtube_token.json`. Scope: `https://www.googleapis.com/auth/youtube` (manage your
  YouTube account: the narrowest one that can edit playlists).
- "Disconnect" revokes the token at Google and deletes the file; `uninstall.bat` deletes it with
  `config.local_dir()`.
- Your own project rather than one shipped with LibSync: the free quota (10 000 units a day) and the "unverified
  app" limits are per project, and no shared secret ends up in the repo.
- Publish the project's OAuth consent screen ("In production", stays unverified: Google shows a warning once that
  you click through). In "Testing", Google ends the sign-in after 7 days.

### 3b. The calls
- `playlistItems.list` (1 unit per 50 entries): the entry ids and positions; the dead entries show as "Deleted
  video" / "Private video".
- Replace in place: `playlistItems.insert` with the dead entry's `position` (50 units), then
  `playlistItems.delete` of the dead entry (50 units). About 100 replacements a day fit in the quota.
- Only playlists the signed-in account owns: for others the API refuses, and the song page says so.
- New provider `youtube_api` in `http.LIMITS` (e.g. 1 s gap, 30 a minute, 150 writes a day, so a mistake can't
  use the whole quota), `SERVICES` entry, docs/apis.md row. `http.py` gets a request with a method and an
  `Authorization` header (today only GET and the AcoustID POST); still the one door for every online call.

### 3c. Safety
- By default (see the decisions above) the changes are collected: "YouTube changes (3)" on the playlist page, each
  with old → new video, applied with one confirm in the app's own dialog (`data-confirm`), never on its own.
- Every change done on YouTube is logged (playlist, removed video id, position, added video id), and
  "Undo on YouTube" puts the old entry back at its place (a deleted video can be inserted again by its id; it
  shows as "Deleted video" again).
- A playlist re-sync after the swap finds the new video, which is already the song's upload: no new song.

### Without step 3
The Dead videos tab lists "replace X with Y" with both links; you do the swap on YouTube by hand (YouTube's own
"Add to playlist", then remove the dead entry). The next re-sync sees the new video and links it to the song,
because it is already one of its uploads. This is cheap, so it comes first (step 2 alone).

## Step 4: 18+ videos

What happens now: yt-dlp gets "Sign in to confirm your age" and the download fails. Song #92 is this case
(confirmed by the video check).

### 4a. Cookies
yt-dlp needs the cookies of a signed-in account that YouTube has age-verified. Settings already has
`cookies_file` and `cookies_from_browser` (on this computer only, `config.COMPUTER_FIELDS`). What changes:
- **Firefox:** `cookies_from_browser = firefox` works while Firefox is open. The easiest choice.
- **Chrome / Edge:** since 2024 their cookies are encrypted in a way other programs usually can't read on Windows,
  so `chrome` / `edge` fail. Use a `cookies.txt` instead, exported from a **private window** that you then close:
  YouTube changes the cookies of open tabs regularly, which makes an export from a normal window stop working after
  a while (yt-dlp's own advice). The Settings text says so, and the page gets a "Test cookies" button that reads
  one known age-restricted video and says "works" / "YouTube still asks for the age: is the account verified?"
  / "the cookies have expired".
- **Expired cookies** are recognized (the 18+ error again although cookies are set) and shown as a banner, not as
  dead videos.

### 4b. Cookies only where needed
Today the cookies go with every yt-dlp call when set. New: every call is made without them; only a video that
answers "Sign in to confirm your age" (or a private playlist) is asked again with cookies. Fewer requests
carry your account, which matters because:

**Risk:** yt-dlp warns that YouTube can block an account whose cookies make many automated requests. LibSync's pace
(at most 25 calls a minute) keeps this low, and 4b keeps it to the few 18+ videos. If that still worries you, use a
second Google account (it too must be age-verified).

### 4c. Showing it
- Video state "18+": not dead, not in the Dead videos tab; the File part says "needs cookies (Settings)" until
  they're set. With cookies set, a download just works.
- Without cookies, "Find another upload" (step 2) is offered: an official audio upload is often not age-restricted.

## Order of work

1. Step 1a + 4c's state: one classifier, no more false "dead" after throttling. Tests with real error texts.
2. Step 1b-1c: Check videos (action, schedule), Video states, Dead videos tab.
3. Step 4a-4b: cookies only where needed, Test cookies, Settings text. (Small, and it gets song #92.)
4. Step 2: search, narrow down, sound check (thresholds tuned on the library), `names_source_id`.
5. Step 1d: Wayback Machine for unknown videos.
6. Step 3: OAuth, playlist edits, YouTube change list, undo. Only if you want it.

Each step updates docs/song-states.md (Video states, the new actions), docs/matching-rules.md (how a replacement
is judged) and docs/apis.md (new providers and limits) with the code.

## Results of the video check

Every one of the 184 playlist videos was opened once with yt-dlp (2026.12.12), without cookies, without
downloading, about one every 1.5 s:

| Video | Result |
|---|---|
| 182 videos | Fine: public, audio formats offered, no age limit. |
| `lQzu4721Cvw` (song #92, Camellia, Nanahira "NANI THE FUCK!!") | **18+**: "Sign in to confirm your age. This video may be inappropriate for some users." Not dead. This is why it was never downloaded. Step 4. |
| `EuJ6UR_pD5s` (not in the library) | **Gone**: "This video is no longer available because the YouTube account associated with this video has been terminated." No title is known: step 1d, then step 2. |

So today: one dead video (unknown song) and one 18+ video. None of the 183 imported songs has a dead video yet.
