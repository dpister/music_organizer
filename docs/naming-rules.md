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
- `&` is not split, because it's part of band names (MYTH & ROID). If a database lists the members separately,
  "Tielle & Gemie" plus "Tielle" and "Gemie" collapse into "Tielle, Gemie".
- **Voice synths are always credited:** after the people (producer, singers), in their Latin name, without
  version: "Inabakumori, Kaai Yuki", "Hiiragi Magnetite, Kasane Teto" (重音テトSV → Kasane Teto). Vocaloid, UTAU,
  Synthesizer V, CeVIO, VOICEROID and VOICEVOX voices (`metadata/voices.py`).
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
  ("SawanoHiroyuki[nZk]" → "Hiroyuki Sawano"). The Names page ★ can choose the other way round.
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

## Category
- Strong signals win: an OP/ED marker in the video title, "(Anime Version)", an anime database hit, or AniList
  knowing "X OST".
- Otherwise the playlist's default category replaces the parser's guess.

## Alternative names
- The Names page maps spellings (romaji, English, Japanese, old names) to the library's canonical name.
- ★ on a name makes it the library name of its group: every song using a name of the group switches to it
  (except locked fields), and it counts as your choice. Every group has a field to add another name.
- The first canonical name wins, so manual choices stick.
- Database names only follow canonical names that you set by hand.
