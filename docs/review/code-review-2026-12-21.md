# Code review: 2026-12-21

What I looked at: the logic of `app.py`, `services/` (jobs, edits, library, naming, matching, aliases, videos,
untracked, duplicates, file_info, parts of anime_info and library_dir), `db/`, and the tests. I skimmed the metadata
providers, launcher and desktop code and did not review them in depth. Nothing was changed. All 526 tests pass
(80 s).

The sections are ordered by how much each finding matters. Line numbers are as of commit `98f02b5`.

---

## 1. Bugs found while reading the logic

### 1.1 `check_track` reuses the parameter `own` as a local list, then passes it to the retry *(likely crash)*
[services/matching.py:511](../../music_organizer/services/matching.py#L511) and [:627](../../music_organizer/services/matching.py#L627)

`own` is the user's own entry (`DbCandidate | None`). The "artist's recordings by reading" stage reassigns it:
`own = [c for c in musicdb.musicbrainz_artist_recordings(...)]`. Later, when the anime databases swap title and
artist, the function calls itself again with `check_track(..., _retry=True, own=own)`. `own` is now a list, so the
retry thinks the user gave their own entry (`searching = own is None` is False) and calls
`best_match(..., [own])` with a list inside a list. That fails as soon as `.title` is read on the inner list.

When it happens: a normal search (no own entry) for a Latin title that isn't matched by name, with MusicBrainz among
the providers, and AnisongDB reports title and artist the other way round. The job then fails with an
`AttributeError`. Fix: rename the local (for example `recordings`).

### 1.2 Jobs that don't check for a deleted song
- `job_redetect` [app.py:815](../../music_organizer/app.py#L815) and `job_download` [app.py:972](../../music_organizer/app.py#L972) use
  `track.title` without checking `track is None`. Every other per-song job has that check. A song deleted while
  the job waits in the queue makes the whole job fail, and the remaining songs are skipped.
- `job_rename_all` [app.py:798](../../music_organizer/app.py#L798) passes `s.get(Track, tid)` straight into `sync_track_file`
  (`track.id` on `None`).

### 1.3 Undo bypasses everything `set_field` does
[services/edits.py:87-106](../../music_organizer/services/edits.py#L87-L106)

`undo_change` sets the attribute directly. Unlike `set_field`, it:
- doesn't call `aliases.follow` for a title, so the Names page keeps showing the undone title as the library name
- doesn't set `db_dirty` / `db_edited`, so undoing an edit of title or artist doesn't make the Database state "Check DB"
- doesn't normalize (the artist format, variant names)
- leaves the lock or hint that the undone manual edit added

Because `set_field` is never called with `origin="undo"`, the `"undo"` in
`automatic = origin not in ("manual", "undo")` [edits.py:46](../../music_organizer/services/edits.py#L46) is dead. The likely
intent was for undo to go through `set_field`.

### 1.4 The fingerprint note reports the wrong score
[services/matching.py:329](../../music_organizer/services/matching.py#L329)

`sure = f"{same[0][0]:.0%}"` is the score of the first recording in `same`. The one that is used is `ranked[0]`,
which can be a different recording after ranking by title, artist and popularity. The note ("AcoustID, 98 % sure")
can then describe another recording than the one matched.

### 1.5 `Source.unavailable_reason` has two meanings
[services/videos.py:330-351](../../music_organizer/services/videos.py#L330-L351), [app.py:959](../../music_organizer/app.py#L959)

The field holds why a video can't be used (gone, blocked, 18+, "details from the Wayback Machine") *and* why a
sound comparison failed ("couldn't compare the sound: …"). Two consequences:
- `uncompared(src)` is False for any upload with a reason, so an alive upload with a video-state reason (an 18+ one,
  for example) is never compared.
- `job_compare_uploads` writes `src.unavailable_reason = note`, which is `""` after a successful comparison. That
  erases a real reason the upload had.

A separate `sound_note` column would keep the two apart.

### 1.6 The year loses its hint in "Fill in Data automatically"
[app.py:747-749](../../music_organizer/app.py#L747-L749)

If the year is a hint, it is cleared, and then `hinted_fields = []` drops every hint. This is intended for the names,
but for a song without a database entry (`entry is None`), nothing puts a year back. A year you typed as a hint is
simply lost, and nothing is written to the History (the year is set directly, not through `set_field`).

### 1.7 `job_artist_cleanup` writes around `set_field`
[app.py:2947-2959](../../music_organizer/app.py#L2947-L2959)

- For a locked artist it writes a `ChangeLog` row and the attribute by hand. This is deliberate (a format-only
  change), but it breaks the rule that metadata edits go only through `set_field`.
- `t.variant = OLD_VARIANTS…` isn't logged at all, so the History doesn't show it and Undo can't revert it.

A `set_field(..., force=True)` or an origin that is allowed to touch locked fields would keep the rule intact.

### 1.8 Smaller logic slips
- `youtube_callback` [app.py:2989-2991](../../music_organizer/app.py#L2989-L2991): the result of `youtube_account.finish(...)` is
  assigned to `who` and immediately overwritten.
- `job_check_db` [app.py:704-705](../../music_organizer/app.py#L704-L705): if any entry couldn't be read, the message is only
  "Couldn't read the database entry", even when other songs were checked in the same job.
- Bulk `set:<field>` [app.py:1762-1764](../../music_organizer/app.py#L1762-L1764): an `EditError` (unknown variant) rolls back and
  redirects with no message, so the edit silently does nothing.
- `upload_cover` doesn't set `updated_at`; `bulk_cover` and `remove_cover` do.
- `delete_song` [services/library.py:178](../../music_organizer/services/library.py#L178) deletes `covers/{id}.jpg` by a
  hard-coded name instead of `track.cover_path`.

---

## 2. Dead code

### 2.1 `Track.needs_review`: written in about 12 places, read nowhere
Nothing in the templates or the logic reads it. Library tabs and states use `no_db`, `user_approved` and
`data_conflict`. It is still:
- set in `check_track`, `_no_entry`, `approve`, `unapprove`, `redetect_track`, `job_check_videos`,
  `videos.check_with_account`, the importers, and `run_check` (which saves and restores it)
- kept in the file tag (`file_info.KEPT`)
- migrated in [db/session.py:46-51](../../music_organizer/db/session.py#L46-L51) ("send everything else back to Review once")
- asserted in about 15 tests (see 5.1)

The "Review" it stood for is gone: `?status=review` is redirected to `fix` as an "old link"
([app.py:1105](../../music_organizer/app.py#L1105), [:1120](../../music_organizer/app.py#L1120)). Related stale texts:
- the `job_redetect` result "… got new names (now in Review)" [app.py:823](../../music_organizer/app.py#L823)
- the `mark_not_found` docstring "back to Review" [matching.py:940](../../music_organizer/services/matching.py#L940)
- the model comment "needs_review = not (database match or user_approved)"

### 2.2 "Re-detect names" has no button any more
No template sends `action=redetect`. Reachable only from the tests:
- the bulk branch [app.py:1679-1681](../../music_organizer/app.py#L1679-L1681)
- `job_redetect` [app.py:810](../../music_organizer/app.py#L810)
- `naming.redetect_track`, `parser_owned_fields`, `PARSER_ORIGINS` [naming.py:180-215](../../music_organizer/services/naming.py#L180-L215)

It also carries a second, older idea of "which fields are the app's" (the last `ChangeLog` origin), next to the one
everything else uses (`free_fields`: not locked, not a hint).

### 2.3 The whole-track lock and its route
`POST /tracks/{id}/lock` (`toggle_lock`, [app.py:1835](../../music_organizer/app.py#L1835)) and `edits.set_lock` are called by
no template or script. With them, `Track.locked` can only become True through a file tag restored on import, yet
`is_locked()` checks it everywhere.

### 2.4 Unused functions, parameters and values
| What | Where |
|---|---|
| `logs.has_console()` | [logs.py:37](../../music_organizer/logs.py#L37): never called |
| `anime.anime_name()` | [metadata/anime.py:623](../../music_organizer/metadata/anime.py#L623): never called (not by tests either) |
| `approve(track, session=None)`: the `session` branch | [matching.py:895-900](../../music_organizer/services/matching.py#L895-L900): no caller passes a session; `app.approve_song` removes the entry itself first |
| `jobs.running_label()` | [jobs.py:112](../../music_organizer/services/jobs.py#L112): the same as `running()[1]`; two functions for one thing |
| `PlaylistsReport.playlists` | [untracked.py:125](../../music_organizer/services/untracked.py#L125): counted, never read |
| `extra` in `row_action` | [app.py:1418](../../music_organizer/app.py#L1418): always `{}` |
| `"checked"` bulk action | [app.py:1734](../../music_organizer/app.py#L1734): no template sends it (an old name for `approve`) |
| `from urllib.parse import quote` inside `_back` | [app.py:3118](../../music_organizer/app.py#L3118): already imported at the top |
| Empty `# ---- settings ----` section header | [app.py:2968](../../music_organizer/app.py#L2968) |
| `Detection.learned` comment says 3-tuples | [naming.py:42-43](../../music_organizer/services/naming.py#L42-L43): they are 4-tuples (with the source) |
| `bulk_edit` docstring | [app.py:1639-1641](../../music_organizer/app.py#L1639-L1641): lists 6 of about 25 actions |

### 2.5 One-time migrations that run at every start
These are correct, but each one is permanent code for something that happened once:
- `db/session.py`: the `user_approved` and `db_edited` backfills, and `_migrate_hints`
- `aliases.tidy`: `_titles_to_songs` (kind `"title"` → `title:<id>`), the `guess` backfill, the `series_id` backfill
- `naming.tidy_series_aliases`: junk and mixed artist names
- `matching.judge_unjudged`: songs from before the Data state
- `app.library`: the `status in ("check", "review")` redirect, twice

A small migration table (name → done) would let them run once and then be deleted from the code. It would also make
the start faster: `aliases.tidy` loops `while True` over every alias kind, re-querying all rows on each merge.

---

## 3. Duplicate code

1. **Reading an entry by its id with the store country.**
   `fetch_entry(id, db_source.rpartition(" ")[2] if db_source.startswith("iTunes ") else "US")` appears twice:
   [app.py:694](../../music_organizer/app.py#L694) and [:739](../../music_organizer/app.py#L739).
2. **"Names back to the video, logged as net changes".** `_names_from_video` ([app.py:1147](../../music_organizer/app.py#L1147))
   exists, but the same three lines are written out again in `fill_data` ([:757-759](../../music_organizer/app.py#L757-L759))
   and `job_check_videos` ([:859-861](../../music_organizer/app.py#L859-L861)).
3. **Three action dispatchers with different names for the same action.** `row_action` (`ROW_ACTIONS`),
   `detail_action` (`SONG_ACTIONS`) and `bulk_edit`:
   - "Mark wrong DB Entry" is `db-notfound`, `wrong` and `reset`.
   - bulk `reset` and `reset-song` mean different things, and `reset:<field>` is a third.
   - "Approve without DB Entry" is `approve` and `checked`, and also its own route `/reviewed` (`mark_reviewed`).
   - The guards differ: `detail_action` only accepts a doubt with an id; `row_action` `db-accept` doesn't check.

   One table of actions (key → function, guard, job or not) used by all three would remove most of `bulk_edit`'s
   if-chain.
4. **Thumbnail URLs of an upload.** `[*youtube_thumbnail_urls(id), src.thumbnail_url] if youtube else [thumbnail_url]`
   is in `redetect_cover` ([matching.py:882-888](../../music_organizer/services/matching.py#L882-L888)) and `use_thumbnail`
   ([:985](../../music_organizer/services/matching.py#L985)).
5. **`forget_wrong_entries` / `forget_wrong_entry`** ([matching.py:953-967](../../music_organizer/services/matching.py#L953-L967)):
   one is the other with a filter.
6. **"Same title, same variant, an artist in common"** is written three times:
   - `untracked._twin`
   - `untracked.same_names` ([untracked.py:502-522](../../music_organizer/services/untracked.py#L502-L522))
   - the `names` sign in `duplicates.find`
7. **Title clean-up regexes**, overlapping and slightly different:
   - `matching.clean_db_title` (version, producer, `<AM>`)
   - `matching._base_title` (everything after `(` or ` - `)
   - the remix / edit / version regex in `anime_info.enrich_anime` [:60](../../music_organizer/services/anime_info.py#L60)
   - `title_parser.without_edit_kind`
   - `naming.series_display` / `clean_series_name` / `title_case` for series
8. **"Title and artist the other way round"** is handled in four places:
   - the swapped search in `check_track`
   - the swap in `enrich_anime`, which triggers the `_retry` of `check_track`
   - `agrees()` in `_fingerprint_match`
   - the "read the other way round" branch at [matching.py:336-338](../../music_organizer/services/matching.py#L336-L338)
9. **Tidying alternative names at start** is split: `naming.tidy_series_aliases` deletes junk and mixed artist
   names and cleans series names, then calls `aliases.tidy`, which deletes multi-artist names. Both belong in
   `aliases`. The deletions also bypass the `aliases` module.
10. **Deleting aliases from `app.py`.** `names_add` deletes `Alias` rows itself
    ([app.py:2834-2837](../../music_organizer/app.py#L2834-L2837)) instead of going through an `aliases` function.
11. **The restart page response** is built twice: `_restart_into` and `app_restart`
    ([app.py:2542](../../music_organizer/app.py#L2542), [:2729](../../music_organizer/app.py#L2729)).
12. **The untracked video entry dict** is built in `untracked.compare` (`_KEPT`) and again by hand in `_now_in`.

---

## 4. Convoluted logic

### 4.1 `check_track` (≈260 lines) [services/matching.py:373-631](../../music_organizer/services/matching.py#L373-L631)
- Six search stages: own entry, fingerprint, name queries, swapped, artist recordings, free text, description.
- Each stage repeats the same skeleton:
  `if searching and not (result and result.status == "matched") and …: attempts += 1; try … except: failures += 1;
  r = chosen(entry_fits(…best_match(…))); if matched: result, via_text, how = …; break; keep_doubt(r)`.
- About ten pieces of state are shared across the stages: `result`, `doubt`, `via_text`, `how`, `blocked`,
  `searching`, `attempts`, `failures`, and `title_names` / `artist_names` / `queries`, which the fingerprint stage
  rewrites.
- The function also recurses through `_retry`.

Bug 1.1 comes from this shape. A list of stage functions, each returning a `MatchResult` or `None` and sharing one
small context object, would make the order and the "stop at the first match" rule explicit.

### 4.2 `detect()` learns while it detects
`naming.detect` calls `aliases.add` and `aliases.tie_series` ([naming.py:99-109](../../music_organizer/services/naming.py#L99-L109)).
It is called by `start_from_video` (before every database check), `reset_field` (🗑) and `video_detection`. So "put
the names back to what the video says" also writes alternative names and ties series groups to AniList ids, every
time. That is hard to reason about when debugging the Names page. Returning `d.learned` and letting the import do the
learning would keep detection free of side effects.

### 4.3 `aliases.add` [services/aliases.py:164-241](../../music_organizer/services/aliases.py#L164-L241)
- The library name's own row (`own`) is created first, held back, and only stored together with the first other
  name, or at the end if `hinted`.
- On top of that: the title special cases (re-canonicalizing the group to `given`), the `manual` / `guess` /
  `different` checks inside the loop, and `i == 0` meaning "the canonical name".

It works (the Names tests cover it), but the function needs its docstring to be read three times. Splitting
"resolve the group" from "add the names to it" would help.

### 4.4 `_localized_artists` [services/matching.py:118-164](../../music_organizer/services/matching.py#L118-L164)
- `library_name()` alone has five exits.
- Then three passes over the result (`used`, de-duplication by canonical, `library_artist` again), calling
  `aliases.canonical` in an O(n²) loop.
- `library_artist` is called up to twice per name, and each call scans every track's artist.

### 4.5 Smaller tangles
- `library_rows` sort ([app.py:1094-1097](../../music_organizer/app.py#L1094-L1097)) sorts twice to keep empty values last when
  descending. One key, `(value == "", value)` with the value negated for descending, would do.
- `run_check` saves 12 fields to restore them when offline ([app.py:634-645](../../music_organizer/app.py#L634-L645)). It is easy to
  forget a new `db_*` field there. Not checking (not touching the track) when every provider is down would avoid
  the save and restore.
- `untracked_count()` runs `untracked.listed()` on **every page render** (the navigation bar). That loads all untracked
  rows, all YouTube sources, files, playlists and members. `library_state` (polled) builds a full `track_view` for
  up to 3000 songs, each with several queries. Not a logic bug, but the polling cost grows with the library.

---

## 5. Tests

### 5.1 Tests that pin dead or old behaviour
- **`needs_review`**: about 15 asserts in test_matching, test_app, test_library. They check a field nothing reads, so
  they pass whatever the UI does. They should assert `user_approved` / `db_status` / the tab counts instead, or go
  with the field.
- **Migration tests for old databases**: `test_migration_sends_old_auto_approvals_back_to_review`
  ([test_matching.py:190](../../tests/test_matching.py#L190)) and the `needs_review` part of
  `test_migration_adds_new_columns_to_old_database` ([test_app.py:44](../../tests/test_app.py#L44)). They test a one-time step
  for databases from before "Review" was removed.
- **`/?status=review`** is used as a normal URL in `test_pages_render_and_inline_edit`
  ([test_app.py:14](../../tests/test_app.py#L14), [:28](../../tests/test_app.py#L28), [:33](../../tests/test_app.py#L33)). The test exercises
  the old-link redirect rather than the real tab.
- **Negative assertions about removed UI**: `'href="/?status=review"' not in …/settings`, `"Find official cover" not
  in`, `"Re-detect cover" not in`, `"Review <svg class=\"i caret\"" not in` ([test_app.py:30](../../tests/test_app.py#L30),
  [:71](../../tests/test_app.py#L71), [:77](../../tests/test_app.py#L77)). These can't fail any more and only make the tests longer.
- **Re-detect names**: `redetect_track` / `parser_owned_fields` are tested ([test_matching.py:322-333](../../tests/test_matching.py#L322-L333))
  for a feature no button reaches (2.2).
- **The `test_jobs.py` docstring** reads "Stopping jobs: </svg> Stop in the jobs panel": an emoji → icon search and
  replace hit a comment.

### 5.2 What isn't covered (and would have caught the bugs above)
- **`check_track` with the anime swap retry** (`_retry`) after the MusicBrainz artist recordings stage ran: bug 1.1.
- **Jobs on a song deleted while queued** (`job_download`, `job_redetect`, `job_rename_all`): bug 1.2.
- **Undo of a title edit**: the Names page, the Database state, locks. `undo_change` is only tested for the simple
  case in test_library: bug 1.3.
- **The fingerprint note** when ranking changes the winner: bug 1.4.
- **No test reads `unavailable_reason`** after a comparison of an upload that already had a reason: bug 1.5.
- **No tests at all** for `musicdb` parsing, `http` limits beyond the job stop test, `youtube_account` (only via
  monkeypatches in test_untracked), `export/playlists`, `tagger` round trips, `covers`.

### 5.3 Test style
- `test_pages_render_and_inline_edit` ([test_app.py:9-41](../../tests/test_app.py#L9-L41)) is one long scenario: it renders
  pages, edits cells, locks, creates a playlist, runs bulk actions and approves. When it fails, the name says little
  about what broke.
- Many UI assertions match exact HTML fragments (`'lightbulb"></use></svg></span>'`, `"</svg> Mark wrong DB Entry"`).
  Every icon or markup change rewrites a batch of tests, as the `</svg>` in the docstring shows. A small helper that
  checks "the button for action X is in the row" (by `ACTIONS` key or a `data-action` attribute) would make them
  sturdier.
- The `sleep`-based waits in test_launcher (1.8 s, 0.5 s) are the slowest and most timing-sensitive tests. The
  `_wait_for(cond)` pattern from test_jobs would make them faster and more reliable.

---

## 6. Suggested order
1. Fix 1.1 (rename the local) and 1.2 (`None` checks). Both are small and each prevents a job from failing.
2. Decide on `needs_review`, Re-detect names, and the whole-track lock: remove them (with their tests) or bring them
   back on purpose.
3. Route undo through `set_field` (1.3) and give the sound comparison its own column (1.5).
4. One action table for row, song page and bulk (3.3).
5. Restructure `check_track` into stages (4.1). The existing matching tests are a good safety net for that.
