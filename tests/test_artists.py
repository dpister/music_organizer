import pytest

from music_organizer.metadata.artists import finalize, normalize_artist_field, split_artists


@pytest.mark.parametrize("raw, expected", [
    ("Masayuki Suzuki ft. Airi Suzuki", "Masayuki Suzuki, Airi Suzuki"),
    ("Camellia feat. Reol", "Camellia, Reol"),
    ("SawanoHiroyuki[nZk] Feat. Tielle & Gemie", "SawanoHiroyuki[nZk], Tielle & Gemie"),
    ("A featuring B, C", "A, B, C"),
    ("Sayuri x Mafumafu", "Sayuri, Mafumafu"),
    ("MYTH & ROID", "MYTH & ROID"),          # band names with & stay intact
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
