"""Chains of monthly runs while the corpus changes and sources fail, beside the same chain where nothing failed."""

import dataclasses
import random

import pytest

from citeforge import publish
from citeforge.curated import Curated
from citeforge.model import Author, Claim, Kind, Member, Record, Rel, Source, Status
from citeforge.run import RunResult
from citeforge.state import State
from citeforge.text import title_key
from tests.synthetic import Corpus, Outage, build, corpus, digest, serve, word

MONTHS = 5


@dataclasses.dataclass
class World:
    """A corpus that changes from month to month, and the decisions a person has taken so far."""

    rng: random.Random
    c: Corpus
    everyone: tuple[Member, ...]
    curated: Curated = dataclasses.field(default_factory=Curated)
    count: int = 0

    def paper(self) -> Record:
        return self.c.crossref[self.rng.choice(sorted(self.c.crossref))]

    def put(self, r: Record, **changes) -> None:
        table = self.c.arxiv if r.source is Source.ARXIV else self.c.crossref
        table[min(r.ids)] = dataclasses.replace(r, **changes)

    def claim(self, r: Record) -> None:
        for m in self.everyone:
            if any(a.orcid == m.orcids[0] for a in r.authors):
                self.c.orcid[m.orcids[0]] += (Claim(Source.ORCID, r.ids, r.title, r.year),)

    def new_doi(self, r: Record) -> Record:
        self.count += 1
        return dataclasses.replace(r, source=Source.CROSSREF, ids=frozenset({f"doi:10.5555/{self.count}"}))

    # what can happen to the corpus in a month

    def appears(self) -> None:
        r = self.new_doi(dataclasses.replace(self.paper(), title=" ".join(word(self.rng) for _ in range(8))))
        self.put(r)
        self.claim(r)

    def gains_doi(self) -> None:
        taken = {r.title for r in self.c.crossref.values()}
        without = [c.record for p in sorted(self.c.dblp) for c in self.c.dblp[p] if c.record and c.title not in taken]
        if without:
            r = self.new_doi(self.rng.choice(without))
            self.put(r)
            self.claim(r)

    def changes_first_author(self) -> None:
        r = self.paper()
        self.put(r, authors=(*r.authors[1:], r.authors[0]))

    def is_retracted(self) -> None:
        self.put(self.paper(), status=Status.RETRACTED)

    def splits(self) -> None:
        copy = self.c.arxiv[self.rng.choice(sorted(self.c.arxiv))]
        self.put(copy, title=" ".join(word(self.rng) for _ in range(8)))

    def merges(self) -> None:
        a, b = self.paper(), self.paper()
        if a is not b:
            self.put(b, title=a.title, authors=a.authors, relations=frozenset({(Rel.IDENTICAL, min(a.ids))}))
            self.put(a, relations=frozenset({(Rel.IDENTICAL, min(b.ids))}))

    def is_joined_to_its_copy(self) -> None:
        copy = self.c.arxiv[self.rng.choice(sorted(self.c.arxiv))]
        r = self.new_doi(copy)
        self.put(r, kind=Kind.ARTICLE, howpublished=None, container=("Journal of Ice",),
                 relations=frozenset({(Rel.HAS_PREPRINT, min(copy.ids))}))  # fmt: skip
        self.claim(self.c.crossref[min(r.ids)])

    def is_unlisted(self) -> None:
        """No source lists a work or any version of it any more; one version left alone goes by what a run remembers."""
        records = self.c.crossref | self.c.arxiv
        gone = title_key(self.paper().title)
        for table in (self.c.orcid, self.c.dblp):
            for source, claims in table.items():
                titles = [title_key(records.get(min(c.ids), c).title) for c in claims]
                kept = tuple(c for c, title in zip(claims, titles, strict=True) if title != gone)
                table[source] = kept or claims  # an empty list beside a full one reads as a failure

    def roster_changes(self) -> None:
        away = self.rng.choice([None, *self.everyone])
        self.c.members = tuple(m for m in self.everyone if m is not away)

    def a_person_decides(self) -> None:
        r = self.paper()
        who = self.rng.choice(["*", *(m.dirname for m in self.everyone)])
        self.curated = dataclasses.replace(self.curated, reject={**self.curated.reject, (who, min(r.ids)): "namesake"})

    def month(self) -> None:
        c = self.c
        self.c = Corpus(c.members, dict(c.crossref), dict(c.arxiv), dict(c.orcid), dict(c.dblp))
        changes = (
            self.appears, self.gains_doi, self.changes_first_author, self.is_retracted, self.splits, self.merges,
            self.is_joined_to_its_copy, self.is_unlisted, self.roster_changes, self.a_person_decides,
        )  # fmt: skip
        for change in self.rng.sample(changes, 2):
            change()


def _world(seed: int) -> World:
    rng = random.Random(seed)
    c = corpus(4, works_each=12, seed=seed)
    # some papers have a second member on them, so one file belongs to two folders
    for doi in sorted(c.crossref):
        if rng.random() < 0.4:
            r = c.crossref[doi]
            m = rng.choice([m for m in c.members if m.orcids[0] != r.authors[0].orcid])
            given, family = m.name.split()
            c.crossref[doi] = dataclasses.replace(r, authors=(*r.authors, Author(given, family, orcid=m.orcids[0])))
            c.orcid[m.orcids[0]] += (Claim(Source.ORCID, r.ids, r.title, r.year),)
    return World(rng, c, c.members)


def _outage(rng: random.Random, c: Corpus) -> Outage:
    def some(ids, share: float) -> frozenset[str]:
        return frozenset(i for i in sorted(ids) if rng.random() < share)

    listings = c.orcid.keys() | c.dblp.keys()
    return Outage(
        listings=some(listings, rng.choice((0, 0.2, 0.5))),
        lookups=some(c.crossref.keys() | c.arxiv.keys(), rng.choice((0, 0, 0.05, 0.5, 1))),
        searches=rng.random() < 0.4,
        gone=some(listings, rng.choice((0, 0, 0.2))),
        short=some(listings, rng.choice((0, 0, 0.3))),
    )


def _entries(result: RunResult) -> dict[tuple[str, str], str]:
    """Each folder's entries by all but their citation key, since a name once given outlives a new title."""
    bibs = {p: t for p, t in result.files.items() if p.suffix == ".bib"}
    return {(p.parent.as_posix(), t.partition("\n")[2]): p.name for p, t in bibs.items()}


def _emitted(state: State, member: str) -> dict[str, frozenset[str]]:
    return {k: row.work.aliases for k, row in state.items() if publish.emitted(row, member)}


def _check(before: State, result: RunResult) -> None:
    """Every file gone has a reason and a held member loses none; run() itself refuses a folder with a DOI twice."""
    for name, member in result.report["members"].items():
        held = member["status"] not in ("complete", "no_works_in_window")
        after = _emitted(result.state, name)
        kept = {a for aliases in after.values() for a in aliases}
        gone = dict(member["removed"])
        for k, aliases in _emitted(before, name).items():
            if held and not aliases & kept:
                assert gone[k].startswith("curated"), (name, k, member)
        assert gone.keys() == _emitted(before, name).keys() - after.keys(), (name, member)


def _lost(result: RunResult, twin: RunResult) -> list[tuple[str, str]]:
    """The works in a folder of the run that never failed that no file in the same folder stands for."""
    lost = []
    for name in twin.report["members"]:
        kept = {a for aliases in _emitted(result.state, name).values() for a in aliases}
        lost += [(name, k) for k, aliases in _emitted(twin.state, name).items() if not aliases & kept]
    return lost


def chain(seed: int, monkeypatch: pytest.MonkeyPatch, same_files: bool = True) -> None:
    w = _world(seed)
    trouble = random.Random(seed)
    serve(monkeypatch, w.c)
    result = twin = build(w.c)
    for _ in range(MONTHS):
        w.month()
        serve(monkeypatch, w.c)
        before, twin = twin.state, build(w.c, twin.state, w.curated)
        _check(before, twin)
        serve(monkeypatch, w.c, _outage(trouble, w.c))
        with monkeypatch.context() as patch:
            if trouble.random() < 0.1:
                patch.setattr("citeforge.run.PER_YEAR_CAP", 1)
            before, result = result.state, build(w.c, result.state, w.curated)
        _check(before, result)
    serve(monkeypatch, w.c)
    for _ in range(3):  # a work its member no longer has moves to its new key, then waits out two runs
        twin, result = build(w.c, twin.state, w.curated), build(w.c, result.state, w.curated)
    assert _lost(result, twin) == []
    if same_files:
        assert _entries(result).keys() == _entries(twin).keys()
    again = build(w.c, result.state, w.curated)
    once_more = build(w.c, again.state, w.curated)
    assert not again.stale and again.files == result.files and digest(once_more) == digest(again)


# in chain 100 a paper merges into one that a failed lookup keeps at its earlier version
@pytest.mark.parametrize("seed", [*range(7), 100])
def test_a_chain_of_failing_runs_ends_where_one_that_never_failed_does(
    monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    chain(seed, monkeypatch)


# A paper with two DOIs, or a preprint two papers named in turn, keeps the version the last run to see the link chose.
# When that link was up only during an outage, the two chains choose different versions of one paper and lose none.
@pytest.mark.parametrize("seed", [255, 271, 475, 610, 731])
def test_a_link_seen_only_during_an_outage_costs_no_paper(monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    chain(seed, monkeypatch, same_files=False)
