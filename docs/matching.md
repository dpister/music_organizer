# Matching: which real song is this video?

Code: `services/matching.py`, `services/naming.py`, `metadata/musicdb.py`, `metadata/fingerprint.py`,
`metadata/romaji.py`. Anime lookups: [anime.md](anime.md). Resulting field format: [naming.md](naming.md). Services and
limits: [apis.md](apis.md). Diagnosed failures of search runs go in [failures/](failures/), one file per run.

Library artists (`library_artist`, `existing_spelling`) come from an index of spellings by `core_tokens`, built once
per session and again when another song's artist changes (`matching._artist_index`; why: [replay.md](replay.md)).

## Trust
A song's names are **trusted** only when:
- a database entry agrees on title, artist, version **and** length, **and** [fits the video](#fits-the-video); or
- the audio fingerprint identifies the recording; or
- you approve (*Use found DB Entry*, *Approve Data*) or lock it. Field by field: [states.md](states.md#data).

*Add own DB Entry* is not trusted blindly ([actions.md](actions.md#add-own-db-entry)). Deliberately strict: fewer
wrong green songs, more to approve.

## Order of a search
`app.run_check` → `job_check_db` → `check_track`. DB-approved songs are not searched.
0. **Read the video** (`videos.read_never_read`), only if YouTube never said anything about it (a link from a file's tags,
   imported while YouTube didn't respond: [sync.md](sync.md#importing-files)). No answer: searched with the file's tags,
   [Incomplete](states.md#incomplete).
1. **Start from the video** (`naming.start_from_video`): automatic fields back to parser + anime theme lookup. Names an
   earlier match wrote are never their own evidence; a video naming no artist gives an empty artist. Databases
   unreachable: nothing changes ([what counts](states.md#database)); a match with AnisongDB unreachable: the earlier
   anime stays.
2. **Fingerprint** (downloaded songs): AcoustID → MusicBrainz recordings.
3. **Name search:** title + first artist and their alternative names, Deezer → iTunes → MusicBrainz; Japanese-script
   names also iTunes Japan and MusicBrainz (`musicdb.PROVIDERS` / `NATIVE_PROVIDERS`).
4. **Swapped:** title and artist swapped on Deezer ("Snow Halation - µ's"); then the artist's own MusicBrainz recordings,
   for a title only written in Japanese there ("Chiki Chiki Bang Bang" → "チキチキバンバン").
5. **Free text:** readings of the raw video title; an entry counts only if its title **and** an artist appear in the video
   title or channel, and the length fits.
6. **Description** (`use_descriptions`): "Song: / Artist:" lines and '"X" by Y' in its first lines.
7. **Anime theme fallback:** the name came from an anime theme database and no music database has it: found, length unverified.

Steps 3–6 accept only an entry that fits the video; otherwise it is a doubt and the search goes on.

**Outcome:**
- Match: entry's names replace automatic fields and correct hints; then voices and the channel artist are credited,
  names romanized, anime info filled in, the database cover used.
- Doubt whose names fit the video (only length or version unsure, e.g. a TV-size entry for a full video): best guess,
  names filled in like a match (not the cover), Data orange.
- Doubt the video contradicts (another artist or title: a cover?): video's names.
- No match: video's names, anime info still filled in. If the anime database has title and artist swapped, those are
  used and the music databases searched once more ("Chitty Chitty Bang Bang - QUEENDOM" → "Chiki Chiki Banban").
- *Mark wrong DB Entry* sets "Search DB" and puts the names back to the video (`app.reject_entry`).

## Fits the video
`matching.entry_fits` / `data_conflicts`. An entry found by name must not contradict the video:
- **Title:** if the video names a song, one spelling of the entry's title fits it (same reading in any script, or in the video title).
- **Artist:** if the video names artists, one entry artist is among them, in the video title, or is the channel
  (compared by reading: "Hiiragi Magnetite" = 柊マグネタイト).
- **No artist named:** if the video names neither an artist nor a fitting anime, an entry found by title alone doesn't
  count ("Bad Apple!!": hundreds of covers). The channel counts when the entry credits it.
- Voice synths named in the video never conflict. Hints and locks count as the video. Found via the description: the
  description counts as the video.

## Name comparison (`best_match`)
- Title ≥ 85 % (token set), artist ≥ 75 %; alternative names count.
- **No artist known:** title ≥ 95 % and length within 3 s; titles under 6 letters never match this way.
- **Version lengths:** nightcore / sped up 68–93 % of the original; slowed 107–150 %; extended ≥ 97 %; edit 40–160 %;
  else ±7 s (or ±5 %). Remix, cover, live, instrumental (incl. acoustic) and extended need an entry of the same
  version; the others (edits too) match the original's entry.
- **TV size** isn't a version: the length check picks the database's TV entry.
- A wrong length makes a doubt; among several doubts, one whose names fit the video wins.

## Audio fingerprint
- AcoustID confidence ≥ 85 %. Recordings of one fingerprint are ranked by:
  1. same version (for an edit the original counts too);
  2. the video names its title (a Japanese title the video writes in Latin ranks the same: "恋愛サーキュレーション",
     453 submissions, beats Myun's cover "Renai Circulation", 1; "X - Y" is also read reversed);
  3. the video names one of its artists;
  4. it credits more of the artists the video names (Lagtrain: Inabakumori + Kaai Yuki beats Inabakumori);
  5. confidence; 6. popularity (submissions).
- "The video" = parsed title (without the `noise_words`), channel, hints and locks.
- **Matched** if the video names the title (any script), names no song ("Highschool DxD Opening 1"), or the entry title
  is Japanese, the video writes it in Latin and the artist agrees or none is named ("僕の戦争" / "My War").
  **Doubt** if the video names another title, another artist (voice synths excepted), or the version differs.
- A recording the fingerprint disputes can't be confirmed afterwards by a name search.
- The note names the confidence of the recording used, not the best one of the fingerprint.

## Voice synths
Voices (`metadata/voices.py`: Vocaloid, UTAU, Synthesizer V, CeVIO, VOICEROID, VOICEVOX) named in the video are taken
as correct: credited, never the producer, never conflicting. A credit with only voices gets a producer
(`matching.voice_producers`):
1. **VocaDB** (`metadata/vocadb.py`, at the check, match or not): original/remaster with the same title, sung by one of
   the voices, length within 30 s ("World is Mine" → ryo; "GAME OVER" by GUMI → KonranP).
2. Else the channel, only if the video names it (title or description) and doesn't say it is a re-upload ("From nico
   nico!", "English subs", "re-upload", "I don't own", "credits to"). Also the rule at import (`naming.detect`), where
   VocaDB isn't asked.
3. Else the voice alone.

## Channel as artist
Counts only when confirmed: a YouTube Music "X - Topic" channel, or an artist Deezer knows (exact name, ≥ 1000 fans).
Labels and distributors (UNIVERSAL MUSIC JAPAN, Crunchyroll, Aniplex, "… Series" channels) never count. Added to the
credit (not for covers) unless it is an entry artist under another name: MusicBrainz aliases of the entry's artists
(by artist id) are compared first ("VK Blanka" = ビッケブランカ "Vicke Blanka": one artist, "VK Blanka" learned as his
name). Deezer / iTunes entries have no MusicBrainz ids and aren't compared.

## Romaji sources
For confirmed songs, never for hinted or locked fields, in this order:
1. Names you chose (Names page).
2. **Western store title** (iTunes US / Deezer) of the same recording: same artist and version, length within 2 s, and
   a title that reads like the Japanese one (loanwords: consonants compared, "ラグトレイン" = "Lagtrain", "サイサキ" ≠
   "Kissaki") or that the video writes next to it. Never a translation ("行方知れず" is not "missing").
3. AnisongDB (anime songs).
4. Latin text in the video title that reads like the Japanese name ("オトノケ(Otonoke)").
5. Known alternative names; for artists MusicBrainz aliases. "美波 (Minami)" → "Minami". A *legal name* alias only
   counts when it reads like the artist's name (澤野弘之 → Hiroyuki Sawano, never deadman 死人 → Noah Ryan Murphy).

A pykakasi reading (`metadata/romaji.py`) is only used to compare, never written.
