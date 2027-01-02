# Service outages during a job

`services/outages.py`. A job of several songs asks you what to do when a service it needs doesn't respond; a job of one
song never does (the song becomes [Incomplete](states.md#incomplete)). In searches, a database that
doesn't respond opens no window: [collector.md](collector.md). No internet connection at all: [connection.md](connection.md). Tests: `tests/test_outage_window.py`.

## For a job
`for done, tid in outages.songs(ctx, ids, work, needs, again)` instead of a plain loop. A song can come twice: count by
song, at the end. The loop just ends when the job stops (`ctx.status`, `ctx.note`: said before the job's message).
- `Work`: the **vital** services (all of a group silent: going on makes no sense) and what going on without one costs.
- `needs`: asked before the first song (`app.search_needs`: the anime databases only with anime songs, VocaDB only with
  songs credited to voices, YouTube only with a video that was never read). The others show up when a song asks them.
- `again(song)`: a silent service cost it something, it is worth doing again.
- Used by: searches, new videos, downloads, imports, *Check Video*, *Find another source*, *Automatic Cover*;
  `outages.ready` before a playlist is read. Not: the automatic check of playlists. The other actions ask no service (at most a
  thumbnail LibSync doesn't have any more). Changes on YouTube only ask about the connection (`connection_back`).
- `Work.offline`: what the job can still do without an internet connection (imports); `refuse=False`: a job of one song
  starts without one ([connection.md](connection.md#jobs)).

## When it asks
In a search (`collect=True`) the databases are left out of all this: only YouTube, cover images, a used up daily budget, no internet
connection, and Deezer, iTunes and MusicBrainz all silent at once (looked at every 30 s at most, `LOOK_AGAIN`).
- Before the first song: every service in `needs` gets one small question (`http.check`); silent: once more after 3 s.
- After a song: the services that didn't respond to it are asked the small question. Silent, or the third song in a row
  without a response (YouTube takes LibSync for a bot, but the site is up): the window. It names every silent service.
- The title, the table and the job's message say what is wrong (`http.problem`, from `_refusal`): overloaded, too many requests, busy or
  in maintenance. Everything else "does not respond".
- The log has every failure with its reason (`http.note_status`), also when no window opens, and your answer with the
  reasons (`Watch.act`).
- Stop and your answer don't wait for a small question that is still open (`_asked`; a silent service takes up to 35 s).
- yt-dlp's errors count through `ytdlp.no_answer` → `http.note_result`.

## AnisongDB's song search
AnisongDB refuses searches by song, artist or composer while Anime Music Quiz plays ranked; searches by anime, and so the
small question, still work. No outage:
- The refusal isn't retried. These searches are off until ranked is over + 1 min (`http.SongSearchOff`, `song_search_until`): none is sent, also
  not by *Search DB* of one song. No window. The songs say "AnisongDB's song search was off".
- **When it is over** (`http._ranked_end`): AnisongDB says so itself (`/api/ranked_time_status`, asked once per refusal), else the
  schedule (20:30-21:23 in Copenhagen, Chicago and Tokyo; needs `tzdata`), else a new try after `http.DOWN_PAUSE`.
- The block is there on purpose: AnisongDB's other endpoints (`song_name_autocomplete`, ...) aren't used to get around it.
- Over before the job ends: its songs come again at the end of it. Else they follow:

### Follow-up
`services/follow_up.py`: the search job ends ("12 songs follow at 04:24", "3 songs follow when VocaDB answers"),
nothing waits, other jobs run. When it is time, or their requests are answered ([collector.md](collector.md)), a job of its own (`app.job_follow_up`) searches
those that are still Incomplete for this reason, not approved, deleted or in another job. Songs that are ready wait up to `GATHER` (1 min) for the others.
It is short: the other answers are [kept](apis.md#kept-answers).
- It goes on with the song's History entry, if that is still its newest one ([history.md](history.md)).
- A line in the jobs panel, with *Drop*. Only in memory: after Quit the songs stay Incomplete.
- Refused again: it follows again, `MOST_TRIES` (3) times at most. A new question without an answer: `MOST_ROUNDS` (20).
- Not for a search of one song, *Add own DB Entry* / *Use found DB Entry*, a stopped job.

## The outage window
`_outage.html`, opened by the jobs panel (`base.html`), once per question; *Decide* / *Change* in the panel open it again.

| | |
|---|---|
| **Wait** | Goes on by itself; first the songs the service didn't respond to. If they fail too, the waiting goes on (one song per try, no new window). |
| **Continue without** | The affected songs are done again at the end if the service responds by then. |
| **Stop** | Finished songs stay, the others as they were. What follows the job (the search after an import) still runs. |

- **Default** when the timer runs out: Wait if a vital group is silent (YouTube; all of Deezer, iTunes, MusicBrainz;
  cover images for *Automatic Cover*), else Continue.
- Waiting too long: Stop if vital, else Continue. If you didn't answer, it also goes on as soon as nothing vital is silent.
- The window closes by itself when the services respond.
- **Two jobs ask at once** (one in each bulk lane): one window after the other (`Watch._my_turn`). The second opens, and its timer starts, when the first is
  answered; not at all if that answer (Wait, Continue) was about the same services.
- An answer holds for the jobs already waiting in the bulk lanes; cleared when both are empty. A wait that ended in
  Stop stops them too, if the service is vital for them.
- A notification with a sound and a flashing taskbar button; the window never comes to the front by itself
  ([app-lifecycle.md](app-lifecycle.md#window-and-tray)).

## Timers
| Constant | | |
|---|---|---|
| `outages.ASK_FOR` | 2 min | the window waits for an answer |
| `outages.ASK_AGAIN` | 30 s | meanwhile the services are asked that often |
| `outages.RETRY` | 5 min | the same while waiting |
| `outages.WAIT_AT_MOST` | 3 h | the longest wait; daily budget used up: until midnight, if that is later. Sleep doesn't count |
| `outages.IN_A_ROW` | 3 songs | without a response, although the small question is answered |
| `http.SILENT_FOR` | 10 min | "did not respond … ago": *Search DB* of one song asks "Search anyway?" (`data-asks`) |
| `http.DOWN_PAUSE` | 5 min | a failed service is skipped; going on without it, the job asks it again after that |

*Search DB* of one song lifts every pause (`http.lift_pauses`): the services are really asked.

## Sleep
The bulk lanes keep the computer awake (`jobs._keep_awake`); the screen may turn off. On battery, a laptop with Modern
Standby ends that 5 minutes after its sleep timeout. Closing the lid or choosing Sleep always works.
