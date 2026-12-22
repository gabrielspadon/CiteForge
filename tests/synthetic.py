"""A generated corpus of any size, served by stubbed sources: shared surnames, preprint copies, DBLP-only works."""

import dataclasses
import hashlib
import io
import json
import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path

import pytest

from citeforge import state
from citeforge.curated import Curated
from citeforge.http import Batch, Http, Result
from citeforge.model import Author, Claim, Fetch, Kind, Member, Record, Source
from citeforge.run import RunResult, Settings, run
from citeforge.sources import arxiv, crossref, datacite, dblp, doiorg, openalex, orcid
from citeforge.sources.dblp import DblpPerson
from citeforge.sources.orcid import OrcidRecord
from citeforge.text import title_key

_UNUSED = Path()
SETTINGS = Settings(_UNUSED, Path("output"), _UNUSED, _UNUSED, _UNUSED, _UNUSED, 2020, date(2026, 12, 1), "")
_SYLLABLES = ("ba", "ce", "di", "fo", "gu", "ha", "ki", "lo", "mu", "ne", "pa", "ro", "si", "ta", "vu", "za")


def word(rng: random.Random, syllables: int = 3) -> str:
    return "".join(rng.choice(_SYLLABLES) for _ in range(syllables))


@dataclasses.dataclass
class Corpus:
    members: tuple[Member, ...]
    crossref: dict[str, Record]
    arxiv: dict[str, Record]
    orcid: dict[str, tuple[Claim, ...]]
    dblp: dict[str, tuple[Claim, ...]]


def corpus(members: int, works_each: int = 10, seed: int = 0) -> Corpus:
    rng = random.Random(seed)
    surnames = [word(rng).title() for _ in range(400)]
    out = Corpus((), {}, {}, {}, {})
    for m in range(members):
        given, family = word(rng).title(), surnames[m % len(surnames)]
        who = Member(f"{given} {family}", f"{family} ({m})", f"{m}/1", (f"orcid-{m}",), ())
        me = Author(given, family, orcid=who.orcids[0])
        claimed, listed = [], []
        for w in range(works_each):
            title = " ".join(word(rng) for _ in range(8)).capitalize()
            others = [Author(word(rng).title(), rng.choice(surnames)) for _ in range(3)]
            authors, year = (me, *others), 2020 + rng.randrange(7)
            doi = f"doi:10.1234/{m}.{w}"
            container = (f"Journal of {word(rng).title()}",)
            paper = Record(Source.CROSSREF, frozenset({doi}), Kind.ARTICLE, "journal-article", title, authors,
                           year=year, container=container)  # fmt: skip
            if w % 5 == 4:  # known to DBLP alone, with no DOI
                key = frozenset({f"dblp:conf/x/{m}w{w}"})
                rec = dataclasses.replace(paper, source=Source.DBLP, ids=key, kind=Kind.INPROCEEDINGS)
                listed.append(Claim(Source.DBLP, key, title, year, record=rec))
                continue
            out.crossref[doi] = paper
            claimed.append(Claim(Source.ORCID, paper.ids, title, year))
            if w % 2:  # an arXiv copy no registry links to the paper
                copy = f"arxiv:{year % 100:02d}01.{len(out.arxiv):05d}"
                out.arxiv[copy] = Record(Source.ARXIV, frozenset({copy}), Kind.PREPRINT, "arxiv", title.upper(),
                                         authors, year=year, howpublished="arXiv")  # fmt: skip
                claimed.append(Claim(Source.ORCID, frozenset({copy}), title, year))
        out.orcid[who.orcids[0]], out.dblp[f"{m}/1"] = tuple(claimed), tuple(listed)
        out.members += (who,)
    return out


@dataclasses.dataclass(frozen=True)
class Outage:
    """What fails in one run: ORCID iDs, DBLP pids, the DOIs and arXiv ids no lookup returns, and title searches.

    A gone listing is answered as not found, and a short one comes back whole but with most of its works left out.
    """

    listings: frozenset[str] = frozenset()
    lookups: frozenset[str] = frozenset()
    searches: bool = False
    gone: frozenset[str] = frozenset()
    short: frozenset[str] = frozenset()


def serve(patch: pytest.MonkeyPatch, c: Corpus, outage: Outage = Outage()) -> None:
    names = {m.orcids[0]: m.name for m in c.members}
    titled: dict[str, list[Record]] = defaultdict(list)
    for doi in sorted(c.crossref):
        titled[title_key(c.crossref[doi].title)].append(c.crossref[doi])

    def listed(source: str, table: Mapping[str, tuple[Claim, ...]]) -> tuple[Claim, ...]:
        return table[source][: 2 if source in outage.short else None]

    def orcid_record(http: Http, o: str) -> Result[OrcidRecord]:
        if o in outage.listings:
            return Result(Fetch.FAILED, None, "http_error")
        if o in outage.gone:
            return Result(Fetch.NOT_FOUND, None, "not_found")
        given, family = names[o].split()
        return Result(Fetch.OK, OrcidRecord(given, family, None, (), (), listed(o, c.orcid)))

    def dblp_person(http: Http, pid: str) -> Result[DblpPerson]:
        if pid in outage.listings:
            return Result(Fetch.FAILED, None, "challenge")
        if pid in outage.gone:
            return Result(Fetch.NOT_FOUND, None, "not_found")
        return Result(Fetch.OK, DblpPerson((), (), listed(pid, c.dblp)))

    def search(http: Http, title: str, family: str, year: int | None) -> Result[tuple[Record, ...]]:
        if outage.searches:
            return Result(Fetch.FAILED, None, "http_error")
        return Result(Fetch.OK, tuple(titled.get(title_key(title), ())))

    def batch(table: Mapping[str, Record]):
        def fn(http: Http, ids: Sequence[str]) -> Batch:
            failed = frozenset(ids) & outage.lookups
            found = {i: table[i] for i in ids if i in table and i not in failed}
            return Batch(found, frozenset(ids) - found.keys() - failed, failed)

        return fn

    patch.setattr(orcid, "record", orcid_record)
    patch.setattr(dblp, "person", dblp_person)
    patch.setattr(openalex, "authors_by_orcid", lambda http, orcids: Result(Fetch.OK, {}))
    patch.setattr(openalex, "works_by_doi", batch({}))
    patch.setattr(openalex, "works_holding", batch({}))
    patch.setattr(crossref, "by_doi", batch(c.crossref))
    patch.setattr(crossref, "search", search)
    patch.setattr(datacite, "by_doi", batch({}))
    patch.setattr(doiorg, "agency", lambda http, ids: Result(Fetch.OK, dict.fromkeys(ids)))
    patch.setattr(arxiv, "by_id", batch(c.arxiv))


def build(c: Corpus, previous: state.State | None = None, curated: Curated | None = None) -> RunResult:
    http = Http(io.StringIO(), {}, members=len(c.members))
    return run(SETTINGS, c.members, c.members[:3], curated or Curated(), http, previous or {}, frozenset())


def digest(result: RunResult) -> str:
    """One hash over every file, state row and stable report field."""
    report = {k: v for k, v in result.report.items() if k != "timing"}
    h = hashlib.sha256(json.dumps(report, sort_keys=True).encode())
    for path in sorted(result.files):
        h.update(f"{path}\n{result.files[path]}".encode())
    for key in sorted(result.state):
        h.update(state.encode(result.state[key]).encode())
    return h.hexdigest()


if __name__ == "__main__":
    with pytest.MonkeyPatch.context() as patch:
        generated = corpus(12)
        serve(patch, generated)
        print(digest(build(generated)))
