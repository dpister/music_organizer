import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from music_organizer.db.models import Alias, Playlist, PlaylistEntry, Source, Track
from music_organizer.metadata import musicdb
from music_organizer.metadata.musicdb import DbCandidate
from music_organizer.services import aliases, matching
from music_organizer.services.matching import check_track
from music_organizer.services.naming import detect


def _start(session):
    """What app start does to names: the one-time fixes, then the tidying."""
    from music_organizer.db import migrations
    migrations.run(session)
    aliases.tidy(session)


def test_aliases_canonical_and_names(session):
    aliases.add(session, "artist", "Kenshi Yonezu", ["米津玄師", "Yonezu Kenshi"], "test")
    assert aliases.canonical(session, "artist", "米津玄師") == "Kenshi Yonezu"
    assert aliases.canonical(session, "artist", "kenshi  yonezu") == "Kenshi Yonezu"  # spacing/case don't matter
    assert set(aliases.names(session, "artist", "米津玄師")) == {"Kenshi Yonezu", "米津玄師", "Yonezu Kenshi"}
    aliases.add(session, "artist", "Someone Else", ["米津玄師"])  # first canonical wins
    assert aliases.canonical(session, "artist", "米津玄師") == "Kenshi Yonezu"


def test_detect_uses_aliases_cleans_artists_and_playlist_category(env, session):
    aliases.add(session, "artist", "Kenshi Yonezu", ["米津玄師"])
    aliases.add(session, "series", "Shingeki no Kyojin", ["Attack on Titan"])
    d = detect("米津玄師 feat. Someone - Lemon", "", env, session, default_category="Anime")
    assert (d.values["artist"], d.values["title"], d.values["category"]) == ("Kenshi Yonezu, Someone", "Lemon", "Anime")
    d = detect("Attack on Titan Opening 1 (Guren no Yumiya)", "", env, session, default_category="Music")
    assert (d.values["series"], d.values["category"]) == ("Shingeki No Kyojin", "Anime")  # strong signal wins


@pytest.fixture
def jp_track(session):
    t = Track(title="Zenryoku Summer!", artist="angela")
    session.add(t)
    session.flush()
    s = Source(track_id=t.id, external_id="x", url="u", title="angela - 全力☆Summer!", duration=234)
    session.add(s)
    session.flush()
    t.preferred_source_id = s.id
    aliases.add(session, aliases.title_kind(t), "Zenryoku Summer!", ["全力☆Summer!"])
    session.commit()
    return t


def test_japanese_store_match_keeps_romaji_and_learns_names(env, session, jp_track, monkeypatch):
    calls = []

    def us(title, artist):
        calls.append(("us", title))
        return []

    def jp(title, artist):
        calls.append(("jp", title))
        return [DbCandidate("iTunes JP", "itunes:1", "u", "全力☆Summer!", "アンジェラ", 234.0,
                            artists=["アンジェラ"], cover_url="c")]
    monkeypatch.setattr(musicdb, "PROVIDERS", [us])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [jp])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    aliases.add(session, "artist", "angela", ["アンジェラ"])
    assert check_track(session, jp_track, env) == "matched"
    assert ("jp", "全力☆Summer!") in calls  # searched with the Japanese title
    assert (jp_track.title, jp_track.artist) == ("Zenryoku Summer!", "angela")  # romaji kept


def test_match_rebuilds_artist_list_keeping_featured(env, session, monkeypatch):
    t = Track(title="Flashback", artist="Camellia, Reol")
    session.add(t)
    session.commit()
    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda ti, a: [DbCandidate("Deezer", "d:1", "u", "FLASHBACK", "Camellia")]])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    check_track(session, t, env)
    assert t.artist == "Camellia, Reol"  # Deezer only lists the main artist: Reol stays


def test_names_page_and_playlist_category(env, session):
    t = Track(title="Song", category="Game")
    session.add(t)
    pl = Playlist(name="Anime songs")
    session.add(pl)
    session.flush()
    session.add(PlaylistEntry(playlist_id=pl.id, track_id=t.id, position=1))
    session.commit()
    from music_organizer.app import app
    with TestClient(app) as client:
        client.post("/names", data={"kind": "artist", "canonical": "Kenshi Yonezu", "name": "米津玄師"})
        assert "米津玄師" in client.get("/names?kind=artist").text
        client.post(f"/playlists/{pl.id}/category", data={"category": "Anime", "apply": "true"})
    session.expire_all()
    assert session.get(Track, t.id).category == "Anime"
    assert session.get(Playlist, pl.id).default_category == "Anime"
    assert session.exec(select(Alias).where(Alias.name == "米津玄師")).one().canonical == "Kenshi Yonezu"


def test_startup_cleans_up_old_artist_fields(env, session):
    from music_organizer import app as app_module
    t = Track(title="Senpai (feat. Hentai Dude)", artist="A ft. B")
    session.add(t)
    session.commit()
    assert app_module.artist_cleanup_needed(session) == [t.id]
    class FakeCtx:
        def progress(self, *a):
            pass
    app_module.job_artist_cleanup(FakeCtx(), [t.id])
    session.expire_all()
    t = session.get(Track, t.id)
    assert (t.artist, t.title) == ("A, B, Hentai Dude", "Senpai")


def test_an_undone_cleanup_is_not_done_again_at_start(env, session):
    from music_organizer import app as app_module
    from music_organizer.db.models import Action
    from music_organizer.services import history
    t = Track(title="Song", artist="A ft. B")
    session.add(t)
    session.commit()

    class FakeCtx:
        def progress(self, *a):
            pass
    app_module.job_artist_cleanup(FakeCtx(), [t.id])
    session.expire_all()
    history.undo(session, session.exec(select(Action).where(Action.key == "cleanup")).one())
    session.commit()
    assert session.get(Track, t.id).artist == "A ft. B"
    assert app_module.artist_cleanup_needed(session) == []  # you undid it: it stays as you put it back
    session.get(Track, t.id).artist = "C ft. D"  # (as an older version stored it)
    session.commit()
    assert app_module.artist_cleanup_needed(session) == [t.id]  # other names: cleaned up again


def test_artist_cleanup_changes_a_locked_artist_and_keeps_the_lock(env, session):
    from music_organizer import app as app_module
    t = Track(title="Song", artist="A ft. B", locked_fields=["artist"])
    session.add(t)
    session.commit()

    class FakeCtx:
        def progress(self, *a):
            pass
    app_module.job_artist_cleanup(FakeCtx(), [t.id])
    session.expire_all()
    t = session.get(Track, t.id)
    assert (t.artist, t.locked_fields, t.db_dirty) == ("A, B", ["artist"], False)


def test_same_artist_two_spellings_is_listed_once_in_library_spelling(env, session, monkeypatch):
    aliases.add(session, "artist", "Reol", ["REOL"])
    t = Track(title="New Type Tokyo", artist="Reol")
    t2 = Track(title="LIFE", artist="Rude-alpha")
    session.add_all([t, t2])
    session.commit()
    results = {"New Type Tokyo": [DbCandidate("iTunes", "i:1", "u", "New Type Tokyo", "REOL")],
               "LIFE": [DbCandidate("Deezer", "d:2", "u", "LIFE", "Rude-α")]}
    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda ti, a: results[ti]])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    check_track(session, t, env)
    check_track(session, t2, env)
    assert t.artist == "Reol"
    assert t2.artist == "Rude-alpha"
    assert aliases.canonical(session, "artist", "Rude-α") == "Rude-alpha"


def test_musicbrainz_romanized_sort_name():
    from music_organizer.metadata.musicdb import _mb_latin_name
    assert _mb_latin_name({"name": "福田真太", "artist": {"sort-name": "Fukuda, Shinta"}}) == "Shinta Fukuda"
    assert _mb_latin_name({"name": "LiSA", "artist": {"sort-name": "LiSA"}}) == "LiSA"


def test_artist_junk_removed():
    from music_organizer.metadata.artists import normalize_artist_field
    assert normalize_artist_field("蒼井翔太 /") == "蒼井翔太"
    assert normalize_artist_field("獅白ぼたん【original】") == "獅白ぼたん"


def test_guess_is_corrected_by_database_but_lock_is_not(env, session, monkeypatch):
    from music_organizer.services.edits import set_field
    t = Track(title="Gurenge", artist="")
    t2 = Track(title="Homura", artist="")
    session.add_all([t, t2])
    session.commit()
    set_field(session, t, "artist", "Lisa", lock=False)   # typed as a guess
    set_field(session, t2, "artist", "Lisa", lock=True)   # typed and locked
    session.commit()
    monkeypatch.setattr(musicdb, "PROVIDERS",
                        [lambda ti, a: [DbCandidate("Deezer", f"d:{ti}", "u", ti, "LiSA")]])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    check_track(session, t, env)
    check_track(session, t2, env)
    assert t.artist == "LiSA" and "artist" not in t.locked_fields
    assert t2.artist == "Lisa" and "artist" in t2.locked_fields


def test_store_title_replaces_a_japanese_title(env, session, monkeypatch):
    """The Western store's title of the same recording, as the store writes it."""
    from music_organizer.services import anime_info
    t = Track(title="サイサキ", artist="Reol")
    session.add(t)
    session.commit()
    store = [DbCandidate("Deezer", "d1", "u", "SAISAKI (Live)", "Reol", 230.0),  # another version
             DbCandidate("Deezer", "d2", "u", "Kissaki", "Reol", 217.0),  # another song
             DbCandidate("Deezer", "d3", "u", "SAISAKI", "Reol", 217.0)]
    monkeypatch.setattr(anime_info, "STORE_SEARCHES", lambda title: [(lambda q, a: store, title)])
    assert anime_info.store_title(session, t, 216.5) == "SAISAKI"
    assert anime_info.store_title(session, t, 240.0) == ""  # another length: not the same recording


def test_store_title_must_read_like_the_japanese_title(env, session, monkeypatch):
    """Only a title that reads like the Japanese one counts: '紅蓮華' (machine reading 'guren hana') is not
    replaced by the store's 'Gurenge', '行方知れず' never by 'missing'."""
    from music_organizer.services import anime_info
    t = Track(title="紅蓮華", artist="LiSA")
    session.add(t)
    session.commit()
    store = [DbCandidate("iTunes", "i1", "u", "Gurenge", "LiSA", 236.0)]
    monkeypatch.setattr(anime_info, "STORE_SEARCHES", lambda title: [(lambda q, a: store, title)])
    assert anime_info.store_title(session, t, 236.5) == ""

def test_native_name_with_latin_in_brackets_becomes_the_latin_name(env, session):
    from music_organizer.services import anime_info
    assert anime_info._latin_artist(session, "美波 (Minami)", "") == "Minami"
    assert anime_info._latin_artist(session, "deadman 死人", "") == "deadman 死人"


def test_junk_artist_groups_are_not_learned_and_are_tidied(env, session):
    from music_organizer.db.models import Alias
    from music_organizer.services import aliases
    junk = "(Attack on Titan anime theme) - 進撃の巨人 YOSHIKI"
    assert aliases.add(session, "artist", junk, ["YOSHIKI"], "iTunes") == 0
    session.add(Alias(kind="artist", canonical=junk, name="YOSHIKI", name_key="yoshiki", source="iTunes"))
    session.commit()
    _start(session)
    assert aliases.canonical(session, "artist", "YOSHIKI") is None


def test_a_known_japanese_name_inside_a_longer_one(env, session):
    from music_organizer.services import aliases, anime_info
    aliases.add(session, "artist", "Sayuri", ["さユり"], "YouTube title")
    assert anime_info._latin_artist(session, "酸欠少女さユり", "") == "Sayuri"


def test_a_mixed_name_never_goes_under_a_legal_name(env, session):
    from music_organizer.services import aliases
    assert not aliases.same_artist_name("deadman 死人", "Noah Ryan Murphy")
    assert aliases.same_artist_name("deadman 死人", "deadman")
    aliases.add(session, "artist", "Noah Ryan Murphy", ["deadman 死人"], "MusicBrainz")
    assert aliases.canonical(session, "artist", "deadman 死人") is None


# ---------------- one group per name; merge and split ----------------

def _group(session, kind, canon):
    return {a.name for a in session.exec(select(Alias).where(Alias.kind == kind, Alias.canonical == canon))}


def test_a_library_name_that_is_already_a_name_joins_that_group(session):
    """AnisongDB gives the romaji name first and the English one later: one group, not two."""
    aliases.add(session, "series", "Kuroshitsuji", ["Black Butler"], "AnisongDB")
    aliases.add(session, "series", "Black Butler", ["黒執事", "Kuroshitsuzi"], "AnisongDB")
    assert _group(session, "series", "Kuroshitsuji") == {"Kuroshitsuji", "Black Butler", "黒執事", "Kuroshitsuzi"}
    assert _group(session, "series", "Black Butler") == set()


def test_long_vowels_are_one_name_for_series_but_only_a_hint_for_artists(session):
    aliases.add(session, "series", "Monster Musume: Everyday Life With Monster Girls",
                ["Monster Musume no Iru Nichijō"], "Anime News Network")
    aliases.add(session, "series", "Monster Musume No Iru Nichijou", ["MonMusu"], "AnisongDB")
    assert aliases.canonical(session, "series", "MonMusu") == "Monster Musume: Everyday Life With Monster Girls"
    assert aliases.loose_key("ライト") != aliases.loose_key("Right")  # no readings: only Latin long vowels
    aliases.add(session, "artist", "Aoi Yuki", ["悠木碧"], "MusicBrainz")
    aliases.add(session, "artist", "Aoi Yūki", ["Aoi Yuuki"], "AnisongDB")  # 'Yuki' and 'Yuuki' are different names
    assert aliases.canonical(session, "artist", "Aoi Yūki") == "Aoi Yūki"
    assert [(a, b) for a, b, _ in aliases.hints(session, "artist")] == [("Aoi Yuki", "Aoi Yūki")]
    aliases.not_same(session, "artist", "Aoi Yuki", "Aoi Yūki")
    assert aliases.hints(session, "artist") == []


def test_a_credit_of_several_artists_is_never_a_name_of_one(session):
    assert aliases.add(session, "artist", "SawanoHiroyuki[nZk]:Tielle & Gemie", ["R!N"], "AnisongDB") == 0
    aliases.add(session, "artist", "Konomi Suzuki", ["Koi to Producer featuring Konomi Suzuki", "鈴木このみ"], "AnisongDB")
    assert _group(session, "artist", "Konomi Suzuki") == {"Konomi Suzuki", "鈴木このみ"}
    aliases.add(session, "artist", "MYTH & ROID", ["MYTH&ROID"], "Deezer")  # '&' is part of names
    assert aliases.canonical(session, "artist", "MYTH&ROID") == "MYTH & ROID"
    # learned before the rule: forgotten at app start
    session.add(Alias(kind="artist", canonical="SawanoHiroyuki[nZk]: Tielle & Gemie", name="SawanoHiroyuki[nZk]",
                      name_key=aliases.key("SawanoHiroyuki[nZk]"), source="iTunes"))
    session.commit()
    _start(session)
    assert aliases.canonical(session, "artist", "SawanoHiroyuki[nZk]") is None


def test_a_name_listed_under_two_groups_is_a_hint_and_merge_joins_them(env, session):
    aliases.add(session, "series", "Erased", ["僕だけがいない街"], "AniList")
    aliases.add(session, "series", "Boku Dake Ga Inai Machi", ["僕だけがいない街", "Bokumachi"], "AnisongDB")
    assert [(a, b) for a, b, _ in aliases.hints(session, "series")] == [("Boku Dake Ga Inai Machi", "Erased")]
    t = Track(title="Re:Re:", series="Boku Dake Ga Inai Machi")
    locked = Track(title="Sore wa Chiisana Hikari no You na", series="Boku Dake Ga Inai Machi", locked_fields=["series"])
    session.add_all([t, locked])
    session.commit()
    assert aliases.merge(session, "series", "Boku Dake Ga Inai Machi", "nothing known") is None
    changed = aliases.merge(session, "series", "Boku Dake Ga Inai Machi", "僕だけがいない街")  # any name of the other
    assert [x.series for x in changed] == ["Erased"] and locked.series == "Boku Dake Ga Inai Machi"
    assert _group(session, "series", "Erased") == {"Erased", "僕だけがいない街", "Boku Dake Ga Inai Machi", "Bokumachi"}
    assert aliases.hints(session, "series") == []


def test_split_makes_an_own_name_that_never_comes_back(env, session):
    aliases.add(session, "artist", "Hiroyuki Sawano", ["SawanoHiroyuki", "SawanoHiroyuki[nZk]"], "MusicBrainz")
    named = Track(title="aLIEz", artist="Hiroyuki Sawano, mizuki")
    other = Track(title="Blumenkranz", artist="Hiroyuki Sawano")
    session.add_all([named, other])
    session.flush()
    session.add(Source(track_id=named.id, external_id="a", url="u", title="SawanoHiroyuki[nZk]:mizuki - aLIEz"))
    session.add(Source(track_id=other.id, external_id="b", url="u", title="Kill la Kill OST - Blumenkranz"))
    session.commit()
    nzk = session.exec(select(Alias).where(Alias.name == "SawanoHiroyuki[nZk]")).one()
    assert aliases.split(session, nzk.id) == [named.id]  # the song this name named is searched again
    assert aliases.canonical(session, "artist", "SawanoHiroyuki[nZk]", manual_only=True) == "SawanoHiroyuki[nZk]"
    aliases.add(session, "artist", "SawanoHiroyuki", ["SawanoHiroyuki[nZk]"], "iTunes")  # a database says so again
    assert matching.library_artist(session, "SawanoHiroyuki[nZk]") == ""  # the word rule doesn't either
    assert aliases.canonical(session, "artist", "SawanoHiroyuki[nZk]") == "SawanoHiroyuki[nZk]"
    assert aliases.hints(session, "artist") == []


def test_a_removed_name_is_not_learned_again_until_you_add_it(session):
    song = aliases.title_kind(1)
    aliases.add(session, song, "Gurenge", ["Red Lotus"], "Deezer")
    aliases.remove(session, session.exec(select(Alias).where(Alias.name == "Red Lotus")).one().id)
    session.flush()
    assert aliases.add(session, song, "Gurenge", ["Red Lotus", "紅蓮華"], "Deezer") == 1
    assert aliases.canonical(session, song, "Red Lotus") is None
    aliases.add(session, song, "Gurenge", ["Red Lotus"], "manual")
    assert aliases.canonical(session, song, "Red Lotus") == "Gurenge"


def test_the_same_person_rule_is_remembered_as_a_guess(env, session):
    aliases.add(session, "artist", "SawanoHiroyuki", ["澤野弘之"], "YouTube title")
    session.add(Track(title="Blumenkranz", artist="Hiroyuki Sawano"))
    session.commit()
    assert matching.library_artist(session, "SawanoHiroyuki") == "Hiroyuki Sawano"
    assert _group(session, "artist", "Hiroyuki Sawano") == {"Hiroyuki Sawano", "SawanoHiroyuki", "澤野弘之"}
    assert session.exec(select(Alias).where(Alias.name == "SawanoHiroyuki")).one().guess
    d = detect("SawanoHiroyuki - Layers", "", env, session)  # a new video gets the library name at once
    assert d.values["artist"] == "Hiroyuki Sawano"


def test_startup_joins_two_groups_for_one_name_under_the_name_the_songs_use(env, session):
    def row(canon, name, source="AnisongDB"):
        session.add(Alias(kind="series", canonical=canon, name=name, name_key=aliases.key(name), source=source))
    row("Kuroshitsuji", "Kuroshitsuji"), row("Kuroshitsuji", "Black Butler"), row("Black Butler", "黒執事")
    row("To LOVE-Ru", "To LOVE-Ru"), row("To Love Ru", "とらぶる")
    session.add_all([Track(title="Monochrome no Kiss", series="Black Butler"), Track(title="Forever We Can Make It!", series="To Love Ru")])
    session.commit()
    assert aliases.tidy(session) and not aliases.tidy(session)
    assert _group(session, "series", "Black Butler") == {"Kuroshitsuji", "Black Butler", "黒執事"}
    assert _group(session, "series", "To Love Ru") == {"To LOVE-Ru", "とらぶる"}
    assert session.exec(select(Track.series)).all() == ["Black Butler", "To Love Ru"]  # never a song


def test_names_page_merge_split_and_not_the_same(env, session, monkeypatch):
    from music_organizer import app as app_module
    aliases.add(session, "artist", "Aoi Yuki", ["悠木碧"], "MusicBrainz")
    aliases.add(session, "artist", "Aoi Yūki", ["Aoi Yuuki"], "AnisongDB")
    t = Track(title="Song", artist="Aoi Yūki")
    session.add(t)
    session.flush()
    session.add(Source(track_id=t.id, external_id="x", url="u", title="悠木碧 - Song"))
    session.commit()
    queued = []
    monkeypatch.setattr(app_module.jobs, "submit_tracks", lambda kind, label, fn, ids, *a: queued.append((kind, ids)))
    monkeypatch.setattr(app_module, "request_export", lambda: None)
    with TestClient(app_module.app) as client:
        page = client.get("/names?kind=artist").text
        assert "Possibly the same" in page and "Merge as “Aoi Yuki”" in page
        client.post("/names/merge", data={"kind": "artist", "source": "Aoi Yūki", "target": "Aoi Yuki"})
        session.expire_all()
        assert session.get(Track, t.id).artist == "Aoi Yuki"
        assert "Possibly the same" not in client.get("/names?kind=artist").text
        native = session.exec(select(Alias).where(Alias.name == "悠木碧")).one()
        client.post(f"/names/{native.id}/split", data={"kind": "artist"})
    session.expire_all()
    assert [q for q in queued if q[0] == "check"] == [("check", [t.id])]  # (and its file, renamed)
    assert aliases.canonical(session, "artist", "悠木碧") == "悠木碧"


def test_a_library_name_alone_is_not_stored_and_a_group_can_be_forgotten(env, session):
    """'Noah Ryan Murphy': its only other name was refused, so there is nothing to remember."""
    assert aliases.add(session, "artist", "Noah Ryan Murphy", ["deadman 死人"], "MusicBrainz") == 0
    assert aliases.add(session, aliases.title_kind(1), "Gurenge", [], "Deezer") == 0
    session.add(Alias(kind="title", canonical="Layers", name="Layers", name_key="layers", source="AcoustID"))
    assert aliases.add(session, "artist", "Reol", ["REOL"], "Deezer") == 1  # the spelling new songs get
    aliases.add(session, "artist", "angela", ["アンジェラ"], "AnisongDB")
    session.commit()
    _start(session)
    session.commit()
    assert sorted(a.name for a in session.exec(select(Alias))) == ["Reol", "angela", "アンジェラ"]
    from music_organizer.app import app
    with TestClient(app) as client:
        client.post("/names/forget", data={"kind": "artist", "canonical": "angela"})
    session.expire_all()
    assert [a.name for a in session.exec(select(Alias))] == ["Reol"]


def test_change_spelling_overrides_or_adds_and_chooses(env, session):
    aliases.add(session, "artist", "Reol", ["れをる"], "MusicBrainz")
    aliases.add(session, "artist", "Giga", ["Giga P"], "MusicBrainz")
    t, locked = Track(title="No title", artist="Reol, Giga"), Track(title="LUVORATORRRRRY!", artist="Reol", locked_fields=["artist"])
    session.add_all([t, locked])
    session.commit()
    changed = aliases.respell(session, "artist", "Reol", "REOL")  # only the capitalization: the spelling is replaced
    assert [x.artist for x in changed] == ["REOL, Giga"] and locked.artist == "Reol"
    assert _group(session, "artist", "REOL") == {"REOL", "れをる"} and _group(session, "artist", "Reol") == set()
    assert aliases.canonical(session, "artist", "reol", manual_only=True) == "REOL"
    aliases.respell(session, "artist", "REOL", "Reoru")  # a different name: added and chosen
    assert _group(session, "artist", "Reoru") == {"REOL", "Reoru", "れをる"} and t.artist == "Reoru, Giga"
    aliases.respell(session, "artist", "Giga", "GigaP")  # another name of the group, written another way
    assert _group(session, "artist", "GigaP") == {"Giga", "GigaP"}
    assert aliases.other_group(session, "artist", "GigaP", "れをる") == "Reoru"  # the page asks first
    assert aliases.other_group(session, "artist", "GigaP", "giga") is None
    aliases.respell(session, "artist", "GigaP", "れをる")  # a name of another group: the groups are the same
    assert _group(session, "artist", "れをる") == {"REOL", "Reoru", "れをる", "Giga", "GigaP"}


def test_my_corrections_tab_lists_your_decisions_and_undoes_them(env, session):
    aliases.add(session, "artist", "Hiroyuki Sawano", ["SawanoHiroyuki[nZk]", "Noah"], "MusicBrainz")
    aliases.add(session, "series", "Erased", ["Bokumachi"], "AniList")
    aliases.add(session, "series", "Boku Dake Ga Inai Machi", ["Bokumachi"], "AnisongDB")  # a hint, not a decision
    aliases.split(session, session.exec(select(Alias).where(Alias.name == "SawanoHiroyuki[nZk]")).one().id)
    aliases.remove(session, session.exec(select(Alias).where(Alias.name == "Noah")).one().id)
    session.commit()
    assert aliases.corrections(session) == ([("artist", "Hiroyuki Sawano", "SawanoHiroyuki[nZk]")],
                                        [("artist", "Noah", "Hiroyuki Sawano")])
    from music_organizer.app import app
    with TestClient(app) as client:
        page = client.get("/names?kind=corrections").text
        assert "Names kept apart" in page and "Forbidden names" in page and "Noah" in page and "Erased" not in page
        client.post("/names/allow", data={"kind": "artist", "one": "Hiroyuki Sawano", "other": "SawanoHiroyuki[nZk]"})
        client.post("/names", data={"kind": "artist", "canonical": "Hiroyuki Sawano", "name": "Noah"})
        client.post("/names/spelling", data={"kind": "artist", "canonical": "Hiroyuki Sawano", "name": "Hiroyuki SAWANO"})
    session.expire_all()
    assert aliases.corrections(session) == ([], [])
    assert aliases.canonical(session, "artist", "Noah") == "Hiroyuki SAWANO"
    # undone: the two are suggested again (the same words)
    assert [(a, b) for a, b, _ in aliases.hints(session, "artist")] == [("Hiroyuki SAWANO", "SawanoHiroyuki[nZk]")]


def test_same_words_in_another_order_are_suggested(session):
    aliases.add(session, "artist", "Hatsune Miku", ["初音ミク"], "MusicBrainz")
    aliases.add(session, "artist", "Miku Hatsune", ["MIKU HATSUNE"], "MusicBrainz")
    assert [(a, b) for a, b, _ in aliases.hints(session, "artist")] == [("Hatsune Miku", "Miku Hatsune")]


def test_a_title_group_is_named_after_the_title_the_song_shows(env, session):
    from music_organizer.services.edits import set_field
    video = "'サイサキ / Saisaki' Music Video"
    t = Track(title=video, artist="Reol")
    session.add(t)
    session.commit()
    song = aliases.title_kind(t)
    aliases.add(session, song, video, ["サイサキ"], "AcoustID")
    aliases.add(session, song, video, ["SAISAKI"], "iTunes")
    set_field(session, t, "title", "Saisaki", origin="database")  # also another capitalization of a known name
    assert _group(session, song, "Saisaki") == {video, "サイサキ", "Saisaki"}
    star = session.exec(select(Alias).where(Alias.name == "サイサキ")).one()
    aliases.prefer(session, star.id)  # your choice stays
    t.locked_fields = ["title"]
    set_field(session, t, "title", "SAISAKI", origin="manual")
    assert aliases.canonical(session, song, "Saisaki") == "サイサキ"


def test_change_spelling_asks_before_it_merges_two_groups(env, session):
    aliases.add(session, "artist", "Hatsune Miku", ["初音ミク"], "MusicBrainz")
    aliases.add(session, "artist", "Miku Hatsune", ["MIKU"], "MusicBrainz")
    session.commit()
    from music_organizer.app import app
    with TestClient(app, follow_redirects=False) as client:
        data = {"kind": "artist", "canonical": "Miku Hatsune", "name": "初音ミク"}
        r = client.post("/names/spelling", data=data, headers={"referer": "http://testserver/names?kind=artist&q=miku"})
        assert r.headers["location"].startswith("/names?kind=artist&q=miku&ask=Miku+Hatsune&ask_name=")
        page = client.get(r.headers["location"]).text
        assert "Merge the two?" in page and "is already a name of <strong>Hatsune Miku</strong>" in page
        session.expire_all()
        assert aliases.canonical(session, "artist", "Miku Hatsune") == "Miku Hatsune"  # nothing happened yet
        r = client.post("/names/spelling", data={**data, "confirmed": "1"},
                        headers={"referer": "http://testserver" + r.headers["location"]})
        assert r.headers["location"] == "/names?kind=artist&q=miku"  # not asked again
    session.expire_all()
    assert aliases.canonical(session, "artist", "Hatsune Miku") == "初音ミク"


def test_is_also_called_asks_before_it_takes_a_name_from_another_group(env, session, monkeypatch):
    from music_organizer import app as app_module
    monkeypatch.setattr(app_module, "request_export", lambda: None)
    aliases.add(session, "artist", "Hatsune Miku", ["初音ミク", "Miku"], "MusicBrainz")
    aliases.add(session, "artist", "Kasane Teto", ["重音テト"], "MusicBrainz")
    t = Track(title="Song", artist="Hatsune Miku")
    session.add(t)
    session.commit()
    with TestClient(app_module.app, follow_redirects=False) as client:
        move = {"kind": "artist", "canonical": "Kasane Teto", "name": "Miku"}
        r = client.post("/names", data=move)
        assert "ask_how=add" in r.headers["location"] and "Move the name?" in client.get(r.headers["location"]).text
        session.expire_all()
        assert aliases.canonical(session, "artist", "Miku") == "Hatsune Miku"  # nothing happened yet
        client.post("/names", data={**move, "confirmed": "1"})  # another name of the group: only it moves
        merge = {"kind": "artist", "canonical": "Kasane Teto", "name": "Hatsune Miku"}
        r = client.post("/names", data=merge)
        assert "Merge the two?" in client.get(r.headers["location"]).text
        client.post("/names", data={**merge, "confirmed": "1"})  # its library name: the groups merge
    session.expire_all()
    assert _group(session, "artist", "Kasane Teto") == {"Kasane Teto", "重音テト", "Miku", "Hatsune Miku", "初音ミク"}
    assert session.get(Track, t.id).artist == "Kasane Teto"


def test_a_new_title_joins_the_group_of_the_title_the_song_had(env, session):
    """The video says '【Ado】うっせぇわ', the fingerprint 'うっせぇわ', the romaji step 'Usseewa': one group, named
    after what the song shows. A name two songs share is a name of each ('S3RL')."""
    song = aliases.title_kind(1)
    aliases.add(session, song, "うっせぇわ", ["【Ado】うっせぇわ"], "AcoustID", guess=True)
    aliases.add(session, song, "Usseewa", ["うっせぇわ"], "YouTube title", guess=True)
    assert _group(session, song, "Usseewa") == {"Usseewa", "うっせぇわ", "【Ado】うっせぇわ"}
    aliases.add(session, aliases.title_kind(2), "MTC (DJ edit)", ["S3RL"], "AcoustID")
    aliases.add(session, aliases.title_kind(3), "Hentai", ["S3RL"], "AcoustID")
    assert aliases.canonical(session, aliases.title_kind(2), "S3RL") == "MTC (DJ edit)"
    assert aliases.canonical(session, aliases.title_kind(3), "S3RL") == "Hentai"


def test_startup_gives_old_title_groups_to_their_song_and_every_group_its_own_row(env, session):
    from music_organizer.db.models import ChangeLog
    t = Track(title="Kura Kura", artist="Ado")
    session.add(t)
    session.flush()
    session.add(ChangeLog(track_id=t.id, field="title", old_value="【Ado】クラクラ", new_value="クラクラ", origin="database"))
    for name in ("クラクラ", "【Ado】クラクラ"):
        session.add(Alias(kind="title", canonical="クラクラ", name=name, name_key=aliases.key(name), source="AcoustID"))
    session.add(Alias(kind="artist", canonical="AkoRiko", name="あこりこ", name_key="あこりこ", source="MusicBrainz"))
    session.commit()
    assert aliases.other_group(session, "artist", "ANRI", "akoriko") == "AkoRiko"  # even before the repair
    _start(session)
    assert _group(session, aliases.title_kind(t), "Kura Kura") == {"Kura Kura", "クラクラ", "【Ado】クラクラ"}
    assert _group(session, "artist", "AkoRiko") == {"AkoRiko", "あこりこ"}


def test_groups_of_one_anime_are_joined(session):
    """'Noragami Aragoto' learned as its own group: AniList says it is season 2 of 'Noragami', so it joins."""
    aliases.add(session, "series", "Noragami Aragoto", ["ノラガミ ARAGOTO"], "AnimeThemes")
    aliases.tie_series(session, "Noragami Aragoto", 20)
    aliases.add(session, "series", "Noragami", ["ノラガミ", "Noragami Aragoto"], "AniList")
    assert aliases.tie_series(session, "Noragami", 20, ["Noragami Aragoto"], 2) == "Noragami"  # the anime's name
    assert aliases.canonical(session, "series", "ノラガミ ARAGOTO") == "Noragami"
    assert aliases.season_of_name(session, "Noragami Aragoto") == 2
    assert aliases.season_of_name(session, "ノラガミ") is None


def test_groups_of_one_anime_you_kept_apart_stay_apart(session):
    aliases.add(session, "series", "Noragami Aragoto", ["ノラガミ ARAGOTO"], "AnimeThemes")
    aliases.tie_series(session, "Noragami Aragoto", 20)
    aliases.add(session, "series", "Noragami", ["ノラガミ"], "AniList")
    aliases.not_same(session, "series", "Noragami", "Noragami Aragoto")
    aliases.tie_series(session, "Noragami", 20)
    assert aliases.canonical(session, "series", "ノラガミ") == "Noragami"
    assert aliases.canonical(session, "series", "ノラガミ ARAGOTO") == "Noragami Aragoto"


def test_split_out_name_is_not_that_anime_any_more(session):
    aliases.add(session, "series", "Noragami", ["Noragami Aragoto"], "AniList")
    aliases.tie_series(session, "Noragami", 20, ["Noragami Aragoto"], 2)
    row = session.exec(select(Alias).where(Alias.name == "Noragami Aragoto")).one()
    aliases.split(session, row.id)
    assert (row.series_id, row.season) == (None, None)


def test_startup_ties_groups_to_the_anime_of_their_songs(session):
    aliases.add(session, "series", "Shingeki no Kyojin", ["Attack on Titan"], "AniList")
    aliases.add(session, "series", "Shingeki no Kyojin: The Final Season", ["進撃の巨人 The Final Season"], "AniList")
    session.add_all([Track(title="a", series="Shingeki no Kyojin", series_id=16498, category="Anime"),
                     Track(title="b", series="Shingeki no Kyojin", series_id=16498, category="Anime"),
                     Track(title="c", series="Shingeki no Kyojin: The Final Season", series_id=16498,
                           category="Anime")])
    session.flush()
    _start(session)
    # (in the form a series is shown: anime.series_display)
    assert aliases.canonical(session, "series", "進撃の巨人 The Final Season") == "Shingeki No Kyojin"


def test_a_season_name_learned_on_its_own_joins_its_anime(session):
    """A group of its own for a season's name, with no song: AniList names it as season 2 of 'Noragami'."""
    aliases.add(session, "series", "Noragami", ["ノラガミ"], "AniList")
    aliases.tie_series(session, "Noragami", 20)
    aliases.add(session, "series", "Noragami Aragoto", ["ノラガミ ARAGOTO"], "AnimeThemes")
    aliases.add(session, "series", "Some Other Anime", ["Other Season Two"], "AnimeThemes")
    aliases.tie_series(session, "Some Other Anime", 99)
    aliases.tie_series(session, "Noragami", 20, ["Noragami Aragoto", "Other Season Two"], 2)
    assert aliases.canonical(session, "series", "ノラガミ ARAGOTO") == "Noragami"
    assert aliases.season_of_name(session, "Noragami Aragoto") == 2
    assert aliases.canonical(session, "series", "Other Season Two") == "Some Other Anime"  # another anime's name


def test_two_songs_with_one_title_have_names_of_their_own(env, session, monkeypatch):
    """'Again' (Your Lie in April) and 'again' (YUI): learned as one shared group before titles belonged to their
    song. At start each song gets its own; 'アゲイン' goes to the song once called that, a name neither song was
    called goes to both. A spelling change of one never renames the other."""
    from music_organizer import app as app_module
    from music_organizer.db.models import ChangeLog
    monkeypatch.setattr(app_module, "request_export", lambda: None)
    april = Track(title="Again", artist="Masaru Yokoyama")
    yui = Track(title="again", artist="YUI")
    session.add_all([april, yui])
    session.flush()
    session.add(ChangeLog(track_id=april.id, field="title", old_value="アゲイン", new_value="Again", origin="database"))
    for name, source in (("again", "Anime News Network"), ("アゲイン", "store"), ("uwu", "manual")):
        session.add(Alias(kind="title", canonical="again", name=name, name_key=aliases.key(name), source=source))
    session.commit()
    _start(session)
    session.commit()
    assert _group(session, aliases.title_kind(april), "Again") == {"Again", "アゲイン", "uwu"}
    assert _group(session, aliases.title_kind(yui), "again") == {"again", "uwu"}
    assert not list(session.exec(select(Alias).where(Alias.kind == "title")))
    with TestClient(app_module.app) as client:
        client.post("/names/spelling", data={"kind": aliases.title_kind(yui), "canonical": "again", "name": "Again (YUI)"})
    session.expire_all()
    assert (session.get(Track, yui.id).title, session.get(Track, april.id).title) == ("Again (YUI)", "Again")
    assert set(aliases.names(session, aliases.title_kind(april), "Again")) == {"Again", "uwu", "アゲイン"}


def test_a_deleted_song_takes_its_titles_along_and_a_merged_one_gives_them(env, session):
    from music_organizer.services.library import delete_song
    one, two = Track(title="Gurenge", artist="LiSA"), Track(title="紅蓮華", artist="LiSA")
    session.add_all([one, two])
    session.flush()
    aliases.add(session, aliases.title_kind(one), "Gurenge", ["Red Lotus"], "Deezer")
    aliases.add(session, aliases.title_kind(two), "紅蓮華", ["Guren"], "Deezer")
    aliases.move_song(session, two.id, one.id, one.title)
    assert _group(session, aliases.title_kind(one), "Gurenge") == {"Gurenge", "Red Lotus", "紅蓮華", "Guren"}
    delete_song(session, one)
    session.flush()
    assert not list(session.exec(select(Alias)))


def test_names_are_listed_alphabetically_whatever_the_case(env, session):
    for name, other in (("beta", "ベータ"), ("Gamma", "ガンマ"), ("Alpha", "アルファ")):
        aliases.add(session, "artist", name, [other], "MusicBrainz")
    songs = [Track(title="again", artist="YUI"), Track(title="Again", artist="Masaru Yokoyama")]
    session.add_all(songs)
    session.flush()
    for t in songs:
        aliases.add(session, aliases.title_kind(t), t.title, ["アゲイン"], "store")
    session.commit()
    from music_organizer.app import app
    with TestClient(app) as client:
        page = client.get("/names?kind=artist").text
        assert page.index(">Alpha<") < page.index(">beta<") < page.index(">Gamma<")
        page = client.get("/names?kind=title").text
        assert "Masaru Yokoyama" in page and "YUI" in page  # two rows, each with its song
        assert page.index("Masaru Yokoyama") < page.index("YUI")


def test_a_name_is_added_to_the_song_picked_on_the_song_titles_tab(env, session):
    yui, april = Track(title="again", artist="YUI"), Track(title="Again", artist="Masaru Yokoyama")
    session.add_all([yui, april, Track(title="Gurenge", artist="LiSA")])
    session.commit()
    from music_organizer.app import app
    with TestClient(app) as client:
        picks = client.get("/names/songs", params={"song_q": "again"}).text
        assert f'data-track="{yui.id}"' in picks and f'data-track="{april.id}"' in picks and "Gurenge" not in picks
        assert "No song found" in client.get("/names/songs", params={"song_q": "zzzz"}).text
        client.post("/names", data={"kind": "title", "track_id": "", "name": "Nothing"})  # no song picked: nothing
        client.post("/names", data={"kind": "title", "track_id": str(yui.id), "name": "アゲイン"})
        assert 'id="song-name"' in client.get("/names?kind=title").text
    session.expire_all()
    assert _group(session, aliases.title_kind(yui), "again") == {"again", "アゲイン"}
    assert not _group(session, aliases.title_kind(april), "Again")
    assert aliases.canonical(session, aliases.title_kind(yui), "Nothing") is None


def test_a_library_name_without_other_names_says_why_it_is_kept(env, session):
    aliases.add(session, "artist", "Reol", ["REOL"], "Deezer")  # stored for its spelling
    aliases.add(session, "artist", "LiSA", ["Lia"], "AcoustID")
    aliases.split(session, session.exec(select(Alias).where(Alias.name == "Lia")).one().id)
    aliases.add(session, "artist", "angela", ["アンジェラ"], "AnisongDB")
    session.commit()
    from music_organizer.app import app
    with TestClient(app) as client:
        page = client.get("/names?kind=artist").text
    assert ">Reol<" in page and "Kept as the spelling new songs get" in page
    assert "Kept because you said it is not\n        LiSA." in page


def test_one_time_fixes_run_once(session):
    """A migration is recorded as done: an old-style name saved after it is left alone (only old data has it)."""
    from music_organizer.db import migrations
    from music_organizer.db.models import Migration
    migrations.run(session)
    assert set(session.exec(select(Migration.name))) == set(migrations.ONCE)
    session.add(Alias(kind="artist", canonical="Reol", name="れをる", name_key="れをる", source="library"))
    session.flush()
    migrations.run(session)
    assert not session.exec(select(Alias.guess).where(Alias.name == "れをる")).one()


def test_series_names_are_learned_clean(session):
    """A new series group is named as the series is shown; the spelling it came in stays one of its names."""
    aliases.add(session, "series", "OVERLORD III ED/", ["オーバーロード"], "AnimeThemes")
    assert aliases.canonical(session, "series", "OVERLORD III ED/") == "Overlord"
    assert aliases.canonical(session, "series", "オーバーロード") == "Overlord"
    aliases.add(session, "series", "MY ANIME", ["x"], "manual")  # yours: as you wrote it
    assert aliases.canonical(session, "series", "x") == "MY ANIME"


def test_join_checks_artist_names_like_add(session):
    aliases.add(session, "artist", "deadman 死人", ["死人"], "MusicBrainz")
    assert not aliases.join(session, "artist", "Noah Ryan Murphy", "deadman 死人", "library", guess=True)
    assert aliases.canonical(session, "artist", "死人") == "deadman 死人"
    assert not aliases.join(session, "artist", "A, B", "死人", "library")  # a credit of several artists
    assert aliases.join(session, "artist", "deadman", "deadman 死人", "library", guess=True)  # its own Latin part
