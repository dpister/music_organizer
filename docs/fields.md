# Fields: who decides, what is filled in automatically

Name fields: title, artist, series, Info (`theme`), category, variant. Plus year and cover.
What they should look like: [naming.md](naming.md). How a search finds them: [matching.md](matching.md).

## Automatic, hint, lock
| State | Set by | Behaviour |
|---|---|---|
| Automatic | the app | Rebuilt from the video at the start of every database check (`naming.start_from_video`). |
| Hint (lightbulb, `hinted_fields`) | you (Enter in an edit box) | Searched with; a match may correct it, and the corrected value stays a hint (hint "lisa" → match "LiSA - Gurenge": "LiSA" hint, "Gurenge" automatic). |
| Locked (`locked_fields`) | you | Taken as true; never changed automatically. Only the format clean-up at start rewrites a locked artist's spelling (comma list), through `set_field(force=True)`; it stays locked. |

- Every edit goes through `services/edits.set_field`, inside the action it belongs to (History, Undo on the song page: [history.md](history.md)).
- Same buttons wherever a field is edited (table cell, bulk edit, song page): hint, lock, reset (trash: `naming.reset_field`,
  forgets hint/lock and puts back what an import of the video gives today), cancel. Bulk edit has the reset per field.
- Hints and locks count as "what the video says" when the Data is judged and when an entry must
  [fit the video](matching.md#fits-the-video).
- Editing title, artist, series or variant: Database → Search DB (`db_dirty`; the entry stays until the next search) and
  the song joins *Search DB for changed songs* (`db_edited`). Hints/locks on title, artist, series, Info or variant count.
- A song without a video starts from its file's tags (`Track.file_tags`, `naming.detect_tags`): [naming.md](naming.md#a-song-without-a-video).
- Category source (`category_source`): detected | guess | playlist | manual. A playlist's default category is applied
  (as you type) only to songs whose category is a guess (`naming.apply_playlist_category`).

## When fields are filled in
Only automatic fields. Every change of a field or the cover also renames and retags the file ([files.md](files.md)).

| When | Fields | From |
|---|---|---|
| Import | title, artist, series, Info, category, variant | Title parser on video title + channel. Anime songs: anime databases add official series, "OP1 / ED2 / Season 2", and title/artist when the video only says "Anime X Opening 1". |
| | category | A real signal (OP/ED, anime database hit), else the playlist's default. |
| | cover | Video thumbnail. New songs are then searched (if database searches are on). |
| Start of every search | name fields | What an import of the video gives today. |
| Search: match | artist | Entry's credit, Latin where known; voices and a confirmed channel artist added ([naming.md](naming.md#artist)). |
| | title | Entry's title, cleaned. A Latin title is never replaced by a Japanese-script one. |
| | year | Entry's year, only if empty. |
| | series, Info | Anime songs only ([anime.md](anime.md)). |
| | cover | Entry's cover. |
| Search: Unsure, names fit the video | artist, title, year, series, Info | As a match ("best guess"), not the cover. |
| Search: Unsure, video contradicts / not found | series, Info | Anime info only. Not found: title/artist only if the anime database has them swapped. |
| Use found DB Entry / Add own DB Entry | as a match | That one entry. |
| Fill in Data automatically | name fields (hints too), year if empty | The song's entry if it has one, else the video. |
| Merge (`duplicates.merge`) | artist, series, Info, year the kept song has none of | The merged song's, as hints (locked if locked there): [duplicates.md](duplicates.md#what-the-kept-song-gets). |
| Playlist default category changed | category | Songs of the playlist whose category is a guess. |
| App start | nothing | [states.md](states.md#app-start). |

## When not
- Locked fields: never (only reset and *Reset Song* change them).
- Hints: not reset at a search start; changed only by a correcting match, reset, *Fill in Data automatically*, *Reset Song*.
- DB approved songs: searches skip them.
- Variant: only from the video or you. Category: only from the video, the playlist default or you. No database changes either.
- Year: never overwritten; removed only with its entry (*Remove* / *Mark wrong DB Entry*, *Reset Song*).
- Series and Info: only for the Anime category; the series only in a spelling AniList confirms.
- A cover you chose (My thumbnail, My Cover, No Cover): only *Automatic Cover* and *Reset Song* replace it.
- Databases unreachable, or lookups off in config (`music_db_lookup`, `anime_lookup`; not on the Settings page): nothing is searched or changed.
- Data approval, DB approval, wrong DB entries: never set automatically, only dropped.
