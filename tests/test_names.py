import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from music_organizer.db.models import Alias, Playlist, PlaylistEntry, Source, Track
from music_organizer.metadata import musicdb
from music_organizer.metadata.musicdb import DbCandidate
from music_organizer.services import aliases, matching
from music_organizer.services.matching import check_track
from music_organizer.services.naming import detect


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
    t = Track(title="Zenryoku Summer!", artist="angela", needs_review=True)
    session.add(t)
    session.flush()
    s = Source(track_id=t.id, external_id="x", url="u", title="angela - 全力☆Summer!", duration=234)
    session.add(s)
    session.flush()
    t.preferred_source_id = s.id
    aliases.add(session, "title", "Zenryoku Summer!", ["全力☆Summer!"])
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
    t = Track(title="Flashback", artist="Camellia, Reol", needs_review=True)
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


def test_same_artist_two_spellings_is_listed_once_in_library_spelling(env, session, monkeypatch):
    aliases.add(session, "artist", "Reol", ["REOL"])
    t = Track(title="New Type Tokyo", artist="Reol", needs_review=True)
    t2 = Track(title="LIFE", artist="Rude-alpha", needs_review=True)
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
    t = Track(title="Gurenge", artist="", needs_review=True)
    t2 = Track(title="Homura", artist="", needs_review=True)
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
    """Rule N3/M5: the Western store's title of the same recording, as the store writes it."""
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
    from music_organizer.services.naming import tidy_series_aliases
    junk = "(Attack on Titan anime theme) - 進撃の巨人 YOSHIKI"
    assert aliases.add(session, "artist", junk, ["YOSHIKI"], "iTunes") == 0
    session.add(Alias(kind="artist", canonical=junk, name="YOSHIKI", name_key="yoshiki", source="iTunes"))
    session.commit()
    tidy_series_aliases(session)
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
