# Naming rules

How a song's fields should look once it's in the library: title, artist, series, Info, category, variant.
How the app *finds* those names is in [matching-rules.md](matching-rules.md).

## Who may change a field
- Every change goes through `services/edits.set_field` and is logged (undo on the song's page).
- The same buttons everywhere a field is edited (table cell, bulk editing, song page):
  - **💡 hint** (Enter): searched with; a database match may correct it, and the corrected value stays a hint.
  - **🔒 lock:** taken as absolutely true, never changed automatically.
  - **🗑 reset:** forgets the hint/lock and puts back what an import of the video gives today.
  - **✕** cancels the edit.
- Everything else is automatic and is rebuilt from the video at every database check
  ([matching-rules.md](matching-rules.md#who-decides-a-field)).
- *Reset names to the video* (bulk) does 🗑 on every name field of the selected songs (locks stay).

## A song without a video
A song imported from a file that names no video starts from the file's tags (`Track.file_tags`,
`naming.detect_tags`): the title tag (else the file name) is read like a video title; the artist tag counts when the
title names no artist, the album tag is the series when the title names none. See [sync.md](sync.md).

## Title
- The song's own name, without junk: no "Official Video", "Lyrics", "FULL", "TV size", "[ENG/ROM LYRICS + COLOR
  CODED]", track numbers, producer credits ("(Produced by HYDE)"), version notes ("-TV version-") or uploader
  tags in curly braces ("{kjworldlyrics}").
- Featured artists written in the title ("(feat. X)") move to the artist list.
- Variants that aren't part of the name (nightcore, slowed, sped up, extended, instrumental) are removed from
  the title and added back in the file name as a uniform suffix: "Lemon (Slowed + Reverb)".
  Remix, cover, live and edit keep their own wording, because it names the remixer, the coverer or the kind of
  edit: "Shelter (Zedd Remix)", "Libera me from hell (No Opera Edit)". When the title doesn't say it, the file
  name gets "(Remix)", "(Edit)"…
- **Edit:** a fan's edit of a song (parts cut out or repeated). Detected by the word "edit" in the video title,
  or set by you; the kind of edit is whatever the title says before "Edit". When a database entry (the original)
  fills in the title, "(No Opera Edit)" is carried over from the title the song had. Edits that record labels
  release ("Radio Edit", "Single Edit", "Album Edit") and the anime's cut ("Anime Edit") are not this variant.
- Acoustic versions are filed under Instrumental. "8D" is not a variant.
- **Western store title:** a Japanese-script title is replaced by the title a Western store (iTunes US, Deezer)
  uses for the same recording, exactly as the store writes it, capitalization and English subtitle included:
  "Lagtrain", "Kura Kura", "SAISAKI", "Kanashimi ga Tomaranai I CAN'T STOP THE LONELINESS". Other romaji sources
  follow ([matching-rules.md](matching-rules.md#romaji-sources)). A machine reading or machine translation is
  never shown.
- A video title that writes the Latin reading next to the Japanese one ("オトノケ(Otonoke)") gives the Latin one.

## Artist
- Always a comma list, `A, B, C`. Never "feat.", "ft.", "featuring", "starring", " x ", "vs" (`metadata/artists.py`).
- Hashtags are not part of a name ("Shiki(TMNS) #TeamImouto" → "Shiki(TMNS)"). "×" splits even without spaces
  ("酸欠少女さユり×MY FIRST STORY").
- `&` is not split, because it's part of band names (MYTH & ROID). Only the "&" / "and" before the last name of
  a comma list is dropped ("A, B, & C" → "A, B, C"). If a database lists the members separately,
  "Tielle & Gemie" plus "Tielle" and "Gemie" collapse into "Tielle, Gemie".
- **Voice synths are always credited:** after the people (producer, singers), in their Latin name, without
  version: "Inabakumori, Kaai Yuki", "Hiiragi Magnetite, Kasane Teto" (重音テトSV → Kasane Teto). Vocaloid, UTAU,
  Synthesizer V, CeVIO, VOICEROID and VOICEVOX voices (`metadata/voices.py`). A song credited only to voices gets
  its producer from VocaDB, else from a channel the video names as its own (never from a re-upload), see
  [matching-rules.md](matching-rules.md#voice-synths).
- **Character songs:** the characters are credited, not their voice actors. A credit "character (CV: voice
  actor)" says exactly who is who, in both forms databases use: "桜島麻衣(CV:瀬戸麻沙美), 古賀朋絵(CV:東山奈央)" and
  "桜島麻衣、古賀朋絵(CV:瀬戸麻沙美、東山奈央)". The names inside the CV brackets are dropped; everyone outside them
  stays (the characters, a band credited next to them). Without a CV marker nothing is dropped.
- **Artists the video names are kept:** artists written in the video title ("Camellia feat. Nanahira") stay
  next to the database credit, matched across scripts so they aren't doubled (ななひら = Nanahira). After a match
  by free text or fingerprint, they are kept only if the database agrees with at least one of them (otherwise the
  title was parsed wrong).
- **The channel as an artist:** only when it is confirmed to be an artist (a YouTube Music "X - Topic" channel,
  or an artist Deezer knows), see [matching-rules.md](matching-rules.md#channel-as-artist).
- **Remixes:** on a database match, the database's credit (the remixer isn't added back from the title).
  Without a match, the remixer from the title is added.
- Deezer lists only the main artist, so featured artists we already had are kept on a Deezer match.
- **Japanese-script names** are replaced by their Latin name when a source knows it. "美波 (Minami)": a Japanese
  name with its Latin spelling in brackets becomes the Latin one.
- **Mixed names stay mixed:** "deadman 死人" stays as it is, unless a pure-Latin name of the same artist is
  known ("deadman"), which is preferred. A different name never replaces it, not even through a learned
  alternative name: no legal names unless the artist goes by them (澤野弘之 → Hiroyuki Sawano is fine, deadman 死人
  → Noah Ryan Murphy is not). Such learned names are removed at startup.
- If the library already writes a database-confirmed artist one way (`Ado`), new songs use that spelling.
- **The same person under another spelling:** a database name whose words are those of an artist already in the
  library, in any order, written together or with a project tag, becomes the library's name
  ("SawanoHiroyuki[nZk]" → "Hiroyuki Sawano"). What the rule finds is stored as an alternative name (a guess),
  so the Names page shows it and a new video gets the library's name at import. The Names page ★ can choose the
  other way round; ⤴ there takes a name out for good ("SawanoHiroyuki[nZk]" as its own artist).
- A parsed "artist" named like the song itself is dropped ("Blumenkranz feat. Paperblossom - EDM" → not
  "Blumenkranz" as an artist).

## Series (the anime / game)
- Clean: no "TV anime", "OP/", "Opening", "FULL", quotes, or Japanese duplicates next to a Latin name.
- **Every word capitalized** ("Owari No Seraph", "Dr. Stone"). Words that already mix case stay ("DxD"), as do
  Roman numerals and words that start with a number ("Initial D 1st Stage").
- The **first season's** name from AniList. The season is never part of the series name; it goes into Info.
- **One name per anime:** every song with the same AniList id has the same name. Which one (setting
  *Anime names*, default "Most common"):
  1. your choice on the Names page (★);
  2. the name the library's song videos of that anime use ("POP TEAM EPIC" → Pop Team Epic, "Tonikaku Kawaii"
     → Tonikaku Kawaii);
  3. when that's a tie, the English name.
- Only AniList's names are written. If AniList doesn't answer, the series stays as it is; if AniList knows no
  anime of that name at all, it was no anime (an album name in the video title) and is removed.
- Movies and OVAs keep their own name, with no season.

## Info (field `theme`)
- `OP1`, `ED2`, `OST`, or blank.
- **Blank when the song can't be placed with certainty.** An insert-song listing only says the song was played
  in some episode: the anime is added, the Info stays blank. (No "Insert Song" label.)
- A season after the first is written in front: `Season 2 OP1`, `Season 4 OP1`, `Season 3 OST`.
- The season number comes from AniList's prequel chain. "Part 2", "2nd cour" and specials continue a season;
  spin-offs (Boruto) don't count as a season of their parent.
- **One decision** (`anime.season_from`), from the most certain to the least:
  1. the anime entry the song is listed under (AnisongDB: the song's own anime);
  2. a number in the video ("Season 2", "III"), or the season the song already has;
  3. the season the series name in the video stands for ("Noragami Aragoto" → 2, learned from AniList, see
     [alternative names](#alternative-names));
  4. AniList asked with a name. AniList asked about the whole anime says "1": that never replaces a season
     known otherwise.
- The season is only stored in Info: it is what you edit, hint and lock. There is no second season field.

## Category
- Strong signals win: an OP/ED marker in the video title, "(Anime Version)", an anime database hit, or AniList
  knowing "X OST".
- Otherwise the playlist's default category replaces the parser's guess.

## Alternative names
- The Names page maps spellings (romaji, English, Japanese, old names) to the library's canonical name.
  It lists groups alphabetically, whatever the case. A library name without other names (kept as the spelling
  new songs get, or left after ✕ / ⤴) says so in a note.
- **Song titles belong to their song.** Artists and series are shared by every song that uses them; the names of
  a title are only that song's (two songs called "Again" have a group each, listed with their artist). ★,
  Change spelling, ✕ and ⤴ on a title change only that song, its names are searched only for it, and they go
  with it when it is deleted (merged songs: the merged song's titles become names of the kept one). A title is
  given more names at the top of the Song titles tab (type, pick the song from the best matches, add the name;
  also for a song that has no other names yet) or on its row ("Add name…"). "Merge into…" is for artists and series.
- ★ on a name makes it the library name of its group: every song using a name of the group switches to it
  (except locked fields), and it counts as your choice.
- **Change spelling…** on a group writes its library name another way (your choice; songs switch to it).
  Another capitalization, spacing or punctuation replaces the spelling: a name is stored once, whatever its
  case ("REOL" and "Reol" are one name). A different name is added and becomes the library name; one that
  belongs to another group brings that group along, after the page asked ("Merge the two?"). Series names are still written with every word capitalized.
  A name is added without choosing it with the form at the top of the page ("… is also called …"). A name
  that belongs to another group is asked about first: another group's library name merges the two groups, any
  other name moves alone.
- The first canonical name wins, so manual choices stick.
- Database names only follow canonical names that you set by hand.

### One group per name
- A name belongs to one group. When a database gives names under a library name that is already a name of
  another group, they join that group ("Black Butler" is a name of "Kuroshitsuji": no second group).
- **Long vowels:** for series and song titles, Latin spellings that differ only in their long vowels are one
  name ("Nichijō" = "Nichijou" = "Nichijo"). Nothing else is folded: no readings of kana or kanji, no l = r.
  For artists this is only a hint ("Yuki" and "Yuuki" are different names).
- **One artist per name:** a credit of several artists ("SawanoHiroyuki[nZk]:Tielle & Gemie", "X featuring Y",
  "A (CV: B) / C (CV: D)") is never stored as a name, nor are names stored under one. "&" alone is part of names.
- **A library name alone** (no other name) is only stored where it does something: for artists and series it
  is the spelling new songs get ("REOL" → "Reol"). A song title alone is not stored.
- **Song titles:** the library name of a title group is the title its song shows. When a song's title changes
  to another name of the group, that name becomes the library name ("'サイサキ / Saisaki' Music Video" →
  "SAISAKI"), unless you chose one yourself. A song's title changes in steps (video title → database title →
  romaji): each new title joins the group of the title the song had before, so one song has one group
  ("【Ado】うっせぇわ", "うっせぇわ" and "Usseewa"). Title names learned by older versions (shared by every song
  of that name) are given to their songs at app start: a song gets the groups its title or a former title is in,
  as one group named after its title (groups you kept apart stay apart). Of a group two songs share, each gets the
  names it was called or uploaded as, and both get the names neither was ("アゲイン" goes to the "Again" that was
  once called that, not to YUI's "again"). (Artists and series work the other way round: songs get the
  library name.)
- **Guesses** (dashed on the Names page): names the app concluded itself, because they read alike, have the same
  words, or are the two sides of a confirmed match. Names a database lists together are not guesses.

### Series and seasons
- A series group stands for one anime: its AniList id (of the first season) is stored with its names. Groups of
  one anime are joined (one group per anime), unless you said they are not the same: when AniList names the
  anime of a song, and at app start for groups whose songs are filed under one AniList id. A group of its own
  for a name AniList gives a season of the anime ("Noragami Aragoto" learned from a video before AniList was
  asked) joins too, when it is no other anime's.
- The name of a later season's own AniList entry remembers its season ("Noragami Aragoto" → 2, "Attack on Titan
  Final Season" → 4). A video that writes only that name gets the season in Info.
- A name you take out of the group (⤴) forgets its anime and season.

### Merge, split, hints (Names page)
- **Merge into…** (next to "Add a name…") joins a group into another (typed by any of its names). The merged group's songs switch to
  the other library name, except locked fields. It counts as your choice.
- **⤴** takes a name out of its group: it becomes its own library name (still used for searching). The songs
  that use the group's library name and have the taken-out name in their video title or history are searched
  again; their names start from the video.
- **✕** on a name forgets it. **✕** next to a library name forgets the whole group (it may be learned again);
  no song changes. To drop only the library name, ★ another name of the group first, then ✕ the old one.
- What you take out with ⤴ or ✕ is remembered and never added to that group automatically again, by a
  database or by the same-person rule. Adding the name by hand, or merging, ends that.
- **My corrections** (a tab of the Names page) lists only what you decided: *Names kept apart* (⤴, "Not the same";
  merge them after all, or undo) and *Forbidden names* (✕ on a name; put it back, or undo). Undo forgets the
  decision: the names stay as they are, but may be suggested, joined or learned again. Names the rules refuse
  (credits of several artists, mixed names under another name) are not recorded anywhere.
- **Possibly the same:** two groups are suggested for merging when a database listed a name of the one under
  the other, when two of their names differ only in their long vowels, or (artists) when two of their names
  are the same words in another order ("Hatsune Miku" / "Miku Hatsune"; the same-person rule itself only runs
  when a song with that artist is checked). "Not the same" keeps them apart and
  ends the suggestion.
