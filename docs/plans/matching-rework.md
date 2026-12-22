# Matching rework: game music and `check_track` as stages (not built, later)

Written 2026-12-22. Not for now: this waits for the performance work ([performance.md](performance.md)) and for the
import of the whole library. Open points it takes over from the code review: 3.8, 4.1, 4.2, 4.4 (the cleanup).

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

## When
1. After [performance.md](performance.md) parts 1–3 are built (the lock, the library page, API usage).
2. After the whole library is imported and checked once: collect what is not found or wrong, by kind (game, anime,
   other), into `docs/failures/`.
3. Then, in its own session, in this order: stages and the plan (1), `detect()` without writes (2),
   `_localized_artists` (3), the swapped reading once (4): no change in results, the existing matching tests decide.
   Then game music (5), stage by stage, against the collected failures.

## Keep in mind until then
- New matching rules go into `check_track` as they are today: small, and noted here if they make the rework bigger.
- Changes to the performance work that touch matching (the artist index, fewer searches per song, the cache of
  answers) must keep the results the same. The stages build on them.
- When the replay of the performance plan is built, it also works with stages that don't write: nothing there needs
  to be undone.
