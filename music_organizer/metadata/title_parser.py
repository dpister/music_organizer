"""Turn messy YouTube titles into clean artist / title / series / variant.

Rules-based and deliberately conservative: when unsure, it says so (confident=False)
so the track is flagged for review instead of being silently mislabelled.
Users can add their own rules (extra noise words, find => replace) in Settings.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

VARIANTS = (
    "original", "nightcore", "sped_up", "slowed", "slowed_reverb", "remix", "cover",
    "extended", "live", "8d", "instrumental", "acoustic",
)
VARIANT_LABELS = {
    "original": "Original", "nightcore": "Nightcore", "sped_up": "Sped Up", "slowed": "Slowed",
    "slowed_reverb": "Slowed + Reverb", "remix": "Remix", "cover": "Cover", "extended": "Extended",
    "live": "Live", "8d": "8D Audio", "instrumental": "Instrumental", "acoustic": "Acoustic",
}
# Variants whose marker is removed from the title and re-added as a uniform suffix,
# e.g. "Lemon (slowed+reverb)" -> title "Lemon", file "… - Lemon (Slowed + Reverb)".
# Remix/cover/live/acoustic keep their own wording (it names the remixer / coverer).
SUFFIX_VARIANTS = {"nightcore", "sped_up", "slowed", "slowed_reverb", "8d", "extended", "instrumental"}
# "TV size" is NOT a variant: it describes how the video was cut, not a different version of the song. It is removed
# from titles like other noise, and the length check matches the upload to a database's "TV version" entry.

# Order matters: first match wins (a nightcore of a remix is matched as nightcore).
_VARIANT_PATTERNS: list[tuple[str, str]] = [
    ("slowed_reverb", r"slowed\s*(?:\+|&|and|n'?|x)?\s*reverb(?:ed)?"),
    ("nightcore", r"\bnightcore\b"),
    ("sped_up", r"\b(?:sped|speed)[\s-]*up\b"),
    ("slowed", r"\bslowed(?:\s*down)?\b"),
    ("8d", r"\b8d(?:\s*audio)?\b"),
    ("remix", r"\b(?:remix|rmx|bootleg|mashup)\b"),
    ("cover", r"\bcover(?:ed)?\b|歌ってみた|弾いてみた"),
    ("live", r"[(\[【]\s*live\b[^)\]】]*[)\]】]|\blive\s+(?:at|in|from|ver\.?|version)\b"),
    ("acoustic", r"[(\[【][^)\]】]*\bacoustic\b[^)\]】]*[)\]】]|\bacoustic\s+(?:ver\.?|version)\b"),
    ("instrumental", r"\binstrumental\b|\boff[\s-]*vocal\b|\bkaraoke\b|\bno\s+vocals?\b"),
    ("extended", r"\bextended(?:\s*(?:mix|version|ver\.?))?\b"),
]
_VARIANT_RES = [(v, re.compile(p, re.IGNORECASE)) for v, p in _VARIANT_PATTERNS]
_SUFFIX_STRIP_RES = [r for v, r in _VARIANT_RES if v in SUFFIX_VARIANTS]

# Words that carry no song information.
_NOISE = re.compile(
    r"""\b(?:
        official(?:\s+(?:music|lyrics?|hd|4k))?(?:\s+(?:video|audio|mv|visuali[sz]er))?
      | (?:music|lyrics?|lyric)\s+video | (?:with\s+|w/\s*)?lyrics? | visuali[sz]er
      | audio | video | hq | hd | 4k | uhd | \d{3,4}p | \d{2}fps | high\s+quality | best\s+quality
      | mv | pv | amv | mad | gmv | full(?:\s*(?:version|ver\.?|song|size))? | complete | creditless | nc
      | eng(?:lish)?\s*subs? | (?:eng|english|romaji|kanji|jp)(?:\s*/\s*(?:eng|english|romaji|kanji|jp))*\s*(?:lyrics|subs?)?
      | subbed | sub | free\s+download | download | out\s+now | no\s+copyright | copyright\s+free | ncs(?:\s+release)?
      | español | espanol | legendado | subtitulado | vostfr | pt-br
      | tv\s*(?:size|ver\.?|version) | tvサイズ
      | 字幕 | 高音質 | 歌詞 | 公式
    )\b""",
    re.IGNORECASE | re.VERBOSE,
)
_BRACKETS = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]|【([^【】]*)】|｛([^｛｝]*)｝")
_QUOTED = re.compile(r"[「『“\"]([^」』”\"]+)[」』”\"]")
_ANIME_MARK = re.compile(
    r"\b(?:op|ed|opening|ending|anime|insert\s+song)\s*\d*\b|アニメ|主題歌|オープニング|エンディング", re.IGNORECASE
)
_KIND = r"(?P<kind>op|ed|opening|ending)(?:\s*(?P<num>\d+))?(?:\s+(?:theme|song)\b)?"
# "Naruto Shippuden Opening 16" (series + marker, nothing after)
_ANIME_SPLIT = re.compile(rf"^(?P<series>.*?)\s*[-:|]?\s*\b{_KIND}\b(?:\s*(?:full|tv\s*size))?\s*[-:|]?\s*$",
                          re.IGNORECASE)
# "Aho Girl Opening FULL (Zenryoku☆Summer!)" / "Angel Beats Op Full HD w/lyrics My Soul, Your Beats!"
_ANIME_INLINE = re.compile(rf"^(?P<series>.+?)[\s-]+{_KIND}\b(?P<rest>.*)$", re.IGNORECASE)
# "OP Shinmai Maou no Testament Full" (marker first)
_ANIME_PREFIX = re.compile(rf"^{_KIND}\b\s+(?P<series>.+)$", re.IGNORECASE)
_OST_MARK = re.compile(r"\b(?:o\.?s\.?t\.?|(?:original\s+)?sound\s*track|bgm|game\s+music)\b", re.IGNORECASE)
# "Kara no Kyoukai OST 1 M13" / "Tengen Toppa Gurren Lagann OST Sorairo Days" / "Ao no Exorcist Original Sound track 03 U & Cloud"
_OST_INLINE = re.compile(r"^(?P<series>.+?)\s+(?:o\.?s\.?t\.?|(?:original\s+)?sound\s*track)\s*\d*\s+(?P<rest>.+)$",
                         re.IGNORECASE)


def _strip_track_number(title: str) -> str:
    """'2: 02. The First Layer' / '03 U & Cloud' / '07 - Resurrections' -> the song name."""
    return re.sub(r"^(?:\d{1,3}\s*[-.:)]?\s+|\d{1,3}\s*[-.:)]\s*)+", "", title).strip()
_DASH_SPLIT = re.compile(r"\s+[-–—~|｜]\s+|\s*[｜|✧◆♦※]\s*")
_JP_QUOTE = re.compile(r"[「『]([^」』]*)[」』]")
# Junk at the very end of a title: "Kyouran Hey Kids! Full Song + DOWNLOAD"
_TRAIL_NOISE = re.compile(
    r"(?:\s*[+|/-]?\s*\b(?:full(?:\s*(?:version|ver\.?|song|size))?|tv\s*(?:size|ver|version)|download|lyrics?"
    r"|eng\s*subs?|sub|hd|hq|amv|mv|\d{3,4}p)\b\.?)+\s*$",
    re.IGNORECASE)
_SLASH_SPLIT = re.compile(r"\s+/\s+")
_BY = re.compile(r"\s+(?:by|from)\s+(?P<artist>[^()\[\]]+)$", re.IGNORECASE)
_TOPIC = re.compile(r"\s*-\s*Topic$", re.IGNORECASE)
_VEVO = re.compile(r"VEVO$")
_CHANNEL_SUFFIX = re.compile(r"\s*(?:official(?:\s+channel)?|オフィシャル|公式チャンネル)$", re.IGNORECASE)
_NIGHTCORE_PREFIX = re.compile(r"^\s*(?:\[?nightcore\]?)\s*[-:|]?\s*", re.IGNORECASE)


@dataclass
class ParseRules:
    """User-editable extras (Settings page)."""
    noise_words: list[str] = field(default_factory=list)  # removed wherever they appear
    replacements: list[tuple[str, str]] = field(default_factory=list)  # (find, replace), case-insensitive

    @classmethod
    def from_lines(cls, noise_words: list[str], replacement_lines: list[str]) -> ParseRules:
        reps = []
        for line in replacement_lines:
            if "=>" in line:
                find, repl = line.split("=>", 1)
                if find.strip():
                    reps.append((find.strip(), repl.strip()))
        return cls([w.strip() for w in noise_words if w.strip()], reps)

    def apply(self, text: str) -> str:
        for find, repl in self.replacements:
            text = re.sub(re.escape(find), lambda _m: repl, text, flags=re.IGNORECASE)
        for word in self.noise_words:
            text = re.sub(rf"[(\[【]?\s*(?<!\w){re.escape(word)}(?!\w)\s*[)\]】]?", " ", text, flags=re.IGNORECASE)
        return text


@dataclass
class ParsedTitle:
    title: str
    artist: str = ""
    series: str = ""
    variant: str = "original"
    category: str = "Music"
    confident: bool = False
    theme_kind: str = ""  # "OP" / "ED" for anime themes (used for database lookup)
    theme_number: int | None = None
    is_ost: bool = False  # from a soundtrack ("Made in Abyss OST")

    @property
    def theme(self) -> str:
        """Info field: 'OP1', 'ED', 'OST' ..."""
        if self.theme_kind:
            return f"{self.theme_kind}{self.theme_number or ''}"
        return "OST" if self.is_ost else ""
    title_found: bool = True  # False = the title is only a placeholder like "Chobits OP"


def detect_variant(text: str) -> str:
    for variant, rx in _VARIANT_RES:
        if rx.search(text):
            return variant
    return "original"


def variant_suffix(variant: str, title: str = "") -> str:
    if variant in SUFFIX_VARIANTS:
        return f" ({VARIANT_LABELS[variant]})"
    # Remix/cover/live/acoustic normally say so in the title ("(Zedd Remix)"); if not, add it.
    if variant in VARIANT_LABELS and variant != "original" and variant.replace("_", " ") not in title.lower():
        return f" ({VARIANT_LABELS[variant]})"
    return ""


def _tidy(s: str) -> str:
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\(\s*\)|\[\s*\]|【\s*】", "", s)
    return s.strip(" -–—~|｜:・,.").strip()


def _is_noise_only(content: str) -> bool:
    stripped = _NOISE.sub("", content)
    for rx in _SUFFIX_STRIP_RES:
        stripped = rx.sub("", stripped)
    return not re.sub(r"[\s\-+/&,.!|:・x]", "", stripped, flags=re.IGNORECASE)


def _series(text: str) -> str:
    """Series names lose noise words: 'Code Geass Full' -> 'Code Geass'.
    '幼女戦記 OP / Youjo Senki' -> 'Youjo Senki' (keep the last of several spellings)."""
    text = _tidy(_NOISE.sub(" ", text))
    if " / " in text:
        text = text.rsplit(" / ", 1)[1]
    return _tidy(text)


def _kind(word: str) -> str:
    return "OP" if word.lower() in ("op", "opening") else "ED"


def _clean_channel(uploader: str) -> tuple[str, bool]:
    """Return (artist-like name, trusted?) from a channel name."""
    if not uploader:
        return "", False
    if _TOPIC.search(uploader):
        return _TOPIC.sub("", uploader).strip(), True
    if _VEVO.search(uploader) and len(uploader) > 4:
        name = _VEVO.sub("", uploader)
        return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).strip(), True
    cleaned = _CHANNEL_SUFFIX.sub("", uploader).strip()
    return cleaned, cleaned != uploader.strip()


def parse_title(raw_title: str, uploader: str = "", rules: ParseRules | None = None) -> ParsedTitle:
    raw = unicodedata.normalize("NFKC", raw_title or "").strip()
    if rules:
        raw = re.sub(r"\s+", " ", rules.apply(raw)).strip()
    variant = detect_variant(raw)
    category = "Music"
    series = ""
    artist = ""
    kind, number = "", None
    is_ost = False
    title_found = True

    def _set_theme(m: re.Match) -> None:
        nonlocal kind, number, category
        kind = _kind(m.group("kind"))
        number = int(m.group("num")) if m.group("num") else None
        category = "Anime"

    s = _NIGHTCORE_PREFIX.sub("", raw) if variant == "nightcore" else raw

    # 1. Bracket groups: drop noise / suffix-variant markers, pull series out of "(X OST)" / "(X Opening 2)".
    def _bracket(m: re.Match) -> str:
        nonlocal series, category, is_ost
        content = next(g for g in m.groups() if g is not None).strip()
        if _OST_MARK.search(content) and not series:
            series = _tidy(_OST_MARK.sub("", content))
            category, is_ost = "Game", True
            return " "
        if _ANIME_MARK.search(content) and not series:
            am = _ANIME_SPLIT.match(_tidy(_NOISE.sub(" ", content)))  # "[Watamote OP Full Version]"
            if am and am.group("series").strip():
                series = _series(am.group("series"))
                _set_theme(am)
                return " "
        if _is_noise_only(content):
            return " "
        return m.group(0)

    prev = None
    while prev != s:  # nested / repeated groups
        prev = s
        s = _BRACKETS.sub(_bracket, s)

    # 2. Remove free-standing suffix-variant markers ("Song - Slowed + Reverb").
    for rx in _SUFFIX_STRIP_RES:
        s = rx.sub(" ", s)
    # Japanese quotes that only hold junk: 『Lyrics AMV』, 「AMV」
    s = _JP_QUOTE.sub(lambda m: " " if _is_noise_only(m.group(1)) else m.group(0), s)
    s = _tidy(s)

    # 3. Quoted song name: 'Demon Slayer Opening『Gurenge』by LiSA' / 'YOASOBI「夜に駆ける」'.
    title = ""
    qm = _QUOTED.search(s)
    if qm:
        title = qm.group(1).strip()
        before = _tidy(s[: qm.start()])
        after = _tidy(_NOISE.sub(" ", s[qm.end():]))  # "FULL Version - Shinsei Kamattechan" -> "Shinsei Kamattechan"
        if " - " in title:  # 『Frederic - Kanashii Ureshii』
            inner_artist, inner_title = (x.strip() for x in title.split(" - ", 1))
            if inner_artist and inner_title:
                artist, title = inner_artist, inner_title
        bm = _BY.match(" " + after) if after else None
        if bm and not artist:
            artist = _tidy(bm.group("artist"))
        elif after and not artist and not _is_noise_only(after):
            artist = _tidy(after)
        if before:
            am = _ANIME_SPLIT.match(before)
            if am:
                series = series or _series(am.group("series"))
                _set_theme(am)
            elif _OST_MARK.search(before):
                series = series or _tidy(_OST_MARK.split(before)[0])
                category, is_ost = "Game", True
            elif not artist:
                artist = before
    else:
        # 4. "Title / Artist" (Japanese convention) or "Artist - Title".
        parts = [p for p in (_tidy(x) for x in _SLASH_SPLIT.split(s)) if p]
        if len(parts) == 2 and not _DASH_SPLIT.search(s):
            title, artist = parts
        else:
            parts = [p for p in (_tidy(x) for x in _DASH_SPLIT.split(s)) if p and not _is_noise_only(p)]
            # A part that is (or ends with) "Opening 3": everything before it is the series, after it the song.
            # "Sword Art Online II ✧ Opening 3 full ✧ Ignite" / "Akame Ga Kill - OP1|Skyreach"
            marker = next(((i, m) for i, p in enumerate(parts[:-1]) if (m := _ANIME_SPLIT.match(p))), None)
            if marker and _series(" ".join([*parts[: marker[0]], marker[1].group("series")])):
                i, am = marker
                series = series or _series(" ".join([*parts[:i], am.group("series")]))
                _set_theme(am)
                title = " - ".join(parts[i + 1:])
                if " - " in title:  # "... Opening | Kenshi Yonezu - Peace Sign"
                    artist, title = (x.strip() for x in title.split(" - ", 1))
            elif len(parts) >= 2:
                left, right = parts[0], " - ".join(parts[1:])
                if _OST_MARK.search(left):
                    series = series or _tidy(_OST_MARK.split(left)[0])
                    category, is_ost = "Game", True
                    title = _strip_track_number(right) or right
                elif len(parts) == 2 and _OST_MARK.search(right) and _tidy(_OST_MARK.split(right)[0]):
                    # "Hanezeve Caradhina | Made in Abyss OST": the series comes second
                    series = series or _tidy(_OST_MARK.split(right)[0])
                    category, is_ost = "Game", True
                    title = _strip_track_number(left) or left
                else:
                    artist, title = left, right
            else:
                title = parts[0] if parts else s
                # 5. Inline anime theme: "<Series> Opening [n] [FULL] [noise] [(Song) | Song]".
                im = _ANIME_INLINE.match(title)
                pm = _ANIME_PREFIX.match(title)
                om = _OST_INLINE.match(title)
                if not series and not im and pm and _series(pm.group("series")):
                    series = _series(pm.group("series"))
                    _set_theme(pm)
                    title = f"{series} {kind}{number or ''}".strip()
                    title_found = False
                elif not series and not im and om and _series(om.group("series")):
                    series = _series(om.group("series"))
                    category, is_ost = "Game", True
                    title = _strip_track_number(om.group("rest")) or om.group("rest")
                elif im and not series and im.group("series").strip():
                    series = _series(im.group("series"))
                    _set_theme(im)
                    rest = _NOISE.sub(" ", im.group("rest"))
                    rest = re.sub(r"[(\[【]\s*[)\]】]", " ", rest)  # brackets emptied by noise removal
                    rest = _tidy(re.sub(r"^\s*[(\[【](.*)[)\]】]\s*$", r"\1", _tidy(rest)))
                    if rest and not _is_noise_only(rest):
                        title = rest
                    else:
                        title = f"{series} {kind}{number or ''}".strip()
                        title_found = False
        if not artist:
            bm = _BY.search(title)
            if bm:
                artist = _tidy(bm.group("artist"))
                title = _tidy(title[: bm.start()])

    if category == "Music" and _ANIME_MARK.search(raw):
        category = "Anime"

    # 6. Channel name as artist (only for trusted channels like "X - Topic" / VEVO).
    channel_artist, trusted = _clean_channel(uploader)
    if trusted and not artist:
        artist = channel_artist

    title = _tidy(_TRAIL_NOISE.sub("", title)) or _tidy(title) or _tidy(raw)
    confident =bool(title_found and title and (artist or series))
    return ParsedTitle(title=title, artist=artist, series=series, variant=variant, category=category,
                       confident=confident, theme_kind=kind, theme_number=number, title_found=title_found,
                       is_ost=is_ost)
