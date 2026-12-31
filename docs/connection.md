# No internet connection

`services/connection.py`. Tests: `tests/test_connection.py`, `test_covers_offline.py`,
`test_youtube_offline.py`. A single service that doesn't respond: [outages.md](outages.md).

## How it is found out
1. **Windows** (`windows()`: `GetNetworkConnectivityHint`, about 1 µs, nothing is sent). No network (`NONE`): offline.
   Internet: believed until a service doesn't respond (a router with a dead line still looks like internet). A network without
   internet (`LOCAL`, `CONSTRAINED`): the test decides, as a VPN or DNS blocker can cause it.
2. **The test** (`_reached`): Deezer, MusicBrainz, AcoustID and cover images (`SERVICES`: the highest daily budgets, run by
   different companies) get their small question at once. The first answer ends it, an HTTP error is one too. None within
   10 s (`TEST_FOR`): offline, whatever Windows says. The calls count against the daily budgets like any other.
3. An answer of any service less than 30 s ago (`FRESH`), with no failure since, replaces the test.

When it is back, `http.back_online` ends the pauses the services got meanwhile, and they no longer lead to "Search anyway?".

## Jobs
| | |
|---|---|
| One song | `connection.require()` before it starts (`outages.songs`): the job fails with "No internet connection. Nothing was changed.", the song doesn't become Incomplete. |
| One song, starts all the same (`refuse=False`, `Work.offline`) | the lookup after [another video was chosen](sources.md#choosing-a-source-videosuse_source), Automatic Cover (the picture may still be here; else the cover stays and the message says it), an import of one file (its link: [*Couldn't verify*](states.md#video)). |
| Several songs | The [outage window](outages.md#the-outage-window) "No internet connection": Wait (default) or Stop; *Continue without* only for imports of songs. Asked before the first song if Windows says no network; else when a service doesn't respond. |
| Changes on YouTube | One song: refused with the same words. Several: the window (Wait or Stop) once YouTube can't be reached (`outages.connection_back`); then the playlists are read again ([youtube-account.md](youtube-account.md#order-youtube-first-then-libsync)). |
| The check of playlists | not tested: it says itself that YouTube couldn't be reached. |

- **Waiting** (`connection.Watch`): tested every 60 s (`AGAIN`), and at once when Windows says that the connection is back
  (still nothing: once more after 5 s, `SETTLE`). At most `outages.WAIT_AT_MOST`, then the job stops, and so do the jobs of
  several songs waiting behind it.
- Gone again in the same job after you waited: it waits again without a new window, for the full time.

## Banner
On every page (`_offline.html`, with the jobs panel every 2 s): `connection.banner`. It only asks Windows. While there seems to
be no connection, the test runs in the background at the same pace. A dead line that Windows hasn't noticed shows only
after a job ran into it.
