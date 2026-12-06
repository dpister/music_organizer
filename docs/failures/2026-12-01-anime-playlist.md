# 2026-12-01 — full anime playlist check

Results of re-checking every song of the anime playlist (183 songs) with the database. Each row is a song
that came out wrong, with its diagnosed cause. Rule references point to Part 3 of
[naming-rules.md](../naming-rules.md) (N…) and [matching-rules.md](../matching-rules.md) (M…).

## Names

| Song | What's wrong | Cause |
|---|---|---|
| 悲しみがとまらない (ANRI) | Title stays Japanese, though the video title has "I CAN'T STOP THE LONELINESS" | No source we use has the Latin title. The video's Latin text is an English translation, not romaji, so it isn't recognised. Deezer has "Kanashimi ga Tomaranai I CAN'T STOP THE LONELINESS" (267 s, same length). |
| ラグトレイン, ロストアンブレラ, クラクラ, サイサキ | Titles stay Japanese, though well-known Latin names exist | Same. iTunes writes "Lagtrain" (252 s, same length) and "Kura Kura"; Deezer writes "SAISAKI". |
| サイサキ (Reol) | Became "Kissaki", plus a wrong anime (Rurouni Kenshin ED1) | The anime song lookup accepted Reol's *other* song "Kissaki" by a rough title likeness ("Saisaki" ≈ "Kissaki"), although the video spells out "Saisaki". |
| Tiny Little Adiantum (Omae wa mou) | Artist "Noah Ryan Murphy" | The fingerprint gave the right artist, "deadman 死人". The romaji step then took a MusicBrainz alias of type *legal name*, the producer's real name. |
| Lagtrain / Lost Umbrella | Vocalist Kaai Yuki (歌愛ユキ) missing | The fingerprint chose the more popular recording, which credits only Inabakumori. |
| Camellia / Nanahira songs | Inconsistent: Petals, NANI THE FUCK!! and STAND UP! have only Camellia; Bassdrop Freaks has only Nanahira | We use the database credit as is. Artists the video names ("feat. Nanahira", "vo. ななひら", "Camellia feat.Nanahira") or the uploading channel ("ななひら / Nanahira") are not added back. |
| POP TEAM EPIC vs PSYCHO:LOGY | Series "Poputepipikku" vs "Pop Team Epic" | Same AniList entry. The second song got its name from a fallback (AnisongDB's English name) at a moment when AniList didn't answer. |
| Kiseijuu songs | "Kiseijuu" vs "Kiseijuu: Sei No Kakuritsu"; 4 Parasyte songs without a series | The short name is ambiguous on AniList, so it was only cleaned. The parser doesn't read "(Parasyte:The Maxim / Kiseijuu: Sei no Kakuritsu) OST". |
| すぱそにっ♥ (Super Sonico) | No anime | AnisongDB has it ("Super Soni♥", SoniAni OP2), but the title likeness was just under our thresholds (the small っ is read as "tsu"). |
| Snow Halation (Love Live!) | No anime, broken names | Title and artist were parsed swapped, and "[FULL ENG/ROM LYRICS + COLOR CODED]" was kept as part of the title. |
| Blumenkranz, Hanezeve Caradhina, Old Stories, Lost One's Weeping, Miku, I Really Want to Stay at Your House | Info "Insert Song" | AnisongDB lists every song that was ever played in an episode. Some are real insert songs (Edgerunners). Some are soundtrack pieces (Made in Abyss, Kill la Kill). Some are one-off uses in unrelated anime ("Miku" → Shinkalion, "Lost One's Weeping" → Voidoll Irregular). |

## Matches

| Song | Result | Cause |
|---|---|---|
| 【GUMI】 GAME OVER (channel 混乱P) | Matched "Music mode" by Amk on Deezer | An older version matched "Music mode" through the video description (29 Nov). Every re-check since then searches with those saved names, finds the same entry, and confirms itself. AcoustID doesn't know the recording, so nothing stops it. Neither "Music mode" nor "Amk" appears in the video title. |
| Tetoris (channel Hiiragi Magnetite) | Cover by YaboiMatoi | The fingerprint ranked the **original** (テトリス by 柊マグネタイト) first. It then called it a "doubt", because the video names 重音テトSV, which is the voice, not the producer. The channel name "Hiiragi Magnetite" wasn't recognised as 柊マグネタイト. The disputed original was set aside, and a name search with the leftover names "Tetoris / YaboiMatoi" confirmed the cover. |
| 【東方】Bad Apple!! PV | Cover by FalKKonE | The video names no artist. The "no artist" rule accepted an entry with the exact title and a length within 3 s. For a song with hundreds of covers, that's a coincidence, not evidence. AcoustID doesn't know this upload. |
| サイサキ (Reol) | Title "Kissaki" + wrong anime | The loose anime-song rule matched Reol's other song "Kissaki", although the video writes "Saisaki" in Latin letters. |
| Tiny Little Adiantum | Artist "Noah Ryan Murphy" | MusicBrainz *legal name* alias used as the romaji of "deadman 死人". |
| Lagtrain / Lost Umbrella | Vocalist dropped | The more popular recording wins, and it credits fewer artists. |
| すぱそにっ♥ | No anime | Just under the loose-rule thresholds (74 vs 55 = 19 points, rule needs 20; small っ read as "tsu"). |
| Snow Halation | Doubt + no anime | The parser swapped title and artist and kept "[FULL ENG/ROM LYRICS + COLOR CODED]". The video is 33 s longer than the Deezer entry. |
| Parasyte OST songs | No series | The parser doesn't read "(Parasyte:The Maxim / Kiseijuu: Sei no Kakuritsu) OST". |
| PSYCHO:LOGY | Series "Pop Team Epic" (other song: "Poputepipikku") | A fallback wrote AnisongDB's English name when AniList didn't answer. |

The common thread:
- **Names saved by an earlier match are treated like evidence.** They're only our previous guess.
- **A name match never checks that it fits the video** (GAME OVER → "Music mode").
- **Voice synths aren't recognised** as artists of a different kind.
