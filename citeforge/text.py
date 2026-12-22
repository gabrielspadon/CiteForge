import html
import re
import unicodedata
import zlib
from array import array
from collections.abc import Iterable
from functools import lru_cache
from itertools import pairwise

from pylatexenc.latex2text import LatexNodes2Text
from rapidfuzz import fuzz
from unidecode import unidecode

from citeforge.model import Author, NameKey
from citeforge.tables import ACRONYM_CASE_CORRECTIONS, AUTHOR_NAME_SUFFIXES, NAME_HONORIFICS, STOPWORDS

MIN_SHINGLES = 30
_TAG = re.compile(r"</?[A-Za-z][\w:.-]*(?:\s[^<>]*)?/?>")
_LATEX_SPECIAL = re.compile(r"(?<!\\)([%$&#_])")
_MATH_SPECIAL = re.compile(r"(?<!\\)([%&#])")
# Pandoc's rule for $...$: opens before a non-space, closes after one, not followed by a digit; $$...$$ is free.
# A lone macro such as $\sim$ may close before a digit, as in $\sim$10.
_MATH = re.compile(
    r"\$\$(?=[^$]*(?:[^\W_]|\\))([^$]+?)\$\$|(?<!\$)\$(?=[^\s$])(?=[^$]*(?:[^\W_]|\\))([^$]*?[^\s$])\$(?![\d$])"
    r"|(?<!\$)\$(\\[A-Za-z]+)\$(?!\$)"
)
_SCRIPT = re.compile(r"(?<!\\)([\^_])\s*(?:\{\s*(\\circ|[\d+\-=()ni]+)\s*\}|(\\circ(?![A-Za-z])|\d))")
_SUPERSCRIPT = str.maketrans("0123456789+-=()ni", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱ")
_SUBSCRIPT = str.maketrans("0123456789+-=()ni", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₙᵢ")
_SCRIPT_LEFT = re.compile(r"(?<!\\)[\^_]")
_ESCAPED_DOLLAR = re.compile(r"(?<!\\)((?:\\\\)*)\\\$")
_MATH_ALNUM = re.compile("[\U0001d400-\U0001d7ff]")
# what plain text drops: format characters that print nothing, and the braces and backslashes LaTeX leaves behind;
# a control character separates words
_PLAIN: dict[int, str | None] = {
    **dict.fromkeys(map(ord, "\u00ad\u200b\u200c\u200d\u2060\ufeff{}\\")),
    **dict.fromkeys((*range(0x20), *range(0x7F, 0xA0)), " "),
}
_MARKUP = re.compile(r"[<&\\{}$\x00-\x1f\x7f]")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_PARTICLES = frozenset({
    "al", "bin", "da", "das", "de", "del", "della", "den", "der", "di", "do", "dos", "du", "el", "la", "le", "ten",
    "ter", "van", "von",
})  # fmt: skip
# written with a capital these still open a surname; Van, La and Le are also given names, as in Hai Van Nguyen
_CAPITAL_PARTICLES = frozenset({"De", "Del", "Di", "El"})
# the particles a given name in capitals can hold; VAN in "PHAM VAN" and DO in "DO KYUNG" are names
_GIVEN_PARTICLES = frozenset({"da", "de", "del", "della", "den", "der", "dos", "von"})
_GROUP = re.compile(
    r"\b(consortium|collaboration|group|network|initiative|committee|team|study|investigators)\b", re.IGNORECASE
)
_AFFILIATION = re.compile(
    r"\b(university|universit[éàäy]|school of|department|faculty|institute|laborator(?:y|ies)|college|hospital"
    r"|agency|office|cent(?:er|re)|association|society|inc\.?|ltd\.?)(?=\W|$)",
    re.IGNORECASE,
)
_ACRONYMS = [(re.compile(rf"\b{re.escape(k)}\b"), v) for k, v in ACRONYM_CASE_CORRECTIONS.items()]
_COMPOUND_AI = re.compile(r"\bAi(?=-)")
_WORD = re.compile(r"\S+")
CLAUSE_END = re.compile(r"(?:[:?!.]|\s[-\u2013\u2014])\s+$")
_SPACED_MARK = re.compile(r"\s+([:;,?!])(?=\s|$)")
_APOSTROPHE = re.compile(r"(?<=\w)['\u2019](?=\w)")
_TITLE_SLIPS = (
    (re.compile(r"\s*[\u2013\u2014]+$"), ""),
    (re.compile(r"(?<=[:?!]) [\u2013\u2014]+(?=\w)"), " "),
    (re.compile(r"(?<=[^\W\d_]{2}) [\u2212\u223c] (?=[^\W\d_])"), " \u2013 "),  # but not X \u2212 Y
    (re.compile(r"(?<!\S)([^\W\d_A-Z])- (?=[A-Z])"), r"\1-"),
    (re.compile(r"(?<=[a-z]{2}):(?=[A-Z][a-z])"), ": "),
)
_JOINED_BRACKET = re.compile(r"(?<=[a-z]{3})\((?=[A-Z]\w*[A-Z])")
_EMAIL = re.compile(
    r"(?:\b(?:electronic address|e-?mail(?: address)?)\s*[:.]?\s*)?[\w.%+-]+@[\w-]+(?:\.[\w-]+)+\.?", re.I
)
_EMPTY_PART = re.compile(r"\(\s*\)|\[\s*\]|(?<=[,;])\s*[,;]")
_GIVEN_TOKEN = re.compile(r"[^\W\d_]+")
_JOINED_INITIALS = re.compile(r"(?<![^\W\d_])[^\W\d_](?:\.[^\W\d_])+(?![^\W\d_])")
_BARE_INITIALS = re.compile(r"(?<!\S)([^\W\d_a-z]{2,4})\.?(?!\S)")
_NOT_INITIALS = frozenset({"ii", "iii", "iv", "md", "yu"})  # generations, short Mohammed, one Cyrillic letter
_CONSONANTS = re.compile(r"(?!MD)[B-DF-HJ-NP-TV-XZ]{2,3}")  # initials, as in MJ Adamson
_LEAKED_INITIAL = re.compile(r"((?:[^\W\d_]\.\s*)+)(?=[^\W\d_]{2})")
_LEADING_WORD = re.compile(r"\s*([^\W\d_]+)\.?(?![^\W\d_])\s*")
_latex = LatexNodes2Text()


def _strip_markup(s: str) -> str:
    while True:
        unescaped = s
        while (step := html.unescape(unescaped)) != unescaped:
            unescaped = step
        stripped = _TAG.sub("", unescaped)
        if stripped == s:
            return s
        s = stripped


def _script(m: re.Match[str]) -> str:
    body = m[2] or m[3]
    if body == "\\circ":
        return "°" if m[1] == "^" else ""
    return body.translate(_SUPERSCRIPT if m[1] == "^" else _SUBSCRIPT)


def _math_text(math: str) -> str:
    # plain text has no script operator, so a ^ or _ with no Unicode form is dropped
    return _MATH_SPECIAL.sub(r"\\\1", _SCRIPT_LEFT.sub("", _SCRIPT.sub(_script, math)))


def _latex_source(s: str) -> str:
    s = _ESCAPED_DOLLAR.sub(r"\1$", s)
    parts, last = [], 0
    for m in _MATH.finditer(s):
        parts += [_LATEX_SPECIAL.sub(r"\\\1", s[last : m.start()]), "$", _math_text(m[1] or m[2] or m[3]), "$"]
        last = m.end()
    return "".join(parts) + _LATEX_SPECIAL.sub(r"\\\1", s[last:])


def _latex_text(s: str) -> str:
    try:
        return _latex.latex_to_text(_latex_source(s))
    except AttributeError, IndexError, KeyError, RecursionError, TypeError, ValueError:
        return s  # pylatexenc fails on a macro without its argument, such as a title that ends in \sqrt


def clean(s: str) -> str:
    if s.isascii() and not _MARKUP.search(s):
        return " ".join(s.split())
    out = _clean_once(s)
    # Dollars a pass leaves as text can pair into math once braces between them are gone.
    while (again := _clean_once(out)) != out:
        out = again
    return out


def _clean_once(s: str) -> str:
    s = _strip_markup(s)
    if "\\" in s or "{" in s or "}" in s or "$" in s:
        s = _latex_text(s)
    s = _MATH_ALNUM.sub(lambda m: unicodedata.normalize("NFKC", m.group(0)), s)
    return " ".join(unicodedata.normalize("NFC", s).translate(_PLAIN).split())


def affiliation(s: str) -> str:
    """Clean affiliation text and drop the e-mail addresses registries embed in it."""
    return clean(_EMPTY_PART.sub("", _EMAIL.sub(" ", clean(s)))).strip(" ,;:")


@lru_cache(maxsize=1 << 16)
def fold(s: str) -> str:
    return " ".join(_NON_ALNUM.sub(" ", unidecode(s).casefold()).split())


@lru_cache(maxsize=1 << 16)
def title_key(s: str) -> str:
    return fold(clean(s))


def shingles(abstract: str) -> bytes:
    """The hash of every two-word run in an abstract, or nothing when it is too short to tell two papers apart."""
    words = _NON_ALNUM.sub(" ", unidecode(_TAG.sub(" ", html.unescape(abstract))).casefold()).split()
    runs = {zlib.crc32(f"{a} {b}".encode()) for a, b in pairwise(words)}
    return array("I", sorted(runs)).tobytes() if len(runs) >= MIN_SHINGLES else b""


def overlap(a: bytes, b: bytes) -> float:
    """The share of all two-word runs in two abstracts that both contain."""
    x, y = _runs(a), _runs(b)
    both = len(x & y)
    return both / (len(x) + len(y) - both) if both else 0.0


@lru_cache(maxsize=1 << 14)
def _runs(shingled: bytes) -> frozenset[int]:
    return frozenset(array("I", shingled))


def ratio(a: str, b: str) -> float:
    return fuzz.ratio(title_key(a), title_key(b)) / 100


def token_set(a: str, b: str) -> float:
    return fuzz.token_set_ratio(title_key(a), title_key(b)) / 100


def word_prefix(a: str, b: str, min_words: int = 3) -> bool:
    wa, wb = title_key(a).split(), title_key(b).split()
    short, long = sorted((wa, wb), key=len)
    return len(short) >= min_words and long[: len(short)] == short


def _family_parts(family: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return the whole-surname keys and the single surname tokens of a family name."""
    tokens = fold(family).split()
    core = [t for t in tokens if t not in _PARTICLES and t not in AUTHOR_NAME_SUFFIXES] or tokens
    whole = {"".join(tokens), "".join(core)} - {""}
    return frozenset(whole), frozenset(t for t in core if len(t) >= 3)


@lru_cache(maxsize=1 << 16)
def family_keys(family: str) -> frozenset[str]:
    whole, tokens = _family_parts(family)
    return whole | tokens


def _title_word(given: str) -> re.Match[str] | None:
    m = _LEADING_WORD.match(given)
    # an upper-case "DR" or "MS" is a pair of initials, not a title
    return m if m and given[m.end() :] and fold(m[1]) in NAME_HONORIFICS and not m[1].isupper() else None


def untitled(given: str) -> str:
    """A given name without the honorific a source put before it."""
    while m := _title_word(given):
        given = given[m.end() :].lstrip(". ")
    return given


def initials(given: str) -> str:
    return "".join(t[0] for t in fold(untitled(given)).split() if t not in AUTHOR_NAME_SUFFIXES)


def first_given(given: str) -> str:
    """The folded first given name when it is written out; "" for an initial, "GS" or "Md"."""
    m = _GIVEN_TOKEN.search(untitled(given))
    if m is None:
        return ""
    token, folded = m[0], fold(m[0])
    written = len(folded) >= 2 and not token.isupper() and any(c in "aeiouy" for c in folded)
    return folded if written else ""


@lru_cache(maxsize=1 << 16)
def name_key(given: str, family: str) -> NameKey:
    whole, tokens = _family_parts(family)
    return NameKey(whole | tokens, initials(given), whole, first_given(given))


def _bare_initials(m: re.Match[str]) -> str:
    word, key = m[1], fold(m[1])
    # "MA" and "JI" can be a whole given name; "DR", or "RM" after a name, cannot
    if not word.isupper() or key in _NOT_INITIALS:
        return m[0]
    clear = m.start() > 0 or m[0].endswith(".") or not any(c in "aeiouy" for c in key)
    return " ".join(f"{c}." for c in word) if clear else m[0]


def _spaced_initials(given: str) -> str:
    """Set initials apart ("A.B.", "John RM"), since BibTeX keeps the first letter of each word and drops the others."""
    return _BARE_INITIALS.sub(_bare_initials, _JOINED_INITIALS.sub(lambda m: m[0].replace(".", ". "), given))


def _recase_name(name: str, particles: frozenset[str]) -> str:
    def word(m: re.Match[str]) -> str:
        w = m[0].lower()
        # str.lower() leaves a loose dot behind the dotted capital I of a Turkish name
        return w if w in particles else m[0][0] + m[0][1:].replace("\u0130", "i").lower()

    return re.sub(r"[^\W\d_]+", word, name)


def name_parts(a: Author) -> tuple[str, str]:
    """The given and family name to print, or the whole name and "" for a group or a name deposited in one piece."""
    given, family = untitled(clean(a.given)).strip(",; "), clean(a.family).strip(",; ")
    if not family:
        return clean(a.literal or a.given), ""
    if is_group(family) and len(f"{given} {family}".split()) > 2:
        return f"{given} {family}".strip(), ""
    whole = f"{given} {family}"
    if given and whole.isupper() and max(map(len, _GIVEN_TOKEN.findall(whole))) > 3:
        # a particle opens a longer surname; DAS or LE alone is the surname
        opening = _PARTICLES if " " in family else frozenset()
        family = _recase_name(family, opening)
        given = " ".join(w if _CONSONANTS.fullmatch(w) else _recase_name(w, _GIVEN_PARTICLES) for w in given.split())
    elif family.islower() and family.isalpha() and family not in _PARTICLES and given[:1].isupper():
        family = family.capitalize()
    # a middle initial deposited with the family name, and a particle deposited with the given name
    if given and (m := _LEAKED_INITIAL.match(family)):
        given, family = f"{given} {m[1].strip()}", family[m.end() :]
    words = given.split()
    n = len(words)
    while n > 1 and words[n - 1].lower() in _PARTICLES:
        n -= 1
    if n < len(words) and words[-1].islower():
        given, family = " ".join(words[:n]), " ".join([*words[n:], family])
    return given if family.isupper() else _spaced_initials(given), family


def split_literal(name: str) -> tuple[str, str]:
    if "," in name:
        family, _, given = name.partition(",")
        return given.strip(), family.strip()
    parts = name.split()
    while len(parts) > 1 and fold(parts[-1]) in AUTHOR_NAME_SUFFIXES:
        parts.pop()
    start = max(len(parts) - 1, 0)
    # the surname of Leo van Iersel is van Iersel, and that of Massimiliano Di Penta is Di Penta
    while start > 1 and parts[start - 1] in _PARTICLES | _CAPITAL_PARTICLES:
        start -= 1
    return " ".join(parts[:start]), " ".join(parts[start:])


def author_key(a: Author) -> NameKey | None:
    if a.family:
        return name_key(a.given, a.family)
    if a.literal and not is_group(a.literal) and not is_affiliation(a.literal):
        return name_key(*split_literal(a.literal))
    return None


def name_matches(names: Iterable[NameKey], a: Author, swapped: bool = False) -> bool:
    """Match a byline slot to the member's names; swapped also reads the given name as the family name."""
    keys = [author_key(a)]
    if swapped and a.given and a.family:
        keys.append(name_key(a.family, a.given))
    names = list(names)
    firsts = {n.first for n in names if n.first}
    for k in keys:
        if k is None:
            continue
        # a written given name must agree with one the member is known by, whichever name variant the surname hit
        given_ok = bool(k.first) and any(_given_agrees(k.first, f) for f in firsts)
        if k.first and firsts and not given_ok:
            continue
        # one token of a compound surname names the member only beside an agreeing written given name
        if any(
            n.families & k.families and _initials_compatible(n.initials, k.initials) and (n.whole & k.whole or given_ok)
            for n in names
        ):
            return True
    return False


def _given_agrees(a: str, b: str) -> bool:
    short, long = sorted((a, b), key=len)
    # Stan and Stanislaw agree; Gabriel and Gabriela, or Lu and Lucas, are two names
    return short == long or (len(short) >= 3 and long.startswith(short) and len(long) - len(short) >= 2)


def _initials_compatible(a: str, b: str) -> bool:
    return not a or not b or a.startswith(b) or b.startswith(a)


def is_group(name: str) -> bool:
    return bool(_GROUP.search(name))


def is_affiliation(name: str) -> bool:
    return bool(_AFFILIATION.search(name)) and not is_group(name)


def space_brackets(s: str) -> str:
    """Set an acronym apart from the word before it, as in "Applications for Health(SeGAH)"."""
    return _JOINED_BRACKET.sub(" (", s)


def tidy_title(s: str, language: str | None = None) -> str:
    """Drop the space some deposits put before punctuation, which French keeps, a stray dash and a closing full stop."""
    for pattern, replacement in _TITLE_SLIPS:
        s = pattern.sub(replacement, s)
    if language != "french":
        s = _SPACED_MARK.sub(r"\1", s)
    last = s[:-1].split()[-1:] if s.endswith(".") else []
    # a short last word or one with its own dots (Inc., U.S.) is an abbreviation, and dots in a row an ellipsis
    ends = any("." not in w and (len(w) > 3 or w.isupper()) for w in last)
    return s[:-1] if ends else s


def recase_title(s: str) -> str:
    letters = [c for c in s if c.isalpha()]
    if len(letters) < 4 or sum(c.isupper() for c in letters) < 0.8 * len(letters):
        return _COMPOUND_AI.sub("AI", re.sub(r"\bIot\b", "IoT", s))

    def word(m: re.Match[str]) -> str:
        w = m.group(0)
        lower = w.lower()
        if lower in STOPWORDS and m.start() > 0 and not CLAUSE_END.search(s, 0, m.start()):
            return lower
        return "-".join(p[:1].upper() + p[1:] for p in lower.split("-"))

    out = _WORD.sub(word, s)
    for pattern, replacement in _ACRONYMS:
        out = pattern.sub(replacement, out)
    return out


def slug_words(title: str) -> list[str]:
    words = title_key(_APOSTROPHE.sub("", clean(title))).split()
    return [w[0].upper() + w[1:] for w in words if w not in STOPWORDS]


def ascii_family(family: str, suffix: bool = False) -> str:
    """A surname as file names spell it, without a Jr. or III that some sources leave out unless suffix is set."""
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", unidecode(family)) if p]
    while not suffix and len(parts) > 1 and parts[-1].casefold() in AUTHOR_NAME_SUFFIXES:
        parts.pop()
    return "".join(p[0].upper() + p[1:] for p in parts)
