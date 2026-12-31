import pytest
from conftest import has_action
from sqlmodel import select

from music_organizer.db.models import Source, Track
from music_organizer.metadata import musicdb
from music_organizer.metadata.musicdb import DbCandidate, best_match, length_check
from music_organizer.services import aliases, matching
from music_organizer.services.edits import set_field
from music_organizer.services.matching import check_track


def cand(title, artist="LiSA", duration=236.0, provider="Deezer", **kw):
    return DbCandidate(provider=provider, id=f"x:{title}", url="https://example/x", title=title, artist=artist,
                       duration=duration, cover_url="https://example/cover.jpg", **kw)


# ---------- length rules ----------

@pytest.mark.parametrize("variant, yt, db, ok", [
    ("original", 240, 236, True),
    ("original", 236 * 0.8, 236, False),   # undetected nightcore must NOT match
    ("nightcore", 236 * 0.8, 236, True),
    ("nightcore", 236, 236, False),        # "nightcore" that isn't faster: suspicious
    ("slowed_reverb", 236 * 1.25, 236, True),
    ("original", 236 * 1.25, 236, False),
    ("extended", 300, 236, True),
    ("edit", 222, 288, True),              # an edit: parts cut out or repeated, loose length
    ("edit", 236 * 1.5, 236, True),
    ("edit", 60, 236, False),
    ("original", None, 236, True),         # no length known: can't verify, not a reason to reject
])
def test_length_check(variant, yt, db, ok):
    assert length_check(variant, yt, db)[0] is ok


def test_edit_matches_the_original_with_a_loose_length():
    r = best_match("Libera me from hell (No Opera Edit)", "Taku Iwasaki", "edit", 222,
                   [cand("Libera me from hell", "Taku Iwasaki", 288.0)])
    assert r.status == "matched"
    r = best_match("Libera me from hell", "Taku Iwasaki", "original", 222,
                   [cand("Libera me from hell", "Taku Iwasaki", 288.0)])
    assert r.status == "doubt"  # not marked as an edit: the length doesn't fit


def test_undetected_nightcore_is_flagged_not_matched():
    r = best_match("Gurenge", "LiSA", "original", 236 * 0.8, [cand("Gurenge")])
    assert r.status == "doubt" and "nightcore" in r.note


def test_nightcore_matches_original_entry_by_length_ratio():
    r = best_match("Gurenge", "LiSA", "nightcore", 190, [cand("Gurenge")])
    assert r.status == "matched"


def test_remix_does_not_match_the_original():
    r = best_match("Shelter (Zedd Remix)", "Porter Robinson", "remix", 236,
                   [cand("Shelter", "Porter Robinson")])
    assert r.status == "not_found" and "only has the original" in r.note


def test_tv_size_source_matches_the_tv_version_entry_by_length():
    # TV size isn't a variant: the length decides which entry fits.
    entries = [cand("Gurenge"), cand("Gurenge -TV version-", duration=89)]
    assert best_match("Gurenge", "LiSA", "original", 90, entries).candidate.title == "Gurenge -TV version-"
    r = best_match("Gurenge", "LiSA", "original", 237, entries)
    assert r.status == "matched" and r.candidate.title == "Gurenge"


def test_wrong_artist_is_not_a_match():
    assert best_match("Gurenge", "Aimer", "original", 236, [cand("Gurenge")]).status == "not_found"


def test_without_artist_needs_exact_title_and_length():
    assert best_match("Gurenge", "", "original", 236, [cand("Gurenge")]).status == "matched"
    assert best_match("Gurenge", "", "original", None, [cand("Gurenge")]).status == "not_found"
    assert best_match("Gurenge Remastered", "", "original", 236, [cand("Gurenge")]).status == "not_found"


# ---------- check_track ----------

@pytest.fixture
def track(session):
    t = Track(title="gurenge", artist="", variant="original", cover_source="youtube",
              cover_path="covers/1.jpg")
    session.add(t)
    session.flush()
    s = Source(track_id=t.id, external_id="abc", url="u", title="LiSA - Gurenge", duration=237)
    session.add(s)
    session.flush()
    t.preferred_source_id = s.id
    session.commit()
    return t


@pytest.fixture
def fake_db(monkeypatch):
    results = {"deezer": [cand("Gurenge", year="2019")], "mb": []}
    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda t, a: results["deezer"], lambda t, a: results["mb"]])
    covers = []
    monkeypatch.setattr(matching, "apply_cover",
                        lambda tr, urls, src: covers.append((urls, src)) or setattr(tr, "cover_source", src) or True)
    return results, covers


def test_match_approves_fills_and_uses_db_cover(env, session, track, fake_db):
    _, covers = fake_db
    assert check_track(session, track, env) == "matched"
    assert (track.db_status, track.artist, track.title, track.year) == ("matched", "LiSA", "Gurenge", "2019")
    assert track.cover_source == "database" and covers[0][1] == "database"
    assert not track.db_dirty


def test_match_never_overwrites_locked_fields_or_manual_cover(env, session, track, fake_db):
    set_field(session, track, "title", "Gurenge")  # manual -> locked
    track.cover_source = "manual"
    check_track(session, track, env)
    assert track.title == "Gurenge" and track.cover_source == "manual"


def test_not_found_keeps_review_and_unavailable_when_down(env, session, track, fake_db, monkeypatch):
    results, _ = fake_db
    results["deezer"] = []
    assert check_track(session, track, env) == "not_found" and not track.user_approved
    def down(t, a):
        raise OSError("offline")
    monkeypatch.setattr(musicdb, "PROVIDERS", [down, down])
    assert check_track(session, track, env) == "unavailable" and track.db_dirty


def test_edits_mark_changed_but_database_fills_dont(session, track):
    track.db_dirty = False
    set_field(session, track, "year", "2020")
    assert not track.db_dirty
    set_field(session, track, "artist", "LiSA", origin="database")
    assert not track.db_dirty
    set_field(session, track, "title", "Gurenge (TV)")
    assert track.db_dirty and track.name_source == "manual"


def test_search_unsearched_hints_and_row_buttons(env, session, track, monkeypatch):
    from fastapi.testclient import TestClient

    from music_organizer import app as app_module
    submitted = []
    monkeypatch.setattr(app_module.jobs, "submit", lambda kind, label, fn, *a, **kw: submitted.append((kind, a)) or 1)
    set_field(session, track, "artist", "LiSA", lock=False)  # a hint: an edit by you
    session.commit()
    with TestClient(app_module.app) as client:
        ids = client.get("/library-state?status=newmarks").json()["ids"]
        assert ids == [track.id]
        client.post("/tracks/bulk", data={"action": "db_search", "ids": ids})
        assert submitted[-1][0] == "check" and submitted[-1][1][0] == ids
        assert "Searching…" in client.post(f"/tracks/{track.id}/act/db_search").text
        assert "Not searched yet" in client.get(f"/tracks/{track.id}").text


def test_approve_without_entry_and_mark_not_found(env, session, track, fake_db, monkeypatch):
    from music_organizer.services.matching import approve, mark_not_found
    monkeypatch.setattr(matching, "redetect_cover", lambda s, t, force=False: "youtube")
    results, _ = fake_db
    results["deezer"] = []
    check_track(session, track, env)
    approve(track)
    assert track.user_approved and track.db_status == "not_found"

    # A wrong match: mark it as not found -> forgotten, never matched again.
    results["deezer"] = [cand("Gurenge")]
    track.user_approved = False
    check_track(session, track, env)
    assert track.db_status == "matched"
    wrong_id = track.db_id
    mark_not_found(session, track)
    assert (track.db_status, track.db_id, track.user_approved) == ("not_found", "", False)
    assert wrong_id in track.db_rejected
    check_track(session, track, env)
    assert track.db_status == "not_found"


def test_free_text_fallback_fixes_swapped_title_and_artist(env, session, monkeypatch):
    t = Track(title="Mika Nakashima x Hyde", artist="KISS OF DEATH")  # parsed the wrong way
    session.add(t)
    session.flush()
    src = Source(track_id=t.id, external_id="k", url="u", title="KISS OF DEATH - Mika Nakashima x Hyde (MV)",
                 duration=243)
    session.add(src)
    session.flush()
    t.preferred_source_id = src.id
    session.commit()
    queries = []

    def deezer(title, artist):
        queries.append((title, artist))
        return [cand("KISS OF DEATH (Produced by HYDE)", "Mika Nakashima", duration=241,
                     artists=["Mika Nakashima", "HYDE"])] if not artist else []
    monkeypatch.setattr(musicdb, "PROVIDERS", [deezer])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    assert check_track(session, t, env) == "matched"
    assert ("KISS OF DEATH Mika Nakashima x Hyde", "") in queries
    assert (t.title, t.artist) == ("KISS OF DEATH", "Mika Nakashima, HYDE")


def test_free_text_needs_title_and_artist_in_the_youtube_title():
    from music_organizer.metadata.musicdb import match_in_text
    entry = [cand("Paradise", "Rude-α", duration=200)]
    assert match_in_text("Rude-α - Paradise 【MV】", "original", 201, entry).status == "matched"
    assert match_in_text("Paradise - Some Other Band", "original", 201, entry).status == "not_found"
    assert match_in_text("Rude-α - Paradise", "original", None, entry).status == "not_found"  # length required


def test_bulk_reset_is_not_in_db_for_each_song(env, session, track, monkeypatch):
    from fastapi.testclient import TestClient

    from music_organizer import app as app_module
    monkeypatch.setattr(matching, "redetect_cover", lambda s, t, force=False: "youtube")
    track.db_status, track.db_id, track.db_source = "matched", "deezer:1", "Deezer"
    session.commit()
    with TestClient(app_module.app) as client:
        html = client.get("/").text
        assert has_action(html, "db_wrong")
        client.post("/tracks/bulk", data={"ids": [track.id], "action": "db_wrong"})
        app_module.jobs.wait_idle()  # (a job: Mark wrong DB Entry of the selected songs)
    session.expire_all()
    t = session.get(Track, track.id)
    assert (t.db_status, t.db_id) == ("not_found", "") and "deezer:1" in t.db_rejected


def test_guess_title_is_replaced_even_if_spelled_differently(env, session, track, fake_db):
    from music_organizer.services.edits import set_field
    results, _ = fake_db
    set_field(session, track, "title", "Gurenge!!", lock=False)  # a guess
    results["deezer"] = [cand("Gurenge (TV Size)", duration=237)]
    check_track(session, track, env)
    assert track.title == "Gurenge"  # database title, version info removed


def test_locked_title_is_kept(env, session, track, fake_db):
    from music_organizer.services.edits import set_field
    set_field(session, track, "title", "Gurenge!!", lock=True)
    check_track(session, track, env)
    assert track.title == "Gurenge!!"


def test_description_hints_find_the_song(env, session, track, monkeypatch):
    env.use_descriptions = True
    track.title, track.artist = "some messy source", ""
    src = session.get(Source, track.preferred_source_id)
    src.title = "my favourite song!!!"
    src.description = "Song: Gurenge\nArtist: LiSA\nsubscribe"
    session.commit()
    monkeypatch.setattr(musicdb, "PROVIDERS",
                        [lambda t, a: [cand("Gurenge", "LiSA")] if (t, a) == ("Gurenge", "LiSA") else []])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    assert check_track(session, track, env) == "matched"
    assert (track.title, track.artist, track.db_note) == ("Gurenge", "LiSA", "found via the video description")


def test_fingerprint_match_and_variant_guard(env, session, track, monkeypatch):
    from music_organizer.db.models import AudioFile
    from music_organizer.metadata import fingerprint
    env.acoustid_api_key = "key"
    session.add(AudioFile(track_id=track.id, path="x.mp3", fingerprint="237:AQAA"))
    session.commit()
    monkeypatch.setattr(matching, "file_exists", lambda cfg, f: True)
    monkeypatch.setattr(fingerprint, "fpcalc_path", lambda configured="": "fpcalc")
    monkeypatch.setattr(fingerprint, "lookup", lambda key, d, fp: [(0.97, cand("Gurenge", "LiSA", duration=236))])
    monkeypatch.setattr(musicdb, "PROVIDERS", [])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    assert check_track(session, track, env) == "matched" and "AcoustID" in track.db_note
    track.variant = "nightcore"  # the audio is the original recording, but the song says nightcore
    assert check_track(session, track, env) == "doubt" and "variant" in track.db_note


def test_fingerprint_note_gives_the_score_of_the_recording_used(env, session, track, monkeypatch):
    """A cover scores higher, but the video names LiSA's: the note's percentage is the one of LiSA's recording."""
    from music_organizer.db.models import AudioFile
    from music_organizer.metadata import fingerprint
    env.acoustid_api_key = "key"
    session.add(AudioFile(track_id=track.id, path="x.mp3", fingerprint="237:AQAA"))
    session.commit()
    monkeypatch.setattr(matching, "file_exists", lambda cfg, f: True)
    monkeypatch.setattr(fingerprint, "fpcalc_path", lambda configured="": "fpcalc")
    cover = cand("Gurenge", "Some Cover Band", duration=236)
    cover.id = "musicbrainz:cover"
    monkeypatch.setattr(fingerprint, "lookup", lambda key, d, fp: [(0.99, cover),
                                                                   (0.91, cand("Gurenge", "LiSA", duration=236))])
    monkeypatch.setattr(musicdb, "PROVIDERS", [])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    assert check_track(session, track, env) == "matched"
    assert track.artist == "LiSA" and "91%" in track.db_note


def test_fingerprint_errors_are_shown_not_swallowed(env, session, track, fake_db, monkeypatch):
    from music_organizer.db.models import AudioFile
    from music_organizer.metadata import fingerprint
    results, _ = fake_db
    results["deezer"] = []
    env.acoustid_api_key = "bad"
    session.add(AudioFile(track_id=track.id, path="x.mp3", fingerprint="237:AQAA"))
    session.commit()
    monkeypatch.setattr(matching, "file_exists", lambda cfg, f: True)
    monkeypatch.setattr(fingerprint, "fpcalc_path", lambda configured="": "fpcalc")

    def bad_key(*a):
        raise RuntimeError("AcoustID: invalid API key")
    monkeypatch.setattr(fingerprint, "lookup", bad_key)
    check_track(session, track, env)
    assert "invalid API key" in track.db_note


def test_data_conflicts_judge_a_match_against_the_video(env, session):
    """The Data step: a match whose names the video doesn't support is a conflict (GAME OVER, Bad Apple)."""
    from music_organizer.db.models import Source
    from music_organizer.services.matching import data_conflicts

    def case(video, channel, **names):
        t = Track(**names)
        session.add(t)
        session.commit()
        src = Source(track_id=t.id, external_id=f"x{t.id}", url="u", title=video, uploader=channel)
        return data_conflicts(session, t, src, "name")

    assert case("【GUMI】 GAME OVER", "混乱P", title="Music mode", artist="Amk")  # wrong match
    assert case("【東方】Bad Apple!! PV", "someone", title="Bad Apple!!", artist="FalKKonE")  # no artist named
    assert not case("LiSA - Gurenge", "LiSA Official", title="Gurenge", artist="LiSA")
    assert not case("テトリス / 重音テトSV", "Hiiragi Magnetite", title="テトリス", artist="柊マグネタイト")  # voice + channel
    t = Track(title="Music mode", artist="Amk", locked_fields=["title", "artist"])  # yours: never a conflict
    session.add(t)
    session.commit()
    assert not data_conflicts(session, t, Source(track_id=t.id, external_id="y", url="u", title="【GUMI】 GAME OVER"))


def test_voices_are_credited_after_the_people_in_latin_names():
    from music_organizer.metadata import voices
    assert voices.credit(["重音テトSV", "柊マグネタイト"]) == ["柊マグネタイト", "Kasane Teto"]
    assert voices.credit(["Inabakumori", "歌愛ユキ", "Kaai Yuki"]) == ["Inabakumori", "Kaai Yuki"]
    assert voices.voice_name("Zundamon") == "Zundamon" and voices.voice_name("結月ゆかり") == "Yuzuki Yukari"


def test_channel_counts_as_artist_only_when_confirmed(monkeypatch):
    from music_organizer.services.matching import channel_artist
    monkeypatch.setattr(musicdb, "deezer_artist_known", lambda name, min_fans=1000: name == "Nanahira")
    assert channel_artist("ななひら / Nanahira") == "Nanahira"
    assert channel_artist("Camellia - Topic") == "Camellia"
    assert channel_artist("UNIVERSAL MUSIC JAPAN") == ""
    assert channel_artist("some random reuploader") == ""


def test_a_channel_that_is_the_entrys_artist_under_another_name_is_not_credited_again(env, session, track,
                                                                                       monkeypatch):
    """'Black Rover' by ビッケブランカ (= 'Vicke Blanka'), uploaded by 'VK Blanka': MusicBrainz lists that as his
    alias, so the song keeps one artist and the name is learned. Another artist's channel is still credited."""
    from music_organizer.services.matching import _credit_people_and_voices
    src = session.get(Source, track.preferred_source_id)
    src.uploader = "VK Blanka "
    track.title, track.artist = "Black Rover", "Vicke Blanka"
    aliases.add(session, "artist", "Vicke Blanka", ["ビッケブランカ"], "YouTube title")
    session.commit()
    monkeypatch.setattr(musicdb, "deezer_artist_known", lambda name, min_fans=1000: True)
    asked = []
    monkeypatch.setattr(musicdb, "musicbrainz_artist_names",
                        lambda i: asked.append(i) or ["ビッケブランカ", "Vickeblanka", "VK Blanka"])
    entry = DbCandidate("AcoustID", "musicbrainz:r1", "u", "Black Rover", "ビッケブランカ", 210.0,
                        artists=["ビッケブランカ"], artist_ids=["a1"])
    _credit_people_and_voices(session, track, src, [], entry)
    assert track.artist == "Vicke Blanka" and asked == ["a1"]
    assert aliases.canonical(session, "artist", "VK Blanka") == "Vicke Blanka"
    _credit_people_and_voices(session, track, src, [], entry)  # known now: MusicBrainz is not asked again
    assert asked == ["a1"]
    src.uploader = "Nanahira"
    _credit_people_and_voices(session, track, src, [], entry)
    assert track.artist == "Vicke Blanka, Nanahira"


def test_a_name_match_that_doesnt_fit_the_video_is_only_a_doubt(env, session, track, monkeypatch):
    """'GAME OVER' by GUMI found 'Music mode' by Amk through some search: not a match."""
    src = session.get(Source, track.preferred_source_id)
    src.title, src.uploader = "【GUMI】 GAME OVER", "混乱P"
    track.title, track.artist = "GAME OVER", "GUMI"
    session.commit()
    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda t, a: [cand("Music mode", "Amk")]])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(musicdb, "best_match", lambda *a: musicdb.MatchResult("matched", cand("Music mode", "Amk")))
    assert check_track(session, track, env) == "doubt"
    assert (track.title, track.artist) == ("GAME OVER", "GUMI") and "doesn't name" in track.db_note


def test_a_length_doubt_fills_the_best_guess_and_can_be_used(env, session, track, fake_db):
    """Review 2026-12-01: an unsure entry whose names fit the video is filled in (orange Data step); "Use this
    entry" makes it a match with approved data."""
    results, covers = fake_db
    results["deezer"] = [cand("Gurenge", duration=89)]  # TV size in the database, full song in the video
    assert check_track(session, track, env) == "doubt"
    assert (track.title, track.artist) == ("Gurenge", "LiSA")
    assert track.data_status == "conflict" and "Best guess" in track.data_note and not covers
    assert check_track(session, track, env, accept="x:Gurenge") == "matched"
    assert track.db_id == "x:Gurenge" and "Your choice" in track.db_note


def test_a_doubt_the_video_contradicts_keeps_the_video_names(env, session, track, monkeypatch):
    src = session.get(Source, track.preferred_source_id)
    src.title, src.uploader = "【GUMI】 GAME OVER", "混乱P"
    track.title, track.artist = "GAME OVER", "GUMI"
    session.commit()
    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda t, a: [cand("Music mode", "Amk")]])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(musicdb, "best_match", lambda *a: musicdb.MatchResult("matched", cand("Music mode", "Amk")))
    check_track(session, track, env)
    assert (track.title, track.artist, track.data_status) == ("GAME OVER", "GUMI", "unverified")


def test_library_artist_ignores_word_order_and_project_tags(env, session):
    session.add(Track(title="Layers", artist="Hiroyuki Sawano"))
    session.commit()
    assert matching.library_artist(session, "SawanoHiroyuki[nZk]") == "Hiroyuki Sawano"
    assert matching._localized_artists(session, ["(Attack on Titan anime theme) - YOSHIKI", "HYDE"],
                                       ["YOSHIKI", "HYDE"]) == ["YOSHIKI", "HYDE"]


def test_names_page_star_makes_a_name_the_library_name(env, session):
    from music_organizer.db.models import Alias
    from music_organizer.services import aliases
    aliases.add(session, "artist", "SawanoHiroyuki[nZk]", ["Hiroyuki Sawano"], "MusicBrainz")
    session.add(Track(title="X.U.", artist="SawanoHiroyuki[nZk], Gemie"))
    locked = Track(title="aLIEz", artist="SawanoHiroyuki[nZk]", locked_fields=["artist"])
    session.add(locked)
    session.commit()
    star = session.exec(select(Alias).where(Alias.name == "Hiroyuki Sawano")).one()
    changed = aliases.prefer(session, star.id)
    assert [t.artist for t in changed] == ["Hiroyuki Sawano, Gemie"] and locked.artist == "SawanoHiroyuki[nZk]"
    assert aliases.canonical(session, "artist", "SawanoHiroyuki[nZk]", manual_only=True) == "Hiroyuki Sawano"


def test_title_and_anime_need_a_connection_to_the_anime(env, session, track, monkeypatch):
    """'Parasyte _ Next to you (Anime Version)': "Next To You" by Ben L'oncle Soul is another song; Ken Arai's,
    from the anime's soundtrack album, is the one."""
    src = session.get(Source, track.preferred_source_id)
    src.title, src.uploader, src.duration = "Parasyte _ Next to you ( Anime Version )", "My Blog", 214
    track.title, track.artist, track.series = "Next to you", "", "Parasyte"
    session.commit()
    other = cand("Next To You", "Ben L'oncle Soul", duration=214)
    ost = cand("Next to You", "Ken Arai", duration=216, album="Kiseijuu Sei no Kakuritsu Original Soundtrack")
    ost.id = "x:ost"
    from music_organizer.services import aliases
    aliases.add(session, "series", "Parasyte", ["Kiseijuu: Sei no Kakuritsu"], "AniList")
    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda t, a: [other, ost]])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    assert check_track(session, track, env) == "matched"
    assert (track.artist, track.db_id) == ("Ken Arai", "x:ost")
    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda t, a: [other]])
    track.artist = ""
    assert check_track(session, track, env) == "doubt" and "nothing connects it" in track.db_note
    assert track.artist == ""  # the video's names stay (the entry contradicts it)


def test_what_the_video_says_leaves_out_your_noise_words(env, session):
    """The checks that judge the names read the video title as the import did: without your own words."""
    from music_organizer.config import save_config
    from music_organizer.db.models import Source
    from music_organizer.services.matching import _video_names
    src = Source(track_id=1, external_id="x", url="u", title="Kenshi Yonezu - Lemon XTAG", uploader="someone")
    assert _video_names(src)[1] == "Lemon XTAG"
    env.noise_words = ["xtag"]
    save_config(env)
    assert _video_names(src)[1] == "Lemon"


def test_swapped_by_the_anime_database_after_the_artists_recordings_were_read(env, session, monkeypatch):
    """Review 2026-12-21: the artist's recordings (MusicBrainz, by reading) were kept in the variable of your own
    entry, so the search again after the anime database's swap thought you had given one, and failed."""
    t = Track(title="Chiki Chiki Bang Bang", artist="QUEENDOM", category="Anime")
    session.add(t)
    session.commit()
    nothing = lambda title, artist, limit=10: []  # noqa: E731
    monkeypatch.setattr(musicdb, "musicbrainz_search", nothing)
    monkeypatch.setattr(musicdb, "PROVIDERS", [nothing])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(musicdb, "musicbrainz_artist_recordings", lambda artist: [])
    swaps = []

    def swapped_once(session, track, cfg, src=None, candidate=None):
        swaps.append(track.title)
        return ["title", "artist"] if len(swaps) == 1 else []
    monkeypatch.setattr(matching.anime_info, "enrich_anime", swapped_once)
    assert check_track(session, t, env) == "not_found"
    assert len(swaps) == 2  # searched again after the swap


def test_the_search_after_the_anime_databases_swap_finds_the_song(env, session, monkeypatch):
    """The anime database has title and artist the other way round: the music databases are asked again with its
    names, once (a second swap doesn't search a third time)."""
    t = Track(title="QUEENDOM", artist="Chitty Chitty Bang Bang", category="Anime")  # the video wrote it reversed
    session.add(t)
    session.flush()
    src = Source(track_id=t.id, external_id="q", url="u", title="QUEENDOM - Chitty Chitty Bang Bang", duration=200)
    session.add(src)
    session.flush()
    t.preferred_source_id = src.id
    session.commit()
    asked = []

    def deezer(title, artist):
        asked.append((title, artist))
        # (only with the anime database's names: the first search's own reversed reading finds nothing either)
        return [cand("Chitty Chitty Bang Bang", "QUEENDOM", duration=201)] if swaps and artist == "QUEENDOM" else []
    nothing = lambda title, artist, limit=10: []  # noqa: E731
    monkeypatch.setattr(musicdb, "musicbrainz_search", nothing)
    monkeypatch.setattr(musicdb, "PROVIDERS", [deezer, nothing])
    monkeypatch.setattr(musicdb, "NATIVE_PROVIDERS", [])
    monkeypatch.setattr(musicdb, "musicbrainz_artist_recordings", lambda artist: asked.append(("recordings", artist)) or [])
    monkeypatch.setattr(matching, "apply_cover", lambda *a: True)
    swaps = []

    def anime_database(session, track, cfg, src=None, candidate=None):
        swaps.append((track.title, track.artist))
        if track.title != "QUEENDOM":
            return []
        track.title, track.artist = track.artist, track.title
        return ["title", "artist"]
    monkeypatch.setattr(matching.anime_info, "enrich_anime", anime_database)
    assert check_track(session, t, env) == "matched"
    assert swaps[0] == ("QUEENDOM", "Chitty Chitty Bang Bang")
    assert ("recordings", "Chitty Chitty Bang Bang") in asked  # the first search went as far as the artist's recordings
    assert (t.title, t.artist) == ("Chitty Chitty Bang Bang", "QUEENDOM")

    monkeypatch.setattr(musicdb, "PROVIDERS", [lambda title, artist: []])  # found nowhere
    monkeypatch.setattr(matching.anime_info, "enrich_anime", lambda session, track, cfg, src=None, candidate=None:
                        swaps.append(1) or ["title", "artist"])  # an anime database that swaps every time
    t.db_dirty = True
    swaps.clear()
    assert check_track(session, t, env) == "not_found"
    assert len(swaps) == 2  # searched again once, not again after the second swap


def test_library_artist_sees_an_artist_changed_in_the_same_session(session):
    """The artist index is built once per session (matching._artist_index), and again when another song's artist
    changes."""
    other = Track(title="Song", artist="Someone Else")
    session.add(other)
    session.commit()
    assert matching.library_artist(session, "SawanoHiroyuki", 999) == ""
    other.artist = "Hiroyuki Sawano"
    session.add(other)
    assert matching.library_artist(session, "SawanoHiroyuki", 999) == "Hiroyuki Sawano"
