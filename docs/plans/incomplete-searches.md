# Service outages: what is left (not built)

**Built 2026-12-28:** a song with an entry keeps it, short failures are asked again, the Incomplete label and the search logs
([states.md](../states.md#incomplete), [apis.md](../apis.md#failures); tests: `tests/test_outages.py`). The first plan:
`docs/plans/service-outages.md` in commit `d7b3c21`.

**Not counted by the label** (only listed in the logs): the channel's artist credit. Not recorded: covers loaded outside a
search (import, download, *Automatic Cover*).

- **No silent 5-minute skipping** (decided). Today a service is still paused after the repeats; the label makes it visible.
- **Only the missing information** (decided, if possible): the whole search has to run, but kept answers make it cheap
  (`job_check_db`, `fresh=False`). Only the open step again: with [matching-rework.md](matching-rework.md).
- **A service that always fails** (a changed API, not an outage) keeps every entry a search would have taken away.
- **Watch out for:**
  - An exception for pausing must not be an `Exception`, or the lookups swallow it (compare `JobCancelled`). Leaving the
    replay unit and running the song again later keeps neither its session open nor its `track_scope` held for hours.
  - A waiting job blocks the long lane; one-song jobs go on in the quick lane ([jobs.md](../jobs.md)).
  - Waits go through `jobs.sleep` (Stop, Quit). A job waiting at Quit must end up as an interrupted one.
  - `_down_until` is shared by all threads: a one-song search beside a paused job sees the same pause.

## Asking during a bulk job (design of 2026-12-28)
**Decided (user):** jobs of several songs (downloads, imports, searches) ask when a service doesn't respond: at the start
and while they run. A window names the options and their consequences, has a timer, and then takes a default that depends
on how much the service matters. It gets the user's attention (notification, sound). Unattended, a mostly fine job goes
on and a pointless one doesn't. A search of one song never asks; searching again while a service is known to be silent
says so first.

**Proposed (not confirmed):**
- **When:** at the start, one small question to each service the job needs (`http.check`). During it, after a song with a
  silent service: only if `http.check` fails too, or 3 songs in a row had it. Asked between two songs, so no exception has
  to leave a song half-way: the song is saved as incomplete and searched again later.
- **Options:** Wait (goes on by itself when it responds) · Continue without it · Stop (finished songs stay, the others
  stay as they were).
- **Songs done without a service are searched again** at the end of the job if it responds by then.
- **Defaults:** YouTube, no internet, every music database silent: Wait, at most a few hours, then Stop. Everything else:
  Continue. Small ones (covers, VocaDB, AniList, AcoustID): only a line in the jobs panel, no window.
- **The answer** counts for the service until it responds again, also for the jobs that follow (import → search), and can
  be changed in the jobs panel after the timer ran out. The window closes by itself when the service responds.
- **Daily budget used up:** known, not an outage; said before the start. Wait means until midnight.
- **One song, known silent:** the button asks "AnisongDB did not respond 3 minutes ago. Search anyway?"; searching anyway
  really asks it (today the 5-minute pause skips it, so the result is Incomplete again).
- **The computer stays awake** while a bulk job runs (nothing does that today).
- **To find out:** a Windows notification while the window is open (`desktop.notify` needs the tray icon, which shows
  only without a window); a hidden window and the browser tab (`open_in = "tab"`).
- **Later:** video checks, covers and source searches of several songs through the same helper; going on with a stopped
  or interrupted job.
