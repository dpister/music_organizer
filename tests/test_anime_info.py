"""Anime info (series, OP/ED, season), clean series names, romaji names, fingerprint choice. No network."""
import pytest

from music_organizer.db.models import AudioFile, Source, Track
from music_organizer.metadata import anime, fingerprint, musicdb, romaji
from music_organizer.metadata.musicdb import DbCandidate
from music_organizer.metadata.title_parser import parse_title
from music_organizer.services import anime_info, matching
from music_organizer.services.matching import check_track


# ---------- clean series names + seasons ----------

def test_title_case_leaves_words_that_start_with_a_number():
    assert anime.title_case("initial d 1st stage") == "Initial D 1st Stage"
    assert anime.title_case("Initial D 1st Stage") == "Initial D 1st Stage"
    assert anime.title_case("3-gatsu no lion") == "3-gatsu No Lion"
    assert anime.title_case('"oshi no ko" (tv)') == '"Oshi No Ko" (Tv)'


@pytest.mark.parametrize("raw, name, season", [
    ("TV anime『Kabaneri of the Iron Fortress』", "Kabaneri Of The Iron Fortress", None),
    ("OVERLORD III ED/", "Overlord", 3),
    ("Re:Zero kara Hajimeru Isekai Seikatsu Ending - Re:ゼロから始める異世界生活", "Re:Zero Kara Hajimeru Isekai Seikatsu", None),
    ("owari no seraph 1", "Owari No Seraph", 1),
    ('TV anime "Black Clover " Season 3', "Black Clover", 3),
    ("Attack on Titan Season 4", "Attack On Titan", 4),
    ("Re:Zero 2nd Season", "Re:Zero", 2),
    ("Mahoutsukai no Yome ED/", "Mahoutsukai No Yome", None),
    ("Inkya Impulse (インキャインパルス) Asobi Asobase", "Inkya Impulse Asobi Asobase", None),
    ("Dr. STONE", "Dr. Stone", None),
    ("Kaiju No. 8", "Kaiju No. 8", None),       # numbers that aren't seasons
    ("Steins;Gate 0", "Steins;Gate 0", None),
    ("Highschool DxD Born", "Highschool DxD Born", None),  # mixed case stays
])
def test_clean_series_names(raw, name, season):
    base, s = anime.season_of(anime.clean_series_name(raw))
    assert (anime.title_case(base), s) == (name, season)


@pytest.mark.parametrize("raw", ["FULL", "Official", "Opening"])
def test_junk_is_not_a_series(raw):
    assert anime.clean_series_name(raw) == ""


def test_theme_labels():
    assert anime.theme_label("OP", 1, 4) == "Season 4 OP1"
    assert anime.theme_label("ED", None, 1) == "ED"
    assert anime.theme_label("", None, 2, is_ost=True) == "Season 2 OST"
    assert anime.theme_label("IN", None) == ""  # an insert-song listing doesn't place the song
    assert anime.parse_theme_label("Season 2 OP1") == ("OP", 1, 2, False)


def _media(mid, fmt, romaji_name, english=None, prequel=None):
    edges = [{"relationType": "PREQUEL", "node": prequel}] if prequel else []
    return {"id": mid, "format": fmt, "title": {"romaji": romaji_name, "english": english, "native": None},
            "synonyms": [], "relations": {"edges": edges}, "_fresh": True}


def test_season_from_the_prequel_chain(monkeypatch):
    """'Part 2' and specials continue a season; the first season's name is the series name."""
    s1 = _media(1, "TV", "Shingeki no Kyojin")
    s2 = _media(2, "TV", "Shingeki no Kyojin Season 2", prequel=s1)
    s3 = _media(3, "TV", "Shingeki no Kyojin Season 3", prequel=s2)
    s3p2 = _media(4, "TV", "Shingeki no Kyojin Season 3 Part 2", prequel=s3)
    fs = _media(5, "TV", "Shingeki no Kyojin: The Final Season", prequel=s3p2)
    fsp2 = _media(6, "TV", "Shingeki no Kyojin: The Final Season Part 2", prequel=fs)
    special = _media(7, "SPECIAL", "Shingeki no Kyojin: The Final Season - Kanketsu-hen", prequel=fsp2)
    monkeypatch.setattr(anime, "_anilist_search", lambda q: special)
    info = anime.series_info("Shingeki no Kyojin: The Final Season - Kanketsu-hen")
    assert (info.name, info.season) == ("Shingeki No Kyojin", 4)


def test_spin_off_is_not_a_season(monkeypatch):
    naruto = _media(1, "TV", "Naruto: Shippuuden")
    boruto = _media(2, "TV", "Boruto: Naruto Next Generations", prequel=naruto)
    monkeypatch.setattr(anime, "_anilist_search", lambda q: boruto)
    assert (anime.series_info("Boruto").name, anime.series_info("Boruto").season) == \
        ("Boruto: Naruto Next Generations", 1)


def test_series_info_offline_uses_rules(monkeypatch):
    def down(q):
        raise RuntimeError("offline")
    monkeypatch.setattr(anime, "_anilist_search", down)
    info = anime.series_info("OVERLORD III ED/")
    assert (info.name, info.season) == ("Overlord", 3)


# ---------- AnisongDB: which anime is this song from? ----------

def _row(song, artist, anime_name, song_type, names=None, en=None, anilist=None):
    return {"songName": song, "songArtist": artist, "animeJPName": anime_name, "animeENName": en or anime_name,
            "animeAltName": [], "songType": song_type, "animeType": "TV", "annId": hash(anime_name) % 1000,
            "linked_ids": {"anilist": anilist}, "isDub": False, "isRebroadcast": False,
            "artists": [{"names": names or [artist]}]}


@pytest.fixture
def anisong(monkeypatch):
    rows = []
    monkeypatch.setattr(anime, "_anisong_request", lambda body: list(rows))
    anime._anisong_cached.cache_clear()
    anime._anisongdb.cache_clear()
    monkeypatch.setattr(anime, "series_info", lambda name, language="romaji", anilist_id=None:
                        anime.SeriesInfo(anime.title_case(name), None, [name], anilist_id))
    yield rows
    anime._anisong_cached.cache_clear()
    anime._anisongdb.cache_clear()


def test_find_song_needs_title_and_artist(anisong):
    anisong += [_row("unravel", "TK from Ling tosite sigure", "Tokyo Ghoul", "Opening 1",
                     ["TK from Ling tosite sigure", "TK"]),
                _row("unravel", "Someone Else", "Other Anime", "Ending 2")]
    t = anime.find_song(["unravel"], ["TK from 凛として時雨", "TK"])
    assert (t.series, t.kind, t.number) == ("Tokyo Ghoul", "OP", 1)
    assert anime.find_song(["unravel"], ["Nobody"]) is None  # same title, other artist: not this song


def test_anisongdb_theme_links_to_the_anime_page(anisong):
    """AnisongDB has no pages of its own: its themes link to the anime's ANN entry (AnisongDB's annId)."""
    row = _row("unravel", "TK", "Tokyo Ghoul", "Opening 1")
    row["annId"] = 15700
    assert anime._anisong_theme(row).url == "https://www.animenewsnetwork.com/encyclopedia/anime.php?id=15700"
    row["annId"] = None
    assert anime._anisong_theme(row).url == ""


def test_find_song_by_artist_and_series_when_titles_differ(anisong):
    """'My War' is listed as 'Boku no Sensou': the artist + the anime the video names + OP decide."""
    anisong += [_row("Boku no Sensou", "Shinsei Kamattechan", "Shingeki no Kyojin: The Final Season", "Opening 1",
                     en="Attack on Titan Final Season"),
                _row("Yuugure no Tori", "Shinsei Kamattechan", "Shingeki no Kyojin Season 2", "Ending 1")]
    t = anime.find_song(["My War"], ["Shinsei Kamattechan"], series_hint="Attack on Titan Final Season",
                        kind_hint="OP")
    assert (t.song_title, t.kind) == ("Boku no Sensou", "OP")


def test_lookup_theme_accepts_swapped_title_and_artist(anisong, monkeypatch):
    anisong.append(_row("Friend Shitai", "Gakuen Seikatsubu", "Gakkou Gurashi!", "Opening 1"))
    monkeypatch.setattr(anime, "THEME_PROVIDERS", (anime._anisongdb,))
    t = anime.lookup_theme("Gakkou Gurashi!", "OP", None, "Gakuen Seikatsubu", artist_hint="Friend Shitai")
    assert (t.song_title, t.artist) == ("Friend Shitai", "Gakuen Seikatsubu")


def test_check_fills_series_info_and_romaji_from_anime_db(env, session, anisong, monkeypatch):
    env.anime_lookup = True
    anisong.append(_row("Gurenge", "LiSA", "Kimetsu no Yaiba", "Opening 1"))
    t = Track(title="紅蓮華", artist="LiSA", category="Anime")
    session.add(t)
    session.flush()
    s = Source(track_id=t.id, external_id="a", url="u", title="LiSA『紅蓮華』-MUSiC CLiP-", duration=236)
    session.add(s)
    session.flush()
    t.preferred_source_id = s.id
    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda ti, a: [DbCandidate("Deezer", "d:1", "u", "紅蓮華", "LiSA",
                                                                          duration=236)]])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    monkeypatch.setattr(musicdb, "musicbrainz_artist_latin", lambda *a: "")
    names = {"romaji": "Kimetsu No Yaiba", "english": "Demon Slayer: Kimetsu No Yaiba"}
    monkeypatch.setattr(anime, "series_info", lambda name, language="romaji", anilist_id=None: anime.SeriesInfo(
        "Kimetsu No Yaiba", None, [], 101922, "TV", names))
    assert check_track(session, t, env) == "matched"
    # No video names either name: the tie goes to the English one
    assert (t.title, t.series, t.theme, t.series_id) == ("Gurenge", "Demon Slayer: Kimetsu No Yaiba", "OP1", 101922)


def test_one_common_name_per_anime(env, session):
    """The name the library's videos of this anime use; every song of it gets the same name."""
    from music_organizer.services.anime_info import _same_name_everywhere, common_series_name
    names = {"romaji": "Poputepipikku", "english": "Pop Team Epic"}
    a = Track(title="POP TEAM EPIC", series="Poputepipikku", series_id=7, category="Anime")
    b = Track(title="PSYCHO:LOGY", series="Poputepipikku", series_id=7, category="Anime")
    session.add_all([a, b])
    session.flush()
    session.add_all([Source(track_id=a.id, external_id="a", url="u", title="POP TEAM EPIC OP - POP TEAM EPIC"),
                     Source(track_id=b.id, external_id="b", url="u", title="Pop Team Epic Season 2 OP")])
    session.flush()
    assert common_series_name(session, 7, names, "Poputepipikku", None, "common") == "Pop Team Epic"
    names = {"romaji": "Tonikaku Kawaii", "english": "Tonikawa: Over The Moon For You"}
    c = Track(title="Koi no Uta", series_id=8)
    session.add(c)
    session.flush()
    session.add(Source(track_id=c.id, external_id="c", url="u", title="Tonikaku Kawaii OP - Koi no Uta"))
    session.flush()
    assert common_series_name(session, 8, names, "Tonikaku Kawaii", None, "common") == "Tonikaku Kawaii"
    b.series = "Pop Team Epic"
    _same_name_everywhere(session, b, 7, "Pop Team Epic")
    assert a.series == "Pop Team Epic"


def test_soundtrack_album_names_the_series():
    assert anime_info.soundtrack_series("Kiseijuu Sei no Kakuritsu Original Soundtrack") == "Kiseijuu Sei no Kakuritsu"
    assert anime_info.soundtrack_series("Some Album") == ""


# ---------- romaji ----------

@pytest.mark.parametrize("native, text, latin", [
    ("オトノケ", "Creepy Nuts - オトノケ(Otonoke) 【Official MV】 [Dandadan OP]", "Otonoke"),
    ("それは小さな光のような", "Sayuri - Sore wa Shiisana Hikari no Youna / Boku Dake Ga Inai Machi", "Sore wa Shiisana Hikari no Youna"),
    ("サイサキ", "[MV] Reol - 'サイサキ / Saisaki' Music Video", "Saisaki"),
    ("鈴木このみ", 'No Game No Life OP Full "This Game" by Konomi Suzuki', "Konomi Suzuki"),
    ("残酷な天使のテーゼ", "「残酷な天使のテーゼ」MUSIC VIDEO/Zankoku na Tenshi no Te-ze“The Cruel Angel's Thesis”", "Zankoku na Tenshi no Te-ze"),
    ("悠木碧", "Los! Los! Los! - Tanya Degurechaff (悠木 碧)", ""),  # no romaji written: nothing invented
])
def test_romaji_written_in_the_title(native, text, latin):
    assert romaji.latin_in_text(native, text) == latin


def test_names_compare_across_scripts():
    assert romaji.same_name("米津玄師", "Kenshi Yonezu")
    assert romaji.same_name("Kyōran Hey Kids!!", "Kyouran Hey Kids!")
    assert not romaji.same_name("Lunywoo", "Kenshi Yonezu")
    assert not romaji.same_name("Episode X", "行方知れず")


# ---------- audio fingerprint: the recording the video agrees with ----------

@pytest.fixture
def fp_track(env, session, monkeypatch):
    def make(yt_title, title, artist, results):
        env.acoustid_api_key = "key"
        t = Track(title=title, artist=artist, category="Music")
        session.add(t)
        session.flush()
        s = Source(track_id=t.id, external_id=yt_title, url="u", title=yt_title, duration=200)
        session.add(s)
        session.flush()
        t.preferred_source_id = s.id
        session.add(AudioFile(track_id=t.id, path=f"{t.id}.mp3", fingerprint="200:AQAA"))
        session.commit()
        monkeypatch.setattr(fingerprint, "lookup", lambda key, d, fp: results)
        return t
    monkeypatch.setattr(matching, "file_exists", lambda cfg, f: True)
    monkeypatch.setattr(fingerprint, "fpcalc_path", lambda configured="": "fpcalc")
    monkeypatch.setattr(musicdb, "PROVIDERS", [])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    return make


def _rec(title, artists, popularity=1, mbid=None):
    return DbCandidate("AcoustID", f"musicbrainz:{mbid or title + artists[0]}", "u", title, ", ".join(artists),
                       duration=200, artists=artists, popularity=popularity)


def test_fingerprint_prefers_the_recording_the_video_names(env, session, fp_track):
    t = fp_track('Chainsaw Man - Opening FULL "KICK BACK" by Kenshi Yonezu', "Kick Back", "Lunywoo",
                 [(0.99, _rec("Kick Back", ["Lunywoo"], 2)), (0.99, _rec("KICK BACK", ["米津玄師"], 255))])
    assert check_track(session, t, env) == "matched"
    assert t.db_id == "musicbrainz:KICK BACK米津玄師"


def test_fingerprint_title_the_video_doesnt_name_is_a_doubt(env, session, fp_track):
    t = fp_track("【Ado】行方知れず", "Episode X", "Ado", [(0.99, _rec("Episode X", ["Ado"], 2))])
    assert check_track(session, t, env) == "doubt" and "doesn't name that song" in t.db_note


def test_fingerprint_cover_artist_is_a_doubt(env, session, fp_track):
    t = fp_track('Chainsaw Man - Opening FULL "KICK BACK" by Kenshi Yonezu', "Kick Back", "Lunywoo",
                 [(0.99, _rec("Kick Back", ["Lunywoo"], 2))])
    assert check_track(session, t, env) == "doubt" and "Kenshi Yonezu" in t.db_note


def test_disputed_recording_is_not_confirmed_by_name(env, session, fp_track, monkeypatch):
    """The cover's names were saved by an earlier check; searching by them must not 'confirm' the cover."""
    t = fp_track('Chainsaw Man - Opening FULL "KICK BACK" by Kenshi Yonezu', "Kick Back", "Lunywoo",
                 [(0.99, _rec("Kick Back", ["Lunywoo"], 2))])
    deezer = {"Lunywoo": DbCandidate("Deezer", "d:1", "u", "Kick Back", "Lunywoo", duration=200),
              "Kenshi Yonezu": DbCandidate("Deezer", "d:2", "u", "KICK BACK", "Kenshi Yonezu", duration=200)}
    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda ti, a: [deezer[a]] if a in deezer else []])
    assert check_track(session, t, env) == "matched"
    assert (t.db_id, t.artist) == ("d:2", "Kenshi Yonezu")


# ---------- parser cases from the first full-playlist run ----------

@pytest.mark.parametrize("raw, series, title, artist, kind", [
    ("『Lyrics AMV』 Blend S OP Full   Bon Appétit♡S ／ Blend A Mafuyu, Maika, Kaho", "Blend S", "Bon Appétit♡S",
     "Blend A Mafuyu, Maika, Kaho", "OP"),
    ("Suzume no Tojimari『Suzume』Theme Song", "Suzume no Tojimari", "Suzume", "", ""),
    ("No Game No Life -  The Kings Plan (Official Soundtrack)", "No Game No Life", "The Kings Plan", "", ""),
    ("Ikouze Paradise - Interspecies Reviewers OP (Full)", "Interspecies Reviewers", "Ikouze Paradise", "", "OP"),
    ("Ninelie - Kabaneri of the Iron Fortress ED +  Lyrics", "Kabaneri of the Iron Fortress", "Ninelie", "", "ED"),
    ("【東方】Bad Apple!! ＰＶ【影絵】", "", "Bad Apple!!", "", ""),
    ("Inkya Impulse  (インキャインパルス) Asobi Asobase Ending Full", "Asobi Asobase", "Inkya Impulse", "", "ED"),
    ("Dragon Ball Super Soundtrack Full   Ultimate Battle   Akira Kushida Lyrics", "Dragon Ball Super",
     "Ultimate Battle Akira Kushida", "", ""),
    ("Darling in the FranXX OP/Opening Full「KISS OF DEATH - Mika Nakashima x Hyde」[Kami Cover]",
     "Darling in the FranXX OP/", "KISS OF DEATH", "Mika Nakashima x Hyde", "OP"),
    ("OVERLORD III ED/Ending FULL「Silent Solitude」/ OxT  | OVERLORD 第三季 ED FULL", "OVERLORD III ED/",
     "Silent Solitude", "OxT", "ED"),
    ('Color "Freezing Opening Full"', "Freezing", "Color", "", "OP"),
    ('Chainsaw Man - Opening FULL \'\'KICK BACK" by Kenshi Yonezu (Lyrics)', "Chainsaw Man", "KICK BACK",
     "Kenshi Yonezu", "OP"),
    ("kiseijuu OST- Speak (migi's theme)", "kiseijuu", "Speak (migi's theme)", "", ""),
    ("Sayuri - Sore wa Shiisana Hikari no Youna / Boku Dake Ga Inai Machi (ERASED) FULL ENDING",
     "Boku Dake Ga Inai Machi (ERASED)", "Sore wa Shiisana Hikari no Youna", "Sayuri", "ED"),
    ("Mahoutsukai no Yome ED/Ending Full - 「Wa -cycle- Hana Itoki」", "Mahoutsukai no Yome ED/",
     "Wa -cycle- Hana Itoki", "", "ED"),
    ("【Ado】行方知れず", "", "行方知れず", "Ado", ""),
    ("【GUMI】 GAME OVER 【Original Song】", "", "GAME OVER", "GUMI", ""),
    ("Aimer - Through My Blood『Kabaneri of the Iron Fortress』", "Kabaneri of the Iron Fortress",
     "Through My Blood", "Aimer", ""),
])
def test_titles_from_the_first_full_run(raw, series, title, artist, kind):
    p = parse_title(raw)
    assert (p.series, p.title, p.artist, p.theme_kind) == (series, title, artist, kind)


def test_free_text_query_without_the_series():
    qs = musicdb.free_text_queries("Dragon Ball Super Soundtrack Full   Ultimate Battle   Akira Kushida Lyrics",
                                   series="Dragon Ball Super")
    assert "Ultimate Battle Akira Kushida" in qs


def test_longer_video_hint_mentions_intro_outro():
    ok, note = musicdb.length_check("original", 267, 244)
    assert not ok and "intro/outro" in note


def test_fingerprint_accepts_the_japanese_title_of_a_romaji_video(env, session, fp_track):
    t = fp_track("Attack on Titan Season 4 Opening『My War』FULL Version - Shinsei Kamattechan", "My War", "",
                 [(0.94, _rec("僕の戦争", ["神聖かまってちゃん"], 30))])
    assert check_track(session, t, env) == "matched"


def test_fingerprint_decides_when_the_video_names_no_song(env, session, fp_track):
    t = fp_track("Highschool DxD Opening 1 Full Version", "Highschool DxD OP1", "",
                 [(0.95, _rec("Trip -innocent of D-", ["Larval Stage Planning"], 10))])
    assert check_track(session, t, env) == "matched"


def test_character_song_lists_the_singers():
    assert anime._theme_artist("Taiga Aisaka (Rie Kugimiya), Minori Kushieda (Yui Horie) and Ami Kawashima "
                               "(Eri Kitamura)") == "Rie Kugimiya, Yui Horie, Eri Kitamura"


def test_romaji_of_the_title_is_not_an_artist():
    p = parse_title("「残酷な天使のテーゼ」MUSIC VIDEO（HDver.）/Zankoku na Tenshi no Te-ze“The Cruel Angel's Thesis”")
    assert (p.title, p.artist) == ("残酷な天使のテーゼ", "")


def test_romaji_needs_about_the_same_length():
    assert romaji.latin_in_text("クラクラ", "【Ado】クラクラ kurakuraID") == ""
    assert romaji.latin_in_text("さユり", "さユり · Sayuri") == "Sayuri"


def test_pick_theme_prefers_the_exact_title():
    themes = [anime.ThemeInfo("Suzume no Tojimari", "Tears of Suzume", "RADWIMPS", "IN"),
              anime.ThemeInfo("Suzume no Tojimari", "Suzume", "RADWIMPS, Toaka", "ED", 2)]
    assert anime._pick_theme(themes, "", None, "Suzume").song_title == "Suzume"


def test_anime_database_with_swapped_names_corrects_them(env, session, anisong, monkeypatch):
    """『Chitty Chitty Bang Bang - QUEENDOM』: the anime database knows "Chiki Chiki Banban" by QUEENDOM."""
    env.anime_lookup = True
    anisong.append(_row("Chiki Chiki Banban", "QUEENDOM", "Paripi Koumei", "Opening 1"))
    t = Track(title="QUEENDOM", artist="Chitty Chitty Bang Bang", series="Ya Boy Kongming", category="Anime")
    session.add(t)
    session.flush()
    searched = []
    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda ti, a: searched.append((ti, a)) or []])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(anime, "find_song", lambda titles, artists, *a: anime.ThemeInfo(
        series="Paripi Koumei", song_title="Chiki Chiki Banban", artist="QUEENDOM", kind="OP", number=1,
        artist_names=[["QUEENDOM"]]) if "Chitty Chitty Bang Bang" in titles else None)
    check_track(session, t, env)
    assert (t.title, t.artist) == ("Chiki Chiki Banban", "QUEENDOM")
    assert ("Chiki Chiki Banban", "QUEENDOM") in searched  # searched again with the corrected names


def test_a_series_no_anime_database_knows_is_dropped(env, session, anisong, monkeypatch):
    """'Sayuri - Odd Eye「Mikazuki no Koukai」': the bracket is an album, not an anime."""
    env.anime_lookup = True
    t = Track(title="Odd Eye", artist="Sayuri", series="Mikazuki no Koukai", category="Anime")
    hinted = Track(title="X", artist="Y", series="My Own Name", category="Anime", hinted_fields=["series"])
    session.add_all([t, hinted])
    session.flush()
    monkeypatch.setattr(anime, "anilist_knows", lambda name: False)
    anime_info.enrich_anime(session, t, env)
    anime_info.enrich_anime(session, hinted, env)
    assert t.series == "" and hinted.series == "My Own Name"


def test_fingerprint_reads_the_video_names_either_way_round(env, session, fp_track):
    """'Monochrome no kiss - SID (Kuroshitsuji ; Black Butler) - Opening 1' is parsed title 'SID', artist
    'Monochrome no kiss'; the recording 'モノクロのキス' by シド fits it the other way round."""
    t = fp_track("Monochrome no kiss - SID (Kuroshitsuji ; Black Butler) - Opening 1 - [Kanji, Romaji, English Lyrics]",
                 "SID", "Monochrome no kiss", [(0.95, _rec("モノクロのキス", ["シド"], 30))])
    assert check_track(session, t, env) == "matched"


def test_fingerprint_title_ignores_version_notes(env, session, fp_track):
    """'Parasyte _ Next to you (Anime Version)' is Ken Arai's 'NEXT TO YOU -Rhodes Version-'."""
    t = fp_track("Parasyte _ Next to you ( Anime Version )", "Next to you", "",
                 [(0.96, _rec("NEXT TO YOU -Rhodes Version-", ["Ken Arai"], 5))])
    assert check_track(session, t, env) == "matched" and t.artist == "Ken Arai"


def test_fingerprint_prefers_the_original_over_a_cover_with_a_latin_title(env, session, fp_track):
    """'Renai Circulation' (channel MONOGATARI Series - Topic): Myun's cover is titled in Latin letters like the
    video, but the original (恋愛サーキュレーション, far more confirmed) is the same song in Japanese."""
    t = fp_track("Renai Circulation", "Renai Circulation", "", [
        (0.99, _rec("Renai Circulation", ["Myun"], 1)),
        (0.99, _rec("恋愛サーキュレーション", ["千石撫子", "花澤香菜"], 453))])
    session.get(Source, t.preferred_source_id).uploader = "MONOGATARI Series - Topic"
    session.commit()
    assert check_track(session, t, env) == "matched"
    assert t.db_id == "musicbrainz:恋愛サーキュレーション千石撫子"


def test_find_song_helpers(anisong):
    assert anime._particles_apart("Koino Uta") == "Koi no Uta"
    assert anime._particles_apart("koi nouta") == "koi no uta"
    assert anime._plain("Yōko Takahashi") == "Yoko Takahashi"


def test_unique_title_names_the_anime_unless_the_video_names_another(anisong):
    anisong += [_row("Blumenkranz", "Cyua", "Kill la Kill", "Insert Song"),
                _row("Blumenkranz:[nZk] ver.", "Cyua", "Kill la Kill", "Insert Song")]
    t = anime.find_song(["Blumenkranz (dj-Jo remix)", "Blumenkranz"], ["dj-Jo"])
    assert t is not None and t.series == "Kill La Kill"
    anisong[:] = [_row("Queendom", "Akina Homoto", "Love Live! Nijigasaki", "Insert Song")]
    anime._anisong_cached.cache_clear()
    assert anime.find_song(["QUEENDOM"], ["Chitty Chitty Bang Bang"], "Ya Boy Kongming") is None
    # a character song: the database credits the voice actor, we credit the character, the title is spelled
    # a little differently
    anisong[:] = [_row("Fukashigi no Karte", "Asami Seto", "Seishun Buta Yarou", "Ending 1")]
    anime._anisong_cached.cache_clear()
    t = anime.find_song(["Fukashigi No Carte"], ["Mai Sakurajima"])
    assert t is not None and t.kind == "ED"
    # several anime have it: the voice actors (the entry's performers) decide, and the version crediting more
    # of them wins (the group ending over a solo one)
    anisong[:] = [_row("Fukashigi no Karte", "Asami Seto", "Seishun Buta Yarou", "Ending 2"),
                  _row("Fukashigi no Karte", "Asami Seto, Inori Minase", "Seishun Buta Yarou", "Ending 1"),
                  _row("Fukashigi no Karte", "Someone Else", "Shuumatsu Touring", "Insert Song")]
    anisong[1]["artists"] = [{"names": ["Asami Seto"]}, {"names": ["Inori Minase"]}]
    anime._anisong_cached.cache_clear()
    assert anime.find_song(["Fukashigi No Carte"], ["Mai Sakurajima"]) is None
    t = anime.find_song(["Fukashigi No Carte"], ["Mai Sakurajima", "Asami Seto", "水瀬いのり"])
    assert t is not None and (t.kind, t.number) == ("ED", 1)


def test_voice_actors_of_a_character_credit_are_kept_as_performers(monkeypatch):
    rec = {"id": "r1", "title": "不可思議のカルテ", "artist-credit": [
        {"name": "桜島麻衣", "joinphrase": "(CV:", "artist": {"sort-name": "Sakurajima, Mai"}},
        {"name": "瀬戸麻沙美", "joinphrase": ")", "artist": {"sort-name": "Seto, Asami"}}]}
    monkeypatch.setattr(musicdb, "get_json", lambda *a, **k: {"recordings": [rec]})
    c = musicdb.musicbrainz_search("不可思議のカルテ", "")[0]
    assert c.native_artists == ["桜島麻衣"] and "瀬戸麻沙美" in c.performers and "桜島麻衣" not in c.performers


def test_japanese_soundtrack_album_names_the_anime():
    assert anime_info.soundtrack_series("青の祓魔師 オリジナル・サウンドトラック 1") == "青の祓魔師"


# ---------- seasons ----------

def test_series_info_names_the_season_of_a_later_entry(monkeypatch):
    s1 = _media(20, "TV", "Noragami")
    s2 = _media(21, "TV", "Noragami Aragoto", prequel=s1)
    monkeypatch.setattr(anime, "_anilist_search", lambda q: s2 if "aragoto" in q.lower() else s1)
    info = anime.series_info("Noragami Aragoto")
    assert (info.name, info.season, info.anilist_id, info.season_names) == ("Noragami", 2, 20, ["Noragami Aragoto"])
    assert anime.series_info("Noragami").season_names == []  # the whole anime's names stand for no season


def test_one_season_decision():
    assert anime.season_from(entry=1, video=2) == 1      # the song's own anime entry is the most certain
    assert anime.season_from(video=2, asked=1) == 2      # AniList's "1" for the whole anime never replaces it
    assert anime.season_from(named=2, asked=1) == 2      # 'Noragami Aragoto' stands for season 2
    assert anime.season_from(asked=3) == 3
    assert anime.season_from() is None


def _noragami(monkeypatch, session, theme=""):
    """A song the library files under 'Noragami' whose video says 'Noragami Aragoto' (season 2)."""
    from music_organizer.services import aliases
    seasons = {"noragami aragoto": anime.SeriesInfo("Noragami", 2, ["Noragami", "Noragami Aragoto"], 20, "TV",
                                                    {"romaji": "Noragami"}, ["Noragami Aragoto"])}
    asked = []

    def info(name, language="romaji", anilist_id=None):
        asked.append((name, anilist_id))
        return seasons.get(name.lower()) or anime.SeriesInfo("Noragami", 1, ["Noragami"], 20, "TV",
                                                             {"romaji": "Noragami"})
    monkeypatch.setattr(anime, "series_info", info)
    monkeypatch.setattr(anime, "find_song", lambda *a, **k: None)
    aliases.add(session, "series", "Noragami", ["Noragami Aragoto"], "AniList")
    t = Track(title="Kyouran Hey Kids!!", artist="THE ORAL CIGARETTES", series="Noragami", category="Anime",
              theme=theme)
    session.add(t)
    session.flush()
    src = Source(track_id=t.id, external_id="n", url="u", title="Noragami Aragoto OP - Kyouran Hey Kids!!")
    session.add(src)
    session.flush()
    return t, src, asked


def test_the_video_spelling_of_the_series_names_the_season(env, session, monkeypatch):
    from music_organizer.services import aliases
    from music_organizer.services.anime_info import enrich_anime
    env.anime_lookup = True
    t, src, asked = _noragami(monkeypatch, session, "OP")
    enrich_anime(session, t, env, src)
    assert asked[0] == ("Noragami Aragoto", None)  # asked with what the video says, not the library name
    assert (t.series, t.theme, t.series_id) == ("Noragami", "Season 2 OP", 20)
    assert aliases.season_of_name(session, "Noragami Aragoto") == 2  # remembered for the next import
    assert aliases.season_of_name(session, "Noragami") is None


def test_anilist_first_season_answer_never_replaces_a_known_season(env, session, monkeypatch):
    from music_organizer.services.anime_info import enrich_anime
    env.anime_lookup = True
    t, src, _asked = _noragami(monkeypatch, session, "Season 3 OP")
    src.title = "Noragami OP - Kyouran Hey Kids!!"  # AniList says 1 for the whole anime
    enrich_anime(session, t, env, src)
    assert t.theme == "Season 3 OP"


def test_import_uses_the_season_a_series_name_stands_for(env, session):
    from music_organizer.services import aliases
    from music_organizer.services.naming import detect
    aliases.add(session, "series", "Noragami", ["Noragami Aragoto"], "AniList")
    aliases.tie_series(session, "Noragami", 20, ["Noragami Aragoto"], 2)
    d = detect("Noragami Aragoto OP - Kyouran Hey Kids!!", "", env, session)
    assert (d.values["series"], d.values["theme"]) == ("Noragami", "Season 2 OP")


def test_a_video_spelling_of_another_anime_is_not_asked(env, session, monkeypatch):
    """The video's series spelling belongs to another anime we know: the song's own series is asked."""
    from music_organizer.services import aliases
    from music_organizer.services.anime_info import enrich_anime
    env.anime_lookup = True
    t, src, asked = _noragami(monkeypatch, session, "OP")
    aliases.add(session, "series", "Bleach", ["Noragami Aragoto Fake"], "AniList")
    aliases.tie_series(session, "Bleach", 5)
    src.title = "Noragami Aragoto Fake OP - Kyouran Hey Kids!!"
    enrich_anime(session, t, env, src)
    assert asked[0][0] == "Noragami" and t.theme == "OP"
