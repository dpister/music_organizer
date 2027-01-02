# UI conventions and pages

Server-rendered Jinja2 + HTMX (vendored in `static/`), no JS build. Shared script and the confirmation `<dialog>`:
`templates/base.html`.

## Rules
- **Actions:** one name and one icon per action, everywhere: `app.ACTIONS`; words and capitals:
  [vocabulary.md](vocabulary.md). `L.<action>` renders both, `N.<action>`
  the name, `I.<action>` the icon. A row's state menu shows only the actions that apply; the Actions box is
  [below](#actions-box). The song page's
  State box uses the same menus (`templates/_pipeline.html`).
- **What an action does to songs:** `app.SONG_ACTIONS`, keyed like `ACTIONS` (the History key too): which songs it
  acts on (`when`), a change right away (one History entry per song, the file follows), a job, or a job for many
  songs. The row posts `/tracks/{id}/act/<key>` (a typed link as `HX-Prompt`), the song page `/tracks/{id}/do/<key>`
  (`text`), the selection bar `/tracks/bulk` with `action=<key>` (`text`); all three run `app.run_song_action`.
  Selection-bar specials: `song_delete`, `add-playlist`, `reset:<field>`,
  `set:` / `setlock:<field>`.
- **Icons:** no emoji or symbol characters. `icon('name')`: a Lucide icon from `static/icons.svg`, in the text colour;
  a new one is added to the sprite as `<symbol id="name">`.
- **Confirmations** in the app's own window, never `confirm()`: deleting (songs, playlists, shortcuts, covers), taking
  songs out of a playlist, adding to a YouTube playlist, Replace Video on YouTube (Actions box), Reset Song, No Cover, and Automatic Cover over
  your own cover. `{{ C.<key> }}` (`app.CONFIRMS`) or `{{ confirm("Title?", "Text", "Note", "OK") }}` on a form, its
  button, a `type="button"` or a tick box (asks when unticked). Tick boxes: `confirm(..., options=[confirm_option(...)])`,
  `ask_playlist` / `ask_playlist_box`, `ask_delete_song`; a missing answer means LibSync only, keep everything.
  A choice between several: options with the same `name` and a `value` (round; `import.html`).
  Database actions, field reset, Mark wrong source and Forget don't ask: they can be taken back.
- **Options that act on YouTube are always shown.** Without a working sign-in they are greyed out with the reason
  (`app.youtube_access`, `yt` in every template: `yt.why`, `yt.for_playlist(pl)` for a playlist of another channel, `yt.why_none(lists)` / `yt.left_out(lists)` for several; the latter is a yellow line of its own with a triangle, `.leftout`: `confirm_option(..., left=...)` / `confirm(..., left=...)`):
  tick boxes via `confirm_option(..., why_not=...)` (dimmed, the reason after it; an unticked one also
  struck through), buttons
  `disabled` with "Not possible now: ..." on hover, and a line on the page where a whole list depends on it.
  Exception: *Mark as local only* / *Remove local only mark* (`ask_local_only`) ask only when signed in and where YouTube is a question (never for a song
  without a YouTube video).
- **What an action needs of YouTube's daily limit** is in its confirmation: `confirm(..., cost={"action": ...})`
  ([youtube-account.md](youtube-account.md#units)); a new action that changes YouTube gets its case in `app._youtube_changes`.
- **Banners with buttons** (`.banner.row`), one banner per message: the whole text is the first element, the buttons
  are at the right edge; a long text wraps beside them.
- **Library page banners** (`library.html`): ffmpeg and / or Deno not found (Deno alone: *Close*, `Config.deno_banner_closed`), *Updates are available*
  ([data-locations.md](data-locations.md#programs)), yt-dlp not updated for days ([app-lifecycle.md](app-lifecycle.md#packages)). On every page: no internet
  connection, the YouTube sign-in, two versions of the database.
- **Links to other sites** get `target="_blank"` (open in the browser, not the app window).
- **Forms that reload** keep the scroll position; redirect back to the page with its query (`app._back_to_names`), never a bare URL.

## Introduction (Library)
`#intro` in `library.html`: the steps and the five State parts. Its line hides and shows it (remembered per computer, `introHidden`); hidden, the line
still names the steps. The first step, *Set up*, names the needed and recommended programs that are missing; the [features](#settings)
that aren't ready are one line under the steps ("Optional: …").

## Settings
Tabs by topic (`app.SETTINGS_TABS`), not by where a setting is saved ([data-locations.md](data-locations.md)); where that matters, the page says it.
- **Setup** (`services/setup.py`): the *Programs* box, the one place where ffmpeg (needed), Deno (recommended) and fpcalc (optional) are downloaded and
  updated (*Update available*: [data-locations.md](data-locations.md#programs)). Then a card per optional feature with its keys, cookies or sign-in; its
  line also shows the program it needs. Folded, but begun or not working any more. `#setup-<key>` / `#setup-programs` in the address opens it.
  The marks follow each saved setting and the sign-in (`/settings/setup-state`, swapped out of band).
- **Library:** the folder with *Open another library*, *Create another library*, *Move this library* ([data-locations.md](data-locations.md#choosing-a-library)), files,
  loudness, file names. **App:** only this computer's. **Names:** languages.
- A setting is saved when its field changes; there is no Save button.

## Actions box
For the selected songs (`library.html`, `#bulk`):
- **First line:** a menu per state part (with its icon), actions in the row menu's order. **Second line:**
  Download (also in the Audio File menu), Add to playlist, Reset Song, Delete Song.
  The menus are pills like the state labels, the second line ordinary buttons.
- **Conditional actions** (`SongAction.when` / `view`; `app.bulk_actions` → `data-acts` of a row's tick box) show for how
  many of the selected songs they are (no number for a single one) and are left out of the menus when for none. `/tracks/bulk` runs them
  on those songs only. The box's own buttons keep
  their places: Download (`data-main`) and an empty menu are greyed out.
- **For a single song only** (`data-one`): Add source link, Add own DB Entry, Show wrong DB Entries (`data-href`: a link to
  the song page).
- **Only in the row's menu or on the song page:** Show alternative sources, Search on YouTube, links
  (open video / entry, view cover, show file), merging, marks of one source.
- **Only on the song page:** Remove DB Entry, Forget wrong DB Entries.
- **The page stays** (`data-job`: sent in the background, all but Delete Song): the songs stay selected, their rows are
  drawn again; an error is shown as a message (422).
- **Edit data:** a dropdown chooses the field (kept in `sessionStorage`); each field keeps its own typed text.

## Song page
Has every action of a song: the State box (the row's menus) and buttons by topic (cover, file and song, Database, Data,
Playlists, Sources, duplicates, History). A button that can't be used now stays, greyed out with the reason (macro `do` in
`track.html`); an action and its opposite (approve / remove approval, local only) share a place.

## Busy states
A single song's action runs at once; until it answers, the song's states fade and the action reads "· working…" (a
reloading button fades the page). Slow ones: putting names back to the video (anime lookups), covers, reading an added
source. Several songs: long work goes to the jobs panel (`app.job_bulk_wrong`, `job_delete`, `job_sync_files`); the
change itself is saved at once where it needs nothing online. Song jobs show "Checking…" or "Working…" (Video: *Working…* while YouTube is changed) or "Searching…" (Database, Data) on their rows
(`jobs.submit_tracks`), and the song page reloads until they finish.

## Library filters
One at a time (`status=`), narrowed by the playlist and the search. The labels of a song: `_light_view` (`labels`).
- **Quick filters** (`app.QUICK_FILTERS`): All songs · **Unresolved state** (`UNRESOLVED`: video inaccessible, No Video, Incomplete,
  no confirmed DB entry, Unsure Data, Missing Cover, File Cover, Couldn't verify, Not in playlist, Still in playlist, Format, possible duplicate) ·
  Not downloaded (video not gone).
- **The number at "Library"** in the navigation bar: songs of the whole library under Unresolved state or Not
  downloaded, each once (`app.library_count`).
- **Filter** (`app.FILTERS`): tick state labels: the songs with *any* of them (`status=unsure,data`). *Video
  inaccessible* and *No confirmed DB entry* tick several (`FILTER_GROUPS`). Not listed: the plain green labels, a green 18+.
  Applied by *Show songs* or a click outside; Escape discards. The button names one label or group, several as a
  number (all on hover).
- **Hints and locks** (a part of the Filter dropdown, `app._mark_labels`): *Locked* / *Hinted*: any field. *Unsearched
  hints / locks*: `db_edited`, not DB approved (no search would take it out again).
- Links from before the filters (`dead`, `rec`, `nodb`, `check`, `review`) still work.

## Search boxes (`services/search.py`)
Library and Names page. Every word must be found in a song's title, artist, series or one of their alternative names,
in any order, as (best first) **exact** (case and accents ignored), **spelling** (romaji variants, punctuation, spaces,
another script: "kyoran" / "狂乱" → "Kyouran Hey Kids!!") or **typo** (one or two letters, words of 5+ letters).
Results are ordered by their weakest word.

## Editing
Click a cell: lightbulb saves a hint, lock locks it, trash resets, x cancels ([fields.md](fields.md)). Version and
category are combo boxes with fixed options; other fields offer the library's existing values.
