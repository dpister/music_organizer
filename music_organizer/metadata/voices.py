"""Voice synthesizers (Vocaloid, UTAU, Synthesizer V, CeVIO, VOICEROID...): the voice, not the producer.

A video titled "【GUMI】 GAME OVER" names the voice; the song is by the producer (the channel, 混乱P). A voice is
never a *conflicting* artist, and it is credited after the producer, in its Latin name.
"""
from __future__ import annotations

import re
import unicodedata

# Latin name -> other spellings (any script). Versions/editions ("SV", "V4X", "NT") are stripped before lookup.
VOICES: dict[str, tuple[str, ...]] = {
    "Hatsune Miku": ("初音ミク", "Miku Hatsune", "Miku", "ミク"),
    "Kagamine Rin": ("鏡音リン", "Rin Kagamine"),
    "Kagamine Len": ("鏡音レン", "Len Kagamine"),
    "Kagamine Rin, Kagamine Len": ("鏡音リン・レン", "Kagamine Rin Len", "Kagamine Rin & Len"),
    "Megurine Luka": ("巡音ルカ", "Luka Megurine"),
    "KAITO": ("カイト",),
    "MEIKO": ("メイコ",),
    "GUMI": ("Megpoid", "グミ", "メグッポイド"),
    "IA": ("イア",),
    "Kaai Yuki": ("歌愛ユキ", "Yuki Kaai"),
    "Kasane Teto": ("重音テト", "Teto Kasane", "Teto"),
    "Kafu": ("可不", "KAFU"),
    "Sekai": ("星界", "SEKAI"),
    "Rime": ("裏命", "RIME"),
    "flower": ("v flower", "v4 flower", "v4flower"),
    "Yuzuki Yukari": ("結月ゆかり", "Yukari Yuzuki"),
    "Tohoku Kiritan": ("東北きりたん",),
    "Tohoku Zunko": ("東北ずん子",),
    "Zundamon": ("ずんだもん",),
    "Otomachi Una": ("音街ウナ", "Una Otomachi"),
    "Kizuna Akari": ("紲星あかり",),
    "Gackpoid": ("神威がくぽ", "Kamui Gakupo", "Gakupo"),
    "Hiyama Kiyoteru": ("氷山キヨテル",),
    "Nekomura Iroha": ("猫村いろは",),
    "SF-A2 miki": ("miki",),
    "Utane Uta": ("唄音ウタ", "Defoko"),
    "Yokune Ruko": ("欲音ルコ",),
    "Chis-A": ("ちすあ",),
    "Koharu Rikka": ("小春六花",),
    "Sasara": ("さとうささら", "Satou Sasara"),
    "Adachi Rei": ("足立レイ",),
}

_VERSION = re.compile(r"(?:(?:\s+|(?<=[^ -~]))[(（]?\s*(?:sv|synthesizer\s*v|v\d+x?|nt|ai|cevio(?:\s*ai)?|english|"
                      r"append|power|soft|dark|sweet|solid|light|whisper|native|vivid|"
                      r"original|natural|intense|cold|warm|dolce|lite)\s*[)）]?)+$", re.IGNORECASE)


def _key(name: str) -> str:
    s = unicodedata.normalize("NFKC", name or "").strip()
    s = _VERSION.sub("", s).strip()
    s = re.sub(r"^(?:v\d+x?|vocaloid\s*\d?)\s+", "", s, flags=re.IGNORECASE)  # VocaDB: 'V3 GUMI (Power)'
    return re.sub(r"[\s・·]+", " ", s).lower()


_INDEX: dict[str, str] = {}
for _latin, _others in VOICES.items():
    for _n in (_latin, *_others):
        _INDEX.setdefault(_key(_n), _latin)


def voice_name(name: str) -> str:
    """'重音テトSV' -> 'Kasane Teto', 'GUMI' -> 'GUMI', 'Lisa' -> '' (not a voice)."""
    return _INDEX.get(_key(name), "")


def is_voice(name: str) -> bool:
    return bool(voice_name(name))


def credit(artists: list[str]) -> list[str]:
    """People first (producer, singers), then the voices in their Latin name, each once.
    ['重音テトSV', '柊マグネタイト'] -> ['柊マグネタイト', 'Kasane Teto']."""
    people: list[str] = []
    voice_list: list[str] = []
    for a in artists:
        name = voice_name(a)
        if name:
            voice_list += [x for x in name.split(", ") if x not in voice_list]
        elif a and a not in people:
            people.append(a)
    return people + voice_list
