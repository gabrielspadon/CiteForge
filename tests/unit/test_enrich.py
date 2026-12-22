import pytest

from citeforge import enrich
from citeforge.http import REDIRECT_BLOCKED, Batch, Result
from citeforge.model import Fetch, Record, Rel, Source
from citeforge.sources import arxiv, crossref, datacite, doiorg, openalex
from tests.factories import record

DOI = "doi:10.1400/245393"
HTTP = None


def none_of(http, ids) -> Batch:
    return Batch({}, frozenset(ids), frozenset())


@pytest.fixture(autouse=True)
def _nothing_found(monkeypatch: pytest.MonkeyPatch) -> None:
    for source, name in ((crossref, "by_doi"), (datacite, "by_doi"), (arxiv, "by_id"), (openalex, "works_by_doi")):
        monkeypatch.setattr(source, name, none_of)


@pytest.mark.parametrize(
    ("agencies", "csl", "outcome"),
    [
        (Result(Fetch.FAILED, None, "http_error"), None, "failed"),
        (Result(Fetch.FAILED, {}, "http_error"), None, "failed"),
        (Result(Fetch.OK, {DOI: None}), None, "dead"),
        (Result(Fetch.OK, {DOI: "DataCite"}), None, "unlisted"),
        (Result(Fetch.OK, {DOI: "mEDRA"}), Result(Fetch.NOT_FOUND, None, "not_found"), "dead"),
        (Result(Fetch.OK, {DOI: "mEDRA"}), Result(Fetch.FAILED, None, "http_error"), "failed"),
        (Result(Fetch.OK, {DOI: "KISTI"}), Result(Fetch.FAILED, None, REDIRECT_BLOCKED), None),
        (Result(Fetch.OK, {DOI: "Crossref"}), Result(Fetch.FAILED, None, REDIRECT_BLOCKED), "failed"),
        (Result(Fetch.OK, {DOI: "mEDRA"}), Result(Fetch.OK, record(DOI, source=Source.CSL)), "found"),
    ],
)
def test_a_doi_no_registry_api_lists(monkeypatch: pytest.MonkeyPatch, agencies, csl, outcome: str | None) -> None:
    monkeypatch.setattr(doiorg, "agency", lambda http, ids: agencies)
    monkeypatch.setattr(doiorg, "csl", lambda http, i: csl)
    reg = enrich.fetch([DOI], HTTP, {}, enrich.Ahead())  # type: ignore[arg-type]
    for name in ("found", "dead", "failed", "unlisted"):
        assert (DOI in getattr(reg, name)) is (name == outcome), name


def test_a_failed_crossref_lookup_stays_failed_unless_datacite_has_the_doi(monkeypatch: pytest.MonkeyPatch) -> None:
    other = "doi:10.5281/zenodo.1"
    monkeypatch.setattr(crossref, "by_doi", lambda http, ids: Batch({}, frozenset(), frozenset(ids)))
    held = record(other, source=Source.DATACITE)
    monkeypatch.setattr(
        datacite, "by_doi", lambda http, ids: Batch({other: held}, frozenset(ids) - {other}, frozenset())
    )
    reg = enrich.fetch([DOI, other], HTTP, {}, enrich.Ahead())  # type: ignore[arg-type]
    assert reg.failed == {DOI} and reg.found == {other: held} and not reg.dead


def test_versions_named_by_either_side_are_fetched_and_openalex_fills_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    listed, copy, later, dead = "doi:10.1/a", "arxiv:2101.00001", "doi:10.1/b", "doi:10.1/dead"
    table: dict[str, Record] = {
        listed: record(listed, relations=frozenset({(Rel.HAS_PREPRINT, copy)})),
        later: record(later),
    }
    preprint = record(copy, source=Source.ARXIV, relations=frozenset({(Rel.PUBLISHED_AS, later)}))
    asked: list[list[str]] = []

    def by_doi(http, ids) -> Batch:
        return Batch({i: table[i] for i in ids if i in table}, frozenset(ids) - table.keys(), frozenset())

    monkeypatch.setattr(crossref, "by_doi", by_doi)
    monkeypatch.setattr(doiorg, "agency", lambda http, ids: Result(Fetch.OK, dict.fromkeys(ids)))
    monkeypatch.setattr(arxiv, "by_id", lambda http, ids: Batch({copy: preprint}, frozenset(), frozenset()))
    monkeypatch.setattr(
        openalex,
        "works_by_doi",
        lambda http, ids: (asked.append(sorted(ids)), Batch({}, frozenset(), frozenset({later})))[1],
    )
    have = {listed: record(listed, "openalex:W1", source=Source.OPENALEX)}
    reg = enrich.fetch([listed, dead], HTTP, have, enrich.Ahead())  # type: ignore[arg-type]
    assert set(reg.found) == {listed, copy, later}
    assert reg.dead == {dead} and reg.failed == {later} and reg.openalex == have
    assert asked == [[later]]
