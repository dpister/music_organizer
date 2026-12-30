# Naming rules

What a song's fields should look like. Who may change them: [fields.md](fields.md). How they are found:
[matching.md](matching.md). Series and Info: [anime.md](anime.md). Alternative names: [aliases.md](aliases.md).
Code: `metadata/title_parser.py` (rule-based; add real titles to `tests/test_title_parser.py`), `metadata/artists.py`,
`services/naming.py`.

## Title
- The song's own name, without junk: "Official Video", "Lyrics", "FULL", "TV size", "[ENG/ROM LYRICS + COLOR CODED]",
  track numbers, producer credits ("(Produced by HYDE)"), version notes ("-TV version-"), uploader tags in braces
  ("{kjworldlyrics}"), and the noise words from Settings.
- "(feat. X)" moves to the artist list.
- A Japanese-script title is replaced by the **Western store title** of the same recording, exactly as the store writes
  it ("Lagtrain", "SAISAKI", "Kanashimi ga Tomaranai I CAN'T STOP THE LONELINESS"), else other
  [romaji sources](matching.md#romaji-sources). Never a machine reading or translation.
- "オトノケ(Otonoke)" (Latin reading next to the Japanese) gives the Latin one.
- A Japanese title followed by "Artist - Title" in Latin ("【手描き】ワールドイズマイン【PV】~ Hatsune Miku - World is Mine") is read as that.

## Version
- Nightcore, slowed, sped up, extended, instrumental (incl. acoustic) are removed from the title and added back in the
  file name as a uniform suffix: "Lemon (Slowed + Reverb)". "8D" is not a version.
- Remix, cover, live and edit keep their own wording ("Shelter (Zedd Remix)", "Libera me from hell (No Opera Edit)");
  without it the file name gets "(Remix)", "(Edit)"…
- **Edit** = a fan's cut of a song: "edit" in the video title, or set by you. A database title keeps "(No Opera Edit)"
  from the title the song had. Label edits ("Radio / Single / Album Edit") and "Anime Edit" are not this version.
- Only the video or you set the version; no database changes it.

## Artist
- A comma list `A, B, C`; never "feat.", "ft.", "featuring", "starring", " x ", "vs". "×" splits even without spaces
  ("酸欠少女さユり×MY FIRST STORY"). Hashtags are dropped ("Shiki(TMNS) #TeamImouto").
- `&` isn't split (MYTH & ROID); only the "&"/"and" before the last name of a list is dropped. If a database lists the
  members separately, "Tielle & Gemie" + "Tielle" + "Gemie" → "Tielle, Gemie".
- **Voice synths always credited**, after the people, Latin name without version: "Inabakumori, Kaai Yuki",
  "Hiiragi Magnetite, Kasane Teto" (重音テトSV). Producer of a voices-only credit: [matching.md](matching.md#voice-synths).
- **Character songs:** characters credited, not voice actors. In "character (CV: actor)" credits (both forms:
  "A(CV:x), B(CV:y)" and "A、B(CV:x、y)") the names inside CV brackets are dropped; everyone else stays. No CV marker:
  nothing dropped.
- **Artists the video names are kept** next to the database credit, matched across scripts (ななひら = Nanahira). After
  a free-text or fingerprint match only if the database agrees with at least one (else the title was misparsed).
- **Channel:** only when confirmed ([matching.md](matching.md#channel-as-artist)).
- **Remixes:** a match uses the database credit; without one the remixer from the title is added.
- Deezer lists only the main artist: featured artists we had are kept on a Deezer match.
- Japanese-script names → their Latin name when a source knows it ("美波 (Minami)" → Minami). Mixed names stay mixed
  ("deadman 死人") unless a pure-Latin name of the same artist is known.
- A spelling the library already uses for a confirmed artist ("Ado") is used for new songs; another spelling of a
  library artist becomes the library's ([aliases.md](aliases.md#artists)).
- A parsed "artist" named like the song is dropped ("Blumenkranz feat. Paperblossom - EDM").

## Category
Anime, Game, Music (`Config.categories`). Strong signals win: OP/ED marker, "(Anime Version)", an anime database hit,
AniList knowing "X OST" (the hits only in a search). Otherwise the playlist's default category replaces the parser's guess. No database search
changes it.

## A song without a video
Imported from a file that names no video: starts from its tags (`Track.file_tags`, `naming.detect_tags`). The title tag
(else the file name) is read like a video title; the artist tag counts when the title names no artist; the album tag is
the series when the title names none. ([sync.md](sync.md#importing-files))
