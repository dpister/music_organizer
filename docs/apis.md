# Online services

What each service is used for, its limits and what is sent. How the answers are used: [matching.md](matching.md),
[anime.md](anime.md).

## One door: `metadata/http.py`
- Every call goes through `http.get_json` / `get_bytes` / `download`; before each yt-dlp call `http.acquire("youtube")`.
- Never while holding the database write lock: inside a replay unit an answer is kept for the song and the call made
  with no transaction open; elsewhere `replay.guard` logs it ([replay.md](replay.md)).
- The databases' answers are kept for weeks: [Kept answers](#kept-answers).
- A new service needs a `Limit` in `LIMITS`, an entry in `SERVICES` (name, use, a small `probe` request for "Check
  now") and a row here.
- User-Agent `LibSync/0.1 ( https://github.com/dpister/music_organizer )`: the repo, never an email address.

## Services
| Service | `LIMITS` key | Used for | Endpoints |
|---|---|---|---|
| Deezer | `deezer` | Song search (first); "is this channel an artist?" (exact name, ≥ 1000 fans); Western store title; a track by id (own entry, Use found DB Entry, entry preview) | `api.deezer.com/search`, `/search/artist`, `/track/<id>` |
| iTunes US + Japan | `itunes` | Song search (Japan: Japanese-script names, `country=JP`); Western store title; a song by id | `itunes.apple.com/search`, `/lookup` |
| MusicBrainz | `musicbrainz` | Song search; an artist's recordings; artist aliases (Latin names; is the channel another name of an entry artist); a recording by id | `musicbrainz.org/ws/2/recording`, `/artist` |
| AcoustID | `acoustid` | Fingerprint → MusicBrainz recordings (downloaded songs; free API key in Settings, needs fpcalc) | `api.acoustid.org/v2/lookup` (POST) |
| AnisongDB | `anisongdb` | Themes of a series; which anime a song is from (by title or artist) | `anisongdb.com/api/search_request` (POST) |
| AnimeThemes | `animethemes` | Themes of a series | `api.animethemes.moe/search` |
| Anime News Network | `ann` | Themes from the encyclopedia (XML) | `animenewsnetwork.com/encyclopedia/api.xml` |
| Jikan (MyAnimeList) | `jikan` | Themes of a series | `api.jikan.moe/v4/anime` |
| AniList | `anilist` | Official names, id, season (prequel chain), "is this an anime?" | `graphql.anilist.co` (POST) |
| VocaDB | `vocadb` | Producer of a voices-only song: one title search per check | `vocadb.net/api/songs` |
| YouTube (yt-dlp) | `youtube` | Playlist import/check, video details, downloads (IPv4 first), *Check Video* (one call per source), *Find another source* (≤ 3 searches + preview audio) | yt-dlp; optional cookies |
| YouTube Data API | `youtube_api` | Optional own Google app: sign-in, channel name, owned playlists, the state of every video (`videos.list`, 50 per call, once a day; country blocks judged locally), removing / inserting playlist items ([youtube-account.md](youtube-account.md)). Playlists are still read with yt-dlp | `accounts.google.com`, `oauth2.googleapis.com/token`, `/revoke`, `www.googleapis.com/youtube/v3/channels`, `/playlists`, `/playlistItems` |
| Wayback Machine | `archive` | What a video was that died before LibSync saw it: copy list, then binary search (≤ ~10 reads) | `web.archive.org/cdx/search/cdx`, `web.archive.org/web/<time>id_/<watch page>` |
| Cover images | `images` | YouTube thumbnails, Cover Art Archive, Deezer and Apple images | image URLs |
| GitHub | `github` | On "Download it" / "Download the latest version", and once a week for the downloaded ones (is there a newer version?): latest release of ffmpeg (`yt-dlp/FFmpeg-Builds`), fpcalc (`acoustid/chromaprint`) or Deno, then its zip | `api.github.com/repos/<repo>/releases/latest`, asset URL |

Not a service of the app: the launcher's daily `pip install -U yt-dlp[default]` (PyPI).

## Limits
At or below what each service publishes; "ours" where nothing is published. Per minute = rolling 60 s; the daily budget
resets at local midnight (also while running), the YouTube Data API's at midnight in California, as Google's
(`http.resets_at`). A call waits for the gap and the per-minute limit; it is never dropped. YouTube also has an
[hourly limit](#youtubes-hourly-limit).
`http.acquire` reserves the next free slot under its lock and waits outside it: a wait for one service never holds
up a call to another. The limits are per computer (IP address, key), not per connection: threads share them.

| Service | Gap | /min | /day | Based on |
|---|---|---|---|---|
| Deezer | 0.15 s | 300 | 20 000 | 50 / 5 s |
| iTunes (US + JP) | 3 s | 20 | 2 000 | ~20 / min |
| MusicBrainz | 1.1 s | 50 | 10 000 | 1 / s |
| AcoustID | 0.34 s | 180 | 10 000 | 3 / s |
| AnimeThemes | 0.7 s | 80 | 5 000 | 90 / min |
| Jikan | 0.5 s | 55 | 5 000 | 3 / s, 60 / min |
| AniList | 2.1 s | 28 | 5 000 | 90 / min, 30 while degraded |
| Anime News Network | 1 s | 50 | 2 000 | ours |
| AnisongDB | 1 s | 40 | 3 000 | ours |
| VocaDB | 1 s | 40 | 2 000 | ours |
| YouTube (yt-dlp) | 2 s | 25 | 3 000 | 300 / hour: the yt-dlp wiki's ~300 videos / hour without a sign-in |
| YouTube Data API | 0.2 s | 60 | 10 000 units | 10 000 units/day per project; read 1 unit per 50 entries, insert/delete 50; 2 or more before a job changes your playlists (channel, owners) |
| Cover images | 0.2 s | 200 | 20 000 | ours |
| GitHub | 2 s | 10 | 50 | 60 / h without account |
| Wayback Machine | 1 s | 15 | 500 | ours (slows busy clients) |
| other | 1 s | 30 | 1 000 | default |

AniList and iTunes set the pace of a full search (a few seconds per song).

**Units** (`Limit.units`): the YouTube Data API's budget counts what a call costs (`cost` of `get_bytes` / `acquire`), not calls.
Signing in, a new access token and *Check now* cost none. A call that costs more than is left isn't made. The count is this
computer's; the quota holds for the Google app on all computers, so Google's "quota exceeded" sets it to used up (`http.used_up`).

### YouTube's hourly limit
`Limit.per_hour` = 300 in any 60 min (`http.acquire`): every video, search and playlist read; not the small question of *Check now*.
- The times of the last hour's calls are in `api_usage.json`: a restart doesn't forget them.
- `HOUR_RESERVE` = 30 stay free for the quick lane and the pages: a job of the bulk lanes ([jobs.md](jobs.md)) stops at 270.
- **A job waits**, with "YouTube's hourly limit: goes on at 14:32" in the jobs panel (`http.hour_wait`; a quiet job is shown
  there while it waits). It reserves no slot meanwhile, so the quick lane's calls go on. No outage window; ✕ Stop ends it at once.
- **A page never waits**, nor a job that holds the database write lock: `HourUsedUp` (a `LimitReached`), its text says when it goes on.
- So the first 270 songs of a download run at full speed; after that, calls go out as those of an hour ago drop out.

## Failures
In search jobs of several songs the databases are asked once, and again in the background: [collector.md](collector.md). Everywhere else:
- Daily budget used: `LimitReached`, the service is skipped until tomorrow; the check goes on with the others.
- 429 / 503: up to 3 retries, waiting `Retry-After` (≤ 65 s) or 1.5 / 3 / 4.5 s.
- Timeout, no or a lost connection, 502 / 504: asked again after 1 s and 3 s (`REPEAT_AFTER`); only the databases with
  [kept answers](#kept-answers) and cover images, never YouTube or your account (a change could be made twice).
- Still failing, or another 5xx: paused 5 min (`ProviderDown`, `DOWN_PAUSE`); cover images never pause.
- 404 / 400 are answers, not failures.
- AnisongDB's 503 to searches by song: [outages.md](outages.md#anisongdbs-song-search).
- No internet connection: the pauses it caused end when it is back (`http.back_online`, [connection.md](connection.md)).
- Timeout 8 s (`http.TIMEOUTS`: VocaDB 35 s, and not asked again after a timeout: `ONE_PATIENT_TRY`; Wayback
  Machine 45 s); the small question (`http.check`) at most 35 s.
- `http.LEGACY_TLS` (`archive`, and `images`: the Cover Art Archive forwards to archive.org): Python's strict X.509 flag
  is dropped for archive.org's GoDaddy chain; chain and host are still verified.
- `http.download` (programs): 1 MB pieces, one counted call, gives up after 30 s without a byte, stops on job stop, never pauses the service.
- `http.asking(log)`: every service this thread asks, per `http.step`, with its error, also where the caller swallowed it.
  What a search does with it: [states.md](states.md#incomplete).
- A function that remembers a service's answers uses `http.cached(provider, size)`, not `lru_cache`: the log knows it then.

## Kept answers
`metadata/answers.py`, in `local_dir()\cache\answers.sqlite` (per computer, not the library database).
- The answers of Deezer, iTunes, MusicBrainz, AcoustID, AnimeThemes, Jikan, AniList, ANN, AnisongDB and VocaDB are
  kept: searches (a URL with search / query= / term= / q= / filter, or a POST body) for 30 days, an entry by its id
  for 90. A song searched again, or another song by the same artist, asks nothing ("kept" in the log's call counts).
- Never kept: errors (also 404), your YouTube account, images, downloads, the Wayback Machine, GitHub.
- Asked again: Search DB of one song (row menu, song page: `job_check_db(fresh=True)`, `answers.fresh()`);
  Check now never uses them. The Services page shows their number and size, with **Clear** (asks first), as does Settings ([Storage](data-locations.md#storage)).
- Too old to be used: deleted at app start.

## Status and counting (Services page)
- Calls are counted per service, today and all time, in `local_dir()\api_usage.json` (per computer), with the last known
  state (answered, or failed with reason and time). Never called since tracking began: "Unknown".
- **Check now** (`http.check_all`): every `probe` at once; 429/503 retried twice (≤ 3 s; MusicBrainz sends occasional
  503s); an answer ends a pause, a failure starts one; counted; skipped when the budget is used. YouTube and cover
  images are only checked this way.
- **Nearly used up** (`http.near_limit`, from `NEAR_LIMIT` = 80 % of a day's budget): a triangle at "Services" in the navigation bar,
  with the numbers on hover, and at the service on the page. Per-minute limits don't count: LibSync waits for them.
- The page (`http.status_report`): today's calls or units against the budget, per-minute limit, basis, state; hover: last
  minute, last hour (YouTube) and all time. While the bulk lanes' jobs have to wait: "hourly limit until 14:32". `http.is_down(provider)`: paused or out of budget.

## What is sent
- Search terms (titles, artists, anime names, video ids/URLs). AcoustID: fingerprint, length and your key. VocaDB: the
  title. Wayback Machine: the video's watch URL. GitHub: the release URLs.
- Cookies: only to YouTube via yt-dlp, only where needed ([sources.md](sources.md#18-and-cookies)).
- YouTube Data API: your sign-in and playlist ids; the ids of the library's videos (daily check); video ids and
  positions when changing a playlist.
- Sound comparison of sources and duplicate detection run locally. Nothing else: no library contents, paths or account data.
