# Service outages: incomplete searches (handoff, not built)

Written 2026-12-27 from reading the code; nothing was run or reproduced. Line numbers are of commit `9f5ae0c`.
How failures are handled in general: [apis.md](../apis.md#failures). Related: [matching-rework.md](matching-rework.md).

**Goal:** a service that doesn't answer never silently costs a song its data. The song says that its search is
incomplete, and a job over several songs asks before it goes on without a service.

## The problem today
- **A partial outage counts as "not found".** `check_track` counts every query in `attempts`, every failed one in
  `failures`; only `failures == attempts` gives `unavailable` (`matching.py:635`). One service down and the others
  without a match: `not_found`, nothing marks the song for another search.
- **A song can lose its entry that way.** The `not_found` branch (`matching.py:639`) clears the entry. `run_check`
  (`app.py:864`) started from the video's names and restores the old columns only for `unavailable`; it then also
  replaces the database cover. This breaks "nothing changes while a database is unreachable"
  ([states.md](../states.md#what-always-holds)). A new doubt replaces an old match the same way.
- **Kept answers count as successes:** `http.get_bytes` reads `answers.kept` before it looks at the pause, so even
  fully offline `failures < attempts` is possible.
- **One timeout is enough:** `_fetch` (`http.py:393`) repeats only 429 / 503. A timeout, a lost connection or another
  5xx pauses the service for `DOWN_PAUSE` (5 min) at once; all songs checked meanwhile skip it.
- **Swallowed without a trace on the song** (`except Exception`):

| Where | Lost when the service is down |
|---|---|
| `check_track`: names, swapped, artist's recordings, free text, description | the entry |
| `anime.find_song` (AnisongDB) | anime, opening / ending; `run_check` keeps an earlier series and Info |
| `anime.lookup_theme`: a single provider or AniList (all down: a note in `naming.detect`) | anime names |
| `matching.voice_producers` (VocaDB) | the producer |
| `matching._entry_artist_named`, `channel_artist` | the channel's artist credit |
| `anime_info.store_title`, `musicbrainz_artist_latin` | Latin names |
| `matching._description` (YouTube) | search hints |
| `covers.fetch_image` | the database cover (falls back to the thumbnail) |

Already visible: all music databases down (`unavailable`); failed downloads, video checks and imports (listed or counted
in the job's message, the job goes on); AcoustID (`db_note`, if no name search matched).

## Decided by the user
- A song is not green while its search is incomplete.
- It is green if a service failed but the needed data came from the services that are up. There is no fixed split into
  main and side services.
- A new yellow state label **Incomplete**, with what failed in detail.
- One failed service: a line at the top of the label's dropdown is enough. Several: a "show log" option that leads to a
  section on the song page (like the known sources).
- No silent 5-minute skipping.
- A search of several songs lets the user choose, when a service is down: accept the loss or wait.
- An option to search only the missing information, if possible.

## Proposed (not confirmed)

### When a search is complete
Questions are judged, not services. A failure matters only if its question is still open at the end:

| Question | Closed when |
|---|---|
| Which entry? | a music database gives a match, or all of them answered |
| Which anime, which opening / ending? (category Anime only) | an anime database names it, or all relevant ones answered |
| Who made it? (credited only to voices) | a producer was found, or VocaDB answered |
| A readable Latin name? | one was found, or all services asked for it answered |
| The database cover? (matched, entry has one, not an own cover) | it was loaded |

- Deezer down, iTunes matches: green. Deezer down, iTunes finds nothing: Incomplete. All answered, nothing found: Not in DB.
- Accepted loss: the missing service might have had a better match.

### The Incomplete label
- In the Database part; counts as *Unresolved state*; its own Library filter, to select and search these songs again.
- The song keeps the entry, names and cover it had. Search DB then only means never searched, or changed since.
- Dropdown: "Anime not found: AnisongDB didn't answer (timeout, 14:32)" or "3 services didn't answer" + *Show log*,
  then the search action.
- Song page section: per service what it was asked for, the error, the time.
- Stored in a new `Track` column (service, question, error, time), emptied by the next complete search.

### Searching the missing information
- **No entry yet: the whole search has to run.** Later steps use the title and artist found before them (without a
  match: the video's names, or the best guess of an Unsure DB entry); `enrich_anime` can even find title and artist
  swapped and start the search again (`_retry`).
- **It is cheap anyway:** answers are kept 30 days, also "found nothing", never errors
  ([apis.md](../apis.md#kept-answers)). A normal search mostly asks only the service that failed, and what follows from
  its answer. The action must run `job_check_db` with `fresh=False`: Search DB of one song uses `fresh=True`.
- **Entry there, only the anime missing:** the entry can be read by its id and applied without a search, as
  `app.fill_data` does; that function also overwrites hints, so it can't be used unchanged.

### Asking the user
- **Before** a search of several songs: check the services these songs need. **During** it: repeat a failure briefly, then
  pause before the current song is saved.
- "AnisongDB isn't answering. 212 songs left, 90 of them anime songs." **Wait** (also without an answer: asks the service
  again now and then and goes on by itself) · **Continue without it** (this service, this job) · **Stop**.
- Daily budget used up: the same question; Wait means until midnight and says so.
- One song: no question, it just becomes Incomplete.
- At the end: "38 songs incomplete", linked to the filter.

## Order (proposed)
[matching-rework.md](matching-rework.md) waits for the import of the whole library, but that import is when an outage
does the most damage. So:

1. **Before the import**
   1. Tests that reproduce the lost entry: a matched song, its provider raises, the others return nothing; the same
      with a kept answer. (`tests/test_matching.py`, `tests/test_library.py` already test unreachable databases.)
   2. Keep the old data when a service failed and no match was found.
   3. Repeat timeouts and lost connections once or twice before a pause.
   4. A simple Incomplete: a service failed, and the entry or the anime (anime songs) is missing.
   5. The question during a job, then the check before it (same window).
2. **With the rework:** open questions tracked exactly, by stages that return what they couldn't ask; only the affected
   stages run again.

## Watch out for
- **Pausing:** an exception for it must not be an `Exception`, or the lookups swallow it (compare `JobCancelled`).
  Waiting inside `http.py` avoids that, and replay units never go online with the write lock held
  ([replay.md](../replay.md)). To check: the song's session stays open and `track_scope` holds the song for hours.
  Leaving the unit and running the song again later avoids both.
- A waiting job blocks the long lane; one-song jobs go on in the quick lane ([jobs.md](../jobs.md)).
- Waits go through `jobs.sleep`, so that Stop and Quit work. A job waiting at Quit must end up as an interrupted one.
- `_down_until` is shared by all threads: a one-song search beside a paused job sees the same pause.
- `run_check` puts columns back except `OFFLINE_COLUMNS`: the new column must survive that.
- The new column belongs in `file_info.KEPT`; "Incomplete" goes into [vocabulary.md](../vocabulary.md) first. Update
  states.md, apis.md, jobs.md, matching.md and ui.md with the change.

## Open questions
- Does a song with a good entry but without its anime show Incomplete in the Database part, or in Data?
- Should downloads pause too, when YouTube says "try again later" / "not a bot"? Today they go on with the next song.
- How long does Wait wait before it gives up, if ever?
- Do searches LibSync starts itself (after an import) ask as well, or only wait?
