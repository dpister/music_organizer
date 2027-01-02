"""Turn messy YouTube titles into clean artist / title / series / variant.

Rules-based and deliberately conservative: when unsure, it says so (confident=False)
so the track is flagged for review instead of being silently mislabelled.
`ParseRules.noise_words`: extra words to remove (the library's settings.json, not on the Settings page).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

VARIANTS = (
    "original", "nightcore", "sped_up", "slowed", "slowed_reverb", "remix", "cover",
    "extended", "live", "instrumental", "edit",
)
VARIANT_LABELS = {
    "original": "Original", "nightcore": "Nightcore", "sped_up": "Sped Up", "slowed": "Slowed",
    "slowed_reverb": "Slowed + Reverb", "remix": "Remix", "cover": "Cover", "extended": "Extended",
    "live": "Live", "instrumental": "Instrumental", "edit": "Edit",
}
# Variants that were merged into another one (songs still carrying them are moved by the clean-up job; any other
# unknown variant, like the removed "8d", becomes "original").
OLD_VARIANTS = {"acoustic": "instrumental"}
# Variants whose marker is removed from the title and re-added as a uniform suffix,
# e.g. "Lemon (slowed+reverb)" -> title "Lemon", file "… - Lemon (Slowed + Reverb)".
# Remix/cover/live/edit keep their own wording (it names the remixer / coverer / the kind of edit).
SUFFIX_VARIANTS = {"nightcore", "sped_up", "slowed", "slowed_reverb", "extended", "instrumental"}
# "TV size" is NOT a variant: it describes how the video was cut, not a different version of the song. It is removed
# from titles like other noise, and the length check matches the source to a database's "TV version" entry.

# Order matters: first match wins (a nightcore of a remix is matched as nightcore).
_VARIANT_PATTERNS: list[tuple[str, str]] = [
    ("slowed_reverb", r"slowed\s*(?:\+|&|and|n'?|x)?\s*reverb(?:ed)?"),
    ("nightcore", r"\bnightcore\b"),
    ("sped_up", r"\b(?:sped|speed)[\s-]*up\b"),
    ("slowed", r"\bslowed(?:\s*down)?\b"),
    ("remix", r"\b(?:remix|rmx|bootleg|mashup)\b"),
    ("cover", r"\bcover(?:ed)?\b|歌ってみた|弾いてみた"),
    ("live", r"[(\[【]\s*live\b[^)\]】]*[)\]】]|\blive\s+(?:at|in|from|ver\.?|version)\b"),
    # acoustic versions are filed under Instrumental (one variant for both)
    ("instrumental", r"\binstrumental\b|\boff[\s-]*vocal\b|\bkaraoke\b|\bno\s+vocals?\b"
                     r"|[(\[【][^)\]】]*\bacoustic\b[^)\]】]*[)\]】]|\bacoustic\s+(?:ver\.?|version)\b"),
    ("extended", r"\bextended(?:\s*(?:mix|version|ver\.?))?\b"),
    # A fan's edit of a song ("(No Opera Edit)"). Not the edits record labels release under that name ("Radio
    # Edit"): databases list those as the song itself. Not "(Anime Edit)" either: that is the anime's cut.
    ("edit", r"(?<!radio\s)(?<!single\s)(?<!album\s)(?<!video\s)(?<!anime\s)(?<!clean\s)(?<!tv\s)\bedit\b"),
]
_VARIANT_RES = [(v, re.compile(p, re.IGNORECASE)) for v, p in _VARIANT_PATTERNS]
_SUFFIX_STRIP_RES = [r for v, r in _VARIANT_RES if v in SUFFIX_VARIANTS]

# Words that carry no song information: (how the Settings page shows it, pattern). Order matters (the first
# alternative that matches wins). Your own words (Settings) are plain text and are removed before these.
BUILTIN_NOISE: list[tuple[str, str]] = [
    ("official (music) video / audio", r"official(?:\s+(?:music|lyrics?|hd|4k))?(?:\s+(?:video|audio|mv|visuali[sz]er))?"),
    ("music video, lyric video", r"(?:music|lyrics?|lyric)\s+video"),
    ("(with) lyrics", r"(?:with\s+|w/\s*)?lyrics?"),
    ("visualizer", r"visuali[sz]er"),
    ("audio", r"audio"), ("video", r"video"), ("HQ", r"hq"), ("HD", r"hd"), ("4K", r"4k"), ("UHD", r"uhd"),
    ("1080p", r"\d{3,4}p"), ("60fps", r"\d{2}fps"), ("high quality", r"high\s+quality"),
    ("best quality", r"best\s+quality"),
    ("MV", r"mv"), ("PV", r"pv"), ("AMV", r"amv"), ("MAD", r"mad"), ("GMV", r"gmv"),
    ("full (version / song / size)", r"full(?:\s*(?:version|ver\.?|song|size))?"),
    ("complete", r"complete"), ("creditless", r"creditless"), ("NC", r"nc"),
    ("eng subs", r"eng(?:lish)?\s*subs?"),
    ("eng / romaji / kanji lyrics", r"(?:eng|english|romaji|rom|kanji|jp)(?:\s*/\s*(?:eng|english|romaji|rom|kanji|jp))*\s*(?:lyrics|subs?)?"),
    ("color coded", r"colou?r\s*coded"),
    ("subbed", r"subbed"), ("sub", r"sub"), ("free download", r"free\s+download"), ("download", r"download"),
    ("out now", r"out\s+now"), ("no copyright", r"no\s+copyright"), ("copyright free", r"copyright\s+free"),
    ("NCS (release)", r"ncs(?:\s+release)?"),
    ("español", r"español"), ("espanol", r"espanol"), ("legendado", r"legendado"),
    ("subtitulado", r"subtitulado"), ("vostfr", r"vostfr"), ("pt-br", r"pt-br"),
    ("TV size / version", r"tv\s*(?:size|ver\.?|version)"), ("TVサイズ", r"tvサイズ"),
    ("HD ver. / full ver.", r"(?:hd|hq|full|mv|pv)\s*ver\.?"),
    ("original song", r"original\s+song"), ("オリジナル曲", r"オリジナル曲"), ("字幕", r"字幕"), ("高音質", r"高音質"),
    ("歌詞", r"歌詞"), ("公式", r"公式"), ("フルver", r"フル\s*(?:ver\.?|バージョン|サイズ)"),
]
_NOISE = re.compile(r"\b(?:" + "|".join(pattern for _label, pattern in BUILTIN_NOISE) + r")\b", re.IGNORECASE)
_BRACKETS = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]|【([^【】]*)】|｛([^｛｝]*)｝")
_QUOTED = re.compile(r"[「『“\"]([^」』”\"]+)[」』”\"]")
_ANIME_MARK = re.compile(
    r"\b(?:op|ed|opening|ending|anime|insert\s+song)\s*\d*\b|アニメ|主題歌|オープニング|エンディング", re.IGNORECASE
)
_KIND = r"(?P<kind>op|ed|opening|ending|intro\s+song)(?:\s*(?P<num>\d+))?(?:\s+(?:theme|song)\b)?"
# "Naruto Shippuden Opening 16" (series + marker, nothing after)
_ANIME_SPLIT = re.compile(rf"^(?P<series>.*?)\s*[-:|]?\s*\b{_KIND}\b(?:\s*(?:full|tv\s*size))?\s*[-:|+]?\s*$",
                          re.IGNORECASE)
# "Aho Girl Opening FULL (Zenryoku☆Summer!)" / "Angel Beats Op Full HD w/lyrics My Soul, Your Beats!"
_ANIME_INLINE = re.compile(rf"^(?P<series>.+?)[\s-]+{_KIND}\b(?P<rest>.*)$", re.IGNORECASE)
# "OP Shinmai Maou no Testament Full" (marker first)
_ANIME_PREFIX = re.compile(rf"^{_KIND}\b\s+(?P<series>.+)$", re.IGNORECASE)
_OST_MARK = re.compile(r"\b(?:o\.?s\.?t\.?|(?:original\s+)?sound\s*track|bgm|game\s+music)\b", re.IGNORECASE)
# "Kara no Kyoukai OST 1 M13" / "Tengen Toppa Gurren Lagann OST Sorairo Days" / "Ao no Exorcist Original Sound track 03 U & Cloud"
_OST_INLINE = re.compile(r"^(?P<series>.+?)\s+(?:o\.?s\.?t\.?|(?:original\s+)?sound\s*track)\s*\d*\s+(?P<rest>.+)$",
                         re.IGNORECASE)


def _same_reading(a: str, b: str) -> bool:
    from music_organizer.metadata.romaji import contained, has_japanese, similarity  # noqa: PLC0415
    return similarity(a, b) >= 80 or (has_japanese(b) and contained(b, a, 85))


def is_latin_text(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and all(ord(c) < 0x250 for c in letters)


def _strip_track_number(title: str) -> str:
    """'2: 02. The First Layer' / '03 U & Cloud' / '07 - Resurrections' -> the song name."""
    return re.sub(r"^(?:\d{1,3}\s*[-.:)]?\s+|\d{1,3}\s*[-.:)]\s*)+", "", title).strip()
_DASH_SPLIT = re.compile(r"\s+[-–—~|｜_]\s+|\s*[｜|✧◆♦※]\s*")
# '(Anime Version)': the anime's cut of a song - not a variant, but a sign the song is from an anime
_ANIME_VERSION = re.compile(r"^\s*anime\s+(?:version|ver\.?|edit|size|cut)\s*$", re.IGNORECASE)
_JP_QUOTE = re.compile(r"[「『]([^」』]*)[」』]")
# '(Attack on Titan anime theme)': the bracket names the anime
_ANIME_THEME = re.compile(r"^(?P<series>.+?)\s+anime\s+(?:theme(?:\s+song)?|song|opening|ending)$", re.IGNORECASE)
# 'Kill La Kill (Ruyko's theme)': a character's theme from the soundtrack of the series before it
_CHARACTER_THEME = re.compile(r"^(?P<series>.+?)\s*\((?P<who>[^()]*?)'?s?\s+theme\)$", re.IGNORECASE)
# '…MV(フルver)TVアニメ『ゴールデンカムイ』第二期OPテーマ': the anime named after the song (Japanese description)
_JP_ANIME_NOTE = re.compile(r"アニメ\s*[『「](?P<series>[^』」]+)[』」](?P<rest>[^『「]*)")
# 'オトノケ(Otonoke)': the song's name, then its reading in Latin letters
_NATIVE_LATIN = re.compile(r"^(?P<native>[^()（）]+?)\s*[(（](?P<latin>[^()（）]+)[)）]$")
# Junk at the very end of a title: "Kyouran Hey Kids! Full Song + DOWNLOAD"
_TRAIL_NOISE = re.compile(
    r"(?:\s*[+|/-]?\s*\b(?:full(?:\s*(?:version|ver\.?|song|size))?|tv\s*(?:size|ver|version)|download|lyrics?"
    r"|eng\s*subs?|sub|hd|hq|amv|mv|pv|\d{3,4}p)\b\.?)+\s*$",
    re.IGNORECASE)
_SLASH_SPLIT = re.compile(r"\s+/\s+")
_BY = re.compile(r"\s+(?:by|from)\s+(?P<artist>[^()\[\]【】「」『』]+)$", re.IGNORECASE)
_BARE_KIND = re.compile(rf"^\W*{_KIND}\W*$", re.IGNORECASE)  # '[FULL - OP]' after noise removal: just the marker
_THEME_SONG = re.compile(r"^(?:main\s+|movie\s+)?theme(?:\s+song)?$", re.IGNORECASE)
# '【東方】Bad Apple!! PV【影絵】': short Japanese tags around a Latin title
_CJK_TAG = re.compile(r"^\s*【([^】a-zA-Z]{1,8})】|【([^】a-zA-Z]{1,8})】\s*$")
# 'Inkya Impulse (インキャインパルス) Asobi Asobase': the song (with its Japanese name), then the series
_SONG_THEN_SERIES = re.compile(r"^(?P<title>[^()（）]*[A-Za-z][^()（）]*?)\s*[(（](?P<native>[^)）]*[぀-ヿ㐀-鿿][^)）]*)[)）]"
                               r"\s*(?P<series>[A-Za-z].+)$")
# Separators only artist lists have: 'Mika Nakashima x Hyde', 'Mafuyu, Maika, Kaho', 'A feat. B'
_ARTIST_LIST = re.compile(r"\s[x×]\s|,\s|\sfeat\.?\s|\sft\.?\s|\s&\s", re.IGNORECASE)


def _artist_title(left: str, right: str) -> tuple[str, str]:
    """'Artist - Title' is the usual order, but '「KISS OF DEATH - Mika Nakashima x Hyde」' is 'Title - Artist':
    the side that is a list of names is the artist."""
    if _ARTIST_LIST.search(right) and not _ARTIST_LIST.search(left):
        return right, left
    return left, right
_TOPIC = re.compile(r"\s*-\s*Topic$", re.IGNORECASE)
_VEVO = re.compile(r"VEVO$")
_CHANNEL_SUFFIX = re.compile(r"\s*(?:official(?:\s+channel)?|オフィシャル|公式チャンネル)$", re.IGNORECASE)
_NIGHTCORE_PREFIX = re.compile(r"^\s*(?:\[?nightcore\]?)\s*[-:|]?\s*", re.IGNORECASE)


@dataclass
class ParseRules:
    """Your own words to remove from video titles (Settings page), on top of BUILTIN_NOISE."""
    noise_words: list[str] = field(default_factory=list)  # removed wherever they appear

    def apply(self, text: str) -> str:
        for word in (w.strip() for w in self.noise_words):
            if word:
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


_EDIT_BRACKET = re.compile(r"[(\[【]\s*([^()\[\]【】]*\bedit)\s*[)\]】]", re.IGNORECASE)
_EDIT_TRAILING = re.compile(r"(?:^|[-–—|:)\]】]\s*)((?:[\w']+\s+){1,3}edit)\s*$", re.IGNORECASE)


def edit_kind(text: str) -> str:
    """What kind of edit a title describes, as it is written into the song's title (like a remix names its
    remixer): 'Song (No Opera Edit)' -> 'No Opera Edit'. '' if the title doesn't say."""
    m = _EDIT_BRACKET.search(text or "") or _EDIT_TRAILING.search(text or "")
    kind = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
    return "" if kind.lower() == "edit" else kind


def without_edit_kind(title: str) -> str:
    """'Song (No Opera Edit)' -> 'Song': the name databases have the song under."""
    base = _tidy(_EDIT_TRAILING.sub(" ", _EDIT_BRACKET.sub(" ", title or "")))
    return base or title


def variant_suffix(variant: str, title: str = "") -> str:
    if variant in SUFFIX_VARIANTS:
        return f" ({VARIANT_LABELS[variant]})"
    # Remix/cover/live/edit normally say so in the title ("(Zedd Remix)"); if not, add it.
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
    return "ED" if word.lower() in ("ed", "ending") else "OP"  # 'intro song' is the opening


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
    anime_version = False

    def _set_theme(m: re.Match) -> None:
        nonlocal kind, number, category
        kind = _kind(m.group("kind"))
        number = int(m.group("num")) if m.group("num") else None
        category = "Anime"

    s = _NIGHTCORE_PREFIX.sub("", raw) if variant == "nightcore" else raw
    s = re.sub(r"(?<!\w)''(?=\S)", '"', s)  # ''KICK BACK" (two single quotes as an opening quote)
    s = re.sub(r"\s*\{[^{}]*\}", " ", s)  # '{kjworldlyrics}': an uploader's tag, never part of the song
    # '(Parasyte:The Maxim / Kiseijuu: Sei no Kakuritsu) OST': the bracket names the soundtrack's series
    s = re.sub(r"\(([^()]+)\)\s*(o\.?s\.?t\.?|(?:original\s+)?sound\s*track)(?=\W|$)", r"(\1 \2)", s,
               flags=re.IGNORECASE)
    s = re.sub(r"\s+-\s*(by|from)\s+", r" \1 ", s, flags=re.IGNORECASE)  # 'I AM -by KEN ARAI'

    # 1. Bracket groups: drop noise / suffix-variant markers, pull series out of "(X OST)" / "(X Opening 2)".
    def _bracket(m: re.Match) -> str:
        nonlocal series, category, is_ost, anime_version
        content = next(g for g in m.groups() if g is not None).strip()
        if _ANIME_VERSION.match(content):
            category, anime_version = "Anime", True
            return " "
        at = _ANIME_THEME.match(content)
        if at and not series:
            series, category = _series(at.group("series")), "Anime"
            return " "
        if _OST_MARK.search(content) and not series:
            series = _series(_OST_MARK.sub(" ", content))  # "(Official Soundtrack)" names no series
            category, is_ost = "Game", True
            return " "
        if _ANIME_MARK.search(content) and not series:
            am = _ANIME_SPLIT.match(_tidy(_NOISE.sub(" ", content)))  # "[Watamote OP Full Version]"
            if am and am.group("series").strip():
                series = _series(am.group("series"))
                _set_theme(am)
                return " "
            bare = _BARE_KIND.match(_tidy(_NOISE.sub(" ", content)))  # "[FULL - OP]"
            if bare and not kind:
                _set_theme(bare)
                return " "
        if _is_noise_only(content):
            return " "
        return m.group(0)

    prev = None
    while prev != s:  # nested / repeated groups
        prev = s
        s = _BRACKETS.sub(_bracket, s)

    if re.search(r"[A-Za-z]", _CJK_TAG.sub("", s)):
        s = _CJK_TAG.sub(" ", s)
    # "kiseijuu OST- Speak" -> "kiseijuu OST - Speak" (but not "Wa -cycle- Hana")
    s = re.sub(r"(?<!\S)([^\s\-]\S*?)-\s+(?=\S)", r"\1 - ", s)
    # "Keijo!!!!! Op Full [DREAMxSCRAMBLE - AiRI]": a bracket holding "song - artist" in an anime title
    if not _QUOTED.search(s) and _ANIME_MARK.search(s):
        s = re.sub(r"[\[【]([^\[\]【】]+\s-\s[^\[\]【】]+)[\]】]", r"「\1」", s, count=1)

    # 2. Remove free-standing suffix-variant markers ("Song - Slowed + Reverb").
    for rx in _SUFFIX_STRIP_RES:
        s = rx.sub(" ", s)
    # Japanese quotes that only hold junk: 『Lyrics AMV』, 「AMV」
    s = _JP_QUOTE.sub(lambda m: " " if _is_noise_only(m.group(1)) else m.group(0), s)
    s = _tidy(s)
    # '【Ado】クラクラ' / '【GUMI】 GAME OVER': the artist in brackets, then just the song
    lead = re.match(r"^【(?P<artist>[^】]{1,30})】\s*(?P<rest>[^【】「」『』\"“”]+)$", s)
    if lead and not _DASH_SPLIT.search(lead.group("rest")) and not _SLASH_SPLIT.search(lead.group("rest")) \
            and not _ANIME_MARK.search(s) and not _OST_MARK.search(s):
        artist, s = _tidy(lead.group("artist")), _tidy(lead.group("rest"))

    # 3. Quoted song name: 'Demon Slayer Opening『Gurenge』by LiSA' / 'YOASOBI「夜に駆ける」'.
    title = ""
    qm = _QUOTED.search(s)
    if qm:
        title = qm.group(1).strip()
        # 'Vickeblanka/ 「Black Rover」': the separator before the quote belongs to neither
        before = re.sub(r"[\s/／|｜:：\-–—~～]+$", "", _tidy(s[: qm.start()]))
        after = _tidy(_NOISE.sub(" ", s[qm.end():]))  # "FULL Version - Shinsei Kamattechan" -> "Shinsei Kamattechan"
        jp = _JP_ANIME_NOTE.search(after)
        if jp and not series:  # 'さユり『レイメイ』MV TVアニメ『ゴールデンカムイ』第二期OPテーマ'
            series, category = jp.group("series").strip(), "Anime"
            km = re.search(r"\b(OP|ED)\b|オープニング|エンディング", jp.group("rest"), re.IGNORECASE)
            if km and not kind:
                kind = "ED" if (km.group(1) or "").upper() == "ED" or km.group(0) == "エンディング" else "OP"
        if before and not _ANIME_MARK.search(before) and not _OST_MARK.search(before) \
                and re.search(r"[「『(（]", after):
            # '酸欠少女さユり『アノニマス』MV(フルver)「消滅都市」コラボソング': the artist comes before the song; what
            # follows is a description (with more quoted names)
            after = ""
        if series and after and re.match(r"^[぀-ヿ㐀-鿿]+\s+[A-Za-z]", after):
            # '"Red Swan" (Attack on Titan anime theme) - 進撃の巨人 YOSHIKI feat. HYDE': the anime's Japanese name
            after = after.split(None, 1)[1]
        ct = _CHARACTER_THEME.match(before)
        if ct and not series:  # 'Kill La Kill (Ruyko's theme) "Don't lose your way"'
            series, category, is_ost, before = _series(ct.group("series")), "Anime", True, ""
        # '「Silent Solitude」/ OxT | OVERLORD 第三季 ED': the artist is the first piece after the song
        after = next((x for x in (_tidy(x) for x in re.split(r"\s*[|｜/]\s*", after)) if x), "")
        qa = _ANIME_SPLIT.match(_tidy(_NOISE.sub(" ", title)))
        if qa and _series(qa.group("series")) and before and not series:
            # 'Color "Freezing Opening Full"': the quote names the anime, the song comes before it
            series = _series(qa.group("series"))
            _set_theme(qa)
            title, before = before, ""
            if " - " in title:
                artist, title = (x.strip() for x in title.split(" - ", 1))
        elif " - " in title:  # 『Frederic - Kanashii Ureshii』
            inner_artist, inner_title = (x.strip() for x in title.split(" - ", 1))
            if inner_artist and inner_title:
                artist, title = _artist_title(inner_artist, inner_title)
        elif (" - " in before and not _ANIME_MARK.search(before) and is_latin_text(title)
              and is_latin_text(before) and not series and not after):
            # 'Aimer - Through My Blood『Kabaneri of the Iron Fortress』': Artist - Title『Series』
            series = title
            artist, title = (x.strip() for x in before.split(" - ", 1))
            before = ""
        bm = _BY.match(" " + after) if after else None
        if bm and not artist:
            artist = _tidy(bm.group("artist"))
        elif after and _THEME_SONG.match(after) and before and not series:
            series, before, category = _series(before), "", "Anime"  # 'Suzume no Tojimari『Suzume』Theme Song'
        elif after and not artist and not _is_noise_only(after) and not _same_reading(after, title):
            # (not '「残酷な天使のテーゼ」/Zankoku na Tenshi no Te-ze': that's the title again, in romaji)
            artist = _tidy(after)
        if before:
            am = _ANIME_SPLIT.match(before)
            if am:
                series = series or _series(am.group("series"))
                _set_theme(am)
            elif _OST_MARK.search(before):
                series = series or _tidy(_OST_MARK.split(before)[0])
                category, is_ost = "Game", True
            elif is_ost and not series:  # 'Your Lie in April - Again (OST) - 四月は君の嘘「アゲイン」'
                series = _series(_DASH_SPLIT.split(before)[0])
            elif not artist:
                artist = before
    else:
        # 4. "Title / Artist" (Japanese convention) or "Artist - Title".
        parts = [p for p in (_tidy(x) for x in _SLASH_SPLIT.split(s)) if p]
        if len(parts) == 2 and not _DASH_SPLIT.search(s):
            title, artist = parts
            im = _ANIME_INLINE.match(title)  # 'Blend S OP Full Bon Appétit♡S / Blend A'
            if im and not series and _series(im.group("series")):
                rest = _tidy(_NOISE.sub(" ", im.group("rest")))
                if rest and not _is_noise_only(rest):
                    series = _series(im.group("series"))
                    _set_theme(im)
                    title = rest
        else:
            parts = [p for p in (_tidy(x) for x in _DASH_SPLIT.split(s)) if p and not _is_noise_only(p)]
            # A part that is (or ends with) "Opening 3": everything before it is the series, after it the song.
            # "Sword Art Online II ✧ Opening 3 full ✧ Ignite" / "Akame Ga Kill - OP1|Skyreach"
            marker = next(((i, m) for i, p in enumerate(parts[:-1]) if (m := _ANIME_SPLIT.match(p))), None)
            last = _ANIME_SPLIT.match(_tidy(_NOISE.sub(" ", parts[-1]))) if len(parts) >= 2 else None
            if marker is None and last and _series(last.group("series")):
                # 'Ikouze Paradise - Interspecies Reviewers OP': song first, then "<series> OP"
                raw_series = last.group("series")
                _set_theme(last)
                title = " - ".join(parts[:-1])
                if " / " in raw_series:  # 'Sayuri - Sore wa ... / Boku Dake Ga Inai Machi (ERASED) FULL ENDING'
                    artist, (title, raw_series) = title, (x.strip() for x in raw_series.rsplit(" / ", 1))
                elif " - " in title:
                    artist, title = (x.strip() for x in title.split(" - ", 1))
                series = series or _series(raw_series)
            elif marker is None and last and len(parts) >= 3:
                # 'Monochrome no kiss - SID (Kuroshitsuji ; Black Butler) - Opening 1': the series is in brackets
                _set_theme(last)
                rest = " - ".join(parts[:-1])
                bm2 = re.search(r"\(([^()]+)\)", rest)
                if bm2 and not series:
                    series = _series(re.split(r"\s*[;/]\s*", bm2.group(1))[0])
                    rest = _tidy(rest[: bm2.start()] + rest[bm2.end():])
                artist, title = (x.strip() for x in rest.split(" - ", 1)) if " - " in rest else ("", rest)
            elif marker and _series(" ".join([*parts[: marker[0]], marker[1].group("series")])):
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
                elif is_ost and not series and len(parts) == 2:
                    # 'No Game No Life - The Kings Plan (Official Soundtrack)'
                    series, title = _series(left), _strip_track_number(right) or right
                elif len(parts) == 2 and _OST_MARK.search(right) and _tidy(_OST_MARK.split(right)[0]):
                    # "Hanezeve Caradhina | Made in Abyss OST": the series comes second
                    series = series or _tidy(_OST_MARK.split(right)[0])
                    category, is_ost = "Game", True
                    title = _strip_track_number(left) or left
                elif len(parts) == 3 and "|" in s.rsplit(" - ", 1)[-1] and not series:
                    # 'Snow Halation - µ's [lyrics] | Love Live!': the piece after the last "|" names the source
                    artist, title = left, parts[1]
                    series = _series(parts[2])
                elif len(parts) == 3 and not is_latin_text(left) and is_latin_text(parts[1]) \
                        and is_latin_text(parts[2]):
                    # '【手描き】ワールドイズマイン【PV】~ Hatsune Miku - World is Mine': the Japanese title first, then
                    # "Artist - Title" in Latin letters
                    artist, title = parts[1], parts[2]
                elif anime_version and len(parts) == 2 and not series:
                    # 'Parasyte _ Next to you (Anime Version)': the anime, then the song
                    series, title = _series(left), right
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
                    rest = _tidy(_NOISE.sub(" ", om.group("rest"))) or om.group("rest")
                    title = _strip_track_number(rest) or rest
                elif im and not series and im.group("series").strip():
                    series = _series(im.group("series"))
                    _set_theme(im)
                    rest = _NOISE.sub(" ", im.group("rest"))
                    sm = _SONG_THEN_SERIES.match(series)
                    if sm and not _tidy(rest):  # 'Inkya Impulse (インキャインパルス) Asobi Asobase Ending'
                        series, rest = _tidy(sm.group("series")), sm.group("title")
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
    nl = _NATIVE_LATIN.match(title)
    if nl and not is_latin_text(nl.group("native")) and is_latin_text(nl.group("latin")) \
            and _same_reading(nl.group("latin"), nl.group("native")):
        title = nl.group("latin").strip()  # 'オトノケ(Otonoke)' -> 'Otonoke' (romaji first)
    confident = bool(title_found and title and (artist or series))
    return ParsedTitle(title=title, artist=artist, series=series, variant=variant, category=category,
                       confident=confident, theme_kind=kind, theme_number=number, title_found=title_found,
                       is_ost=is_ost)
