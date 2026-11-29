import pytest
from sqlmodel import select

from music_organizer.db.models import Source, Track
from music_organizer.metadata import musicdb
from music_organizer.metadata.musicdb import DbCandidate, best_match, length_check
from music_organizer.services import matching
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
    ("original", None, 236, True),         # no length known: can't verify, not a reason to reject
])
def test_length_check(variant, yt, db, ok):
    assert length_check(variant, yt, db)[0] is ok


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


def test_tv_size_upload_matches_the_tv_version_entry_by_length():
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
    t = Track(title="gurenge", artist="", variant="original", needs_review=True, cover_source="youtube",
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
    assert (track.needs_review, track.artist, track.title, track.year) == (False, "LiSA", "Gurenge", "2019")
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
    assert check_track(session, track, env) == "not_found" and track.needs_review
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


def test_recheck_changed_and_row_buttons(env, session, track, monkeypatch):
    from fastapi.testclient import TestClient

    from music_organizer import app as app_module
    submitted = []
    monkeypatch.setattr(app_module.jobs, "submit", lambda kind, label, fn, *a: submitted.append((kind, a)) or 1)
    with TestClient(app_module.app) as client:
        assert "Recheck changed songs (1)" in client.get("/").text
        client.post("/tracks/bulk", data={"action": "recheck-changed"})
        assert submitted[-1] == ("check", ([track.id],))
        assert "Checking…" in client.post(f"/tracks/{track.id}/act/db-search").text
        assert "Searching…" in client.post(f"/tracks/{track.id}/act/cover-find").text
        assert "Not checked yet" in client.get(f"/tracks/{track.id}").text


def test_old_auto_approvals_are_not_shown_as_user_approved(env, session, track, fake_db):
    results, _ = fake_db
    results["deezer"] = []
    track.needs_review = False  # left over from the old pattern-based auto-approval
    session.commit()
    check_track(session, track, env)
    assert track.needs_review and not track.user_approved


def test_approve_without_entry_and_mark_not_found(env, session, track, fake_db, monkeypatch):
    from music_organizer.services.matching import approve, mark_not_found
    monkeypatch.setattr(matching, "redetect_cover", lambda s, t, force=False: "youtube")
    results, _ = fake_db
    results["deezer"] = []
    check_track(session, track, env)
    approve(track)
    assert not track.needs_review and track.user_approved and track.db_status == "not_found"

    # A wrong match: mark it as not found -> forgotten, back to review, never matched again.
    results["deezer"] = [cand("Gurenge")]
    track.user_approved = False
    check_track(session, track, env)
    assert track.db_status == "matched"
    wrong_id = track.db_id
    mark_not_found(session, track)
    assert (track.db_status, track.db_id, track.needs_review) == ("not_found", "", True)
    assert wrong_id in track.db_rejected
    check_track(session, track, env)
    assert track.db_status == "not_found"


def test_migration_sends_old_auto_approvals_back_to_review(tmp_path, monkeypatch):
    import sqlite3

    from music_organizer.db import session as db_session
    monkeypatch.setenv("MUSIC_ORGANIZER_DATA", str(tmp_path))
    con = sqlite3.connect(tmp_path / "library.db")
    con.execute("CREATE TABLE track (id INTEGER PRIMARY KEY, title VARCHAR NOT NULL, needs_review BOOLEAN, "
                "db_status VARCHAR DEFAULT '', db_dirty BOOLEAN DEFAULT 0)")
    con.execute("INSERT INTO track VALUES (1, 'auto-approved by pattern', 0, 'not_found', 0)")
    con.execute("INSERT INTO track VALUES (2, 'database match', 0, 'matched', 0)")
    con.commit()
    con.close()
    db_session.reset_engine()
    with db_session.get_engine().connect() as conn:
        rows = conn.exec_driver_sql("SELECT id, needs_review, user_approved FROM track ORDER BY id").all()
    db_session.reset_engine()
    assert [tuple(r) for r in rows] == [(1, 1, 0), (2, 0, 0)]


def test_free_text_fallback_fixes_swapped_title_and_artist(env, session, monkeypatch):
    t = Track(title="Mika Nakashima x Hyde", artist="KISS OF DEATH", needs_review=True)  # parsed the wrong way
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
    track.db_status, track.db_id, track.db_source, track.needs_review = "matched", "deezer:1", "Deezer", False
    session.commit()
    with TestClient(app_module.app) as client:
        html = client.get("/").text
        assert "Re-detect names" not in html and "Reset database entry" in html
        client.post("/tracks/bulk", data={"ids": [track.id], "action": "reset"})
    session.expire_all()
    t = session.get(Track, track.id)
    assert (t.db_status, t.db_id, t.needs_review) == ("not_found", "", True) and "deezer:1" in t.db_rejected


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
    track.title, track.artist = "some messy upload", ""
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


def test_parser_refresh_only_touches_parser_owned_fields(env, session):
    from music_organizer.services.edits import set_field
    from music_organizer.services.naming import parser_owned_fields, redetect_track
    t = Track(title="old parse", artist="", series="")
    session.add(t)
    session.flush()
    s = Source(track_id=t.id, external_id="z", url="u", title="Ao no Exorcist Original Sound track 03 U & Cloud")
    session.add(s)
    session.flush()
    t.preferred_source_id = s.id
    set_field(session, t, "artist", "Hiroyuki Sawano", lock=False)  # your guess
    session.commit()
    assert "artist" not in parser_owned_fields(session, t.id)
    redetect_track(session, t, env)
    assert (t.title, t.series, t.artist) == ("U & Cloud", "Ao no Exorcist", "Hiroyuki Sawano")
