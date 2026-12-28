# Service outages: what is left (not built)

**Built 2026-12-28:** a song with an entry keeps it, short failures are asked again, the Incomplete label and the search logs
([states.md](../states.md#incomplete), [apis.md](../apis.md#failures); tests: `tests/test_outages.py`). The first plan:
`docs/plans/service-outages.md` in commit `d7b3c21`.

**Not counted by the label** (only listed in the logs): the channel's artist credit. Not recorded: covers loaded outside a
search (import, download, *Automatic Cover*).

- **No silent 5-minute skipping** (decided). Today a service is still paused after the repeats; the label makes it visible.
- **Asking during a job** (decided: accept the loss or wait): "AnisongDB isn't answering. 212 songs left, 90 of them anime
  songs." Wait (goes on by itself) · Continue without it (this service, this job) · Stop. Daily budget used up: Wait means
  until midnight. One song: no question. At the end "38 songs incomplete", linked to the filter.
- **The check before a job** of several songs, in the same window.
- **Only the missing information** (decided, if possible): the whole search has to run, but kept answers make it cheap
  (`job_check_db`, `fresh=False`). Only the open step again: with [matching-rework.md](matching-rework.md).
- **Open questions:** how long Wait waits (proposed: no limit); whether searches LibSync starts itself ask too (proposed:
  yes, and wait); whether downloads pause when YouTube says "try again later" (proposed: yes, separately).
- **A service that always fails** (a changed API, not an outage) keeps every entry a search would have taken away.
- **Watch out for:**
  - An exception for pausing must not be an `Exception`, or the lookups swallow it (compare `JobCancelled`). Leaving the
    replay unit and running the song again later keeps neither its session open nor its `track_scope` held for hours.
  - A waiting job blocks the long lane; one-song jobs go on in the quick lane ([jobs.md](../jobs.md)).
  - Waits go through `jobs.sleep` (Stop, Quit). A job waiting at Quit must end up as an interrupted one.
  - `_down_until` is shared by all threads: a one-song search beside a paused job sees the same pause.
