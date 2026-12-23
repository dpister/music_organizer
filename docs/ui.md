# UI conventions and pages

Server-rendered Jinja2 + HTMX (vendored in `static/`), no JS build. Shared script and the confirmation `<dialog>`:
`templates/base.html`.

## Rules
- **Actions:** one name and one icon per action, everywhere: `app.ACTIONS`; words and capitals:
  [vocabulary.md](vocabulary.md). `L.<action>` renders both, `N.<action>`
  the name, `I.<action>` the icon. A row's state menu shows only the actions that apply; the Actions box (selected
  songs) shows one line per state part, in the menu's order, and skips songs an action doesn't apply to. The song page's
  State box uses the same menus (`templates/_pipeline.html`).
- **What an action does to songs:** `app.SONG_ACTIONS`, keyed like `ACTIONS` (the History key too): which songs it
  acts on (`when`), a change right away (one History entry per song, the file follows), a job, or a job for many
  songs. The row posts `/tracks/{id}/act/<key>` (a typed link as `HX-Prompt`), the song page `/tracks/{id}/do/<key>`
  (`text`), the selection bar `/tracks/bulk` with `action=<key>` (`text`); all three run `app.run_song_action`.
  Selection-bar specials: `recheck-changed`, `song_delete`, `add-playlist`, `remove-playlist:<id>`, `reset:<field>`,
  `set:` / `setlock:<field>`.
- **Icons:** no emoji or symbol characters. `icon('name')`: a Lucide icon from `static/icons.svg`, in the text colour;
  a new one is added to the sprite as `<symbol id="name">`.
- **Confirmations** in the app's own window, never `confirm()`: deleting (songs, playlists, shortcuts, covers), taking
  songs out of a playlist, adding to a YouTube playlist, Reset Song, No Cover, and Automatic Cover / thumbnail over an
  uploaded cover. `{{ C.<key> }}` (`app.CONFIRMS`) or `{{ confirm("Title?", "Text", "Note", "OK") }}` on a form, its
  button, a `type="button"` or a tick box (asks when unticked). Tick boxes: `confirm(..., options=[confirm_option(...)])`,
  `ask_playlist` / `ask_playlist_box`, `ask_delete_song`; a missing answer means LibSync only, keep everything.
  Database actions, field reset, Mark wrong source and Forget don't ask: they can be taken back.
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
source. Several songs: long work goes to the jobs panel (`app.job_bulk_entries`, `job_delete`, `job_sync_files`); the
change itself is saved at once where it needs nothing online. Song jobs show "Checking…" (Video) or "Searching…" (Database, Data) on their rows
(`jobs.submit_tracks`), and the song page reloads until they finish.

## Library tabs
`app.STATUS_TABS`:
All songs · **Needs fixing** (dead or no video, Not in DB, Data?, cover missing) · Not downloaded (alive) · Video gone
(dead or none) · Not in database (not matched or Search DB, and not DB approved) · Data to check · Cover missing (no
cover you didn't choose) · Duplicates?. *Not in playlist*, *Still in playlist*, 18+ and duplicates are not
*Needs fixing*.

## Search boxes (`services/search.py`)
Library and Names page. Every word must be found in a song's title, artist, series or one of their alternative names,
in any order, as (best first) **exact** (case and accents ignored), **spelling** (romaji variants, punctuation, spaces,
another script: "kyoran" / "狂乱" → "Kyouran Hey Kids!!") or **typo** (one or two letters, words of 5+ letters).
Results are ordered by their weakest word.

## Editing
Click a cell: lightbulb saves a hint, lock locks it, trash resets, x cancels ([fields.md](fields.md)). Variant and
category are combo boxes with fixed options; other fields offer the library's existing values.
