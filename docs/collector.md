# Unanswered requests: asked again in the background

`services/collector.py`. A search job of several songs never waits for a database that fails now and then: the request goes on
the service's **waiting list**, the job goes on, and the song is searched again when it is answered. Tests: `tests/test_collector.py`.

- **Why:** in the night of 2027-01-01 MusicBrainz answered 8 of 30 requests (503, the whole site overloaded, not our rate), and VocaDB took 0.1 to 32 s for the same one. Longer
  timeouts, more retries on the spot and a pause of 5 min didn't help: the next bad spell is longer, and a song that needs three answers in a row rarely gets them. An [outage
  window](outages.md) would stop 180 songs for one that a few need.
- **Which services:** those whose answers are kept (`answers.AGES`). Not YouTube, cover images, the Wayback Machine, your YouTube account:
  [outages.md](outages.md).
- **Which jobs:** `outages.songs(collect=True)`, from `app._searched_songs`: searches, the lookup after choosing a source, follow-ups. A search of
  one song (a button you wait for) asks as before, with retries and pauses ([apis.md](apis.md#failures)).

## In the job's thread
- `collector.collecting(job, song)` sets `http.collecting.ask`; `http.get_bytes` then asks through it: **one** try of 8 s (`TRY`), without repeats
  and without `DOWN_PAUSE`. No answer: on the list, `http.Waiting` (a `ProviderDown`) is raised and the search goes on with the
  other services, so all missing requests of a song are known at once.
- The service is **flaky** (its last request failed and its list isn't empty): not asked, straight on the list.
- `collector.finish(incomplete)` at the end of `app.run_check`: something is missing and the song would be *Incomplete* → `SongWaits` (a
  `BaseException`): the run is thrown away like any replay run ([replay.md](replay.md)). No row, file, alternative name or History entry is written. An
  answer that made no difference isn't waited for.
- What the thrown-away run was answered is kept for the next one (`collector.seen`, `replay.unit(seen=)`): covers, the video, the fingerprint.
- While a song waits nobody holds it: it can be edited; the next run reads it anew.
- Songs whose requests are answered come next. When only waiting songs are left, they are saved as they are (*Incomplete*) and
  [follow](outages.md#follow-up); the job ends.

## The collector
One list and one thread per service, for the whole app; two jobs that miss the same request wait for one. No database session, no work on songs;
through `http.acquire`, so the limits are shared. It rests without an internet connection (`connection.banner`).

| What came | Then |
|---|---|
| An answer | kept (`answers.keep`); its songs are ready |
| 404 / 400 | an answer too. Not kept, so remembered (`_ends`) while a song waits that asks it again |
| 503 / 429 | the next request after `Retry-After`, at least 2 s; 4, 8, ... 30 s when it keeps refusing (`REFUSED_LONGER`) |
| Timeout (15 s; VocaDB 35 s), 5xx, lost connection, iTunes' 403 | the next request after 5, 10, 20, 40, 60 s (`PAUSES`); from 5 again after an answer |
| AnisongDB: ranked began | its song searches end; the songs follow when it is over |
| Daily budget used up | the list ends |

- **Given up:** a request that failed 20 times while others were answered in between (`BAD_REQUEST`; 503 / 429 don't count: they say nothing about the request); the whole list after an hour of asking without
  any answer (`GIVE_UP`). Its songs stay *Incomplete*; a follow-up that got no answer at all isn't started.
- **Dropped:** requests nobody waits for any more (✕ Stop, *Drop*). Quit: gone, only in memory. Answers that came stay kept.

## What you see
- Jobs panel, in the running job: "Waiting for VocaDB: 7 songs" (`app.waits_for`). Waiting songs don't count as done.
- Services page: **Flaky**, "7 requests waiting: no answer (timeout)".
- No window, no notification, unless there is no internet connection or all of Deezer, iTunes and MusicBrainz are silent (`Watch._databases`).
- The log: the first failure, how many it took until the next answer, and what is given up.
