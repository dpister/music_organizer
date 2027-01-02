# Anime songs: series, Info, seasons

Only for songs in the Anime category. Code: `services/anime_info.py` (`enrich_anime`), `metadata/anime.py`
(providers, `season_from`), `services/aliases.py` (`tie_series`). Providers: AnisongDB → AnimeThemes → Anime News
Network → Jikan, each retried with AniList's official names when the spelling finds nothing; AniList for official
names, ids and seasons ([apis.md](apis.md)).

## Series (the anime / game)
- Clean: no "TV anime", "OP/", "Opening", "FULL", quotes, or a Japanese duplicate next to a Latin name.
- Every word capitalized ("Owari No Seraph", "Dr. Stone"); mixed-case words ("DxD"), Roman numerals and words starting
  with a number ("1st") stay.
- The **first season's** name; the season goes into Info. Movies and OVAs keep their own name, no season.
- **One name per anime:** only AniList's names are written; its id is stored with the song, and every song of one id
  gets the same name. Which name: your choice on the Names page, else setting *Anime names* (`anime_name_language`):
  "Same language as the video title" (default: the name the library's videos of that anime use, English when tied),
  English, Romaji ("Original, in Latin letters") or Native ("Original script").
- AniList doesn't answer: the series stays, the song is [Incomplete](states.md#incomplete). AniList knows no anime of that name: it wasn't one (an album in the video
  title) and is removed, unless hinted or locked.

## Info (field `theme`)
- `OP1`, `ED2`, `OST`, or blank; a later season in front: `Season 2 OP1`, `Season 3 OST`.
- **Blank unless certain:** an insert-song listing only says it was played in some episode: the anime is added, Info
  stays blank (no "Insert Song" label).
- Seasons come from AniList's prequel chain; "Part 2", "2nd cour" and specials continue a season; spin-offs (Boruto)
  aren't a season of their parent.
- **One decision** (`anime.season_from`), most certain first: the anime entry the song is listed under (AnisongDB);
  a number in the video ("Season 2", "III") or the season the song already has; the season the video's series name
  stands for ("Noragami Aragoto" → 2, learned from AniList); AniList asked with a name (its "1" for the whole anime never
  replaces a season known otherwise).
- The season lives only in Info (edit, hint, lock it there).

## Lookup (`enrich_anime`)
1. **AnisongDB "which anime has this song?"** (`find_song`): by title, then by artist (Latin names only). Counts if two
   of title, artist, the series we have (+ OP/ED kind) agree. Nothing: title and artist swapped.
   - **Loose rule** (only when no Latin title is known): artist agrees, title ≥ 60 % alike and ≥ 20 points closer
     than any other song of that artist ("Saisaki" never matches Reol's "Kissaki"). A small っ at a word end isn't "tsu".
   - Searched with: Latin titles without accents ("Yōko" → "Yoko"), the title without "(… remix)", the entry's own
     title, the reading of a Japanese title (particle "no" apart: "恋のうた" → "koi no uta"), the longest word
     ("Fukashigi" finds "Fukashigi no Karte"). Readings are only searched with. "(feat. X)" is ignored in comparing.
   - Japanese title vs the database's romaji: compared by reading, ≥ 85 % instead of 88 %.
   - **Character songs:** listed under the voice actors; the "(CV: …)" names of the matched entry are searched too.
     Of several versions in one anime (six solo endings and the group one) the one crediting more of them wins.
   - **Unique title:** ≥ 8 letters and only one anime has it (or ≥ 88 % alike: "Carte" / "Karte") names that anime,
     unless the video names another ("Blumenkranz" → Kill la Kill, also its remix).
   - The Info field (also a hint) prefers the theme it names.
2. **Nothing found:** a soundtrack album ("… Original Soundtrack") or our series is resolved through AniList, asked with
   the series as the video writes it ("Noragami Aragoto") when that is a name of the song's series or of no other known
   anime; if that gives another anime than the song's (its id, or that of the library's other songs of the series), the
   library name is asked instead. A short ambiguous name ("Kiseijuu") is resolved through a library song with an id.
3. Season: `season_from` (above). The anime and season names AniList gives are learned (`aliases.tie_series`).
4. Insert songs: anime added, Info blank.

## Series alias groups
- A series group stands for one anime: the AniList id (first season) is stored with its names. Groups of one anime are
  joined when AniList names a song's anime (also the group of the name the song gets) and at app start, unless you said they differ. A group of a name AniList
  gives a season of the anime joins too, when it is no other anime's.
- A later season's own name remembers its season ("Noragami Aragoto" → 2, "Attack on Titan Final Season" → 4): a video
  writing only that name gets the season in Info.
- A name taken out of the group forgets its anime and season. General alias rules: [aliases.md](aliases.md).
