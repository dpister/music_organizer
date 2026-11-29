import pytest

from music_organizer.metadata.title_parser import detect_variant, parse_title


@pytest.mark.parametrize(
    "raw, uploader, title, artist, series, variant, category",
    [
        ("Imagine Dragons - Believer (Official Music Video)", "ImagineDragonsVEVO",
         "Believer", "Imagine Dragons", "", "original", "Music"),
        ("Nightcore - Monster (Lyrics)", "NightcoreReality", "Monster", "", "", "nightcore", "Music"),
        ("Kenshi Yonezu - Lemon (slowed + reverb)", "someone", "Lemon", "Kenshi Yonezu", "", "slowed_reverb", "Music"),
        ("Lemon", "Kenshi Yonezu - Topic", "Lemon", "Kenshi Yonezu", "", "original", "Music"),
        ("Naruto Shippuden Opening 16 | Silhouette (HD)", "x", "Silhouette", "", "Naruto Shippuden", "original", "Anime"),
        ("Demon Slayer - Opening Full『Gurenge』by LiSA", "x", "Gurenge", "LiSA", "Demon Slayer", "original", "Anime"),
        ("YOASOBI「夜に駆ける」Official Music Video", "Ayase / YOASOBI", "夜に駆ける", "YOASOBI", "", "original", "Music"),
        ("夜に駆ける / YOASOBI", "x", "夜に駆ける", "YOASOBI", "", "original", "Music"),
        ("Megalovania (Undertale OST)", "x", "Megalovania", "", "Undertale", "original", "Game"),
        ("Celeste Original Soundtrack - 07 - Resurrections", "x", "Resurrections", "", "Celeste", "original", "Game"),
        ("【MAD】TK from Ling tosite sigure - Unravel [Full]", "x", "Unravel", "TK from Ling tosite sigure", "", "original", "Music"),
        ("Porter Robinson - Shelter (Zedd Remix)", "x", "Shelter (Zedd Remix)", "Porter Robinson", "", "remix", "Music"),
        ("Song Name (sped up)", "x", "Song Name", "", "", "sped_up", "Music"),
        ("Crush 40 - Live and Learn", "x", "Live and Learn", "Crush 40", "", "original", "Music"),
    ],
)
def test_parse_title(raw, uploader, title, artist, series, variant, category):
    p = parse_title(raw, uploader)
    assert (p.title, p.artist, p.series, p.variant, p.category) == (title, artist, series, variant, category)


@pytest.mark.parametrize(
    "raw, series, title, kind, number, found",
    [
        ("Aho Girl Opening FULL (Zenryoku☆Summer!) - LYRICS", "Aho Girl", "Zenryoku☆Summer!", "OP", None, True),
        ("Angel Beats Op Full HD w/lyrics My Soul, Your Beats!", "Angel Beats", "My Soul, Your Beats!", "OP", None, True),
        ("Chobits opening full", "Chobits", "Chobits OP", "OP", None, False),
        ("Naruto Shippuden Ending 12 [HD]", "Naruto Shippuden", "Naruto Shippuden ED12", "ED", 12, False),
        ("Naruto Shippuden Opening 16 | Silhouette (HD)", "Naruto Shippuden", "Silhouette", "OP", 16, True),
    ],
)
def test_inline_anime_themes(raw, series, title, kind, number, found):
    p = parse_title(raw)
    assert (p.series, p.title, p.theme_kind, p.theme_number, p.title_found, p.category) == \
        (series, title, kind, number, found, "Anime")


@pytest.mark.parametrize(
    "raw, series, title, artist, number",
    [  # real titles from the library that came out wrong in the first version
        ("Koi to Uso opening (full song) |『Frederic - Kanashii Ureshii』", "Koi to Uso", "Kanashii Ureshii", "Frederic", None),
        ("Kuzu no Honkai Ending Full『Sayuri - Heikousen』(ENG SUB)", "Kuzu no Honkai", "Heikousen", "Sayuri", None),
        ("Attack on Titan Season 4 Opening『My War』FULL Version - Shinsei Kamattechan",
         "Attack on Titan Season 4", "My War", "Shinsei Kamattechan", None),
        ("Steins;Gate Opening Theme - Hacking to the Gate (Full Version)", "Steins;Gate", "Hacking to the Gate", "", None),
        ("Highschool DxD Born-Opening Full", "Highschool DxD Born", "Highschool DxD Born OP", "", None),
        ("Code Geass Full Opening 1: Colors By Flow", "Code Geass", "Colors", "Flow", 1),
        ("Hellsing Ultimate OVA Volume 9 Ending Theme Scars", "Hellsing Ultimate OVA Volume 9", "Scars", "", None),
        ("[Watamote OP Full Version] Watashi ga Motenai no wa", "Watamote", "Watashi ga Motenai no wa", "", None),
        ("Sword Art Online II ✧ Opening 3 full 「AMV」✧ Ignite ✧ [ HD ]", "Sword Art Online II", "Ignite", "", 3),
        ("Akame Ga Kill - OP1|Skyreach |AMV|", "Akame Ga Kill", "Skyreach", "", 1),
        ("My Hero Academia Season 2 Full Opening (1080p) | Kenshi Yonezu - Peace Sign",
         "My Hero Academia Season 2", "Peace Sign", "Kenshi Yonezu", None),
        ("Kyouran Hey Kids! (Noragami Aragoto OP) Full Song + DOWNLOAD", "Noragami Aragoto", "Kyouran Hey Kids!", "", None),
        ("OP Shinmai Maou no Testament Full", "Shinmai Maou no Testament", "Shinmai Maou no Testament OP", "", None),
    ],
)
def test_real_anime_titles(raw, series, title, artist, number):
    p = parse_title(raw)
    assert (p.series, p.title, p.artist, p.theme_number) == (series, title, artist, number)


def test_quoted_title_after_text_is_artist_not_noise():
    p = parse_title("TK from 凛として時雨 『unravel』 Music Video(Full Size)")
    assert (p.title, p.artist) == ("unravel", "TK from 凛として時雨")


def test_user_rules():
    from music_organizer.metadata.title_parser import ParseRules
    rules = ParseRules.from_lines(["AnimeChannelTag"], ["AoT => Attack on Titan", "bad line"])
    p = parse_title("AoT Opening 1 [AnimeChannelTag] (Guren no Yumiya)", rules=rules)
    assert (p.series, p.title, p.theme_number) == ("Attack on Titan", "Guren no Yumiya", 1)


def test_jikan_theme_line_parsing():
    from music_organizer.metadata.anime import parse_jikan_theme
    t = parse_jikan_theme('1: "Zenryoku☆Summer! (全力☆Summer!)" by angela (アンジェラ) (eps 1-12)', "OP", "Aho Girl")
    assert (t.song_title, t.artist, t.number) == ("Zenryoku☆Summer!", "angela", 1)
    t = parse_jikan_theme('"My Soul, Your Beats!" by Lia', "OP", "Angel Beats!")
    assert (t.song_title, t.artist, t.number) == ("My Soul, Your Beats!", "Lia", None)


def test_pick_theme_prefers_title_then_number():
    from music_organizer.metadata.anime import ThemeInfo, _pick_theme
    themes = [ThemeInfo("X", "First", "A", "OP", 1), ThemeInfo("X", "Second", "B", "OP", 2),
              ThemeInfo("X", "End", "C", "ED", 1)]
    assert _pick_theme(themes, "OP", None, "").song_title == "First"
    assert _pick_theme(themes, "OP", 2, "").song_title == "Second"
    assert _pick_theme(themes, "ED", None, "").song_title == "End"
    assert _pick_theme(themes, "OP", None, "second").song_title == "Second"
    assert _pick_theme(themes, "OP", 1, "Totally different song") is None


def test_live_in_song_name_is_not_a_live_variant():
    assert detect_variant("Live and Learn") == "original"
    assert detect_variant("Song (Live at Budokan)") == "live"


def test_confidence():
    assert parse_title("Imagine Dragons - Believer").confident
    assert not parse_title("Nightcore - Monster").confident


@pytest.mark.parametrize("line, title, artist, num, aliases", [
    ('#1: "Pre-Parade" (プレパレード) by Taiga Aisaka, Minori Kushieda, and Ami Kawashima (Rie Kugimiya, Yui Horie, and Eri Kitamura) (eps 2-16)',
     "Pre-Parade", "Rie Kugimiya, Yui Horie, Eri Kitamura", 1, ["プレパレード"]),
    ('"Let Me Be With You" by ROUND TABLE feat. Nino', "Let Me Be With You", "ROUND TABLE feat. Nino", None, []),
    ('#2: "silky heart" by Yui Horie (eps 17-24)', "silky heart", "Yui Horie", 2, []),
])
def test_ann_and_mal_theme_lines(line, title, artist, num, aliases):
    from music_organizer.metadata.anime import parse_jikan_theme
    t = parse_jikan_theme(line, "OP", "x")
    assert (t.song_title, t.artist, t.number, t.title_aliases) == (title, artist, num, aliases)
