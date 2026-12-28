# Incomplete searches (not built)

What is left of the plan for service outages (the first, longer version: `docs/plans/service-outages.md` in commit
`d7b3c21`). **Built 2026-12-28:** a song with an entry keeps it when a service didn't answer
([states.md](../states.md#database)); short failures are asked again ([apis.md](../apis.md#failures)). Tests:
`tests/test_outages.py`.

## Decided by the user
- A song is not green while its search is incomplete. It is green if a service failed but the needed data came from the
  others. No fixed split into main and side services.
- A yellow state label **Incomplete**, with what failed in detail: one service: a line at the top of the label's dropdown;
  several: "show log", leading to a section on the song page (like the known sources).
- No silent 5-minute skipping.
- A search of several songs lets the user choose when a service is down: accept the loss or wait.
- An option to search only the missing information, if possible.

## Open questions (for the user)
1. A good entry but no anime, because the anime databases were down: Incomplete in Database or in Data? (Proposed: Database.)
2. Should downloads pause too, when YouTube says "try again later" / "not a bot"? Today they go on with the next song.
3. How long does Wait wait before it gives up, if ever?
4. Do searches LibSync starts itself (after an import) ask as well, or only wait?

## Open points (code)
- **No entry yet, one service down:** still "Not in DB", nothing marks the song for another search.
- **Entry kept, nothing says so:** only the job's message counts it; the song looks as before, also green when another
  video was just chosen for it.
- **Matched, but something else was lost** (still swallowed): anime, opening / ending (`anime.find_song`,
  `lookup_theme`), producer (`voice_producers`), the channel's credit (`_entry_artist_named`, `channel_artist`), Latin names
  (`store_title`, `musicbrainz_artist_latin`), database cover (`covers.fetch_image`).
- **`anime.anilist_knows` keeps an outage:** its `lru_cache` remembers None ("couldn't be asked") until the app restarts.
- **A service that always fails** (a changed API, not an outage) keeps every entry a search would have taken away.
- After the repeats the service is still paused for 5 minutes and skipped silently.

## Proposed (not confirmed)
**When a search is complete:** questions are judged, not services; a failure matters only if its question is still open.

| Question | Closed when |
|---|---|
| Which entry? | a music database gives a match, or all of them answered |
| Which anime, which opening / ending? (category Anime only) | an anime database names it, or all relevant ones answered |
| Who made it? (credited only to voices) | a producer was found, or VocaDB answered |
| A readable Latin name? | one was found, or all services asked for it answered |
| The database cover? (matched, entry has one, not an own cover) | it was loaded |

**The label:** counts as *Unresolved state*; its own Library filter. The song keeps the entry, names and cover it had.
Search DB then only means never searched, or changed since. "Anime not found: AnisongDB didn't answer (timeout, 14:32)".
Stored in a new `Track` column (service, question, error, time), emptied by the next complete search.

**The question:** "AnisongDB isn't answering. 212 songs left, 90 of them anime songs." **Wait** (also without an answer:
asks the service again now and then, goes on by itself) · **Continue without it** (this service, this job) · **Stop**.
Daily budget used up: Wait means until midnight and says so. One song: no question. At the end: "38 songs incomplete",
linked to the filter.

**Only the missing information:** the whole search has to run (later steps use what earlier ones found), but kept answers
make it cheap: `job_check_db` with `fresh=False`.

## Order
1. Before the import of the whole library: a simple Incomplete (a service failed, and the entry or the anime of an anime
   song is missing), then the question during a job, then the check before it (same window).
2. With [matching-rework.md](matching-rework.md): open questions tracked exactly, by stages that return what they
   couldn't ask; only the affected stages run again.

## Watch out for
- **Pausing:** an exception for it must not be an `Exception`, or the lookups swallow it (compare `JobCancelled`). Leaving
  the replay unit and running the song again later keeps neither its session open nor its `track_scope` held for hours.
- A waiting job blocks the long lane; one-song jobs go on in the quick lane ([jobs.md](../jobs.md)).
- Waits go through `jobs.sleep` (Stop, Quit). A job waiting at Quit must end up as an interrupted one.
- `_down_until` is shared by all threads: a one-song search beside a paused job sees the same pause.
- `run_check` puts columns back except `OFFLINE_COLUMNS`: the new column must survive that. It belongs in
  `file_info.KEPT`; "Incomplete" goes into [vocabulary.md](../vocabulary.md) first.
