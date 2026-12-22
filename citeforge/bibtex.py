import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence

from pylatexenc.latexencode import UnicodeToLatexEncoder

from citeforge.ids import first_id, preprint_server_of, split_id
from citeforge.model import Author, Kind, Names, Record, Source, Work
from citeforge.tables import (
    BIBTEX_ESCAPES,
    ENTRY_TYPES,
    GENERIC_SERIES_NAMES,
    LANGUAGE_NAMES,
    NEW_PLACES,
    PREPRINT_ONLY_PUBLISHERS,
    PROPER_NOUNS,
    PUBLISHER_CORRECTIONS,
    PUBLISHER_NAMES,
    REGION_WORDS,
    VENUE_CORRECTIONS,
)
from citeforge.text import (
    CLAUSE_END,
    ascii_family,
    clean,
    fold,
    is_group,
    name_parts,
    recase_title,
    slug_words,
    space_brackets,
    tidy_title,
)

FIELD_ORDER = (
    "title", "author", "year", "journal", "booktitle", "howpublished", "publisher", "volume", "number", "pages",
    "doi", "url", "eprint", "archiveprefix", "primaryclass", "editor", "school", "institution", "language",
)  # fmt: skip
STEM_MAX = 60
STEM_WORDS_MIN = 10
FAMILY_MAX = 40
PAGES_MAX_DIGITS = 8
_ESCAPE_RE = re.compile(r"[\\~^&%$#_{}\u2010\u2011]")
_LETTERS = re.compile(r"[^\W\d_]+")
_COMMON_ENDING = re.compile(r"[A-Z][a-z]+(?:ed|en|ing)|Adaptive|Aware|Compliant|Like|Specific")
_SYMBOL = re.compile(r"[\u0370-\u03ff\u2070-\u209c\u2190-\u22ff]")
_SIGN = re.compile(r"[\u2070-\u209c\u2190-\u22ff]")
_GREEK_TEXT = re.compile(r"[\u0370-\u03ff\u1f00-\u1fff]{4}")
_ENSUREMATH = re.compile(r"\{\\ensuremath\{(.+)\}\}")
# BibTeX takes the first byte of a curly quote for the initial of a nickname, and passes over a plain one
_NAME_QUOTES = str.maketrans({"\u2018": "`", "\u2019": "'", "\u201c": "``", "\u201d": "''"})
_INITIAL = re.compile(r"(?<![^\W\d_])[\u00c0-\u024f]")
_PAGE_DASH = re.compile(r"\s*[-‐-―−]+\s*")  # noqa: RUF001
_PAGE_PART_SPLIT = re.compile(r"[-–—,\s]+")  # noqa: RUF001
_LETTERED_PAGE = re.compile(r"[A-Za-z]{1,4}\d{1,10}")
_SUPPLEMENT_PAGE = re.compile(r"(?<=\d)\.e\d+$")
# 102222, e12744, e00179-21 (ASM) and btad552 (Oxford), but not the tail of a DOI such as hed.70353
_ARTICLE_NUMBER = re.compile(r"[A-Za-z]{0,7}\d+(?:-\d+|[A-Za-z])?")
_URL = re.compile(r"[^\s\x00-\x1f\x7f-\x9f]+")
_FIELD_LINE = re.compile(r"  ([a-z]+) = \{(.*)\},?")
_HEAD = re.compile(r"@([a-z]+)\{([^,\s]+),")
_tex = UnicodeToLatexEncoder(
    non_ascii_only=True,
    replacement_latex_protection="braces-all",
    unknown_char_policy="keep",
    unknown_char_warning=False,
)


def _symbol(m: re.Match[str]) -> str:
    math = _ENSUREMATH.fullmatch(_tex.unicode_to_latex(m[0]))
    return f"{{${math[1]}$}}" if math else m[0]


def _symbols(value: str) -> str:
    """Set Greek letters and signs as math; the default text font of no TeX engine holds them."""
    # four Greek letters in a row are Greek text, which wants a Greek font and not math
    return (_SIGN if _GREEK_TEXT.search(value) else _SYMBOL).sub(_symbol, value)


def _tex_initials(name: str) -> str:
    """Spell an accented initial in TeX, since BibTeX abbreviates to one byte, which is half of a UTF-8 letter."""
    return _INITIAL.sub(lambda m: _tex.unicode_to_latex(m[0]), name)


def escape(value: str, field: str) -> str:
    if field == "doi":
        return value
    if field == "url":
        return value.replace("{", "%7B").replace("}", "%7D")
    return _ESCAPE_RE.sub(lambda m: BIBTEX_ESCAPES[m.group(0)], value)


def _needs_brace(segment: str) -> bool:
    letters = [c for c in segment if c.isalpha()]
    caps = sum(c.isupper() for c in letters)
    inner = any(c.isupper() and segment[i - 1].isalpha() for i, c in enumerate(segment) if i > 0)
    return caps >= 2 or inner


def _word(token: str) -> str:
    m = _LETTERS.search(token)
    return m[0] if m else ""


def _protect_segment(segment: str, named: bool) -> str:
    name = _word(segment) in PROPER_NOUNS or (named and segment[:1].isupper())
    return f"{{{segment}}}" if name or (len(segment) == 1 and segment.isupper()) else segment


def _protect_compound(compound: str, named: bool) -> str:
    if compound == "A":
        return compound
    segments = compound.split("-")
    acronyms = [n for n, s in enumerate(segments, 1) if _needs_brace(s)]
    if not acronyms:
        return "-".join(_protect_segment(s, named) for s in segments)
    # the word that closes "AI-Driven" is no part of the name, unlike the one that closes "VeReMi-Extension"
    n = len(segments)
    while n > acronyms[-1] and _COMMON_ENDING.fullmatch(segments[n - 1]):
        n -= 1
    return "-".join(["{" + "-".join(segments[:n]) + "}", *segments[n:]])


def _is_sentence_case(title: str) -> bool:
    words = [w for w in map(_word, title.split()[1:]) if len(w) > 3]
    return len(words) > 2 and sum(w[0].isupper() for w in words) * 3 < len(words)


def protect(title: str) -> str:
    """Brace what a style that prints titles in sentence case must not lower-case: acronyms, single letters, names."""
    sentence = _is_sentence_case(title)

    def token(m: re.Match[str]) -> str:
        parts = re.fullmatch(r"([^\w\\]*)(.*?)([^\w}]*)", m[0])
        if not parts or not parts[2]:
            return m[0]
        lead, core, tail = parts.groups()
        opens = lead or not m.start() or CLAUSE_END.search(title, 0, m.start())
        # a capital inside a sentence-case title marks a name, and so does "North" before "Atlantic"
        following = _word(title[m.end() :].partition(" ")[2].partition(" ")[0])
        region = following in (NEW_PLACES if core == "New" else PROPER_NOUNS if core in REGION_WORDS else ())
        named = region or (sentence and not opens)
        first, *rest = re.split(r"([/\u2013\u2014])", core)
        return lead + _protect_compound(first, named) + "".join(_protect_compound(c, False) for c in rest) + tail

    return re.sub(r"\S+", token, title)


def first_non_generic_container(values: Iterable[str]) -> str | None:
    for candidate in values:
        text = candidate.strip()
        if text and text.lower() not in GENERIC_SERIES_NAMES:
            return text
    return None


def _is_page(part: str) -> bool:
    """True for 12, 13:1, S41, D690 or e2324963, and False for a posting number such as 2025.11.07.685935."""
    if part[:1].isdecimal():
        return "." not in part and len(re.sub(r"\D", "", part)) <= PAGES_MAX_DIGITS
    return _LETTERED_PAGE.fullmatch(part) is not None


def format_pages(r: Record) -> str | None:
    """The page range, else the first page, else the registry's article number, else a lettered page."""
    # Cell Press adds the last supplement page to the range, as in 568-584.e23
    pages, number = _SUPPLEMENT_PAGE.sub("", clean(r.pages or "")), clean(r.article_number or "")
    if not all(_is_page(p) for p in _PAGE_PART_SPLIT.split(pages) if p):
        pages = ""
    # ASM deposits the number e00211-19 in both fields, and its hyphen makes no range
    if pages and pages == number and not pages[0].isdecimal():
        return number
    parts = [p for p in _PAGE_DASH.split(pages) if p]
    if len(set(parts)) > 1:
        return "--".join(parts)
    page = next(iter(parts), None)
    # Inderscience numbers an article with the tail of its DOI, which is no place in the volume
    if page and page.isdecimal():
        return page
    return number if _ARTICLE_NUMBER.fullmatch(number) else page


def _breaks_slot(part: str) -> bool:
    """True when BibTeX would read `part` as more than one name part: a comma, an `and`, or a lowercase word."""
    return "," in part or any(w[:1].islower() or w.lower() == "and" for w in re.split(r"[\s~-]+", part) if w)


def _brace_words(given: str) -> str:
    """Brace the words that would end the given names, and only those, so a style still abbreviates every other word."""
    if _breaks_slot(given) and ("," in given or not re.match(r"[^\W\d_]", given)):
        return "{" + given + "}"
    return " ".join("{" + w + "}" if _breaks_slot(w) else w for w in given.split())


def _name(a: Author) -> str:
    given, family = name_parts(a)
    if not family:
        literal = escape(given, "author")
        return "{" + literal + "}" if literal else ""
    given, family = (escape(part, "author").translate(_NAME_QUOTES) for part in (given, family))
    if len(family.split()) > 1 or _breaks_slot(family):
        family = "{" + family + "}"
    given = _brace_words(given)
    return _tex_initials(f"{given} {family}" if given else family)


def _names(authors: Sequence[Author]) -> str | None:
    return " and ".join(n for a in authors if (n := _name(a))) or None


def _venue(venue: str) -> str:
    venue = VENUE_CORRECTIONS.get(venue, venue)
    words = venue.split()
    # one or two words in capitals are an acronym, as in ICLR, NIME 2021 or PLOS ONE, unless both are long
    acronym = len(words) == 1 or (len(words) == 2 and min(map(len, words)) < 6)
    return space_brackets(venue if acronym else recase_title(venue))


def _publisher_name(name: str) -> str:
    name = clean(name)
    return PUBLISHER_NAMES.get(name, space_brackets(name))


def _publisher(r: Record, journal: str | None) -> str | None:
    if journal and (corrected := PUBLISHER_CORRECTIONS.get(journal.lower())):
        return corrected
    if r.publisher and (r.kind is Kind.PREPRINT or r.publisher.strip().lower() not in PREPRINT_ONLY_PUBLISHERS):
        return _publisher_name(r.publisher)
    return None


def preprint_server(r: Record) -> str | None:
    if r.howpublished:
        return clean(r.howpublished)
    for work_id in sorted(r.ids):
        kind, value = split_id(work_id)
        if kind == "arxiv":
            return "arXiv"
        if kind == "doi" and (server := preprint_server_of(value)):
            return server
    server = first_non_generic_container(r.container) or r.publisher
    return _publisher_name(server) if server else None


def _language(tag: str) -> str | None:
    known = LANGUAGE_NAMES.get(tag.split("-")[0])
    return known or (tag if len(tag) > 3 else None)


def _value(work_id: str | None) -> str | None:
    return split_id(work_id)[1] if work_id else None


def fields(w: Work) -> dict[str, str]:
    r = w.primary
    containers = [clean(c) for c in r.container]
    if r.source is Source.CROSSREF and w.kind in (Kind.INPROCEEDINGS, Kind.INCOLLECTION):
        # Crossref lists a chapter's series before its volume title
        containers.reverse()
    container = first_non_generic_container(containers)
    journal = booktitle = howpublished = None
    if w.kind is Kind.ARTICLE:
        journal = container
    elif w.kind in (Kind.INPROCEEDINGS, Kind.INCOLLECTION):
        booktitle = container or (clean(r.event) if r.event else None)
    elif w.kind is Kind.PREPRINT:
        howpublished = preprint_server(r)
    arxiv = _value(first_id(w.eprint.ids if w.eprint else r.ids, "arxiv"))
    primary_class = (w.eprint or r).primary_class
    doi = _value(first_id(r.ids, "doi"))
    language = _language(clean(r.language).lower()) if r.language else None
    # the styles print no publisher of a thesis or a report, and warn when the school or institution is missing
    issuer = school = institution = None
    if w.kind in (Kind.PHDTHESIS, Kind.MASTERSTHESIS):
        school = clean(r.school) if r.school else (issuer := _publisher(r, None))
    elif w.kind is Kind.TECHREPORT:
        institution = clean(r.institution) if r.institution else (issuer := _publisher(r, None))
    out = {
        "title": protect(escape(recase_title(tidy_title(clean(r.title), language)), "title")),
        "author": _names(r.authors),
        "year": str(w.year) if w.year is not None else None,
        "journal": _venue(journal) if journal else None,
        "booktitle": _venue(booktitle) if booktitle else None,
        "howpublished": howpublished,
        "publisher": None if w.kind is Kind.PREPRINT or issuer else _publisher(r, journal),
        "volume": clean(r.volume) if r.volume else None,
        "number": clean(r.number) if r.number else None,
        "pages": format_pages(r),
        "doi": doi,
        "url": None if doi or not r.url or not _URL.fullmatch(r.url.strip()) else r.url.strip(),
        "eprint": arxiv,
        "archiveprefix": "arXiv" if arxiv else None,
        "primaryclass": clean(primary_class) if arxiv and primary_class else None,
        "editor": _names(r.editors),
        "school": school,
        "institution": institution,
        "language": language,
    }
    escaped_already = {"title", "author", "editor"}
    present = {k: v if k in escaped_already else escape(v, k) for k, v in out.items() if v is not None and v.strip()}
    return {k: v if k in ("doi", "url") else _symbols(v) for k, v in present.items()}


def entry_type(kind: Kind) -> str:
    return ENTRY_TYPES.get(kind, "misc")


def render(w: Work, names: Names) -> str:
    values = fields(w)
    body = ",\n".join(f"  {k} = {{{values[k]}}}" for k in FIELD_ORDER if k in values)
    return f"@{entry_type(w.kind)}{{{names.citekey},\n{body}\n}}\n"


def _family_part(w: Work) -> str:
    for a in w.primary.authors:
        if a.family and (family := ascii_family(a.family)):
            return family[:FAMILY_MAX]
    for a in w.primary.authors:
        if a.literal and is_group(a.literal):
            words = [p[:1].upper() + p[1:] for p in fold(a.literal).split()[:3]]
            if words:
                return "".join(words)[:20]
    return "anon"


def base_of(w: Work) -> str:
    return f"{_family_part(w)}{w.year if w.year is not None else '0000'}"


def _keeps_name(w: Work, stem: str) -> bool:
    """Whether a file name given earlier still fits: same year and surname, with or without the Jr. or III."""
    lead = next((a.family for a in w.primary.authors if a.family), "")
    return _stem_base(stem) in (base_of(w), f"{ascii_family(lead, suffix=True)[:FAMILY_MAX]}{w.year or '0000'}")


def _stem_base(stem: str) -> str:
    return stem.split("-", 1)[0]


def _claim(root: str, taken: set[str], limit: int | None) -> str:
    name, suffix = root[:limit], ord("b")
    while name.casefold() in taken:
        tail = chr(suffix) if suffix <= ord("z") else str(suffix - ord("a"))
        name = (root if limit is None else root[: limit - len(tail)]) + tail
        suffix += 1
    taken.add(name.casefold())
    return name


def assign_names(works: Sequence[Work], previous: Mapping[str, Names]) -> dict[str, Names]:
    ordered = sorted(works, key=lambda w: w.key)
    result: dict[str, Names] = {}
    taken: set[str] = set()
    keys: set[str] = set()
    for w in ordered:
        prev = previous.get(w.key)
        if prev and _keeps_name(w, prev.stem) and prev.stem.casefold() not in taken:
            taken.add(prev.stem.casefold())
            result[w.key] = Names(prev.stem, _claim(prev.citekey, keys, None))
    pending = [w for w in ordered if w.key not in result]
    words = {w.key: slug_words(w.primary.title) for w in pending}
    by_base: dict[str, list[Work]] = {}
    for w in pending:
        by_base.setdefault(base_of(w), []).append(w)
    for base, group in by_base.items():
        titles = {tuple(words[w.key]) for w in group}
        shared = Counter(t[:n] for t in titles for n in range(2, len(t) + 1))
        for w in group:
            mine = tuple(words[w.key])
            n = min(2, len(mine))
            while n < len(mine) and (shared[mine[:n]] > 1 or len("".join(mine[:n])) < STEM_WORDS_MIN):
                n += 1
            stem = _claim(f"{base}-{''.join(mine[:n])}" if mine else base, taken, STEM_MAX)
            citekey = _claim(f"{base}:{''.join(mine[: max(n, 4)])}" if mine else base, keys, None)
            result[w.key] = Names(stem, citekey)
    return result


def read_entry(text: str) -> dict[str, str]:
    lines = text.split("\n")
    head = _HEAD.fullmatch(lines[0]) if lines else None
    if head is None or lines[-2:] != ["}", ""]:
        raise ValueError("not a CiteForge BibTeX entry")
    entry = {"ENTRYTYPE": head.group(1), "ID": head.group(2)}
    body = lines[1:-2]
    for n, line in enumerate(body):
        m = _FIELD_LINE.fullmatch(line)
        if m is None or line.endswith(",") == (n == len(body) - 1):
            raise ValueError(f"malformed field line {line!r}")
        if m.group(1) in entry:
            raise ValueError(f"field {m.group(1)} repeats")
        entry[m.group(1)] = m.group(2)
    return entry
