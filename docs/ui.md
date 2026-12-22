# UI conventions and pages

Server-rendered Jinja2 + HTMX (vendored in `static/`), no JS build. Shared script and the confirmation `<dialog>`:
`templates/base.html`.

## Rules
- **Actions:** one name and one icon per action, everywhere: `app.ACTIONS`. `L.<action>` renders both, `N.<action>`
  the name, `I.<action>` the icon. A row's state menu shows only the actions that apply; the Actions box (selected
  songs) shows one line per state part, in the menu's order, and skips songs an action doesn't apply to. The song page's
  State box uses the same menus (`templates/_pipeline.html`).
- **Icons:** no emoji or symbol characters. `icon('name')`: a Lucide icon from `static/icons.svg`, in the text colour;
  a new one is added to the sprite as `<symbol id="name">`.
- **Confirmations** in the app's own window, never `confirm()`: deleting (songs, playlists, shortcuts, covers), taking
  songs out of a playlist, adding to a YouTube playlist, Reset Song, No cover, and Automatic Cover / thumbnail over an
  uploaded cover. `{{ C.<key> }}` (`app.CONFIRMS`) or `{{ confirm("Title?", "Text", "Note", "OK") }}` on a form, its
  button, a `type="button"` or a tick box (asks when unticked). Tick boxes: `confirm(..., options=[confirm_option(...)])`,
  `ask_playlist` / `ask_playlist_box`, `ask_delete_song`; a missing answer means LibSync only, keep everything.
  Database actions, field reset, Wrong song and Forget don't ask: they can be taken back.
- **Options that act on YouTube are always shown.** Without a working sign-in they are greyed out with the reason
  (`app.youtube_access`, `yt` in every template: `yt.why`, `yt.for_playlist(pl)` for a playlist of another channel):
  tick boxes via `confirm_option(..., why_not=...)` (dimmed, the reason after it; an unticked one also
  struck through), buttons
  `disabled` with "Not possible now: ..." on hover, and a line on the page where a whole list depends on it.
- **Links to other sites** get `target="_blank"` (open in the browser, not the app window).
- **Forms that reload** keep the scroll position; redirect back to the page with its query (`app._back_to_names`), never a bare URL.

## Busy states
A single song's action runs at once; until it answers, the song's states fade and the action reads "· working…" (a
reloading button fades the page). Slow ones: putting names back to the video (anime lookups), covers, reading an added
upload. Several songs: long work goes to the jobs panel (`app.job_bulk_entries`, `job_delete`, `job_sync_files`); the
change itself is saved at once where it needs nothing online. Song jobs show "Checking…" on their rows
(`jobs.submit_tracks`), and the song page reloads until they finish.

## Library tabs
`app.STATUS_TABS`:
All songs · **Needs fixing** (dead or no video, Not in DB, Data?, cover missing) · Not downloaded (alive) · Video gone
(dead or none) · Not in database (not matched or Check DB, and not DB approved) · Data to check · Cover missing (no
cover you didn't choose) · Duplicates?. *Not in playlist*, *Still in playlist*, 18+ and duplicates are not
*Needs fixing*.

## The library page's rows
- **A few at a time:** the page comes with the first `app.PAGE_ROWS` (150) rows of the tab; the next ones load when
  you scroll to the end (`GET /library-rows`, `_library_rows.html`). Tabs, counts, sorting and the search cover the
  whole library: they come from a light view of every song (`app.library_list`), not from its rows. "Select all"
  loads the remaining rows first.
- **Rows in bulk:** the rows of a list of songs (library, a playlist's page) are built by `app.track_views`, which
  reads what they need with a few queries for all of them (`services/rows.py`). Never `track_view` in a loop.
- **Live:** every 3 s the page asks `GET /library-state` for the counts, the songs of the tab and the songs changed
  since its last question (`rows.changes`, counted at every commit and when a job queues or finishes a song). Those
  rows are drawn again (more than 30: all rows shown, in one request); all rows shown when the tab has other songs
  at their place. Not while you edit a cell or have a menu open. Nothing changed: the last answer, nothing read.
- **Buttons that only start a job** (`data-job` in the Actions box: searches, downloads, covers, video checks,
  resets, Recheck changed songs) are sent in the background: the jobs panel shows the job and the chosen rows show
  it is queued; no dimming, selection and place stay. The other buttons load the page again.
- The number at Import (`app.untracked_count`, with the jobs panel every 2 s) is worked out again only after a write
  to a table it reads.

## Search boxes (`services/search.py`)
Library and Names page. Every word must be found in a song's title, artist, series or one of their alternative names,
in any order, as (best first) **exact** (case and accents ignored), **spelling** (romaji variants, punctuation, spaces,
another script: "kyoran" / "狂乱" → "Kyouran Hey Kids!!") or **typo** (one or two letters, words of 5+ letters).
Results are ordered by their weakest word.

## Editing
Click a cell: lightbulb saves a hint, lock locks it, trash resets, x cancels ([fields.md](fields.md)). Variant and
category are combo boxes with fixed options; other fields offer the library's existing values.
