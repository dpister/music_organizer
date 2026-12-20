# Online services (APIs)

Every online service the app talks to: what it is used for, how fast it may be called, and what is sent.
How the answers are used is in [matching-rules.md](matching-rules.md).

## One door: `metadata/http.py`
- Every call goes through `http.get_json` / `http.get_bytes`. yt-dlp makes its own requests, so
  `http.acquire("youtube")` is called before each yt-dlp call.
- Never call a service directly. A new service needs an entry in `LIMITS`, one in `SERVICES` (its name, what it
  is used for, and a small request for "Check now") and a row in this file.
- Tests never go online: lookups are switched off (`anime_lookup=False`, `music_db_lookup=False`) and providers
  are monkeypatched.

## Services

| Service | Key in `LIMITS` | Used for | Endpoint | Account / key |
|---|---|---|---|---|
| Deezer | `deezer` | Song search (first choice); "is this channel an artist?" (exact name, ≥ 1000 fans); Western store title; one track by its id (own entry, "Use found DB Entry", the preview of an older entry on the song page; the same for iTunes and MusicBrainz) | `api.deezer.com/search`, `/search/artist`, `/track/<id>` | none |
| iTunes (US) | `itunes` | Song search; Western store title; one song by its id (in the store country of the link) | `itunes.apple.com/search`, `/lookup` | none |
| iTunes Japan | `itunes` | Song search for Japanese-script names (`country=JP`) | same | none |
| MusicBrainz | `musicbrainz` | Song search; an artist's recordings; Latin names of artists (aliases); is an uploading channel another name of the entry's artist (its aliases, only before the channel would be credited); one recording by its id | `musicbrainz.org/ws/2/recording`, `/recording/<id>`, `/artist` | none |
| AcoustID | `acoustid` | Audio fingerprint → MusicBrainz recordings (downloaded songs only) | `api.acoustid.org/v2/lookup` (POST) | free API key (Settings); needs `fpcalc` |
| AnisongDB | `anisongdb` | Anime themes of a series; "which anime is this song from?" by song title or artist | `anisongdb.com/api/search_request` (POST) | none |
| AnimeThemes | `animethemes` | Anime themes (OP/ED lists) of a series | `api.animethemes.moe/search` | none |
| Anime News Network | `ann` | Anime themes from the encyclopedia (XML) | `animenewsnetwork.com/encyclopedia/api.xml` | none |
| Jikan (MyAnimeList) | `jikan` | Anime themes of a series | `api.jikan.moe/v4/anime` | none |
| AniList | `anilist` | Official anime names, AniList id, season number (prequel chain), "is this an anime at all?" | `graphql.anilist.co` (POST, GraphQL) | none |
| YouTube (yt-dlp; downloads over IPv4 first, `ytdlp.download`) | `youtube` | Playlist import, video details, audio download; *Check Video* (one call per upload); *Find another Upload* (a search, at most three, and the audio of the first upload, or of all of them to compare when the song has a file) | yt-dlp | optional cookies (Settings) |
| YouTube Data API | `youtube_api` | Optional, your own Google app (Settings): signing in, the name of your channel, which imported playlists it owns, removing a video from a playlist (*Delete* on the Import page), putting another upload in its place (*Replace song on Youtube*), adding and removing a song's video when you choose that in the confirmation window (`sources/youtube_account.py`). Playlists are still read with yt-dlp | `accounts.google.com` (your browser), `oauth2.googleapis.com/token`, `/revoke`, `www.googleapis.com/youtube/v3/channels`, `/playlists`, `/playlistItems` | client ID and secret of your Google app, sign-in |
| Wayback Machine (Internet Archive) | `archive` | What a video was that was gone before LibSync saw it (*Check Video*): the saved copies of its watch page, then a binary search over them for the newest copy that still shows the video (about log2(copies) reads, at most 10) (`metadata/archive.py`) | `web.archive.org/cdx/search/cdx`, `web.archive.org/web/<time>id_/<watch page>` | none |
| VocaDB | `vocadb` | The producer of a song credited only to a voice synth (Vocaloid, UTAU, SynthV): one song search by title at the database check (`metadata/vocadb.py`) | `vocadb.net/api/songs` | none |
| Cover images | `images` | Cover downloads: YouTube thumbnails (`i.ytimg.com`), Cover Art Archive, Deezer and Apple image servers | image URLs | none |
| GitHub | `github` | Only when you click "Download it" / "Download the latest version" (Settings, ffmpeg banner): the latest release of ffmpeg (`yt-dlp/FFmpeg-Builds`) or fpcalc (`acoustid/chromaprint`), then its zip (`services/tools.py`) | `api.github.com/repos/<repo>/releases/latest`, the release file's download URL | none |

Order of use:
- **Music databases:** Deezer → iTunes → MusicBrainz; Japanese-script names also go to iTunes Japan and
  MusicBrainz (`metadata/musicdb.py`, `PROVIDERS` / `NATIVE_PROVIDERS`).
- **Anime databases:** AnisongDB → AnimeThemes → Anime News Network → Jikan, each retried with AniList's official
  names when the spelling finds nothing (`metadata/anime.py`).

Not a service of the app: once a day the launcher runs `pip install -U yt-dlp` (PyPI), before the server starts.
Nothing about your library is sent.

## Program downloads (ffmpeg, fpcalc, Deno)
- `http.download(url, provider, dest, on_progress)` saves a large file piece by piece (1 MB) and counts as one
  call. It gives up after 30 s without a byte, and stops at once when the job is stopped. A failure doesn't pause
  the service: you asked for it and may try again at once.
- `services/tools.py` picks the release file for this computer (ffmpeg: `win64` or `winarm64`, the "shared" build
  with its DLLs; fpcalc: `windows-x86_64`; Deno: `deno-x86_64-pc-windows-msvc`). The file is refused if GitHub gives no SHA-256 for it, and not used
  if the SHA-256 differs. Only the programs (and ffmpeg's DLLs) are taken out of the zip, by name, into
  `%LOCALAPPDATA%\LibSync\tools\<program>`. An older copy is replaced only once the new one starts.
- Sent: the User-Agent and the two URLs. Nothing about your library.

## Limits

The app's own limits, as set in `LIMITS`. They are at or below what each service publishes; where a service
publishes nothing, the limit is a conservative one of ours.

| Service | Gap between calls | Per minute | Per day (our budget) | Based on |
|---|---|---|---|---|
| Deezer | 0.15 s | 300 | 20 000 | Deezer: 50 requests / 5 s |
| iTunes (US + Japan together) | 3 s | 20 | 2 000 | Apple: about 20 requests / minute |
| MusicBrainz | 1.1 s | 50 | 10 000 | MusicBrainz: 1 request / second |
| AcoustID | 0.34 s | 180 | 10 000 | AcoustID: 3 requests / second |
| AnimeThemes | 0.7 s | 80 | 5 000 | AnimeThemes: 90 requests / minute |
| Jikan | 0.5 s | 55 | 5 000 | Jikan: 3 / second, 60 / minute |
| AniList | 2.1 s | 28 | 5 000 | AniList: 90 / minute, 30 while degraded |
| Anime News Network | 1 s | 50 | 2 000 | ours (none published) |
| AnisongDB | 1 s | 40 | 3 000 | ours (none published) |
| YouTube (yt-dlp) | 2 s | 25 | 3 000 | ours (polite, avoids blocks) |
| YouTube Data API | 0.2 s | 60 | 1 000 | YouTube: 10 000 units / day per Google project; reading costs 1 unit (50 entries), adding or removing a video 50: about 200 a day, or 100 replaced songs |
| Cover images | 0.2 s | 200 | 20 000 | ours |
| GitHub | 2 s | 10 | 50 | GitHub: 60 API requests / hour without an account; ours (2 calls per download) |
| Wayback Machine | 1 s | 15 | 500 | ours (none published; it slows down busy clients) |
| VocaDB | 1 s | 40 | 2000 | ours (none published) |
| any other name | 1 s | 30 | 1 000 | default |

- The per-minute limit is a rolling 60 seconds; the daily budget resets at midnight (local date).
- A call waits until the gap and the per-minute limit allow it. It is never dropped for being too fast.
- AniList and iTunes are the slow ones: they set the pace of a full database check (a few seconds per song).

## When a service fails
- **Daily budget used up:** `LimitReached`. The service is skipped until the next day; the check goes on with
  the other services.
- **429 (too many requests) or 503:** retried up to 3 times. The wait is what the service asks for in
  `Retry-After` (at most 65 s), otherwise 1.5 s, 3 s, 4.5 s.
- **Still failing** (a 5xx or 429 answer, a timeout, no connection): the service is paused for 5 minutes
  (`ProviderDown`), so one outage doesn't slow down every song. Cover image downloads don't pause anything.
- **404 / 400** are answers ("no such entry"), not failures: nothing is paused.
- A request times out after 8 seconds (the Wayback Machine: 45 s, it takes its time to serve an old copy).
- **Certificates:** Python (since 3.13) refuses certificate chains that break one strict rule. archive.org's
  GoDaddy intermediate certificate does, although the chain is valid: for the services in `http.LEGACY_TLS` (only
  `archive`) that one rule is left out; the chain and the host name are still verified.
- `http.is_down(provider)` says whether a service is paused or out of budget.

## Status (the Services page)
- The last known state of each service is remembered from the calls the app makes anyway: it answered (a 404 or
  400 is an answer too), or it failed, with the reason ("HTTP 503", "no answer (timeout)", "no connection") and
  the time. It is kept in `%LOCALAPPDATA%\LibSync\api_usage.json` (per computer), so it survives a restart. A service the app hasn't called since
  this was first tracked is "Unknown".
- **Check now** (`http.check_all`) asks every service one small question (`SERVICES[...].probe`: an info or
  status endpoint, or a minimal search), all at the same time. A 429 or 503 is asked again twice after a short
  wait (at most 3 s), because MusicBrainz answers 503 now and then while it works fine. It ignores a running
  pause: an answer ends the pause, a failure starts one. The question is counted like any other call, and it is
  not asked when today's budget is used up.
- YouTube and the cover image servers are only ever checked this way (yt-dlp makes its own requests): their
  state is the one from the last "Check now".
- **Effect on a check:** if no music database can be reached, the song is "unavailable" and keeps its previous
  names. If only AnisongDB can't be reached, the anime found by an earlier check stays.

## Counting
- Every call is counted per service: today and all time, in `%LOCALAPPDATA%\LibSync\api_usage.json` (per computer).
- The **Services** page shows, per service, today's calls as a bar against the budget, the per-minute limit, what
  the limit is based on and the last known state (`http.status_report`); hovering over today's calls shows the
  last minute's calls and the all-time count.
- The daily counts start again at midnight (local date), also while the app keeps running.

## What is sent
- The search terms: song titles, artist names, anime names, video ids and URLs. For AcoustID, the audio
  fingerprint and length of a downloaded file, plus your AcoustID API key. To VocaDB: the song's title. To the Wayback Machine: the address of
  the video's YouTube page. Comparing the sound of two uploads (*Find another Upload*) sends nothing: it runs on
  this computer.
- The User-Agent `LibSync/0.1 ( https://github.com/dpister/music_organizer )`. It names the project
  repository, never an email address.
- Cookies (Settings) are only used by yt-dlp, for YouTube, and only where YouTube needs a sign-in: an 18+ video
  (it is asked without them first) and a playlist that can't be read without them. Everything else goes without the
  account. yt-dlp is given a fresh copy of the file each time (`ytdlp.cookies_copy`, in this computer's folder):
  it writes the cookies back when it is done and drops the ones YouTube expired, which would empty your file.
  Signed in, YouTube's JavaScript challenges must be answered: yt-dlp-ejs (comes with `yt-dlp[default]`)
  with Deno (Settings → Programs).
- To the YouTube Data API: your sign-in and the ids of the imported playlists, only when you sign in, click
  *Test again*, delete an untracked video (then also which place of the playlist to remove) or click *Replace song on
  Youtube* (then also the id of the new video and its position), or add, remove or delete a song and choose YouTube too
  (then also the id of its video or its place in the playlist).
- Nothing else: no library contents, file paths or account data.
