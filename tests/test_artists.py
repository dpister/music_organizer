import pytest

from music_organizer.metadata.artists import finalize, normalize_artist_field, split_artists


@pytest.mark.parametrize("raw, expected", [
    ("Masayuki Suzuki ft. Airi Suzuki", "Masayuki Suzuki, Airi Suzuki"),
    ("Camellia feat. Reol", "Camellia, Reol"),
    ("SawanoHiroyuki[nZk] Feat. Tielle & Gemie", "SawanoHiroyuki[nZk], Tielle & Gemie"),
    ("A featuring B, C", "A, B, C"),
    ("Sayuri x Mafumafu", "Sayuri, Mafumafu"),
    ("MYTH & ROID", "MYTH & ROID"),          # band names with & stay intact
    ("Ari Ozawa, Natsuki Aikawa, & Mayuka Nomura", "Ari Ozawa, Natsuki Aikawa, Mayuka Nomura"),  # last of a list
    ("A, B, and C", "A, B, C"),
    ("& Mayuka Nomura", "& Mayuka Nomura"),  # alone: nothing says it's a list
    ("AC/DC", "AC/DC"),
    ("Ayase / YOASOBI", "Ayase, YOASOBI"),
    ("LiSA, LiSA", "LiSA"),
    ("", ""),
])
def test_normalize_artist_field(raw, expected):
    assert normalize_artist_field(raw) == expected


def test_split_ampersand_only_on_request():
    assert split_artists("Porter Robinson & Madeon", split_ampersand=True) == ["Porter Robinson", "Madeon"]


@pytest.mark.parametrize("artist, title, variant, exp_artist, exp_title", [
    ("", "Senpai (feat. Hentai Dude)", "original", "Hentai Dude", "Senpai"),
    ("Porter Robinson", "Shelter (Zedd Remix)", "remix", "Porter Robinson, Zedd", "Shelter (Zedd Remix)"),
    ("", "ECHO feat. Gumi [ dj-Jo Remix ]", "remix", "Gumi, dj-Jo", "ECHO (dj-Jo Remix)"),
    ("Reol", "LUVORATORRRRRY! feat. nqrse", "original", "Reol, nqrse", "LUVORATORRRRRY!"),
    ("LiSA", "Gurenge", "original", "LiSA", "Gurenge"),
])
def test_finalize(artist, title, variant, exp_artist, exp_title):
    assert finalize(artist, title, variant) == (exp_artist, exp_title)


@pytest.mark.parametrize("raw, expected", [
    ("MAN WITH A MISSION", "MAN WITH A MISSION"),
    ("Sayuri 『Sanketsu-girl』", "Sayuri"),
    ("A (with B)", "A, B"),
])
def test_names_that_look_like_separators(raw, expected):
    assert normalize_artist_field(raw) == expected


def test_ampersand_group_merges_with_separately_listed_members():
    from music_organizer.metadata.artists import merge_ampersand_groups
    assert merge_ampersand_groups(["SawanoHiroyuki[nZk]", "Tielle & Gemie", "Tielle", "Gemie"]) == \
        ["SawanoHiroyuki[nZk]", "Tielle", "Gemie"]
    assert merge_ampersand_groups(["SawanoHiroyuki[nZk]", "Tielle & Gemie", "Gemie"]) == \
        ["SawanoHiroyuki[nZk]", "Tielle & Gemie"]
    assert merge_ampersand_groups(["MYTH & ROID"]) == ["MYTH & ROID"]


@pytest.mark.parametrize("raw, expected", [
    # character songs: the characters are credited, their voice actors aren't
    ("桜島麻衣(CV:瀬戸麻沙美)", "桜島麻衣"),
    ("桜島麻衣、古賀朋絵(CV:瀬戸麻沙美、東山奈央)", "桜島麻衣, 古賀朋絵"),
    ("Mai Sakurajima (CV: Asami Seto), Tomoe Koga (CV: Nao Toyama)", "Mai Sakurajima, Tomoe Koga"),
    ("双葉理央（CV：種﨑敦美）", "双葉理央"),
    ("TrySail, 桜島麻衣 (CV. 瀬戸麻沙美)", "TrySail, 桜島麻衣"),
    ("(CV: Asami Seto)", "Asami Seto"),  # nobody else is named
    ("CVS (Remix)", "CVS (Remix)"),
])
def test_character_credits_drop_the_voice_actors(raw, expected):
    assert normalize_artist_field(raw) == expected


def test_character_mask_for_database_credits():
    from music_organizer.metadata.artists import character_mask
    group = ["、", "、", "(CV:", "、", "、", ")"]  # A、B、C(CV:x、y、z)
    assert character_mask(group) == [True, True, True, False, False, False]
    pairs = ["(CV:", ")、", "（CV：", "）"]  # A(CV:x)、B（CV：y）
    assert character_mask(pairs) == [True, False, True, False]
    assert character_mask([" & ", ""]) == [True, True]
