# Catching up: databases that fail now and then (part A and B are built)

Written 2027-01-01. Waiting and working are taken apart: a search job never waits for a database that fails for a moment. The
missing requests are asked in the background, and the song is searched again when they are answered.

## Why
Failures of the night of 2027-01-01 (library of 188 songs; searches with LibSync, requests timed by hand):

| Service | Seen | Cause |
|---|---|---|
| MusicBrainz | HTTP 503, "currently busy"; 30 requests, one every 2 s: 8 answered (2 of 15 searches, 6 of 15 look-ups by id) | The whole site is overloaded (`X-RateLimit-Zone: global`, `search-shed`), not our rate: LibSync had sent 18 that day |
| VocaDB | 0.1 s to 7 s for the same request, later 31.5 s; HTTP 500 after 32 s; two checks before a job failed (04:40, 04:41), 30 s later six answers in a row (3-7 s) | Bad spells of a minute or so. It gives up itself after about 30 s |
| AnisongDB | HTTP 503 to every search by song or artist, none to searches by anime; off at 03:42 and 03:57, back at 04:28 | On purpose while Anime Music Quiz plays ranked ([part A](#a-ranked-time)) |
| Cover images | "no connection" for every cover of a MusicBrainz entry | Our bug (archive.org's certificate). Fixed |

What was tried, and why it isn't enough:
- **Longer timeout** (VocaDB 8 → 15 → 35 s): the next bad spell is longer, and the job waits for it.
- **More retries on the spot:** mostly in the same bad spell. A song that needs several answers in a row rarely gets them all: at
  MusicBrainz' rate that night, three requests in a row work out in 2 of 100 cases.
- **`DOWN_PAUSE`** (5 min): too long for a service that answers every fourth request, and good answers in that time are missed.
- **Outage window:** made for a service that is *down*. Here it stops 180 songs for one that a few of them need.
- **Again at the end of the job:** right for ranked time, which ends. For random failures it is one more throw of the dice.

Three kinds of failure, then: an **outage** (down for a long time: the window is right), a **flaky** service (nobody knows when it answers:
keep asking) and **ranked time** (the end is known: ask nothing until then).

## Idea
Searching a song again only asks what is missing: every answer is kept (`metadata/answers.py`, 30 / 90 days). So the
search doesn't have to be taken apart. Only failed *requests* are collected; the song itself is simply searched again.

1. A request gets no answer: it goes on the service's **waiting list**, the song waits and isn't saved, the job goes on.
2. Each service has a **collector** of its own that asks the requests on its list until they are answered. They don't wait for each other: a
   35 s timeout of VocaDB costs MusicBrainz nothing.
3. All requests of a song answered: it goes back into the job's queue. A new question that fails goes on a list again.
4. The job ends when only waiting songs are left. It doesn't wait for them: they are saved as *Incomplete* and come back as a
   small **follow-up job** when their answers are there. Other jobs run meanwhile.

## Which services
The databases whose answers are kept (`answers.AGES`): Deezer, iTunes, MusicBrainz, AcoustID, AnisongDB, AnimeThemes, Jikan, AniList, ANN, VocaDB.
Not: YouTube (`vital` for its jobs), cover images and the Wayback Machine (answers not kept), your YouTube account (a change could be made twice).

The outage window stays for: no internet connection, YouTube, cover images, and all of `outages.MUSIC` silent at once.

## The parts

### A. Ranked time
AnisongDB refuses searches by song, artist or composer during ranked; by anime they work. Needs no collector, and builds the follow-up
job (B) the collectors use too.
- On a refusal, ask `GET https://anisongdb.com/api/ranked_time_status` once: `{"active", "region", "remaining_minutes",
  "remaining_seconds", "server_time"}` (`null` when not active; tried 2027-01-01). Not before each job: the refusal is enough.
- These searches are off until then + 1 min, instead of a try every `DOWN_PAUSE`. Nothing is asked meanwhile.
- No answer from it: the schedule, 20:30-21:23 local time, once a day in each region (from AnisongDB's source code). Worked out with `zoneinfo`, so
  that daylight saving is right (needs the `tzdata` package in `requirements.txt`: Windows has no time zones for Python). Outside of it: `DOWN_PAUSE`, as today.

| Region | Time zone | In Berlin, winter |
|---|---|---|
| Central | `Europe/Copenhagen` | 20:30-21:23 |
| Western | `America/Chicago` | 03:30-04:23 |
| Eastern | `Asia/Tokyo` | 12:30-13:23 (summer 13:30-14:23) |

- Its other endpoints (`song_name_autocomplete`, ...) may work during ranked: not used. The block is there on purpose.

### B. The follow-up job (`services/follow_up.py`, new)
- The job ends: "176 songs searched, 12 follow at 04:24, when AnisongDB's song search is back" (flaky: "when VocaDB answers").
- When it is time: `submit_tracks` with those that are still *Incomplete* for this reason and not approved or deleted since. Short: nearly everything is kept.
  Songs of several jobs that are ready together go into one.
- In memory only. Quit: they stay *Incomplete* and you search them yourself (nothing changes at app start).
- Not for a job of one song (you wait for that answer) nor *Add own DB Entry* / *Use found DB Entry*.

### C. The collector (`services/collector.py`, new)
- One per service for the whole app, not per job: two jobs that miss the same request wait for one. In memory only.
- Entry: the request (`url, provider, data, accept, content_type, min_interval`) under `get_bytes`' key, and who waits for it: (job, song).
- One thread per service, started with the first entry, ended when its list is empty. It asks through `http.acquire`, so
  the limits stay shared. No job belongs to it: `jobs.sleep` ends when the app closes. It never opens a database session
  and never works on a song.
- **Answer** → `answers.keep`; whoever waits for it is told.
- **404 / 400** are answers too, but aren't kept: remembered while a song waits for them and raised by the next `get_bytes` with that key.
  Otherwise the song asks again, and could go round for ever.
- **Failure** → the next request of the list (a single bad one doesn't block it), after a pause by what went wrong:

| | Pause | Timeout |
|---|---|---|
| 503 / 429 | `Retry-After`, at least 2 s | 8 s |
| Timeout, 5xx, lost connection | 5, 10, 20, 40, 60 s; back to 5 after an answer | VocaDB 35 s, others 15 s |
| Daily budget used up | not collected, as today | |

- One request that failed 20 times while others were answered in between is given up (a query the service can't do).
- No answer at all for `GIVE_UP` (1 h; nothing is blocked meanwhile): the list is dropped, its songs stay *Incomplete*.

### D. Asking in a job (`metadata/http.py`)
- On in a thread only inside `outages.songs` with a search (`collector.collecting(job, song)`); buttons and jobs of one song stay as
  they are.
- In `get_bytes`, where the call is made: the service is *flaky* now (its list isn't empty and its last answer was a failure) →
  not asked, straight on the list. Else **one** try of 8 s, then on the list. Raises `Waiting(ProviderDown)`: the search goes on
  with the other services, so that all missing requests of a song are known at once.
- `DOWN_PAUSE`, `ONE_PATIENT_TRY` and the retries of `_fetch` don't apply there; elsewhere they stay.

### E. The job's loop (`outages.songs`) and saving
- Two sets: songs to do, songs that wait. After each song, those whose requests are all answered go to the front of the first.
- **A waiting song isn't saved:** its run is thrown away as a replay unit does ([replay.md](../replay.md)) and repeated later. So there is one History entry,
  nothing is learned from a half-finished search (alternative names), and nothing extra has to be stored: the answers are.
  Nothing piles up at the end either: each song is saved as soon as its answers are there.
- **The job ends:** what still waits is saved as *Incomplete* (a run without online calls: ms per song), so you see what was
  found. Ranked time is the usual case: up to 53 min.
- **History:** the follow-up job goes on with that entry (`history.action(join=...)`) if it is still the song's last one and not undone.
  Else it gets its own.
- While a song waits nobody holds it: `track_scope` is closed, you can edit it. The next run reads it anew.
- Out: the question before the first song for these services, `_odd`, `IN_A_ROW`, `song_search_back`.

### F. Stopping
| | Songs | Requests |
|---|---|---|
| ✕ Stop | Waiting ones stay as they were, like those not reached. No follow-up | Dropped, unless another job waits for them |
| Drop the follow-up (jobs panel) | Stay *Incomplete* | the same |
| Quit | Of a running job: as they were. Of a follow-up: *Incomplete* | Gone |

Answers that are there stay kept in every case: searching these songs later is quick.

### G. What you see
- Jobs panel, in a running job: "Waiting for VocaDB: 7 songs". A follow-up: a line of its own with the songs, the reason, the time if it is known, and a
  button to drop it.
- The count is of **finished** songs; a waiting one isn't finished.
- Services page: "flaky: 7 requests waiting" instead of *Down*; "song search is off until 04:24".
- No window, no notification.

## Cross-check with audio-work.md
[audio-work.md](audio-work.md) was written the same night. Nothing contradicts; both change the same loop, so the order matters.

| Audio plan | With this plan |
|---|---|
| **A** hourly limit for YouTube | Independent: YouTube isn't collected. Both touch `http.acquire`; its rule "don't reserve a slot an hour ahead" also suits the collector |
| **B** audio lane | No conflict: no job waits for a database any more, so neither lane is held up. Collectors and follow-ups are per app, so more lanes need nothing extra. Two windows at once (B) stay possible, but rarer: only YouTube, cover images, no connection |
| **B** `_job_ended` forgets answers | Same place (`jobs.ended`): also drops a stopped job's requests, and starts the follow-up's waiting |
| **C** `beside.Work`: no online calls in the pool | Keep the rule, and keep the two apart. `beside` is for programs of one job (CPU); the collector is for requests of the whole app. The sentence "online calls stay on the job's thread" gets this one exception |
| **C** finish open songs before a wait | No new wait: only the window's, as today |
| **C** progress counts finished songs | Same definition here. Build it once |
| **C** holds several songs (`track_scope`) | No new deadlock: a waiting song is held by nobody |
| **C** `Job.pace` | A follow-up is a job like any other; its pace (nearly all kept) must not count for `time_left`'s later estimates |
| **D** downloads | Not affected: they need YouTube and images |
| "Not threaded: searches" | Stays true: songs are still searched one after another; only unanswered requests are asked elsewhere |

[matching-rework.md](matching-rework.md): 6b (only the open steps) loses most of its use, the kept answers do it. 7 (several songs at
once) gains less than before, as nobody waits for a slow service any more: measure again first. Its worry holds here
too: a song searched later sees names the others taught LibSync meanwhile, as with today's second search.

**Order across both plans:**
1. Ranked time and the follow-up job (A, B here): built.
2. The hourly limit for YouTube (audio A): small, independent; needed before faster downloads.
3. The collectors (C to G here). Takes code out of `outages.py` that the audio lane would otherwise have to make fit for two lanes.
4. One complete search of the library, then the clean-up of old code ([open.md](open.md#code)), which needs it.
5. Audio lane (audio B), work beside the job and downloads (audio C, D), then fingerprints, *Format*, even volume (audio G, E, F).

If downloads are more urgent, 5's first two can come before 3: then the collectors replace what the audio lane changed in `outages.songs`.

## Steps
Each leaves the app working, with tests and docs, as its own commit.

| # | What | Size |
|---|---|---|
| 1 | A + B: ranked time, the follow-up job, its line in the panel; one History entry with it. **Built 2027-01-01**: [outages.md](../outages.md#anisongdbs-song-search) | medium |
| 2 | C: collectors, without anyone using them | medium |
| 3 | D + E + F: jobs use them, waiting songs aren't saved; the exceptions in `outages.py` go | medium; the core |
| 4 | G: the rest of the panel, Services page | small |

## Tests
No network: a fake service with a script of answers, clocks that run fast.
- **Ranked:** the status gives the end; without it the schedule, in summer and winter time and across midnight; no song search is sent before the end; the
  follow-up starts then, without songs that were approved, deleted or completed meanwhile.
- **Flaky:** a service that answers every fourth request: all songs end complete, each request is answered once.
- Two services fail: a slow timeout of one doesn't delay the other; a song that needs both comes back once.
- Silent for good: given up after `GIVE_UP`, songs *Incomplete*, the job ended long before.
- An answer leads to a new question that fails: back on the list, ends in the end. 404 from the collector: the song doesn't go round.
- Two songs, and two jobs, that wait for the same request: asked once, both go on. Stop of one: the other still gets it.
- Saving: nothing is written while a song waits (row, cover, file, alternative names); one History entry, also with the follow-up; a second one after an edit
  or Undo in between.
- Limits: collector and job together stay within `Limit`.
- Stop and quit while songs wait; a song edited while it waits; the connection is lost (the window; collectors rest).
- All of `MUSIC` silent: the window.
- **By hand, once:** the full search on a bad evening; compare calls and *Incomplete* songs with the log of 2027-01-01.

## Docs to change with it
[outages.md](../outages.md) · [jobs.md](../jobs.md) · [apis.md](../apis.md) (failures) · [states.md](../states.md) (Incomplete) · [history.md](../history.md) ·
[vocabulary.md](../vocabulary.md): rows for **waiting list**, **flaky** and **follow-up** first · `AGENTS.md`: the collector beside `outages.songs`.

## To check while building
- A run that is thrown away although it needs no write lock: `replay.unit` only does that on `NeedOnline` today.
- A cover that is loaded by a waiting song's run is asked again by the next one (images aren't kept): keep it in memory until the song is saved.
- New songs of an import show their video's names until they are saved: fine for minutes, and the job's end bounds it.
