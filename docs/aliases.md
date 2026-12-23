# Alternative names (Names page)

A group = the names of one artist, series or song title with one library name (`canonical`). Code:
`services/aliases.py`, `templates/names.html`. Series groups and seasons: [anime.md](anime.md#series-alias-groups).

## Rules for code
- Learn names only through `aliases.add` / `aliases.join`: they keep one group per name, refuse multi-artist credits,
  junk and mixed artist names (`_bad_artist_name`) and respect what you took apart (`AliasPair`). `guess=True` for names the app concluded.
- Song titles belong to their song: kind `aliases.title_kind(track)` (`title:<id>`), never plain `"title"`. Artists and
  series are shared.
- The first canonical name wins, so manual choices stick; database names only follow canonical names you set by hand.
- A new series group is named as the series is shown (`anime.series_display`: 'OVERLORD III ED/' → 'Overlord'); the
  spelling it came in stays a name. Yours stay as you wrote them.
- `add` = find the group (`_group_for`) + add the names to it (`_add_to_group`).

## One group per name
- A name is in one group of its kind. Database names under a library name that is a name of another group join that
  group ("Black Butler" is a name of "Kuroshitsuji").
- **Long vowels:** series and titles that differ only in long vowels are one name ("Nichijō" = "Nichijou" = "Nichijo").
  Nothing else is folded (no kana/kanji readings, no l = r). For artists only a hint ("Yuki" ≠ "Yuuki").
- **One artist per name:** a credit of several artists ("SawanoHiroyuki[nZk]:Tielle & Gemie", "X featuring Y",
  "A (CV: B) / C (CV: D)") is never stored as or under a name. "&" alone is part of names.
- **A library name alone** is stored only where it does something: artists and series (the spelling new songs get,
  "REOL" → "Reol"). A title alone is not stored. Capitalization, spacing and punctuation variants are one name.
- **Guesses** (dashed): names the app concluded (read alike, same words, two sides of a confirmed match). Names a
  database lists together are not guesses.

## Song titles
- A title group's library name is the title its song shows. When the title changes to another name of the group, that
  becomes the library name ("SAISAKI"), unless you chose one. A title changes in steps (video → database → romaji):
  each new title joins the group of the previous one ("【Ado】うっせぇわ", "うっせぇわ", "Usseewa").
- Changes to a title group touch only its song; its names are searched only for it and go with it when it is deleted
  (merged songs: the merged song's titles become names of the kept one).
- Title names of older versions (shared by every song of one name) are given to their songs once ([migrations.md](migrations.md)): one group
  per song, named after its title; of a group two songs share, each gets the names it was called or uploaded as, both get
  the rest ("アゲイン" goes to the "Again" once called that). Groups you kept apart stay apart.
- Adding a name: top of the Song titles tab (type, pick the song from the best matches) or "Add name…" on its row.

## Artists
- **Same person, other spelling:** a database name whose words are those of a library artist, in any order, joined or
  with a project tag, becomes the library name ("SawanoHiroyuki[nZk]" → "Hiroyuki Sawano"); stored as a guess so new
  videos get it at import. Runs when a song with that artist is checked, and once more after every database fill.
- A mixed name ("deadman 死人") is never put under a different name (legal names only if the artist goes by them);
  `add` and `join` refuse it.

## What you can do
| Action | Effect |
|---|---|
| Star a name | It becomes the group's library name (your choice); songs using any name of the group switch (not locked fields). |
| Change spelling… | Another capitalization/punctuation replaces the spelling; a different name is added and becomes the library name. If it belongs to another group, asks "Merge the two?". Series stay capitalized. |
| "… is also called …" (top form) | Adds a name without choosing it. Another group's library name merges the groups (after asking); any other name moves alone. |
| Merge into… | Joins a group into another (typed by any name); its songs switch, except locked fields. Artists and series only. |
| Take out (corner-up icon) | The name becomes its own library name (still searched with). Songs using the group's library name that have the taken-out name in their video title or history are searched again from the video. |
| x on a name / on a library name | Forgets the name / the whole group (may be learned again; no song changes). To drop only the library name, star another first. |

- Taken out or forgotten names are remembered (`AliasPair`) and never added to that group automatically again
  (database, same-person rule) until you add or merge them by hand.
- **My corrections** tab: *Names kept apart* (merge after all, or undo) and *Forbidden names* (put back, or undo). Undo
  forgets the decision only. Names the rules refuse are not recorded.
- **Possibly the same:** suggested when a database listed a name of one under the other, two names differ only in long
  vowels, or (artists) two names are the same words reordered ("Hatsune Miku" / "Miku Hatsune"). "Not the same" ends it.
- The page lists groups alphabetically (case ignored); a library name without other names says so.
