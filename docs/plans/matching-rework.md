# Matching rework: game music and `check_track` as stages (not built, later)

Written 2026-12-22. Waits for the import of the whole library. Takes over code review 3.7, 3.8, 4.1, 4.2, 4.4 (the
cleanup; the review of 2026-12-21 is in git history), and part 3 items 4 and 5 of the performance plan (git history, `docs/plans/performance.md`) as sections 6
(fewer searches) and 7 (several songs at once): decide them with the log's calls per song ([jobs.md](../jobs.md)).

## Why later
- **Game music is not covered.** Today "Game" is only a guess: the title parser calls anything with "OST",
  "Soundtrack", "BGM" or "Game Music" a Game song (`title_parser._OST_MARK`), and `detect()` only asks whether such
  a series is an anime instead. No game database is asked. A database check searches game music like any song, by
  title and artist, and soundtrack pieces rarely have an artist in the video title. The rules in
  [matching.md](../matching.md) were tuned on anime themes, Vocaloid and Western songs.
- **The whole library shows what is needed.** After the import, the songs that are not found or found wrongly are the
  test set. Writing the rules before that would be guessing. Each run is written down in `docs/failures/` (one file
  per run), as now.
- **The structure should change once.** `check_track` and `detect()` write to the song as they go. The performance
  plan works around that (replay: a song runs again after each new online answer) instead of rewriting them,
  because they would be rewritten again for game music. This is that rewrite.

## What has to change

### 1. `check_track` as stages that don't write (code review 4.1)
- Today: about 260 lines, six search stages (own entry, fingerprint, names, swapped, the artist's recordings, free
  text, description). They share about ten variables, the fingerprint stage rewrites the search names, and the
  function calls itself again (`_retry`).
- After: a list of stage functions. Each gets one small context (the song's names, the video, the wrong entries, the
  answers so far) and returns a `MatchResult` or nothing. The order and "stop at the first sure match" are in one
  loop.
- The stages don't write. The winner becomes a *plan*: values to set with their origins, the entry, notes, the Data
  state, alternative names to learn, the cover. One function applies the plan through `set_field` / `aliases.add`.
- Game music gets its own stages (below) in that list, instead of more branches in one function.
- After this, a replayed song (performance plan) runs about once: the run only writes at the end.

### 2. `detect()` without writes (code review 4.2)
- Today `detect()` calls `aliases.add` and `aliases.tie_series` while it detects, and then reads `aliases.canonical`,
  which depends on what it just wrote. It runs before every database check (`start_from_video`), at 🗑
  (`reset_field`) and at import.
- After: it returns what it learned (`Detection.learned` already holds it), and reads the canonical names with those
  taken into account. The import and the plan of a check store them.

### 3. `_localized_artists` (code review 4.4)
Five exits in `library_name()`, three passes over the result, `aliases.canonical` in a loop. Its cost is solved (the
artist index of the performance plan); what is left is making it readable: one pass, `library_artist` once per name.

### 4. "Title and artist the other way round" once (code review 3.8)
Four places read a video's "X - Y" either way round: the swapped search in `check_track`, `agrees` in
`_fingerprint_match`, `data_conflicts`, and the title parser. One helper, used by the stages.

### 4b. Title clean-up in one place, its word lists as data (code review 3.7)
- Today several regexes strip parts of a title, each a little differently: `matching.clean_db_title` (version,
  producer, `<AM>`), `matching._base_title` (everything after `(` or ` - `), the remix / edit / version regex in
  `anime_info.enrich_anime`, `title_parser.without_edit_kind`; for series `anime.series_display` /
  `clean_series_name` / `title_case`.
- The hard-coded lists in `title_parser.py` are of two kinds. **Junk** (`BUILTIN_NOISE`: "Official Video", "Lyrics",
  "HD"): removing it is all it does. **Markers** that decide something: the version patterns (version, length check),
  OP / ED / OST (series, Info, category), "TV size" (a shorter length), the edit kinds ("Radio Edit" is the song, "(No
  Opera Edit)" a fan edit).
- Steps: (a) one clean-up module with junk and markers apart, used by the parser and the matching (no change in
  results); (b) the built-in junk as data you see and can switch off (today nothing of it is on the Settings page; `Config.noise_words`, your own words, still works from the file), markers with more spellings of the same meaning
  ("スピードアップ" = sped up), their meaning stays in code with tests; (c) learned junk as suggestions you confirm,
  never added on its own ("Audio" is in real titles): from your title edits (you removed "[Nightcore Reality]") and
  from matched songs (words of video titles their database titles never have, over many songs).
- (b) and (c) change what `detect()` gives: measured like 6, against the import's check.

### 5. Game music (to work out with the failures of the import)
Questions to answer with real songs, not decided:
- **Which database.** Candidates: MusicBrainz (soundtrack releases, release groups of type "Soundtrack"), Deezer
  and iTunes (soundtrack albums: search the album, then its tracks), VGMdb (the best source for game music, but no
  official API: check its terms and what is possible). Each new service needs a `Limit` and a `SERVICES` entry in
  `metadata/http.py`, and a line in [apis.md](../apis.md).
- **What a match is.** A soundtrack piece is a track on an album: match the album by the game's name, then the track
  by title (and track number, length). The artist is the composer, often not in the video.
- **The names.** Series = the game, Info = "OST" (and the disc / track?), artist = the composer(s), the
  game's names in other languages as alternative names. Update [naming.md](../naming.md).
- **Telling a game from an anime and from music.** A strong signal for Game (a game database hit), as an anime
  database hit is for Anime today. A franchise with both (Persona, Fate): what decides?
- **Title parsing.** Track numbers, "- Main Theme", "(Extended)", "1 Hour" versions, `[Game Name] OST - Piece`.
  Real titles go into `tests/test_title_parser.py`.

### 5b. Categorization: song, anime or game
Asked for 2026-12-30.
- Today the category comes only from the video title, the playlist's default or you; no database search changes it
  ([naming.md](../naming.md#category)). The anime databases are asked only for category Anime (`anime_info.enrich_anime`),
  so an anime song whose title doesn't say so ("LiSA - Gurenge") stays Music and nobody notices. Music is the parser's
  default in the background, not a finding.
- After: a search decides it, with "asked, in no anime / game" as an answer of its own, apart from "not asked" and "no
  response".
- **Empty fields** have to be dealt with then: an empty series, Info or year counts as fine today
  ([states.md](../states.md#data)), also where nobody asked. A song from no anime or game could then require
  its album. To decide: an own field, or the series field (already written to the file's album tag); singles and songs
  only on YouTube, which have no album; which album, when a song is on several.

### 6. Fewer searches per song (performance plan, part 3 item 4)
Moved here 2026-12-22: it changes which entries are found, so it belongs with the stages and is measured the same way.
- Today every song asks Deezer, iTunes and MusicBrainz (and the Japanese stores for Japanese names); without a match
  also the swapped search, the artist's recordings, several free-text searches and the description. iTunes (one
  call per 3 s, 2000 a day) sets the pace.
- The idea: stop at the first provider whose match is sure, in the order of `musicdb.PROVIDERS` (Deezer first); iTunes
  only when Deezer isn't sure, or for the Japanese store; the free-text fallback with fewer readings on the slow
  providers. With stages (1) this is the loop's "stop at the first sure match", per provider.
- What decides it: the log lines "Calls for song N …" and the job's calls per song (built in the performance plan),
  from a check of the imported library; and the same songs checked before and after, the differences written down
  in `docs/failures/`. A song found before must still be found, with the same entry.
- **The anime databases are asked twice** for an anime song: before the entry (`naming.detect` → `lookup_theme`: which song
  is "X Opening 1"?) and after it (`enrich_anime` → `find_song`: which anime is this song from?). When the video title
  names the anime and the song, the first look-up is partly redundant: skip it there, or use its answer for the second.
  To check: it also gives the official series name, the song's spelling and its alternative names, and settles the
  anime when AnisongDB is down (`matching._same_song`).
- The kept answers (`metadata/answers.py`) already take away the calls asked again; this is about the first check.

### 6b. Only the open steps of an Incomplete song
Decided 2026-12-28, if possible. Today an [Incomplete](../states.md#incomplete) song is searched again from the start; kept
answers make it cheap (`job_check_db`, `fresh=False`). With stages: only the open steps (`Track.incomplete`), e.g. only
the cover.
Of less use since 2027-01-01: kept answers take away nearly all calls, and only unanswered requests are asked again ([collector.md](../collector.md)).

### 7. Several songs at once (performance plan, part 3 item 5)
Moved here 2026-12-22. A job checks a few songs (3, say) at the same time, each in its own replay unit and thread.
The services' limits stay shared ([apis.md](../apis.md#limits)): it gains the time a song waits for one service
while the others are idle, not more calls.
- Gains less since 2027-01-01: no search waits for a slow database any more ([collector.md](../collector.md)). Measure again first.
- Worth it only if the calls spread over several services. If nearly every song waits for iTunes, the songs still go
  at iTunes' pace. The log's calls per song tell (after 6, which changes them).
- The risk is the results, not the code: songs checked one after another learn from each other. A song's check
  writes alternative names (`aliases.add`) and the artist's spelling the next song of that artist then uses, and
  leaves kept answers. Checked at the same time, the second song doesn't see them yet, and may be named differently
  than in a check one by one. To compare like 6: the same songs one by one and three at once.
- Also to check then: `ctx.progress()` and `jobs.check_stop()` / `jobs.sleep()` from the extra threads (they know
  the job by a thread-local: the threads must get it, or a stop wouldn't reach them); pykakasi (`metadata/romaji.py`)
  used from several threads; the counts and lists of a job added up after each song (already so: `app.for_song`).

## When
1. After the performance work (the lock, the library page, API usage): built 2026-12-22.
2. After the whole library is imported and checked once: collect what is not found or wrong, by kind (game, anime,
   other), into `docs/failures/`.
3. Then, in its own session, in this order: stages and the plan (1), `detect()` without writes (2),
   `_localized_artists` (3), the swapped reading once (4), one title clean-up (4b a): no change in results, the existing matching tests decide.
   Then fewer searches (6) and the word lists as data (4b b, c), measured against the import's check. Then game music (5), stage by stage, against the
   collected failures. Several songs at once (7) last, if the calls per song still spread over several services.

## Keep in mind until then
- New matching rules go into `check_track` as they are today: small, and noted here if they make the rework bigger.
- Changes to the performance work that touch matching (the artist index, fewer searches per song, the cache of
  answers) must keep the results the same. The stages build on them.
- When the replay of the performance plan is built, it also works with stages that don't write: nothing there needs
  to be undone.
