"""Compare names across scripts and find the romaji spelling of a Japanese name.

pykakasi gives a machine reading of Japanese text ("酸欠少女" -> "sanketsu shoujo"). Readings of kanji names are
often wrong ("稲葉曇" is "Inabakumori", not "inaba don") and katakana loanwords come out unreadable ("アイドル" ->
"aidoru"), so the reading is never shown as a name. It is only used to *recognise* a romaji spelling written
somewhere else: in the YouTube title ("オトノケ(Otonoke)"), in an anime song database, in a MusicBrainz alias.
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

from rapidfuzz import fuzz

try:
    import pykakasi
    _KAKASI = pykakasi.kakasi()
except Exception:  # noqa: BLE001 - optional: without it, only exact spellings are recognised
    _KAKASI = None


def has_japanese(text: str) -> bool:
    return any(0x3040 <= ord(c) <= 0x30FF or 0x4E00 <= ord(c) <= 0x9FFF or 0x31F0 <= ord(c) <= 0x31FF
               for c in text or "")


def is_latin(text: str) -> bool:
    letters = [c for c in text or "" if c.isalpha()]
    return bool(letters) and sum(1 for c in letters if ord(c) < 0x250) / len(letters) > 0.8


@lru_cache(maxsize=4096)
def reading(text: str) -> str:
    """Latin reading of `text` ('さユり' -> 'sayuri'); Latin text is returned as it is."""
    text = unicodedata.normalize("NFKC", text or "")
    if _KAKASI is None or not has_japanese(text):
        return text
    # A small っ at the end of a word is a glottal stop, not 'tsu' ('すぱそにっ' -> 'supasoni')
    text = re.sub(r"[っッ](?=$|[^ぁ-んァ-ヶー])", "", text)
    return " ".join(part["hepburn"] for part in _KAKASI.convert(text) if part["hepburn"].strip())


# Romaji is written many ways: Kyouran / Kyōran / Kyoran, wa / ha (the particle は), tsu / tu, shi / si...
_FOLD = [(r"[āâ]", "a"), (r"[ēê]", "e"), (r"[īî]", "i"), (r"[ōô]", "o"), (r"[ūû]", "u"),
         (r"ou|oo|oh(?![aeiou])", "o"), (r"uu", "u"), (r"ee", "e"), (r"ii", "i"), (r"aa", "a"),
         (r"shi", "si"), (r"chi", "ti"), (r"tsu", "tu"), (r"fu", "hu"), (r"ji", "zi"), (r"sha", "sya"),
         (r"sho", "syo"), (r"shu", "syu"), (r"cha", "tya"), (r"cho", "tyo"), (r"chu", "tyu"), (r"ja", "zya"),
         (r"jo", "zyo"), (r"ju", "zyu"), (r"wo", "o"), (r"(?<=[a-z])ha(?=[a-z])", "wa"), (r"l", "r"), (r"v", "b"),
         (r"([a-z])\1", r"\1")]


@lru_cache(maxsize=8192)
def fold(text: str) -> str:
    """Comparable form of a name in any script: Latin reading, lower case, no spaces/punctuation, and romaji
    spelling variants folded together. 'Kyōran Hey Kids!!' == 'Kyouran Hey Kids!' == '狂乱 Hey Kids!!'."""
    s = unicodedata.normalize("NFKC", reading(text)).lower()
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    s = re.sub(r"[^a-z0-9]+", "", s)
    for pattern, repl in _FOLD:
        s = re.sub(pattern, repl, s)
    return s


@lru_cache(maxsize=8192)
def loose_fold(text: str) -> str:
    """fold() that also ignores voicing, which machine readings of kanji often get wrong ('米津玄師' is read
    'yonetsu genshi', the name is 'Yonezu Kenshi'): g=k, z=s, d=t, b=p=h, tsu=su."""
    s = fold(text).replace("tu", "su")
    return s.translate(str.maketrans("gzdbp", "ksthh"))


def _orders(text: str) -> list[str]:
    """The name with its words rotated: 'Konomi Suzuki' -> also 'Suzuki Konomi' (family name first in Japanese)."""
    words = [w for w in re.split(r"\s+", reading(text).strip()) if w]
    if not 2 <= len(words) <= 4:
        return [text]
    return [" ".join(words[i:] + words[:i]) for i in range(len(words))]


def similarity(a: str, b: str) -> float:
    """0-100: how alike two names are, in any script. Person names may be in either order
    ('Suzuki Konomi' == 'Konomi Suzuki')."""
    if not fold(a) or not fold(b):
        return 0.0
    score = 0.0
    for x in _orders(a):
        for y in _orders(b):
            score = max(score, fuzz.ratio(fold(x), fold(y)), fuzz.ratio(loose_fold(x), loose_fold(y)) - 3)
    return score


def consonants_alike(a: str, b: str, threshold: float = 90) -> bool:
    """Katakana adds vowels to loanwords ('ラグトレイン' reads 'ragutorein', the name is 'Lagtrain'): compare the
    consonants only. 'Lagtrain' ~ 'ラグトレイン' (rgtrn), 'Kissaki' !~ 'サイサキ' (ksk / ssk)."""
    def skeleton(x: str) -> str:
        f = re.sub(r"n(?=[bpm])", "m", fold(x))  # ン before b/p/m is an m: 'アンブレラ' = 'umbrella'
        f = f.translate(str.maketrans("gzdbp", "ksthh"))
        return f[:1] + re.sub(r"[aeiouy]", "", f[1:])
    sa, sb = skeleton(a), skeleton(b)
    return bool(sa) and bool(sb) and fuzz.ratio(sa, sb) >= threshold


def same_name(a: str, b: str, threshold: float = 85) -> bool:
    return similarity(a, b) >= threshold


def contained(name: str, text: str, threshold: float = 88) -> bool:
    """Is `name` (any script) written somewhere in `text` (any script)?"""
    fn, ft = fold(name), fold(text)
    if len(fn) < 2 or not ft:
        return False
    # 'Yasuha' folds to 'yasuha' alone but to 'yasuwa…' inside a longer text (the は rule needs a next letter)
    forms = [fn, fn[:-2] + "wa"] if fn.endswith("ha") else [fn]
    if any(f in ft for f in forms):
        return True
    return len(fn) >= 4 and max(fuzz.partial_ratio(f, ft) for f in forms) >= threshold


_BRACKET_CHARS = re.compile(r"[()\[\]【】「」『』（）{}<>\"“”‘’]|(?:^|(?<=\s))'|'(?=\s|$)")
_SEPARATORS = re.compile(r"\s+[-–—~:]\s+|[/／|｜×]|\s+(?:by|feat\.?|ft\.?|vo\.)\s+", re.IGNORECASE)


_EDGE = " .,!?・·•:;@#*+=~-–—_"


def _text_pieces(text: str) -> list[str]:
    text = _BRACKET_CHARS.sub(" | ", unicodedata.normalize("NFKC", text))
    return [p.strip(_EDGE) for p in _SEPARATORS.split(text) if p.strip(_EDGE)]


def _order_free_ratio(candidate: str, target_fold: str) -> float:
    score = fuzz.ratio(fold(candidate), target_fold)
    words = candidate.split()
    if len(words) == 2:  # 'Konomi Suzuki' for 鈴木このみ (family name first in Japanese)
        score = max(score, fuzz.ratio(fold(f"{words[1]} {words[0]}"), target_fold))
    return score


def latin_in_text(native: str, text: str, threshold: float = 82) -> str:
    """The romaji spelling of `native` written in `text`, or ''.
    ('オトノケ', 'Creepy Nuts - オトノケ(Otonoke) 【Official MV】') -> 'Otonoke'
    ('それは小さな光のような', 'Sayuri - Sore wa Shiisana Hikari no Youna / ...') -> 'Sore wa Shiisana Hikari no Youna'"""
    if not has_japanese(native) or not text:
        return ""
    target = fold(native)
    if len(target) < 2:
        return ""
    best, best_score = "", 0.0
    runs: list[list[str]] = []
    for piece in _text_pieces(text):
        # Runs of Latin words ('さユり · Sayuri' -> 'Sayuri'); a run may carry extra words ('Sayuri Mikazuki no
        # Koukai'), so every stretch of words in it is tried.
        run: list[str] = []
        for w in (w.strip(_EDGE) for w in piece.split()):
            if w and is_latin(w) and not has_japanese(w):
                run.append(w)
            elif w:
                runs.append(run)
                run = []
        runs.append(run)
    for words in (r for r in runs if r):
        for i in range(len(words)):
            for j in range(i + 1, min(len(words), i + 12) + 1):
                cand = " ".join(words[i:j])
                if not 0.85 <= len(fold(cand)) / len(target) <= 1.18:  # 'kurakuraID' is not 'kurakura'
                    continue
                score = _order_free_ratio(cand, target)
                if score > best_score or (score == best_score and len(cand) > len(best)):
                    best, best_score = cand, score
    return best if best_score >= threshold else ""


def nice_case(name: str) -> str:
    """'siinamota' -> 'Siinamota' (an all-lowercase romaji name found in a title); anything else unchanged."""
    return name[:1].upper() + name[1:] if name.islower() else name
