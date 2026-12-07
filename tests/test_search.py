import pytest
from fastapi.testclient import TestClient

from music_organizer.app import app, library_rows
from music_organizer.config import load_config
from music_organizer.db.models import Track
from music_organizer.services import aliases, search
from music_organizer.services.search import EXACT, SPELLING, TYPO


@pytest.mark.parametrize("query, text, expected", [
    ("yonezu", "Kenshi Yonezu", EXACT),
    ("LEMON", "Lemon", EXACT),
    ("pokemon", "Pokémon", EXACT),
    ("yonezu kenshi", "Kenshi Yonezu", EXACT),  # words in any order
    ("kyoran", "Kyouran Hey Kids!!", SPELLING),  # romaji spelled another way
    ("heykids", "Kyouran Hey Kids!!", SPELLING),  # spaces and punctuation
    ("re zero", "Re:Zero", EXACT),
    ("rezero", "Re:Zero", SPELLING),
    ("狂乱", "Kyouran Hey Kids!!", SPELLING),  # another script
    ("yoasbi", "YOASOBI", TYPO),
    ("kenhsi yonezu", "Kenshi Yonezu", TYPO),
    ("evangelon", "Neon Genesis Evangelion", TYPO),
    ("yonezu lemon", "Kenshi Yonezu", 0),  # every word must be found
    ("abcd", "Lemon", 0),
    ("lemn", "Lemon", 0),  # too short to guess a typo
    ("", "Lemon", EXACT),
])
def test_score(query, text, expected):
    assert search.score(query, [text]) == expected


def test_words_may_be_in_different_fields():
    assert search.score("yonezu lemon", ["Lemon", "Kenshi Yonezu", ""]) == EXACT


def test_library_search(env, session):
    session.add(Track(title="Lemon", artist="Kenshi Yonezu"))
    session.add(Track(title="Lemonade", artist="Yonezawa"))
    session.add(Track(title="Kyouran Hey Kids!!", artist="THE ORAL CIGARETTES", series="Noragami Aragoto"))
    session.commit()
    aliases.add(session, "artist", "Kenshi Yonezu", ["米津玄師"], "manual")
    aliases.add(session, "series", "Noragami Aragoto", ["ノラガミ ARAGOTO"], "manual")
    session.commit()

    def found(q: str) -> list[str]:
        rows, _tabs = library_rows(session, load_config(), q, None, "", "", "asc")
        return [r["t"].title for r in rows]

    assert found("lemon") == ["Lemon", "Lemonade"]
    assert found("kenshi lemon") == ["Lemon"]
    assert found("kyoran hey kids") == ["Kyouran Hey Kids!!"]
    assert found("noragmi") == ["Kyouran Hey Kids!!"]
    assert found("米津玄師") == ["Lemon"]  # an alternative name from the Names page
    assert found("yonez") == ["Lemon", "Lemonade"]
    assert found("yonezu") == ["Lemon", "Lemonade"]  # exact first, then the near spelling 'Yonezawa'
    assert found("zzzz") == []
    assert len(found("")) == 3
    with TestClient(app) as client:
        assert "Kyouran Hey Kids!!" in client.get("/?q=kyoran").text
        assert "ノラガミ ARAGOTO" in client.get("/names?kind=series&q=aragoto+noragmi").text
        assert "ノラガミ ARAGOTO" not in client.get("/names?kind=series&q=zzzz").text
