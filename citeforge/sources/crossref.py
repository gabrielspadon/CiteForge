import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any
from urllib.parse import quote

from citeforge.http import HOSTS, Batch, Http, ParseError, Result, parsed, unreadable
from citeforge.ids import is_preprint_doi, norm_orcid, norm_ror, split_id, to_id
from citeforge.log import note
from citeforge.model import Author, Fetch, Kind, Record, Rel, Source, Status
from citeforge.tables import (
    AUTHOR_NAME_SUFFIXES,
    CROSSREF_KINDS,
    CROSSREF_RELATIONS,
    CROSSREF_UPDATES,
    GENERIC_SERIES_NAMES,
)
from citeforge.text import affiliation, clean, fold, shingles

HOST = HOSTS["api.crossref.org"]
# A list request takes about 5 s for 1 DOI or 200, so each carries as many as the server's URL limit of 8000 allows.
FILTER_CHARS = 6800
MIN_ROWS = 100
_CONFERENCE = re.compile(r"\b(proceedings|conference|workshop|symposium)\b", re.IGNORECASE)
# Crossref indents the markup in a title; between a tag and a hyphen or bracket that line break is no space
_INDENT = re.compile(r"(?<=[-\u2010(\[])\s*\n\s*(?=<)|(?<=>)\s*\n\s*(?=[-\u2010)\].,])")
_PREPRINT_MARK = re.compile(r"\s*\(preprint\)$", re.IGNORECASE)
SEARCH_ROWS = 5
_STATUS = {Rel.RETRACTS: Status.RETRACTED, Rel.WITHDRAWS: Status.WITHDRAWN}
# issued is Crossref's earliest publication date; approved and posted stand in when a deposit leaves it empty.
_YEAR_FIELDS = (("published-print",), ("journal-issue", "published-print"), ("issued",), ("approved",), ("posted",))


def _chunks(ids: Iterable[str]) -> Iterator[list[str]]:
    """Consecutive ids whose percent-encoded filter stays under FILTER_CHARS."""
    chunk: list[str] = []
    size = 0
    for work_id in ids:
        need = len(quote(f"{work_id},", safe=""))
        if chunk and size + need > FILTER_CHARS:
            yield chunk
            chunk, size = [], 0
        chunk.append(work_id)
        size += need
    if chunk:
        yield chunk


def by_doi(http: Http, ids: Sequence[str]) -> Batch:
    """Look up doi: ids in batches; an id a short reply left out is asked for once more, then on its own."""
    found: dict[str, Record] = {}
    missing: set[str] = set()
    failed: set[str] = set()
    singles: list[str] = []
    batches: list[str] = []
    for work_id in sorted(set(ids)):
        (singles if "," in split_id(work_id)[1] else batches).append(work_id)
    for last in (False, True):
        left_out: list[str] = []
        chunks = list(_chunks(batches))
        for chunk in chunks:
            params = {"filter": ",".join(chunk), "rows": str(max(MIN_ROWS, 2 * len(chunk)))}
            reply = http.get(HOST, "/works", params)
            if reply.status == 400:
                # one DOI Crossref refuses fails the whole request, so halve down to it
                note("retried", "crossref", ",".join(chunk), "batch_refused", status=400)
                if len(chunk) == 1:
                    singles += chunk
                else:
                    half = len(chunk) // 2
                    chunks += [chunk[:half], chunk[half:]]
                continue
            if reply.fetch is not Fetch.OK:
                failed.update(chunk)
                continue
            try:
                items, complete = _items(reply.body)
            except ParseError as exc:
                unreadable(reply, exc)
                failed.update(chunk)
                continue
            got, bad = _match(items, set(chunk))
            found |= got
            failed |= bad
            unmatched = set(chunk) - got.keys() - bad
            if unmatched and not complete:
                note("retried", "crossref", ",".join(sorted(unmatched)), "left_out_of_reply")
            if complete:
                missing |= unmatched
            elif last:
                # the filter can count a DOI and still leave it out, while its own route serves it
                singles += sorted(unmatched)
            else:
                left_out += sorted(unmatched)
        batches = left_out
    for work_id in singles:
        res = _one(http, work_id)
        if res.value is not None:
            found[work_id] = res.value
        elif res.fetch is Fetch.NOT_FOUND:
            missing.add(work_id)
        else:
            failed.add(work_id)
    return Batch(found=found, missing=frozenset(missing), failed=frozenset(failed))


def search(http: Http, title: str, family: str, year: int | None) -> Result[tuple[Record, ...]]:
    query = clean(title)
    if not query:
        return Result(Fetch.OK, ())
    params = {"query.bibliographic": query, "rows": str(SEARCH_ROWS)}
    if family.strip():
        params["query.author"] = family.strip()
    if year is not None:
        params["filter"] = f"from-pub-date:{year - 1},until-pub-date:{year + 1}"
    res = parsed(http.get(HOST, "/works", params), lambda body: _items(body)[0])
    if res.value is None:
        return Result(res.fetch, None, res.reason)
    records = []
    for item in res.value:
        try:
            records.append(parse_work(item))
        except ParseError as exc:
            note("skipped", "crossref", query, "unreadable_hit", detail=exc)
    return Result(Fetch.OK, tuple(records))


def parse_work(item: Mapping[str, Any]) -> Record:
    if not isinstance(item, Mapping):
        raise ParseError("work is not an object")
    doi = to_id("doi", _str(item.get("DOI")))
    if doi is None:
        raise ParseError(f"work has no valid DOI: {item.get('DOI')!r}")
    source_type = _str(item.get("type")).strip().lower()
    if not source_type:
        raise ParseError(f"{doi} has no type")
    title = _title(item)
    if not title:
        raise ParseError(f"{doi} has no title")
    institution = _first_name(item.get("institution"))
    # JMIR registers the DOI of an accepted manuscript as an article, and only the title says it is a preprint
    title, marked = _PREPRINT_MARK.subn("", title)
    if marked and source_type == "journal-article":
        source_type, institution = "posted-content", "JMIR Preprints"
    authors, editors = _people(item.get("author"), doi), _people(item.get("editor"), doi)
    container = tuple(dict.fromkeys(c for c in map(clean, _strs(item.get("container-title"))) if c))
    event = _first_name([item.get("event")])
    relations = {*_relations(item.get("relation"), doi), *_updates(item.get("update-to"), doi)}
    year = next((y for path in _YEAR_FIELDS if (y := _year(_dig(item, path))) is not None), None)
    return Record(
        source=Source.CROSSREF,
        ids=frozenset({doi}),
        kind=_kind(doi, source_type, authors, editors, event, container),
        source_type=source_type,
        title=title,
        alt_titles=_alt_titles(item, title),
        authors=authors,
        editors=editors,
        year=year,
        container=container,
        event=event,
        publisher=clean(_str(item.get("publisher"))) or None,
        volume=_field(item, "volume"),
        number=_field(item, "issue"),
        pages=_field(item, "page"),
        article_number=_field(item, "article-number"),
        language=_field(item, "language"),
        school=institution if source_type == "dissertation" else None,
        institution=institution if source_type == "report" else None,
        # openRxiv posts bioRxiv and medRxiv under one DOI prefix, and only the institution tells them apart
        howpublished=institution if source_type == "posted-content" else None,
        degree=next((d for d in map(clean, _strs(item.get("degree"))) if d), None),
        relations=frozenset(relations),
        status=_status(item.get("updated-by")),
        abstract=shingles(_str(item.get("abstract"))),
    )


def _kind(
    doi: str,
    source_type: str,
    authors: tuple[Author, ...],
    editors: tuple[Author, ...],
    event: str | None,
    container: tuple[str, ...],
) -> Kind:
    # SSRN deposited its papers as articles of an "SSRN Electronic Journal" before preprints had a type
    if source_type == "journal-article" and is_preprint_doi(split_id(doi)[1]):
        return Kind.PREPRINT
    if source_type == "edited-book" and authors and not editors:
        return Kind.BOOK
    # an edited volume with no authors of its own is the proceedings, whichever book type the publisher chose
    if source_type == "book" and editors and not authors:
        return Kind.PROCEEDINGS
    if source_type == "book-chapter" and (
        event or any(c.strip().lower() in GENERIC_SERIES_NAMES or _CONFERENCE.search(c) for c in container)
    ):
        return Kind.INPROCEEDINGS
    return CROSSREF_KINDS.get(source_type, Kind.OTHER)


def _items(body: bytes) -> tuple[list[Mapping[str, Any]], bool]:
    try:
        doc = json.loads(body)
    except ValueError as e:
        raise ParseError(f"invalid JSON: {e}") from e
    if not isinstance(doc, dict) or doc.get("status") != "ok" or doc.get("message-type") not in ("work-list", "work"):
        raise ParseError("not a Crossref work response")
    message = doc.get("message")
    if doc["message-type"] == "work":
        if not isinstance(message, dict):
            raise ParseError("work message is not an object")
        return [message], True
    if not isinstance(message, dict) or not isinstance(items := message.get("items"), list):
        raise ParseError("work-list has no items")
    total = message.get("total-results")
    return items, not isinstance(total, int) or total <= len(items)


def _match(items: Iterable[Mapping[str, Any]], wanted: set[str]) -> tuple[dict[str, Record], set[str]]:
    got: dict[str, Record] = {}
    bad: set[str] = set()
    for item in items:
        try:
            record = parse_work(item)
        except ParseError as exc:
            doi = to_id("doi", _str(item.get("DOI"))) if isinstance(item, Mapping) else None
            hit = ({doi} & wanted) if doi else (wanted - got.keys())
            bad |= hit
            if hit:
                note("failed", "crossref", ",".join(sorted(hit)), "parse_error", detail=exc)
            continue
        for work_id in record.ids & wanted:
            got[work_id] = record
    return got, bad - got.keys()


def _one(http: Http, work_id: str) -> Result[Record]:
    reply = http.get(HOST, "/works/" + quote(split_id(work_id)[1], safe="/"))
    if reply.status in (400, 404):
        return Result(Fetch.NOT_FOUND, None, "not_found")
    return parsed(reply, lambda body: parse_work(_items(body)[0][0]))


def _titles(value: object) -> list[str]:
    return [t for t in (clean(_INDENT.sub("", v)) for v in _strs(value)) if t]


def _title(item: Mapping[str, Any]) -> str:
    title = next(iter(_titles(item.get("title"))), "")
    subtitle = next(iter(_titles(item.get("subtitle"))), "")
    if not title or not subtitle or fold(subtitle) in fold(title):
        return title or subtitle
    return f"{title}: {subtitle}"


def _alt_titles(item: Mapping[str, Any], title: str) -> tuple[str, ...]:
    """Every other title and original-title entry, as bilingual journals deposit both languages."""
    own = fold(title)
    found = (t for key in ("title", "original-title") for t in _titles(item.get(key)))
    return tuple(t for t in dict.fromkeys(found) if not own.startswith(fold(t)))


def _people(value: object, doi: str) -> tuple[Author, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ParseError(f"{doi} has a malformed byline")
    people = [p for p in (_person(raw, doi) for raw in value) if p is not None]
    firsts = [i for i, (_, seq) in enumerate(people) if seq == "first"]
    if len(firsts) == 1 and firsts[0] > 0:
        people.insert(0, people.pop(firsts[0]))
    return tuple(a for a, _ in people)


def _person(raw: object, doi: str) -> tuple[Author, str] | None:
    if not isinstance(raw, Mapping):
        raise ParseError(f"{doi} has a malformed author")
    given, family, name = (clean(_str(raw.get(k))) for k in ("given", "family", "name"))
    if not family and not (name or given):
        return None
    if family and fold(suffix := clean(_str(raw.get("suffix")))) in AUTHOR_NAME_SUFFIXES:
        family = f"{family} {suffix}"
    rors: list[str] = []
    affiliations: list[str] = []
    for aff in raw.get("affiliation") or ():
        if not isinstance(aff, Mapping):
            continue
        if aff_name := affiliation(_str(aff.get("name"))):
            affiliations.append(aff_name)
        for ident in aff.get("id") or ():
            is_ror = isinstance(ident, Mapping) and _str(ident.get("id-type")).upper() == "ROR"
            if is_ror and (ror := norm_ror(_str(ident.get("id")))):
                rors.append(ror)
    author = Author(
        given=given if family else "",
        family=family,
        literal=None if family else (name or given),
        orcid=norm_orcid(_str(raw.get("ORCID"))),
        rors=tuple(dict.fromkeys(rors)),
        affiliations=tuple(dict.fromkeys(affiliations)),
    )
    return author, _str(raw.get("sequence"))


def _relations(value: object, own: str) -> set[tuple[Rel, str]]:
    out: set[tuple[Rel, str]] = set()
    if not isinstance(value, Mapping):
        return out
    for name, targets in value.items():
        rel = CROSSREF_RELATIONS.get(str(name).lower())
        if rel is None or not isinstance(targets, list):
            continue
        for t in targets:
            if isinstance(t, Mapping) and (target := _target(t)) and target != own:
                out.add((rel, target))
    return out


def _target(t: Mapping[str, Any]) -> str | None:
    raw = _str(t.get("id"))
    match _str(t.get("id-type")).lower():
        case "doi":
            return to_id("doi", raw)
        case "arxiv":
            return to_id("arxiv", raw)
        case "uri":
            return to_id("doi", raw) or to_id("arxiv", raw)
        case _:
            return None


def _update_kind(u: object) -> tuple[Rel, str] | None:
    if not isinstance(u, Mapping):
        return None
    rel = CROSSREF_UPDATES.get(_str(u.get("type")).strip().lower().replace("-", "_"))
    target = to_id("doi", _str(u.get("DOI")))
    return (rel, target) if rel and target else None


def _updates(value: object, own: str) -> set[tuple[Rel, str]]:
    pairs = (_update_kind(u) for u in value) if isinstance(value, list) else ()
    return {p for p in pairs if p is not None and p[1] != own}


def _status(value: object) -> Status:
    rels = {p[0] for p in (_update_kind(u) for u in value) if p} if isinstance(value, list) else set()
    for rel in (Rel.RETRACTS, Rel.WITHDRAWS):
        if rel in rels:
            return _STATUS[rel]
    return Status.OK


def _dig(item: Mapping[str, Any], path: tuple[str, ...]) -> object:
    node: object = item
    for key in path:
        node = node.get(key) if isinstance(node, Mapping) else None
    return node


def _year(date: object) -> int | None:
    parts = date.get("date-parts") if isinstance(date, Mapping) else None
    if not isinstance(parts, list) or not parts or not isinstance(parts[0], list) or not parts[0]:
        return None
    y = parts[0][0]
    if isinstance(y, str) and y.isdecimal():
        y = int(y)
    return y if isinstance(y, int) and not isinstance(y, bool) and 1000 <= y <= 9999 else None


def _first_name(value: object) -> str | None:
    entries = value if isinstance(value, list) else ()
    return next((n for e in entries if isinstance(e, Mapping) and (n := clean(_str(e.get("name"))))), None)


def _field(item: Mapping[str, Any], key: str) -> str | None:
    value = item.get(key)
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    return (clean(value) or None) if isinstance(value, str) else None


def _strs(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""
