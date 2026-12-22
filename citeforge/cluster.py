import dataclasses
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from functools import cache
from typing import Literal

from rapidfuzz import fuzz

from citeforge.curated import Curated
from citeforge.http import Http, Result, on_behalf_of
from citeforge.ids import first_id, ids_of, is_bare, is_copy_id, split_id, work_key
from citeforge.log import note
from citeforge.model import (
    REGISTRIES,
    SAME_OBJECT_RELS,
    VERSION_RELS,
    Claim,
    Event,
    EventKind,
    Fetch,
    Group,
    Identity,
    Kind,
    Record,
    Registries,
    Rel,
    Source,
    Work,
)
from citeforge.sources import crossref
from citeforge.state import Searched, State
from citeforge.text import family_keys, fold, name_matches, overlap, ratio, split_literal, title_key
from citeforge.works import EXCLUDED_KINDS, build, classify, doi_agrees, page_span

CROSSWALK_MIN = 0.90
FUZZY_LINK = 0.92
FUZZY_PROPOSAL = 0.80
FUZZY_MARGIN = 0.02
# two papers one team published reach 0.46 when they share an introduction; a paper and its extension start at 0.52
ABSTRACT_LINK = 0.50
ABSTRACT_PROPOSAL = 0.30
SUBTITLED_WORDS = 6
SEARCH_ACCEPT = 0.95
SEARCH_REVIEW = 0.85
PREPRINT_YEARS = 3
POSTPRINT_YEARS = 2
SEARCH_REUSE_DAYS = 90
# a part, volume or edition number, or a year; a longer number is a count that changes between versions
_NUMERAL = re.compile(r"\d{1,2}|(?:19|20)\d\d|x{0,3}(?:ix|iv|v?i{0,3})")
_GROUPED_NUMBER = re.compile(r"(?<!\d)\d{1,3}(?:[,\u2009\u202f ]\d{3})+(?!\d)")
# one word in mixed case; a plain word or an acronym such as COVID-19 is a topic that papers share
_COINED = re.compile(r"(?=.*[a-z])\w[\w+-]*[A-Z][\w+-]*")
_PAGE_NUMBERS = re.compile(r"\d+(?!\d|:)")
_SPRINGER_CHAPTER = re.compile(r"doi:10\.1007/(97[89][\d-]+)_(\d+)(?:-(\d+))?")

type Pair = tuple[str, Claim]
type Search = Callable[[Sequence[Group]], tuple[list[tuple[str, Record]], list[Event]]]
type RecordKey = tuple[Source, frozenset[str]]


def _version_ids(ids: frozenset[str]) -> list[str]:
    return ids_of(ids, "doi", "arxiv")


def _anchor(ids: frozenset[str]) -> str:
    return work_key(_version_ids(ids) or ids)


def _edge(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def _strip_id(claim: Claim, work_id: str) -> Claim:
    record = claim.record
    if record is not None:
        record = dataclasses.replace(
            record, ids=record.ids - {work_id}, relations=frozenset(r for r in record.relations if r[1] != work_id)
        )
    return dataclasses.replace(claim, ids=claim.ids - {work_id}, record=record)


def verify(
    claims: Sequence[Pair], reg: Registries, identities: Mapping[str, Identity]
) -> tuple[list[Pair], list[Pair], list[Event], Registries]:
    """Detach dead and mismatched DOIs from claims, and drop the OpenAlex records that would rejoin them."""
    kept, held, events = [], [], []
    detached: set[tuple[str, str]] = set()
    for member, claim in claims:
        hold = False
        for work_id in ids_of(claim.ids, "doi"):
            if work_id in reg.dead:
                detached |= {(work_id, i) for i in claim.ids - {work_id}}
                claim = _strip_id(claim, work_id)
                events.append(Event(EventKind.DOI_DEAD, member, work_id, claim.title))
                continue
            record = reg.found.get(work_id)
            if record is None:
                continue
            match doi_agrees(claim.title, identities[member], record):
                case "detach":
                    detached |= {(work_id, i) for i in claim.ids - {work_id}}
                    claim = _strip_id(claim, work_id)
                    events.append(Event(EventKind.DOI_DETACHED, member, work_id, f"{claim.title} | {record.title}"))
                case "review" | "group" as verdict:
                    hold = True
                    kind = EventKind.DOI_REVIEW if verdict == "review" else EventKind.GROUP_AUTHOR
                    events.append(Event(kind, member, work_id, f"{claim.title} | {record.title}"))
                case "ok":
                    pass
        if hold:
            held.append((member, claim))
        elif claim.ids:
            kept.append((member, claim))
    openalex = {k: r for k, r in reg.openalex.items() if not any((d, i) in detached for d in r.ids for i in r.ids)}
    return kept, held, events, dataclasses.replace(reg, openalex=openalex)


def _is_copy(work_id: str, records: Iterable[Record]) -> bool:
    """True for an id of a preprint or repository copy, by its form or because its registry says so."""
    return is_copy_id(work_id) or any(
        r.kind is Kind.PREPRINT and r.source in REGISTRIES and work_id in r.ids for r in records
    )


class _Forest:
    def __init__(self, copies: frozenset[str] = frozenset()) -> None:
        self.copies = copies
        self.parent: dict[str, str] = {}
        self.dois: dict[str, frozenset[str]] = {}

    def add(self, x: str) -> None:
        if x not in self.parent:
            self.parent[x] = x
            kind, value = split_id(x)
            published = kind == "doi" and not is_copy_id(x) and x not in self.copies
            self.dois[x] = frozenset({value}) if published else frozenset()

    def find(self, x: str) -> str:
        self.add(x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str, guard: bool = True) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return True
        if guard and self.dois[ra] and self.dois[rb]:
            return False
        if rb < ra:
            ra, rb = rb, ra
        self.parent[rb] = ra
        self.dois[ra] |= self.dois.pop(rb)
        return True


def _registry_title(reg: Registries, work_id: str) -> str | None:
    record = reg.found.get(work_id) or reg.openalex.get(work_id)
    return record.title if record else None


@dataclasses.dataclass(frozen=True, slots=True)
class _Profile:
    title: str
    year: int | None
    families: tuple[str, ...]
    record: Record | None = None
    lead: frozenset[str] = frozenset()  # every word of the first author's name
    # every title the work has gone by: DBLP keeps the first one of an arXiv paper, arXiv shows the latest
    titles: tuple[str, ...] = ()
    abstracts: tuple[bytes, ...] = ()  # none for a data set or a notice, which often repeats its paper's

    @property
    def keys(self) -> frozenset[str]:
        """Every key a shared author could match on."""
        return frozenset().union(*map(family_keys, self.families))


def _profile(records: Sequence[Record], claims: Sequence[Pair]) -> _Profile | None:
    ranked = sorted(
        records,
        key=lambda r: (
            r.source not in REGISTRIES,
            r.source is not Source.ARXIV,
            r.kind is Kind.PREPRINT or any(map(is_copy_id, r.ids)),
            min(r.ids),
        ),
    )
    for r in ranked:
        if r.title:
            titles = tuple(sorted({title_key(o.title): o.title for o in ranked if o.title}.values()))
            paper = classify(r) not in EXCLUDED_KINDS
            abstracts = tuple(sorted({o.abstract for o in ranked if o.abstract})) if paper else ()
            return _Profile(r.title, r.year, _families(r), r, _lead_words(r), titles, abstracts)
    for _, c in sorted(claims, key=lambda p: (p[1].source.value, sorted(p[1].ids))):
        if c.title:
            return _Profile(c.title, c.year, (), titles=(c.title,))
    return None


def _families(r: Record) -> tuple[str, ...]:
    # an organiser or consortium credited by name is no person, so it never counts as the first author
    people = [a.family for a in r.authors if a.family] or [a.literal for a in r.authors if a.literal]
    return tuple(map(fold, people))


def _lead_words(r: Record) -> frozenset[str]:
    lead = next((a for a in r.authors if a.family), None)
    return family_keys(f"{lead.given} {lead.family}") if lead else frozenset()


def _same_lead(a: _Profile, b: _Profile) -> bool:
    """Whether one person leads both bylines, though a source may take a middle name for part of the surname."""
    return bool(family_keys(a.families[0]) & (family_keys(b.families[0]) | b.lead)) or bool(
        family_keys(b.families[0]) & a.lead
    )


def _shared_authors(a: Sequence[str], b: Sequence[str]) -> float:
    unmatched = [family_keys(f) for f in b]
    matched = 0
    for keys in map(family_keys, a):
        hit = next((n for n, other in enumerate(unmatched) if keys & other), None)
        if hit is not None:
            matched += 1
            del unmatched[hit]
    return matched / max(len(a), len(b))


def _byline_fit(pre: _Profile, pub: _Profile) -> Literal["link", "propose"] | None:
    """Whether two versions can carry one paper's byline: "link", "propose" when only the lead author differs."""
    if not pre.families or not pub.families or pre.year is None or pub.year is None:
        return None
    if not -POSTPRINT_YEARS <= pub.year - pre.year <= PREPRINT_YEARS:
        return None
    shared = _shared_authors(pre.families, pub.families)
    if shared < 0.5:
        return None
    # versions often reorder their byline, so a near-identical byline links whoever leads it
    if shared >= 0.8 or _same_lead(pre, pub):
        return "link"
    return "propose"


def _variants(records: Mapping[RecordKey, Record]) -> dict[RecordKey, Record]:
    """Mark a repository deposit of a Crossref article, and each Springer living-reference revision, as a variant."""
    out = dict(records)
    articles: dict[tuple[str, int | None], list[Record]] = defaultdict(list)
    revisions: dict[str, list[tuple[int, RecordKey, Record]]] = defaultdict(list)
    prints: dict[tuple[str, str, tuple[str, ...], str], Record] = {}
    chapters: dict[tuple[str, tuple[str, ...], str, tuple[str, ...]], str] = {}
    for k, r in sorted(records.items(), key=lambda kv: sorted(kv[0][1])):
        doi = first_id(r.ids, "doi")
        if r.source is not Source.CROSSREF or doi is None:
            continue
        if r.kind is Kind.ARTICLE:
            articles[(title_key(r.title), r.year)].append(r)
        # a publisher reprints a chapter in a collected volume under a new DOI and the pages it had
        if r.kind is Kind.INCOLLECTION and r.pages and len(span := _PAGE_NUMBERS.findall(r.pages)) == 2:
            first = chapters.setdefault((title_key(r.title), _families(r), fold(r.publisher or ""), tuple(span)), doi)
            if first != doi:
                out[k] = dataclasses.replace(r, relations=r.relations | {(Rel.VARIANT_OF, first)})
        if (m := _SPRINGER_CHAPTER.fullmatch(doi)) is None:
            continue
        if m[3] is not None:
            revisions[f"{m[1]}_{m[2]}"].append((int(m[3]), k, r))
        elif r.container:
            prints.setdefault((m[2], title_key(r.title), _families(r), title_key(r.container[0])), r)
    for k, r in records.items():
        if r.source is not Source.DATACITE or r.kind is not Kind.ARTICLE:
            continue
        if any(rel in SAME_OBJECT_RELS for rel, _ in r.relations):
            continue
        article = next(
            (
                a
                for a in articles.get((title_key(r.title), r.year), ())
                # a university deposit may name the journal's own publisher, but never the journal
                if (fold(a.publisher or "") != fold(r.publisher or "") or not r.container)
                and _shared_authors(_families(r), _families(a)) >= 0.8
            ),
            None,
        )
        if article is not None and (doi := first_id(article.ids, "doi")) is not None:
            out[k] = dataclasses.replace(r, relations=r.relations | {(Rel.VARIANT_OF, doi)})
    for stem, revs in revisions.items():
        revs.sort(key=lambda t: -t[0])
        latest = revs[0][2]
        chapter = stem.rpartition("_")[2]
        container = title_key(latest.container[0]) if latest.container else ""
        lead = prints.get((chapter, title_key(latest.title), _families(latest), container)) or latest
        lead_doi = first_id(lead.ids, "doi")
        for _, k, r in revs:
            if r is not lead and lead_doi is not None:
                out[k] = dataclasses.replace(r, relations=r.relations | {(Rel.VARIANT_OF, lead_doi)})
    return out


def _misfiled(records: Mapping[RecordKey, Record]) -> dict[RecordKey, Record]:
    """Drop the DOI an arXiv paper names when it is another paper's and the paper has a published version of its own.

    Authors type that DOI by hand, so it can be the one of a sibling paper.
    """
    out = dict(records)
    by_id = {i: r for r in records.values() if r.source in REGISTRIES for i in r.ids}
    papers: dict[str, list[Record]] = defaultdict(list)
    for r in by_id.values():
        if r.kind is not Kind.PREPRINT:
            papers[title_key(r.title)].append(r)
    for k, r in records.items():
        for link in r.relations if r.source is Source.ARXIV else ():
            named = by_id.get(link[1])
            if link[0] is not Rel.PUBLISHED_AS or named is None or ratio(r.title, named.title) >= FUZZY_PROPOSAL:
                continue
            if any(_shared_authors(_families(r), _families(p)) >= 0.8 for p in papers.get(title_key(r.title), ())):
                out[k] = dataclasses.replace(out[k], relations=out[k].relations - {link})
    return out


def cluster(
    claims: Sequence[Pair], reg: Registries, curated: Curated, search: Search | None = None
) -> tuple[list[Group], list[Event]]:
    events: list[Event] = []
    records: dict[RecordKey, Record] = {}
    for r in (*reg.found.values(), *reg.openalex.values(), *curated.records):
        records.setdefault((r.source, r.ids), r)
    for _, c in claims:
        if c.record is not None:
            records.setdefault((c.record.source, c.record.ids), c.record)
    records = _misfiled(_variants(records))
    forest = _Forest(
        frozenset(i for r in records.values() if r.kind is Kind.PREPRINT and r.source in REGISTRIES for i in r.ids)
    )
    strong: set[tuple[str, str]] = set()
    identical: set[tuple[str, str]] = set()
    crosswalk: set[tuple[str, str, str]] = set()
    for r in records.values():
        ids = sorted(r.ids)
        for x in ids:
            forest.add(x)
        if r.source in REGISTRIES or r.source in (Source.ARXIV, Source.CURATED):
            strong |= {_edge(ids[0], x) for x in ids[1:]}
            strong |= {_edge(ids[0], t) for rel, t in r.relations if rel in VERSION_RELS and ids}
            identical |= {_edge(ids[0], t) for rel, t in r.relations if rel in SAME_OBJECT_RELS and ids}
        else:
            _crosswalk(r.ids, r.source.value, strong, crosswalk)
    for _, c in claims:
        for x in c.ids:
            forest.add(x)
        _crosswalk(c.ids, c.source.value, strong, crosswalk)
    for a, b in sorted(identical):
        forest.union(a, b, guard=False)
    for a, b in sorted(strong):
        if not forest.union(a, b):
            events.append(Event(EventKind.LINK_REFUSED, None, a, b))
    for a, b in curated.links:
        forest.union(a, b, guard=False)
    for a, b, source in sorted(crosswalk):
        ta, tb = _registry_title(reg, a), _registry_title(reg, b)
        agree = ta is not None and tb is not None and ratio(ta, tb) >= CROSSWALK_MIN and not _distinct_titles(ta, tb)
        if not agree or not forest.union(a, b):
            events.append(Event(EventKind.CROSSWALK_REJECTED, None, a, f"{b} via {source}"))
    groups = _groups(forest, records, claims)
    if same := _listing_links(groups):
        for a, b in same:
            forest.union(a, b)
            events.append(Event(EventKind.FUZZY_LINK, None, a, b))
        groups = _groups(forest, records, claims)
    if search is not None:
        found, ev = search(groups)
        events += ev
        for key, r in found:
            records.setdefault((r.source, r.ids), r)
            for x in sorted(r.ids):
                if not forest.union(key, x):
                    events.append(Event(EventKind.LINK_REFUSED, None, key, x))
        groups = _groups(forest, records, claims)
    fuzzy = _fuzzy_links(groups, events, curated)
    for a, b in fuzzy:
        forest.union(a, b, guard=False)
    if fuzzy:
        joined = {forest.find(a) for a, _ in fuzzy}
        groups = [dataclasses.replace(g, fuzzy=forest.find(g.key) in joined) for g in _groups(forest, records, claims)]
    return groups, events


def _crosswalk(
    ids: frozenset[str], source: str, strong: set[tuple[str, str]], crosswalk: set[tuple[str, str, str]]
) -> None:
    if not ids:
        return
    anchor = _anchor(ids)
    version = _version_ids(ids)
    strong |= {_edge(anchor, x) for x in ids if x not in version and x != anchor}
    crosswalk |= {(*_edge(anchor, x), source) for x in version if x != anchor}


def _groups(forest: _Forest, records: Mapping[RecordKey, Record], claims: Sequence[Pair]) -> list[Group]:
    members: dict[str, set[str]] = {}
    for x in forest.parent:
        members.setdefault(forest.find(x), set()).add(x)
    rec_by_root: dict[str, list[Record]] = {}
    for r in records.values():
        if r.ids:
            rec_by_root.setdefault(forest.find(_anchor(r.ids)), []).append(r)
    claims_by_root: dict[str, list[Pair]] = {}
    for member, c in claims:
        claims_by_root.setdefault(forest.find(_anchor(c.ids)), []).append((member, c))
    out = []
    for root, ids in members.items():
        recs = rec_by_root.get(root, [])
        cl = claims_by_root.get(root, [])
        if not recs and not cl:
            continue
        uniq = sorted({(m, c) for m, c in cl}, key=lambda p: (p[0], p[1].source.value, sorted(p[1].ids), p[1].title))
        out.append(
            Group(
                key=work_key(ids),
                ids=frozenset(ids),
                records=tuple(sorted(recs, key=lambda r: (r.source.value, sorted(r.ids)))),
                claims=tuple(uniq),
            )
        )
    return sorted(out, key=lambda g: g.key)


def _listed_version(g: Group) -> bool:
    return any(r.source in (Source.DBLP, Source.CURATED) and r.kind is not Kind.PREPRINT for r in g.records)


def _published_group(g: Group) -> bool:
    # DBLP often files an SSRN or Zenodo DOI under the journal record it lists, which stays published
    return _listed_version(g) or not all(_is_copy(i, g.records) for i in ids_of(g.ids, "doi"))


def _copy_group(g: Group) -> bool:
    version = _version_ids(g.ids)
    return bool(version) and all(_is_copy(i, g.records) for i in version) and not _published_group(g)


def _listing_links(groups: Sequence[Group]) -> list[tuple[str, str]]:
    """Pair each record without a DOI, arXiv id or DBLP key with the one publication that has its title and byline.

    OpenAlex files a workshop or PMLR paper without an identifier, so nothing else ties it to the DBLP listing.
    """
    listed: dict[str, list[tuple[str, _Profile]]] = defaultdict(list)
    loose = []
    for g in groups:
        p = _profile(g.records, g.claims)
        if p is None or p.year is None or not p.families:
            continue
        if not ids_of(g.ids, "doi", "arxiv", "dblp", "manual"):
            loose.append((g.key, p))
        elif _published_group(g):
            listed[title_key(p.title)].append((g.key, p))
    links = []
    for key, p in loose:
        near = [
            (abs((q.year or 0) - (p.year or 0)), -shared, target)
            for target, q in listed.get(title_key(p.title), ())
            if (shared := _shared_authors(p.families, q.families)) >= 0.5
        ]
        # a paper and its extension can share a title, and then the year and the byline say which one this is
        best = min(near, default=None)
        if best is not None and best[0] <= 1 and sum(n[:2] == best[:2] for n in near) == 1:
            links.append((key, best[2]))
    return links


def _distinct_titles(a: str, b: str) -> bool:
    """True when near-equal titles still name two papers: a part number differs, or one word is swapped for another."""
    wa, wb = (title_key(_GROUPED_NUMBER.sub(" ", t)).split() for t in (a, b))
    if any(_NUMERAL.fullmatch(t) for t in set(wa) ^ set(wb)):
        return True
    swaps = [(x, y) for x, y in zip(wa, wb, strict=True) if x != y] if len(wa) == len(wb) else []
    if len(swaps) != 1:
        return False
    x, y = swaps[0]
    # a same-length word on another stem (minimum, maximum) names a sibling paper; retitles swap unlike words, letters
    # that trade places (casual, causal) are a typing slip, and a number other than a part or a year is a count
    return len(x) == len(y) and x[:4] != y[:4] and sorted(x) != sorted(y) and not x.isdigit()


def _coined_name(title: str) -> str:
    """The name a paper gives its system before the first colon, such as MLHOps or wildNeRF, folded."""
    name, colon, _ = title.partition(":")
    return fold(name) if colon and _COINED.fullmatch(name.strip()) else ""


def _title_score(a: str, b: str) -> float:
    short, long = sorted((title_key(a), title_key(b)), key=len)
    # a version that only gained a subtitle, or lost it
    if short.count(" ") >= SUBTITLED_WORDS - 1 and short in {
        title_key(t.partition(":")[0]) for t in (a, b) if ":" in t
    }:
        return 1.0
    return fuzz.ratio(short, long, score_cutoff=FUZZY_PROPOSAL * 100) / 100


def _match(a: _Profile, b: _Profile) -> tuple[float, Literal["link", "propose"] | None]:
    scored = [(_title_score(x, y), x, y) for x in a.titles for y in b.titles]
    score = max(s for s, _, _ in scored)
    fit = _byline_fit(a, b) if score >= FUZZY_PROPOSAL else None
    if fit is None:
        return score, None
    same = max(
        (
            s
            for s, x, y in scored
            if s >= (FUZZY_PROPOSAL if _coined_name(x) and _coined_name(x) == _coined_name(y) else FUZZY_LINK)
            and not _distinct_titles(x, y)
        ),
        default=None,
    )
    return (same, "link") if fit == "link" and same is not None else (score, "propose")


def _match_abstracts(pre: _Profile, pub: _Profile) -> tuple[float, Literal["link", "propose"] | None]:
    """Whether a preprint and a paper under another title have one abstract."""
    score = max((overlap(x, y) for x in pre.abstracts for y in pub.abstracts), default=0.0)
    if score < ABSTRACT_PROPOSAL or _byline_fit(pre, pub) != "link":
        return score, None
    # two parts of a study, or two yearly reports, can share most of an abstract
    parts = any(_title_score(x, y) >= FUZZY_PROPOSAL and _distinct_titles(x, y) for x in pre.titles for y in pub.titles)
    return score, "link" if score >= ABSTRACT_LINK and not parts else "propose"


class _Rivals:
    """Finds the groups a copy could be a version of: _byline_fit needs a shared author and close years."""

    def __init__(self, keys: Iterable[str], profiles: Mapping[str, _Profile]) -> None:
        self.order: dict[str, int] = {}
        self.index: dict[tuple[str, int], list[str]] = defaultdict(list)
        for key in keys:
            self.order[key] = len(self.order)
            p = profiles[key]
            if p.year is not None:
                for family in p.keys:
                    self.index[(family, p.year)].append(key)

    def of(self, p: _Profile, before: int, after: int) -> list[str]:
        """Groups dated from `before` years before p to `after` years after it, in the order they were given."""
        if p.year is None:
            return []
        years = range(p.year - before, p.year + after + 1)
        found = {key for family in p.keys for year in years for key in self.index.get((family, year), ())}
        return sorted(found, key=self.order.__getitem__)


def _fuzzy_links(groups: Sequence[Group], events: list[Event], curated: Curated) -> list[tuple[str, str]]:
    profiles = {g.key: p for g in groups if (p := _profile(g.records, g.claims))}
    pre = [g.key for g in groups if g.key in profiles and _copy_group(g)]
    pub = {g.key: g for g in groups if g.key in profiles and _published_group(g)}

    @cache
    def built(key: str) -> Work:
        return build(pub[key], curated)[0]

    links = []
    # copies of one paper on two servers join first, so the pair then links to its published version once
    copies = _Forest()
    rivals = _Rivals(pre, profiles)
    for a in pre:
        for b in rivals.of(profiles[a], PREPRINT_YEARS, PREPRINT_YEARS):
            if rivals.order[b] <= rivals.order[a] or copies.find(a) == copies.find(b):
                continue
            older, newer = sorted((profiles[a], profiles[b]), key=lambda p: p.year or 0)
            score, verdict = _match(older, newer)
            if verdict == "link":
                copies.union(a, b, guard=False)
                links.append((a, b))
                events.append(Event(EventKind.FUZZY_LINK, None, a, b))
            elif verdict == "propose":
                events.append(Event(EventKind.LINK_PROPOSAL, None, a, f"{b} ratio={score:.2f}"))
    joined: dict[str, list[str]] = defaultdict(list)
    for key in pre:
        joined[copies.find(key)].append(key)
    versions = _Rivals(pub, profiles)
    for keys in joined.values():
        scored: dict[str, float] = {}
        retitled: dict[str, float] = {}  # by abstract, so only when no title fits
        proposals: list[Event] = []
        for key in keys:
            for q in versions.of(profiles[key], POSTPRINT_YEARS, PREPRINT_YEARS):
                if q in keys:
                    continue
                score, verdict = _match(profiles[key], profiles[q])
                shared, alike = _match_abstracts(profiles[key], profiles[q]) if verdict != "link" else (0.0, None)
                # a notice, an abstract or front matter never absorbs a preprint, however close its title
                if (verdict is None and alike is None) or built(q).kind in EXCLUDED_KINDS:
                    continue
                if verdict == "link":
                    scored[q] = max(score, scored.get(q, 0.0))
                elif alike == "link":
                    retitled[q] = max(shared, retitled.get(q, 0.0))
                elif verdict == "propose":
                    events.append(Event(EventKind.LINK_PROPOSAL, None, key, f"{q} ratio={score:.2f}"))
                else:
                    proposals.append(Event(EventKind.LINK_PROPOSAL, None, key, f"{q} abstract={shared:.2f}"))
        scored = scored or retitled
        if not scored:
            events += proposals
            continue
        best = max(scored.values())
        tied = sorted(q for q, score in scored.items() if best - score < FUZZY_MARGIN)
        if len(tied) > 1:
            # a paper and its extended abstract, or one paper under two DOIs: the longest version absorbs the copy
            # and a person confirms which version is the record
            events.append(Event(EventKind.LINK_PROPOSAL, None, keys[0], " ".join(tied)))
        target = min(tied, key=lambda q: (-(page_span(built(q).primary.pages) or 0), q))
        links.append((keys[0], target))
        events.append(Event(EventKind.FUZZY_LINK, None, keys[0], target))
    return links


def _search_ok(profile: _Profile, found: Record, identity: Identity) -> bool:
    counts = [n for n in (len(profile.families), len(found.authors)) if n]
    # a title-only ORCID work often carries the year a paper went online, years before the issue it is filed under
    years = 1 if profile.record else PREPRINT_YEARS
    return (
        (profile.year is None or found.year is None or -1 <= found.year - profile.year <= years)
        and (len(counts) < 2 or min(counts) / max(counts) >= 0.5)
        and ratio(profile.title, found.title) >= SEARCH_ACCEPT
        and not _distinct_titles(profile.title, found.title)
        # a listed byline that is the same one names the member, however the registry splits the name
        and (
            any(name_matches(identity.names, a) for a in found.authors)
            or bool(profile.families and _shared_authors(profile.families, _families(found)) >= 0.8)
        )
    )


def previous_links(previous: State) -> dict[str, Record]:
    """Map each alias of a work an earlier run linked by search to the Crossref record of its DOI."""
    out: dict[str, Record] = {}
    for key, row in sorted(previous.items()):
        primary = row.work.primary
        if split_id(key)[0] == "doi" and primary.source is Source.CROSSREF and key in primary.ids:
            for alias in sorted(row.work.aliases - {key}):
                out.setdefault(alias, primary)
    return out


def _dblp_listings(g: Group) -> frozenset[str]:
    listed = (r for r in g.records if r.source is Source.DBLP and r.kind is not Kind.PREPRINT)
    return frozenset(i for r in listed for i in ids_of(r.ids, "dblp"))


def _other_listing(listings: Mapping[str, frozenset[str]], own: frozenset[str], doi: str) -> str | None:
    """The DBLP key doi's group lists beside the searched group's own; two DBLP keys are two publications."""
    other = sorted(listings.get(doi, frozenset()) - own)
    return other[0] if own and other else None


@dataclasses.dataclass(frozen=True, slots=True)
class _Pending:
    member: str
    group: Group
    profile: _Profile
    identity: Identity
    query: tuple[str, str, int | None]
    before: Searched | None


def _earlier_link(
    g: Group, profile: _Profile, identity: Identity, linked: Mapping[str, Record], reg: Registries,
    listings: Mapping[str, frozenset[str]],
) -> tuple[str, Record] | None:  # fmt: skip
    """The DOI an earlier run linked and its record as the registry returns it now, if it still fits the group."""
    prior = next((linked[i] for i in sorted(g.ids) if i in linked), None)
    doi = first_id(prior.ids, "doi") if prior is not None else None
    if doi is None:
        return None
    record = reg.found.get(doi) or (prior if doi in reg.failed else None)
    if record is None or not _search_ok(profile, record, identity):
        return None
    doi = first_id(record.ids, "doi") or ""
    return None if _other_listing(listings, _dblp_listings(g), doi) else (doi, record)


def _judge_hits(
    p: _Pending, hits: Sequence[Record], listings: Mapping[str, frozenset[str]]
) -> tuple[Record | None, str | None]:
    """The hit that is the searched work, or else what a person should review; neither when no title is close."""
    scored = sorted(
        ((ratio(p.profile.title, r.title), doi, r) for r in hits if (doi := first_id(r.ids, "doi"))),
        key=lambda t: (-t[0], _is_copy(t[1], hits), t[1]),
    )
    close = [(doi, r) for score, doi, r in scored if score >= SEARCH_REVIEW]
    if not close:
        return None, None
    papers = [(doi, r) for doi, r in close if not _is_copy(doi, hits)]
    fits = [(doi, r) for doi, r in papers if _search_ok(p.profile, r, p.identity)]
    # a published version leads its preprint, and a near title that fails the test is no rival to one that passes it
    doi, best = fits[0] if fits else close[0]
    review = f"{doi} ratio={ratio(p.profile.title, best.title):.2f}"
    if rivals := {d for d, _ in fits or papers} - {doi}:
        return None, f"{review} rivals={' '.join(sorted(rivals))}"
    if (other := _other_listing(listings, _dblp_listings(p.group), doi)) is not None:
        return None, f"{review} listed={other}"
    return (best, None) if fits or _search_ok(p.profile, best, p.identity) else (None, review)


def _reusable(before: Searched, query: tuple[str, str, int | None], today: date) -> bool:
    return before.query == query and 0 <= (today - before.on).days < SEARCH_REUSE_DAYS


def search_unidentified(
    groups: Sequence[Group],
    http: Http,
    identities: Mapping[str, Identity],
    min_year: int,
    linked: Mapping[str, Record],
    reg: Registries,
    searched: Mapping[str, Searched],
    today: date,
) -> tuple[list[tuple[str, Record]], list[Event], dict[str, Searched]]:
    """Link each DOI-less listed group to its Crossref DOI: by the member's own listing, an earlier link, or a search.

    Searches run newest first while the member stays under http.MEMBER_REQUESTS, and one that linked nothing is not
    repeated for SEARCH_REUSE_DAYS unless its query changes.
    """
    events: list[Event] = []
    found: list[tuple[str, Record]] = []
    keep: dict[str, Searched] = {}
    listings = {i: keys for g in groups if (keys := _dblp_listings(g)) for i in g.ids}
    # every record of each publication a member lists, as an earlier version may carry the title a claim gives
    listed: dict[str, list[list[Record]]] = defaultdict(list)
    for g in groups:
        if not is_bare(g.ids) and (p := _profile(g.records, g.claims)) is not None and p.record is not None:
            for m in sorted({m for m, _ in g.claims}):
                listed[m].append([p.record, *(r for r in g.records if r is not p.record and r.ids)])

    with_doi: dict[str, list[Record]] = defaultdict(list)
    for r in (r for g in groups for r in g.records if ids_of(r.ids, "doi")):
        with_doi[title_key(r.title)].append(r)

    def settle(member: str, key: str, result: Searched) -> None:
        keep[key] = result
        kind = EventKind.SEARCH_REVIEW if result.review is not None else EventKind.SEARCH_MISSED
        events.append(Event(kind, member, key, result.review or ""))

    pending: list[_Pending] = []
    for g in groups:
        if ids_of(g.ids, "doi") or (ids_of(g.ids, "arxiv") and not _listed_version(g)) or not g.claims:
            continue
        profile = _profile(g.records, g.claims)
        member = g.claims[0][0]
        identity = identities.get(member)
        if profile is None or identity is None or not identity.names:
            continue
        if (link := _earlier_link(g, profile, identity, linked, reg, listings)) is not None:
            events.append(Event(EventKind.SEARCH_LINKED, member, g.key, link[0]))
            found.append((g.key, link[1]))
            continue
        if profile.record is None:
            same = [rs[0] for rs in listed[member] if _search_ok(profile, rs[0], identity)] or [
                rs[0] for rs in listed[member] if any(_search_ok(profile, r, identity) for r in rs[1:])
            ]
            same = [r for r in same if r.year == profile.year] or same
            if len(same) == 1:
                events.append(Event(EventKind.SEARCH_LINKED, member, g.key, f"listed {min(same[0].ids)}"))
                found.append((g.key, same[0]))
                continue
        # a match must land within a year of the group, and anything before min_year is cut anyway
        if profile.year is not None and profile.year < min_year - 1:
            continue
        # Crossref requires every query.author word, so a hyphenated surname goes as its words, never joined
        query = (profile.title, fold(split_literal(identity.member.name)[1]), profile.year)
        before = next((searched[i] for i in sorted(g.ids) if i in searched), None)
        # a DOI another member or source lists under this title may be the one the search missed, so it runs again
        listed_now = any(_search_ok(profile, r, identity) for r in with_doi.get(title_key(profile.title), ()))
        if before is not None and _reusable(before, query, today) and not listed_now:
            settle(member, g.key, before)
            continue
        pending.append(_Pending(member, g, profile, identity, query, before))

    results: dict[tuple[str, str, int | None], Result[tuple[Record, ...]]] = {}
    for p in sorted(pending, key=lambda p: (p.member, -(p.profile.year or 0), p.group.key)):
        key = p.group.key
        if p.query not in results:
            with on_behalf_of(p.member):
                spare = http.can_spend()
                if spare:
                    results[p.query] = crossref.search(http, *p.query)
            if not spare:
                events.append(Event(EventKind.SEARCH_DEFERRED, p.member, key, "member request cap reached"))
                note("skipped", "crossref", p.query[0], "member_request_cap", member=p.member)
                if p.before is not None:
                    keep[key] = p.before
                continue
        result = results[p.query]
        if result.fetch is not Fetch.OK or result.value is None:
            claimants = sorted({m for m, _ in p.group.claims})
            events += [Event(EventKind.SEARCH_FAILED, m, key, result.reason) for m in claimants]
            if p.before is not None:
                keep[key] = p.before
            continue
        best, review = _judge_hits(p, result.value, listings)
        if best is None:
            # the same answer keeps its day, or the state would change with every repeat
            old = p.before if p.before is not None and _reusable(p.before, p.query, today) else None
            settle(p.member, key, old if old and old.review == review else Searched(p.query, review, today))
            continue
        events.append(Event(EventKind.SEARCH_LINKED, p.member, key, first_id(best.ids, "doi") or ""))
        found.append((key, best))
    return found, events, keep
