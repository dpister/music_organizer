# Open points from the reviews

What the code review and the History and Undo review of 2026-12-21 left open (both reviews and the points done since
are in git history; the numbers are the review's). What is built is described in the docs. Last update: 2026-12-23.

## Waiting for a decision
- **3.3 One action table** (large). The row menus (`row_action`, `ROW_ACTIONS`), the song page (`detail_action`,
  `SONG_ACTIONS`) and the bulk bar (`bulk_edit`) name one action three ways (*Mark wrong DB Entry*: `db-notfound`,
  `wrong`, `reset`; bulk `reset`, `reset-song` and `reset:<field>` mean three things) and check it differently (the row
  menu's `db-accept` doesn't check for an unsure entry). One table (key → change, guard, job or not) for all three
  replaces most of `bulk_edit`'s if-chain and its outdated docstring. Decision: the routes use the `ACTIONS` keys
  (`db_wrong`; `ROW_KEYS` / `SONG_KEYS` go, History keys stay) or keep their spellings, mapped into the table.

## Code review
- **3.7 Title clean-up regexes** (medium), overlapping and slightly different: `matching.clean_db_title`,
  `matching._base_title`, the remix / edit / version regex in `anime_info.enrich_anime`,
  `title_parser.without_edit_kind`; for series `anime.series_display` / `clean_series_name` / `title_case`.
- **4.3 `aliases.add`** (medium): the held-back library name row, the title special cases, the checks inside the loop
  and `i == 0` meaning "the library name". Split "find the group" from "add the names to it".
- **5.2 Tests missing** (medium): `youtube_account` (only monkeypatched in test_untracked); `check_track`'s retry when
  the anime databases swap title and artist after the MusicBrainz artist recordings ran.
- **Upkeep in `aliases.tidy`** (small, from 2.5): the bad artist names, series names and `series_id` ties are fixed
  at every start because learning still produces them (`aliases.join` doesn't check artist names, series library
  names aren't cleaned when learned). Checked when learned, they would become one-time fixes
  ([migrations.md](../migrations.md#not-one-time)).

## Later
- 3.8, 4.1, 4.2 and 4.4's cleanup of `_localized_artists` belong to the matching rework
  ([plans/matching-rework.md](../plans/matching-rework.md)).
