import io
import random
import threading
import time
from collections import Counter

import httpx
import pytest

from citeforge import enrich
from citeforge.curated import Curated
from citeforge.http import Http
from citeforge.model import Record
from citeforge.run import RunResult, run
from citeforge.sources import arxiv, crossref, datacite, orcid
from citeforge.state import State
from tests.conftest import FakeClock, json_response
from tests.synthetic import SETTINGS, Corpus, corpus, digest, serve

LOOKUPS = ((crossref, "by_doi", crossref.by_doi), (datacite, "by_doi", datacite.by_doi), (arxiv, "by_id", arxiv.by_id))
UNCLAIMED = "doi:10.1234/0.0"


def _work(r: Record) -> dict:
    people = [{"given": a.given, "family": a.family, **({"ORCID": a.orcid} if a.orcid else {})} for a in r.authors]
    return {"DOI": min(r.ids)[4:], "type": r.source_type, "title": [r.title], "author": people,
            "container-title": list(r.container), "issued": {"date-parts": [[r.year]]}}  # fmt: skip


def _entry(r: Record) -> str:
    people = "".join(f"<author><name>{a.given} {a.family}</name></author>" for a in r.authors)
    link = f"<id>http://arxiv.org/abs/{min(r.ids)[6:]}v1</id><published>{r.year}-01-01T00:00:00Z</published>"
    return f"<entry>{link}<title>{r.title}</title>{people}</entry>"


class Registries:
    """Answer each lookup over HTTP after a random wait, so the hosts' replies interleave differently every run."""

    def __init__(self, c: Corpus, down: str, seed: int) -> None:
        self.c, self.down, self.rng = c, down, random.Random(seed)
        self.asked: Counter[str] = Counter()
        self.started = threading.Event()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.started.set()
        time.sleep(self.rng.random() / 500)
        query = request.url.params
        if request.url.host == self.down:
            return httpx.Response(503)
        if request.url.host == "api.datacite.org":
            return json_response({"data": []})
        if request.url.host == "export.arxiv.org":
            ids = [f"arxiv:{i}" for i in query["id_list"].split(",")]
            entries = [_entry(self.c.arxiv[i]) for i in ids if i in self.c.arxiv]
            total = f'<t:totalResults xmlns:t="http://a9.com/-/spec/opensearch/1.1/">{len(entries)}</t:totalResults>'
            feed = f'<feed xmlns="http://www.w3.org/2005/Atom">{total}{"".join(entries)}</feed>'
            return httpx.Response(200, headers={"content-type": "application/atom+xml"}, content=feed.encode())
        ids = query["filter"].split(",")
        self.asked.update(ids)
        items = [_work(self.c.crossref[i]) for i in ids if i in self.c.crossref]
        self.rng.shuffle(items)
        message = {"total-results": len(items), "items": items}
        return json_response({"status": "ok", "message-type": "work-list", "message": message})


def _build(c: Corpus, previous: State, registries: Registries) -> RunResult:
    clock = FakeClock()
    http = Http(io.StringIO(), {}, transport=httpx.MockTransport(registries), clock=clock, sleep=clock.sleep)
    return run(SETTINGS, c.members, c.members[:3], Curated(), http, previous, frozenset())


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> tuple[Corpus, State]:
    """A corpus and its last state, after which one member's ORCID record stops listing a paper."""
    c = corpus(8)
    serve(monkeypatch, c)
    for module, name, real in LOOKUPS:
        monkeypatch.setattr(module, name, real)
    monkeypatch.setattr(crossref, "FILTER_CHARS", 200)
    previous = _build(c, {}, Registries(c, "", 0)).state
    assert UNCLAIMED in previous
    c.orcid |= {o: tuple(x for x in claims if UNCLAIMED not in x.ids) for o, claims in c.orcid.items()}
    return c, previous


@pytest.mark.parametrize("down", ["", "api.crossref.org", "api.datacite.org", "export.arxiv.org"])
def test_asking_ahead_changes_nothing_but_the_order_of_requests(
    world: tuple[Corpus, State], monkeypatch: pytest.MonkeyPatch, down: str
) -> None:
    c, previous = world

    def outcome(seed: int) -> str:
        result = _build(c, previous, Registries(c, down, seed))
        del result.report["sources"]  # request counts, which the one unclaimed DOI may change
        return digest(result)

    early = {outcome(seed) for seed in range(4)}
    monkeypatch.setattr(enrich, "ahead", lambda ids, http: enrich.Ahead())
    assert early == {outcome(0)}


def test_crossref_is_asked_while_the_listings_are_read_and_once_for_each_doi(
    world: tuple[Corpus, State], monkeypatch: pytest.MonkeyPatch
) -> None:
    c, previous = world
    registries = Registries(c, "", 0)
    listed = orcid.record
    waited: list[bool] = []
    monkeypatch.setattr(
        orcid, "record", lambda http, i: (waited.append(registries.started.wait(5)), listed(http, i))[1]
    )
    result = _build(c, previous, registries)
    assert waited and all(waited)
    assert registries.asked[UNCLAIMED] == 1 and set(registries.asked.values()) == {1}
    assert UNCLAIMED not in result.report["run"]["registry_failed"]


def test_an_old_arxiv_id_is_not_asked_for_ahead_of_its_other_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    monkeypatch.setattr(arxiv, "by_id", lambda http, ids: (asked.extend(ids), enrich.NOTHING)[1])
    enrich.ahead(["arxiv:math/0309136", "arxiv:math.DG/0309136", "arxiv:2101.00001"], None)  # type: ignore[arg-type]
    assert asked == ["arxiv:2101.00001"]
