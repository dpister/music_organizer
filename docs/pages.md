# Big pages: loading and live updates

Code: `app.py` (`library_list`, `track_views`, `_shared`, `/library-rows`, `/library-state`), `services/rows.py`,
`templates/_library_rows.html`. Limits kept by `tests/test_rows.py` (5000 generated songs).

## Library page
- **Rows a few at a time:** the first `app.PAGE_ROWS` (150) of the filter; more when you scroll to the end
  (`GET /library-rows`). Filters, counts, sorting and search cover the whole library, from a light view of every song
  (`app.library_list`). "Select all" loads the rest first.
- **Rows in bulk:** `app.track_views` reads what the rows need with a few queries for all songs (`rows.prefetch`).
  Never `track_view` in a loop.
- **Live:** every 3 s `GET /library-state` returns counts, the filter's songs and the songs changed since the last poll
  (`rows.changes`: counted after each commit and when a job queues or finishes a song). Changed rows are drawn again
  (more than 30, or songs moved within the filter: all shown rows). Not while a cell is edited or a menu is open. Nothing
  changed, settings included: the kept answer (worked out again after 30 s at the latest). Every 1.5 s while a job has 1 to 10 of the songs shown.
- **Never a poll per row:** a long job has every row shown. 150 rows asking for themselves filled the browser's 6 connections, and
  every click (Stop, the outage window) waited behind them.
- **Buttons of the Actions box** are sent in the background: [ui.md](ui.md#actions-box).

## Other pages
- **One playlist:** `track_views`, all songs at once.
- **Playlists overview:** one query for the counts; each file checked on disk once.
- **Names:** songs read only for song title names; *My corrections* and the hints kept until an alias or pair changes
  (`app._names_kept`, `rows.changes.version("alias", "aliaspair")`).
- **Number at Import** (`app.untracked_count`, every page and the jobs panel every 2 s): worked out again only after
  a write to `app.UNTRACKED_TABLES`.

- **Number at Library** (`app.library_count`, as often): after a write to `app.LIBRARY_TABLES`, a changed setting
  or 30 s, but at most a tenth of the time while a job writes.

## Rule: nothing costly per row
Anything equal for every row (duplicates, cookies, `tools.deno_path()`: a 5 ms PATH search) is worked out once per
page (`app._shared`). Measured 2026-12-22 (5000 songs): library 19 s → 0.6 s, poll 17 s → 0.4 s (3 ms unchanged), a
5000-song playlist 30 s → 1.4 s, playlists overview 2.8 s → 0.1 s, Names 0.4 s → 0.09 s.
