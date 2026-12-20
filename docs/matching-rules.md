# Matching rules

How the app decides which real song a video is, and where names come from. What the resulting fields should
look like is in [naming-rules.md](naming-rules.md).

The code is in `services/matching.py`, `services/naming.py`, `metadata/musicdb.py`, `metadata/anime.py` and
`services/anime_info.py`. The online services and their limits are in [apis.md](apis.md); the states of a song and
what every action changes are in [song-states.md](song-states.md). Diagnosed failures of
check runs are kept in [failures/](failures/), one file per run.

## Who decides a field
Every name field (title, artist, series, Info, category, variant) is in one of three states:
- **Automatic:** written by the app. Thrown away at the start of every database check
  ([Start from the video](#order-of-a-database-check-job_check_db--check_track)).
- **Hint (💡):** you typed it. It is searched with, and a database match may correct it. A corrected hint stays
  a hint: hint "lisa" → match "LiSA - Gurenge" makes "LiSA" a hint, "Gurenge" automatic.
- **Locked (🔒):** taken as absolutely true, never changed automatically.

🗑 forgets the hint/lock and puts back what an import of the video gives today.

## Trust
A song's name is **trusted** only when one of these is true:
- A database entry agrees on title, artist, variant **and** length, **and** it [fits the video](#fits-the-video).
- The audio fingerprint identifies the recording.
- You approve it (**✓ Approve without DB Entry**). This means "no database entry is needed": an entry the song
  still has is removed first (not marked as wrong), and searches skip the song while the approval stands.
- You choose an unsure entry (**✓ Use found DB Entry**): that entry is read again by its id and taken as a match;
  its names count as approved by you.

**➕ Add own DB Entry** (a Deezer track, MusicBrainz recording or Apple Music song link) is not trusted blindly:
the entry goes through the same checks as a found one (name comparison, length and variant, fits the video), and
the audio fingerprint of a downloaded song must not point to another recording. If it passes it is a match; if
not it is Unsure until you use it. It is never discarded, and nothing else is searched.

**✕ Mark wrong DB Entry** means the entry is wrong: it is never matched again, its cover goes, and every name
it gave goes back to what the video says (hints and locks stay). **➖ Remove DB Entry** does the same without the
mark. "↶ Forget wrong DB Entries" empties the list of wrong entries (shown on the song page).

Every action, and what it changes in the other states of a song, is in [song-states.md](song-states.md).

## Order of a database check (`job_check_db` → `check_track`)
1. **Start from the video:** every automatic field is put back to what the video says (as on import:
   parser + anime theme lookup). Hints and locked fields stay. Names written by an earlier match are never their
   own evidence; a video that names no artist gives an empty artist, not the last check's credit. (A song
   approved without DB entry is not searched at all.) If the databases can't be reached, nothing changes; if only the anime song
   search (AnisongDB) can't be reached, the anime found before stays.
2. **Audio fingerprint**, for downloaded songs only (AcoustID → MusicBrainz recordings).
3. **Name search:** title + first artist, plus their alternative names, on Deezer → iTunes → MusicBrainz.
   Japanese-script names also go to iTunes Japan and MusicBrainz.
4. **Swapped:** title and artist swapped, on Deezer ("Friend Shitai - Gakuen Seikatsubu", "Snow Halation - µ's").
   Then the artist's own recordings on MusicBrainz, for a title that reads like ours but is only written in
   Japanese there ("Chiki Chiki Bang Bang" → "チキチキバンバン" by QUEENDOM).
5. **Free text:** several readings of the raw video title. An entry counts only if its title **and** one of its
   artists appear in the video title or channel name, and the length fits.
6. **Description:** "Song: / Artist:" lines and '"X" by Y' in the first lines of the video description.
7. **Anime theme fallback:** if the name came from an anime theme database and no music database has the song,
   it counts as found, with the length unverified.

Steps 3–6 only accept an entry that [fits the video](#fits-the-video); one that doesn't is a doubt, and the
search goes on. This is deliberately strict: fewer wrong green songs, more to approve.

The history keeps one entry per changed field per check (not the reset and the refill separately).

After the check:
- **Match:** the database's names replace automatic fields (and correct hints). Then voices and the channel
  artist are credited ([naming rules](naming-rules.md#artist)), names are romanized, anime info is filled in, and the database cover
  is used.
- **Doubt whose names fit the video** (only the length or version is unsure, e.g. a TV-size entry for a full
  video): the entry is the **best guess**. Its names are filled in exactly like a match (not its cover), and the
  Data state is orange until you use the entry, correct the names or mark it as wrong.
- **Doubt the video contradicts** (another artist or title: a cover?): the song keeps what the video says.
- **No match:** the song keeps what the video says; anime info is still filled in. If the anime database knows
  the song with title and artist the other way round, those names are used and the music databases are searched
  once more ("Chitty Chitty Bang Bang - QUEENDOM" → "Chiki Chiki Banban" by QUEENDOM).

## Fits the video
An entry found by name (`entry_fits` / `data_conflicts`) must not contradict the video:
- **Title:** if the video names a song, one spelling of the entry's title must fit it (same reading in any
  script, or written in the video title).
- **Artist:** if the video names artists, one of the entry's artists must be among them, written in the video
  title, or be the uploading channel (compared by reading: "Hiiragi Magnetite" = 柊マグネタイト).
- **No artist named:** if the video names neither an artist nor an anime that fits, an entry found by its
  title alone doesn't count ("Bad Apple!!": hundreds of covers share the title). The channel counts as the
  artist when the entry credits it.
- Voice synths (GUMI, 重音テトSV, …) named in the video are never conflicting artists.
- Your hints and locked names count as what the video says.
- Found through the description: the description counts as the video.

## Data state (how far the names can be trusted)
After each check the song's title, artist, series and Info are judged the same way and shown as the **Data** state:
- **Green:** a database entry fits the video, and every name is readable.
- **Orange (*Data?*):** anything else (counts as *Needs fixing*, tab *Data to check*):
  - the video says something else (another title, artist or series, or no artist at all);
  - a name is only in Japanese script (no Latin letters), unless you locked or hinted it;
  - no database confirmed the names, or not judged yet.
- **✓ Approve Data** marks it as fine ("✕ Remove Data approval" takes it back); the approval is dropped when a
  later check judges differently. "Approve without DB Entry" also approves the data.

## Name comparison (`best_match`)
- Title ≥ 85 % alike (token set); artist ≥ 75 % alike; alternative names count.
- **No artist known:** the title must be the same (≥ 95 %) and the length within 3 s. A title shorter than
  6 letters never matches this way. (*Fits the video* then still requires the video to name the artist or anime.)
- **Variants:** nightcore and sped-up must be 68–93 % of the original's length; slowed 107–150 %;
  extended ≥ 97 %; an edit 40–160 %; everything else within ±7 s (or ±5 %).
  Remix, cover, live, instrumental (also acoustic versions) and extended need an entry of the same version;
  the others, edits included, match the original's entry.
- **TV size** isn't a variant: the length check picks the database's "TV version" entry.
- A length that doesn't fit makes the song **doubt** ("Unsure"), with the reason in the note. When several
  searches give a doubt, one whose names fit the video wins over one the video contradicts.

## Audio fingerprint
- AcoustID's confidence must be ≥ 85 %.
- One fingerprint often matches several recordings (the original, covers, re-releases). They are ranked by:
  1. same variant as the song (for an edit, the original recording counts too);
  2. the video title names its title;
  3. the video names one of its artists;
  4. **it credits more of the artists the video names:** Lagtrain credited to Inabakumori + Kaai Yuki
     wins over Inabakumori alone;
  (A Japanese title for a video written in Latin letters ranks like a named title: "恋愛サーキュレーション" by the
  original singers, 453 confirmations, wins over Myun's cover called "Renai Circulation" with 1. The video's
  "X - Y" is also read the other way round: "Monochrome no kiss - SID".)
  5. AcoustID confidence;
  6. popularity (number of AcoustID submissions).
- What "the video says" is: the parsed video title (read as on import, without your own words to remove from
  titles), the channel name, and your hints and locked names.
- **Outcomes:**
  - **Matched** if the video names the title, in any script (romaji readings are compared).
  - **Matched** if the video names no song at all ("Highschool DxD Opening 1").
  - **Matched** if the database title is Japanese, the video writes it in Latin letters, and the artist agrees
    or the video names none ("僕の戦争" for "My War").
  - **Doubt** if the video names a different title, or a different artist (a cover?). A voice synth is not a
    different artist.
  - **Doubt** if the variant differs.
- A recording disputed by the fingerprint can't be confirmed afterwards by a name search.

## Replacing a dead video
*Find another Upload* (`services/videos.find_uploads`): which other upload is the same recording as the song?
- **"The video"** in every rule of this file is the song's own video (`library.names_source`), also when it is gone
  (its snapshot) and when a replacement stands in for it. A replacement only gives the audio.
- **Searches** (YouTube through yt-dlp, flat, one call each, at most three, until three uploads fit): the song's
  artist and title (+ its variant), the title of its own video, "series theme title" for anime songs.
- **An upload fits** when
  - its length is within **3 s** of the song's file (else of its video's length): a TV size, a longer MV cut or
    another song doesn't fit;
  - the title parser gives it the **same variant** (`detect_variant`): a nightcore song only by a nightcore upload;
  - it names the song's title or one of its artists, in any script, or has the title of the song's own video;
  - it isn't already an upload of a song in the library, or marked as not this song.
- **Order:** names (title 3, artist 1.5, the own video's title 2), the label's or the artist's channel ("- Topic",
  "Official") +1.5, a closer length; **−3** for each word that makes it something else (cover, live, nightcore,
  slowed, karaoke, instrumental, fandub, amv …) unless the song or its video says it too.
- **Sound** (`fingerprint.similarity`), only for a song with a file: the best three are downloaded and the first two minutes of each are compared
  with the song's file on this computer (`fpcalc -raw`; the share of equal bits at the best time shift, up to 10 s;
  no AcoustID call). **≥ 90 %: the same recording.** Measured on the library: the same upload again 99.8 %, the
  official upload of the same recording 93 %, another version of the song 77 %, a 90 s TV edit 86 %, another song
  about 50 %.
- **Outcome:** names, length and variant choose the three uploads; the sound only adds the percentage in the upload
  window. Without a file (never downloaded) or without fpcalc nothing is compared. No upload
  is ever used on its own: you choose.

## Voice synths
Voices (`metadata/voices.py`: Vocaloid, UTAU, Synthesizer V, CeVIO, VOICEROID, VOICEVOX…) named in the video
are taken as correct: they are credited ([naming rules](naming-rules.md#artist)) but never count as the producer or as a conflicting
artist. The producer comes from the database or the channel (by reading). A song whose credit has only voices
gets its producer (`matching.voice_producers`):
1. **VocaDB** (`metadata/vocadb.py`): the original (or remaster) with the same title, sung by one of the voices,
   length within 30 s: its producers ("World is Mine" → ryo; "GAME OVER" by GUMI → KonranP). Asked at the database
   check, with or without a match.
2. Else **the channel, only if the video names it** (title or description: "DECO*27 - ヴァンパイア" by DECO*27) and
   doesn't say it is a re-upload ("From nico nico!", "English subs", "re-upload", "I don't own", "credits to").
   This is also the rule at import (`naming.detect`), where VocaDB isn't asked.
3. Else no producer: the voice alone. (Until 2026-12-14 the channel was taken without condition: a fan re-upload of
   "World is Mine" by channel "Deviant Otaku" made it the producer.)

## Channel as artist
The uploading channel counts as an artist only when it is confirmed: a YouTube Music "X - Topic" channel, or a
name Deezer knows as an artist (exact name, ≥ 1000 fans). Labels and distributors (UNIVERSAL MUSIC JAPAN,
Crunchyroll, Aniplex, …) never count. A confirmed channel is added to the credit (not for covers).
Not when it is an artist of the entry under another name: before it is added, MusicBrainz's names of the entry's
artists (their aliases, by artist id) are compared with it. "VK Blanka" uploading "Black Rover" by ビッケブランカ
("Vicke Blanka") is the same person: the song keeps one artist, and "VK Blanka" is learned as his name (so
MusicBrainz is not asked again). Entries without MusicBrainz artist ids (Deezer, iTunes) are not compared.

## Anime info (`enrich_anime`, songs in the Anime category)
1. AnisongDB is asked "which anime has this song?": by song title, then by artist (Latin names only). An entry
   counts if two of these agree: title, artist, the series we already have (+ OP/ED kind).
   - **Loose rule:** the artist agrees and the title is roughly alike (≥ 60 %) and at least 20 points closer
     than any other song of that artist — only when no Latin title is known ("Saisaki" must match "Saisaki",
     never Reol's other song "Kissaki"). A small っ at the end of a word isn't read as "tsu" (すぱそにっ).
   - Nothing found: title and artist are tried swapped.
   - The Info field (also as a 💡 hint) prefers the theme it names: kind, number and season ("Season 2 OP1").
   - Searched with: the Latin titles without accents ("Yōko" → "Yoko"), the version without "(… remix)", the
     database entry's own title, the reading of a Japanese title ("恋のうた" → "koi no uta", the particle "no"
     written apart), and the title's longest word ("Fukashigi" finds "Fukashigi no Karte"). Readings are only
     searched with, never written. A database title with "(feat. X)" is compared without it.
   - A Japanese title against the database's romaji is compared by machine reading (≥ 85 % instead of 88 %).
   - **Character songs:** AnisongDB lists them under the voice actors, whom we don't credit
     ([naming rules](naming-rules.md#artist)). The voice actors of the matched entry's "(CV: …)" credit are
     searched with, next to the artists. When an anime has several versions of a song ("Fukashigi no Karte":
     six solo endings and the group one), the version crediting more of them wins.
   - **Unique title:** a title of 8 letters or more that only one anime has (same title, or ≥ 88 % alike:
     "Carte" / "Karte") names that anime by itself, unless
     the video names another anime ("Blumenkranz" → Kill la Kill, also for the dj-Jo remix; "QUEENDOM" is also
     a Love Live! song, but the video says Ya Boy Kongming).
2. Nothing found: a soundtrack album ("… Original Soundtrack") or the series we have is resolved through AniList.
   AniList is asked with the series as the video writes it ("Noragami Aragoto": it says the season, the library
   name "Noragami" doesn't), when that is a name of the song's series or of no other anime we know. If it finds
   another anime than the song's (its AniList id, or that of the library's other songs of the series), the
   library name is asked instead.
3. **One name per anime:** the series is only written when AniList confirms it (its id is stored with the
   song). Never another database's spelling: if AniList doesn't answer, the series stays as it is. Every song of
   the same AniList id gets the same name ([naming rules](naming-rules.md#series-the-anime--game)). An ambiguous short name ("Kiseijuu") is resolved
   through another library song that already has an AniList id.
   A series from the video that AniList doesn't know at all ("Sayuri - Odd Eye「Mikazuki no Koukai」": an album) is
   removed (unless hinted or locked); if AniList can't be reached it stays.
4. The AniList prequel chain gives the season; one decision picks it (`anime.season_from`: the song's own anime
   entry, then the video's number, then the season the video's series name stands for, then AniList's answer;
   see [naming-rules.md](naming-rules.md#info-field-theme)). The anime and season names AniList gives are
   learned with the series group (`aliases.tie_series`).
5. **Insert songs:** the anime is always added; the Info stays blank.

## Romaji sources
Used for confirmed songs, in this order (never for hinted or locked fields):
1. Names you chose (Names page).
2. **The Western stores:** the title iTunes US / Deezer use for the same recording: same artist, same version,
   length within 2 s, and a title that reads like the Japanese one (for loanwords the consonants are compared:
   "ラグトレイン" = "Lagtrain", "サイサキ" ≠ "Kissaki") or that the video writes next to it. A store title that
   doesn't read like the Japanese one never counts ("行方知れず" is not "missing", even as the store's top answer).
3. AnisongDB (anime songs).
4. Latin text in the video title that reads like the Japanese name ("オトノケ(Otonoke)").
5. Known alternative names; for artists MusicBrainz aliases. "美波 (Minami)" (a Japanese name with its Latin
   spelling in brackets) → "Minami". A *legal name* alias only counts when it reads like
   the artist's own name (澤野弘之 → Hiroyuki Sawano), never a different name (deadman 死人 ≠ Noah Ryan Murphy).

A pykakasi reading itself is never written into a field.

## Possible duplicates
Two songs of the library that are probably one (`services/duplicates.py`). Each sign is enough on its own:
- **Sound:** their files sound the same, whatever they are called. The stored fingerprints are compared (the first two
  minutes, from 90 % on; at any shift, so a longer intro doesn't matter). Measured on 183 songs: two uploads of one
  song 92 %, the most alike other pair 57 %. A shortened (TV size), live or sped-up version doesn't sound the same.
- **Entry:** both are matched (not Unsure) to the same database entry, with the same variant.
- **Names:** the same title and variant, and an artist in common (in any script, `romaji.fold`). The same title alone
  says nothing ("Again" by YUI and by Masaru Yokoyama).

It is only a hint: *Possible duplicate* under the title (library, playlists), the tab *Duplicates?*, and *Possible
duplicates* on the song page with the reasons, both videos and both files to listen to. Nothing is changed, and it
isn't part of *Needs fixing*. **Not a duplicate** removes the hint on both songs for good (`DuplicatePair.different`);
*Might be a duplicate* takes that back. **Merge into this song** makes one song of the two
([song-states.md](song-states.md#merge-into-this-song-possible-duplicates-song-page)).

Names and entries are compared whenever songs are shown. The sound is compared in the background at app start, when the
Import page opens, and after downloads and imports (`app.check_duplicates`); a file without a fingerprint is listened to first (needs
fpcalc, not an AcoustID key). All of it on this computer: nothing is sent.
