import dataclasses
import io
from datetime import date

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from citeforge import cluster as cl
from citeforge import http as http_module
from citeforge.curated import Curated
from citeforge.http import Http, Result
from citeforge.ids import is_copy_id, split_id
from citeforge.model import Author, Claim, Fetch, Kind, Names, Record, Registries, Rel, Source, Status, Work
from citeforge.state import StateRow
from citeforge.text import name_key, ratio, shingles
from citeforge.works import build
from tests.conftest import json_response, make_http
from tests.factories import author, member, record
from tests.unit.test_authorship import identity

ME = "Spadon (bfdGsGUAAAAJ)"
IDLE = Http(io.StringIO(), {})  # crossref.search is replaced in these tests, so no request goes out
TITLE = "Graph neural networks for vessel trajectory forecasting"


def claim(*ids: str, source: Source = Source.ORCID, title: str = TITLE, rec: Record | None = None) -> Claim:
    return Claim(source, frozenset(ids), title, 2023, record=rec)


def reg(*records: Record, **kw) -> Registries:
    return Registries(found={min(r.ids): r for r in records}, **kw)


def test_verify_detaches_dead_and_mismatched_dois_and_holds_reviews() -> None:
    good = record("doi:10.1234/good")
    wrong = record("doi:10.1234/wrong", title="Protein folding with diffusion", authors=(author("Ana Lima"),))
    middle = record("doi:10.1234/mid", title="Graph networks for ship trajectory forecasts at sea")
    claims = [
        (ME, claim("doi:10.1234/good")),
        (ME, claim("doi:10.1234/wrong", "arxiv:2101.00001")),
        (ME, claim("doi:10.1234/dead")),
        (ME, claim("doi:10.1234/mid")),
    ]
    kept, held, events, _ = cl.verify(
        claims, reg(good, wrong, middle, dead=frozenset({"doi:10.1234/dead"})), {ME: identity()}
    )
    assert [c.ids for _, c in kept] == [{"doi:10.1234/good"}, {"arxiv:2101.00001"}]
    assert [c.ids for _, c in held] == [{"doi:10.1234/mid"}]
    assert [e.kind for e in events] == ["doi_detached", "doi_dead", "doi_review"]


def test_a_doi_detached_from_an_openalex_claim_stays_apart_from_it() -> None:
    oa = record("openalex:W1", "doi:10.1/wrong", source=Source.OPENALEX)
    other = record("doi:10.1/wrong", title="Soil bacteria in tropical farms", authors=(author("Ana Lima"),))
    registries = reg(other, openalex={"doi:10.1/wrong": oa})
    kept, _, events, registries = cl.verify(
        [(ME, claim(*oa.ids, source=Source.OPENALEX, rec=oa))], registries, {ME: identity()}
    )
    assert [e.kind for e in events] == ["doi_detached"]
    groups, _ = cl.cluster(kept, registries, Curated())
    assert sorted(sorted(g.ids) for g in groups) == [["doi:10.1/wrong"], ["openalex:W1"]]
    assert [g.claims for g in groups if g.key == "doi:10.1/wrong"] == [()]


def test_strong_edges_and_preprint_relation() -> None:
    pub = record("doi:10.1016/j.x.2024.1", relations=frozenset({(Rel.HAS_PREPRINT, "arxiv:2310.18948")}))
    ax = record("arxiv:2310.18948", source=Source.ARXIV, kind=Kind.PREPRINT)
    groups, _ = cl.cluster([(ME, claim("arxiv:2310.18948"))], reg(pub, ax), Curated())
    (g,) = groups
    assert g.ids == {"doi:10.1016/j.x.2024.1", "arxiv:2310.18948"}
    assert g.key == "doi:10.1016/j.x.2024.1"
    assert len(g.claims) == 1


def test_guard_never_joins_two_published_dois() -> None:
    a = record("doi:10.1234/a", relations=frozenset({(Rel.VERSION_OF, "doi:10.1234/b")}))
    b = record("doi:10.1234/b")
    groups, events = cl.cluster([], reg(a, b), Curated())
    assert len(groups) == 2
    assert [e.kind for e in events] == ["link_refused"]
    same = record("doi:10.1145/3820171.3806907", relations=frozenset({(Rel.IDENTICAL, "doi:10.1145/3801489.3806907")}))
    groups, events = cl.cluster([], reg(same, record("doi:10.1145/3801489.3806907")), Curated())
    assert [sorted(g.ids) for g in groups] == [["doi:10.1145/3801489.3806907", "doi:10.1145/3820171.3806907"]]
    assert events == []


def test_repository_copy_joins_the_publisher_doi_and_never_leads() -> None:
    pub = record("doi:10.3390/s1", title=TITLE)
    copy = record(
        "doi:10.25560/1",
        title=TITLE,
        source=Source.DATACITE,
        source_type="JournalArticle",
        relations=frozenset({(Rel.VARIANT_OF, "doi:10.3390/s1")}),
    )
    groups, events = cl.cluster([(ME, claim("doi:10.25560/1"))], reg(pub, copy), Curated())
    (g,) = groups
    assert g.ids == {"doi:10.3390/s1", "doi:10.25560/1"} and events == []
    work, _ = build(g, Curated())
    assert work.primary.ids == {"doi:10.3390/s1"} and work.key == "doi:10.3390/s1"


@pytest.mark.parametrize("deposit", ["doi:10.3929/ethz-b-000495308", "doi:10.18452/26278"])
def test_a_university_repository_deposit_joins_its_article_and_never_leads(deposit: str) -> None:
    title = "Give more data, awareness and control to individual citizens"
    authors = (author("Mirco Nanni"), author("Stan Matwin"))
    pub = record(
        "doi:10.1007/s10676-020-09572-w", title=title, authors=authors, year=2021, container=("Ethics Inf Technol",)
    )
    copy = record(deposit, title=title, authors=authors, year=2021, source=Source.DATACITE,
                  source_type="JournalArticle", publisher="ETH Zurich")  # fmt: skip
    claims = [(ME, claim(deposit, title=title)), (ME, claim("doi:10.1007/s10676-020-09572-w", title=title))]
    (g,) = cl.cluster(claims, reg(pub, copy), Curated())[0]
    assert g.ids == {deposit, "doi:10.1007/s10676-020-09572-w"}
    work, _ = build(g, Curated())
    assert work.key == "doi:10.1007/s10676-020-09572-w" and work.primary.source is Source.CROSSREF


def test_a_datacite_paper_inside_a_journal_stays_a_version_of_record() -> None:
    authors = (author("Gabriel Spadon"), author("Stan Matwin"))
    a = record("doi:10.1234/p", authors=authors, year=2023)
    b = record("doi:10.5194/x", authors=authors, year=2023, source=Source.DATACITE, container=("Ocean Science",))
    assert len(cl.cluster([], reg(a, b), Curated())[0]) == 2


def test_crosswalk_needs_matching_registry_titles() -> None:
    pub = record("doi:10.1234/p")
    ax_same = record("arxiv:2101.00001", source=Source.ARXIV, kind=Kind.PREPRINT)
    oa = record("doi:10.1234/p", "arxiv:2101.00001", "openalex:W1", source=Source.OPENALEX)
    groups, _ = cl.cluster([(ME, claim("openalex:W1", source=Source.OPENALEX, rec=oa))], reg(pub, ax_same), Curated())
    assert [sorted(g.ids) for g in groups] == [["arxiv:2101.00001", "doi:10.1234/p", "openalex:W1"]]
    ax_other = dataclasses.replace(ax_same, title="Something entirely different about proteins")
    groups, events = cl.cluster(
        [(ME, claim("openalex:W1", source=Source.OPENALEX, rec=oa))], reg(pub, ax_other), Curated()
    )
    assert len(groups) == 2
    assert any(e.kind == "crosswalk_rejected" for e in events)
    assert next(g for g in groups if "openalex:W1" in g.ids).key == "doi:10.1234/p"


def test_fuzzy_link_and_proposal() -> None:
    authors = (author("Gabriel Spadon"), author("Stan Matwin"))
    pub = record("doi:10.1234/p", authors=authors, year=2024)
    pre = record(
        "arxiv:2201.00001", source=Source.ARXIV, kind=Kind.PREPRINT, authors=authors, year=2022, title=TITLE + "s"
    )
    groups, events = cl.cluster([], reg(pub, pre), Curated())
    (g,) = groups
    assert g.fuzzy and g.ids == {"doi:10.1234/p", "arxiv:2201.00001"}
    assert [e.kind for e in events] == ["fuzzy_link"]
    near = dataclasses.replace(pre, title="Graph neural nets for ship trajectory forecasting")
    groups, events = cl.cluster([], reg(pub, near), Curated())
    assert len(groups) == 2 and [e.kind for e in events] == ["link_proposal"]
    late = dataclasses.replace(pre, year=2019)
    assert len(cl.cluster([], reg(pub, late), Curated())[0]) == 2


@pytest.mark.parametrize(
    ("copy", "published"),
    [
        (
            ("arxiv:2201.00001", Source.ARXIV, Kind.PREPRINT),
            ("dblp:conf/iclr/Spadon24", Source.DBLP, Kind.INPROCEEDINGS),
        ),
        (("doi:10.5281/zenodo.1", Source.DATACITE, Kind.ARTICLE), ("doi:10.1234/p", Source.CROSSREF, Kind.ARTICLE)),
        (
            ("doi:10.2196/preprints.17813", Source.CROSSREF, Kind.PREPRINT),
            ("doi:10.2196/17813", Source.CROSSREF, Kind.ARTICLE),
        ),
    ],
)
def test_fuzzy_link_hides_copies_behind_the_published_version(copy, published) -> None:
    authors = (author("Gabriel Spadon"), author("Stan Matwin"))
    a = record(copy[0], source=copy[1], kind=copy[2], authors=authors, year=2023)
    b = record(published[0], source=published[1], kind=published[2], authors=authors, year=2024)
    (g,) = cl.cluster([], reg(a, b), Curated())[0]
    assert g.fuzzy and g.ids == {copy[0], published[0]}


def test_one_published_version_absorbs_several_copies() -> None:
    authors = (author("Gabriel Spadon"), author("Stan Matwin"))
    arx = record("arxiv:2201.00001", source=Source.ARXIV, kind=Kind.PREPRINT, authors=authors, year=2023)
    ssrn = record("doi:10.2139/ssrn.1", kind=Kind.PREPRINT, authors=authors, year=2023)
    pub = record("doi:10.1234/p", authors=authors, year=2024)
    (g,) = cl.cluster([], reg(arx, ssrn, pub), Curated())[0]
    assert g.ids == {"arxiv:2201.00001", "doi:10.2139/ssrn.1", "doi:10.1234/p"}


def test_copy_tied_between_two_published_partners_joins_the_longer_one_and_is_proposed() -> None:
    authors = (author("Gabriel Spadon"), author("Stan Matwin"))
    arx = record("arxiv:2604.09611", source=Source.ARXIV, kind=Kind.PREPRINT, authors=authors, year=2026)
    full = record("doi:10.1145/3788089", authors=authors, year=2026, pages="1-26")
    short = record("doi:10.1145/3801489.3806907", authors=authors, year=2026, pages="91-93")
    groups, events = cl.cluster([], reg(arx, full, short), Curated())
    assert sorted(sorted(g.ids) for g in groups) == [
        ["arxiv:2604.09611", "doi:10.1145/3788089"],
        ["doi:10.1145/3801489.3806907"],
    ]
    assert [(e.kind, e.detail) for e in events] == [
        ("link_proposal", "doi:10.1145/3788089 doi:10.1145/3801489.3806907"),
        ("fuzzy_link", "doi:10.1145/3788089"),
    ]
    conf = record("doi:10.1234/conf", authors=authors, year=2024, kind=Kind.INPROCEEDINGS)
    journal = record("doi:10.1234/journal", authors=authors, year=2025)
    groups, _ = cl.cluster([], reg(arx, journal, conf), Curated())
    assert {"arxiv:2604.09611", "doi:10.1234/conf"} in [g.ids for g in groups] and len(groups) == 2


def test_copy_links_to_its_clearly_closest_partner_and_never_to_a_notice_or_abstract() -> None:
    authors = (author("Gabriel Spadon"), author("Stan Matwin"))
    title = "Meta-analysis of genome-wide association studies of hoarding symptoms"
    pre = record("doi:10.1101/2022.06.19.1", kind=Kind.PREPRINT, authors=authors, year=2022, title=title)
    pub = record("doi:10.1038/s41398-022-1", authors=authors, year=2022, title=title)
    notice = record("doi:10.1038/s41398-022-2", authors=authors, year=2022, title="Correction: " + title)
    abstract = record(
        "doi:10.1016/j.euro.2023.1", authors=authors, year=2023, title="T25. " + title.upper(), pages="S1"
    )
    other = record(
        "doi:10.1109/tem.2021.1", authors=authors, year=2021, title=title.replace("symptoms", "symptom data")
    )
    groups, events = cl.cluster([], reg(pre, pub, notice, abstract, other), Curated())
    assert {"doi:10.1101/2022.06.19.1", "doi:10.1038/s41398-022-1"} in [g.ids for g in groups]
    assert ("fuzzy_link", "doi:10.1101/2022.06.19.1", "doi:10.1038/s41398-022-1") in [
        (e.kind, e.id, e.detail) for e in events
    ]


def test_a_cold_spring_harbor_journal_article_is_a_version_of_record() -> None:
    authors = (author("Robert G. Beiko"), author("Ana Lima"), author("Jo Park"))
    title = "Fast phylogenetic placement of metagenomic reads"
    gr = record("doi:10.1101/gr.278000.123", title=title, authors=authors, year=2024, container=("Genome Research",))
    conf = record("doi:10.1007/978-3-031-00001-1_5", title=title, authors=authors, year=2024, kind=Kind.INPROCEEDINGS)
    arx = record("arxiv:2301.01234", source=Source.ARXIV, kind=Kind.PREPRINT, title=title, authors=authors, year=2023)
    groups, _ = cl.cluster([], reg(gr, conf), Curated())
    assert sorted(g.ids for g in groups) == [{"doi:10.1007/978-3-031-00001-1_5"}, {"doi:10.1101/gr.278000.123"}]
    groups, _ = cl.cluster([], reg(gr, arx), Curated())
    assert [g.ids for g in groups] == [{"arxiv:2301.01234", "doi:10.1101/gr.278000.123"}]


def test_copy_with_partners_closer_than_the_margin_joins_one_and_is_proposed() -> None:
    authors = (author("Gabriel Spadon"), author("Stan Matwin"))
    arx = record("arxiv:2201.00001", source=Source.ARXIV, kind=Kind.PREPRINT, authors=authors, year=2023)
    a = record("doi:10.1234/a", authors=authors, year=2024, title=TITLE + "s")
    b = record("doi:10.1234/b", authors=authors, year=2024, title=TITLE + "es")
    groups, events = cl.cluster([], reg(arx, a, b), Curated())
    assert {"arxiv:2201.00001", "doi:10.1234/a"} in [g.ids for g in groups] and len(groups) == 2
    assert [(e.kind, e.detail) for e in events] == [
        ("link_proposal", "doi:10.1234/a doi:10.1234/b"),
        ("fuzzy_link", "doi:10.1234/a"),
    ]


@pytest.mark.parametrize(
    ("pre_title", "pub_title"),
    [
        (
            "Reinforcement learning for port traffic control: Part II",
            "Reinforcement learning for port traffic control: Part I",
        ),
        ("Succinct data structures for range maximum queries", "Succinct data structures for range minimum queries"),
        ("Benchmarking vessel trajectory models 2", "Benchmarking vessel trajectory models 3"),
    ],
)
def test_fuzzy_link_never_joins_sibling_titles(pre_title: str, pub_title: str) -> None:
    authors = (author("Gabriel Spadon"), author("Stan Matwin"))
    pre = record("arxiv:2401.00001", source=Source.ARXIV, kind=Kind.PREPRINT, authors=authors, title=pre_title)
    pub = record("doi:10.1/pub", authors=authors, title=pub_title)
    groups, events = cl.cluster([], reg(pre, pub), Curated())
    assert len(groups) == 2 and [e.kind for e in events] == ["link_proposal"]


def test_fuzzy_link_keeps_spelling_variants_together() -> None:
    assert not cl._distinct_titles("Modeling ship traffic", "Modelling ship traffic")
    assert not cl._distinct_titles("Graph networks for vessel forecasting", "Graph networks for vessel forecasts")
    assert cl._distinct_titles("Mixing layers: Part I", "Mixing layers")


def test_registry_version_link_to_a_repository_copy_is_kept() -> None:
    a = author("Ada Lovelace")
    journal = record("doi:10.1000/j.1", title="Deep sea mapping with sonar", authors=(a,), year=2023)
    copy = record(
        "doi:10.5281/zenodo.77",
        source=Source.DATACITE,
        kind=Kind.PREPRINT,
        source_type="Preprint",
        title="Deep sea mapping with sonar: preprint version",
        authors=(a,),
        year=2022,
        relations=frozenset({(Rel.VERSION_OF, "doi:10.1000/j.1")}),
    )
    claims = [(ME, claim(*copy.ids, title=copy.title)), (ME, claim(*journal.ids, title=journal.title))]
    groups, events = cl.cluster(claims, reg(journal, copy), Curated())
    assert [g.ids for g in groups] == [{"doi:10.1000/j.1", "doi:10.5281/zenodo.77"}] and events == []


def test_zenodo_concept_and_version_dois_are_one_work() -> None:
    title = "The T-Stick: Maintaining A 12 Year-Old Digital Musical Instrument"
    by = (author("Alex Nieva"), author("Marcelo Wanderley"))
    concept = record("doi:10.5281/zenodo.1302544", source=Source.DATACITE, source_type="Text", title=title, authors=by)
    version = dataclasses.replace(
        concept,
        ids=frozenset({"doi:10.5281/zenodo.1302545"}),
        source_type="ConferencePaper",
        relations=frozenset({(Rel.VERSION_OF, "doi:10.5281/zenodo.1302544")}),
    )
    claims = [
        (ME, claim("doi:10.5281/zenodo.1302544", "openalex:W2982397947", source=Source.OPENALEX, title=title)),
        (ME, claim("doi:10.5281/zenodo.1302545", "dblp:conf/nime/NievaWMW18", source=Source.DBLP, title=title)),
    ]
    groups, events = cl.cluster(claims, reg(concept, version), Curated())
    assert len(groups) == 1 and events == []


def test_profile_prefers_the_published_registry_record_over_its_preprints() -> None:
    by = (author("Suresh Neethirajan"),)
    title = "Artificial Intelligence and Sensor Technologies in Dairy Livestock Export"
    pub = record("doi:10.3390/s23167045", title=title, authors=by)
    odd = record(
        "doi:10.20944/preprints202304.0409.v1",
        kind=Kind.PREPRINT,
        source_type="posted-content",
        title="The Ethical Frontier: Navigating the Metaverse in Modern Animal Farming",
        authors=by,
        relations=frozenset({(Rel.PREPRINT_OF, "doi:10.3390/s23167045")}),
    )
    real = dataclasses.replace(
        odd, ids=frozenset({"doi:10.20944/preprints202307.0473.v1"}), title=title, relations=frozenset()
    )
    groups, events = cl.cluster([], reg(pub, odd, real), Curated())
    assert [g.ids for g in groups] == [pub.ids | odd.ids | real.ids]
    assert [e.kind for e in events] == ["fuzzy_link"]


def test_dblp_preprint_is_not_a_published_version() -> None:
    authors = (author("Gabriel Spadon"),)
    a = record("arxiv:2201.00001", source=Source.ARXIV, kind=Kind.PREPRINT, authors=authors)
    b = record("dblp:journals/corr/abs-2201-00001x", source=Source.DBLP, kind=Kind.PREPRINT, authors=authors)
    assert len(cl.cluster([], reg(a, b), Curated())[0]) == 2


def test_two_published_dois_never_joined_by_title() -> None:
    a, b = record("doi:10.1234/a", year=2021), record("doi:10.1234/b", year=2025)
    assert len(cl.cluster([], reg(a, b), Curated())[0]) == 2


def test_curated_link_and_records() -> None:
    pub = record("doi:10.1234/p")
    ax = record("arxiv:2310.18948", source=Source.ARXIV, kind=Kind.PREPRINT, title="Unrelated preprint title")
    manual = record("manual:spadon-2021-thesis", source=Source.CURATED, kind=Kind.PHDTHESIS)
    cur = Curated(links=(("arxiv:2310.18948", "doi:10.1234/p"),), records=(manual,))
    groups, _ = cl.cluster([], reg(pub, ax), cur)
    assert sorted(len(g.ids) for g in groups) == [1, 2]


ids = st.sampled_from(
    ["doi:10.1234/a", "doi:10.1234/b", "arxiv:2101.00001", "doi:10.21203/rs.3.rs-1/v1", "openalex:W1", "dblp:conf/x/A"]
)


@settings(max_examples=50)
@given(
    st.lists(
        st.tuples(st.sampled_from(["A (1)", "B (2)"]), st.frozensets(ids, min_size=1, max_size=3)),
        min_size=1,
        max_size=8,
    ),
    st.randoms(),
)
def test_cluster_invariant_under_shuffle_and_duplication(raw, rnd) -> None:
    base = record("doi:10.1234/a")
    registries = reg(base, record("doi:10.1234/b"), record("arxiv:2101.00001", source=Source.ARXIV))
    pairs = [(m, claim(*s, source=Source.OPENALEX)) for m, s in raw]
    first, _ = cl.cluster(pairs, registries, Curated())
    shuffled = pairs + pairs[: len(pairs) // 2]
    rnd.shuffle(shuffled)
    second, _ = cl.cluster(shuffled, registries, Curated())
    assert first == second
    for g in first:
        assert sum(1 for i in g.ids if split_id(i)[0] == "doi" and not is_copy_id(i)) <= 1


TODAY = date(2026, 6, 1)


def _search(groups, previous=None, min_year=2020, registries=None, searched=None, today=TODAY):
    linked = cl.previous_links(previous or {})
    found, events, _ = cl.search_unidentified(
        groups,
        IDLE,
        {ME: identity()},
        min_year,
        linked,
        registries or reg(),
        searched or {},
        today,
    )
    return found, events


def _dblp_group(title: str = TITLE, year: int = 2023):
    dblp_rec = record("dblp:conf/x/S23", source=Source.DBLP, title=title, year=year)
    pairs = [(ME, claim("dblp:conf/x/S23", source=Source.DBLP, title=title, rec=dblp_rec))]
    return pairs, cl.cluster(pairs, reg(), Curated())[0]


def test_search_unidentified(monkeypatch: pytest.MonkeyPatch) -> None:
    hit = record("doi:10.1234/found", year=2023)
    seen = []

    def fake_search(http, title, family, year):
        seen.append((title, family, year))
        return Result(Fetch.OK, (hit,))

    monkeypatch.setattr(cl.crossref, "search", fake_search)
    pairs, groups = _dblp_group()
    found, events = _search(groups)
    assert seen == [(TITLE, "spadon", 2023)]
    assert [e.kind for e in events] == ["search_linked"]
    assert found == [("dblp:conf/x/S23", hit)]
    (g,), _ = cl.cluster(pairs, reg(), Curated(), _search)
    assert g.ids == {"dblp:conf/x/S23", "doi:10.1234/found"} and g.key == "doi:10.1234/found"
    longer = dataclasses.replace(hit, title="Graph neural networks for vessel trajectory forecasting at scale")
    monkeypatch.setattr(cl.crossref, "search", lambda *a: Result(Fetch.OK, (longer,)))
    found, events = _search(groups)
    assert [e.kind for e in events] == ["search_review"] and found == []


def test_search_refuses_two_same_title_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    conf = record("doi:10.1109/dcc.2022.55", year=2023, kind=Kind.INPROCEEDINGS)
    journal = record("doi:10.4230/lipics.sea.2022.16", year=2023)
    preprint = record("doi:10.1101/2022.01.01.1", year=2023, kind=Kind.PREPRINT)
    monkeypatch.setattr(cl.crossref, "search", lambda *a: Result(Fetch.OK, (conf, journal)))
    _, groups = _dblp_group()
    found, events = _search(groups)
    assert found == [] and [e.kind for e in events] == ["search_review"]
    assert "rivals=doi:10.4230/lipics.sea.2022.16" in events[0].detail
    monkeypatch.setattr(cl.crossref, "search", lambda *a: Result(Fetch.OK, (conf, preprint)))
    found, _ = _search(groups)
    assert found == [("dblp:conf/x/S23", conf)]


def test_search_failure_is_reported_per_member(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cl.crossref, "search", lambda *a: Result(Fetch.FAILED, None, "timeout"))
    _, groups = _dblp_group()
    found, events = _search(groups)
    assert found == [] and [(e.kind, e.member, e.detail) for e in events] == [("search_failed", ME, "timeout")]


def test_search_reuses_the_previous_link_without_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cl.crossref, "search", lambda *a: pytest.fail("searched again"))
    hit = record("doi:10.1234/found", year=2023)
    w = Work("doi:10.1234/found", hit, None, frozenset(), Kind.ARTICLE, Status.OK, 2023, None)
    w = dataclasses.replace(w, aliases=frozenset({"doi:10.1234/found", "dblp:conf/x/S23"}))
    previous = {w.key: StateRow(w, Names("Spadon2023-Graph", "Spadon2023:Graph"))}
    _, groups = _dblp_group()
    fresh = dataclasses.replace(hit, volume="17", pages="1-9", status=Status.RETRACTED)
    found, events = _search(groups, previous, registries=reg(fresh))
    assert found == [("dblp:conf/x/S23", fresh)] and [e.kind for e in events] == ["search_linked"]
    failed = Registries(failed=frozenset({"doi:10.1234/found"}))
    found, _ = _search(groups, previous, registries=failed)
    assert found == [("dblp:conf/x/S23", hit)]


def test_search_runs_again_when_the_linked_doi_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(cl.crossref, "search", lambda http, *a: seen.append(a) or Result(Fetch.OK, ()))
    hit = record("doi:10.1234/found", year=2023)
    w = Work("doi:10.1234/found", hit, None, frozenset(), Kind.ARTICLE, Status.OK, 2023, None)
    w = dataclasses.replace(w, aliases=frozenset({"doi:10.1234/found", "dblp:conf/x/S23"}))
    previous = {w.key: StateRow(w, Names("Spadon2023-Graph", "Spadon2023:Graph"))}
    found, _ = _search(_dblp_group()[1], previous, registries=reg(dead=frozenset({"doi:10.1234/found"})))
    assert found == [] and len(seen) == 1


def test_search_sends_a_compound_surname_as_its_words(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(
        cl.crossref, "search", lambda http, title, family, year: seen.append(family) or Result(Fetch.OK, ())
    )
    nur = identity(member=member(name="Nur Zincir-Heywood", dirname=ME), names=(name_key("Nur", "Zincir-Heywood"),))
    cl.search_unidentified(_dblp_group()[1], IDLE, {ME: nur}, 2020, {}, reg(), {}, TODAY)
    assert seen == ["zincir heywood"]


@pytest.mark.parametrize(
    ("listed", "found"),
    [
        (
            "Reinforcement learning for port traffic control: Part II",
            "Reinforcement learning for port traffic control: Part I",
        ),
        ("Succinct data structures for range maximum queries", "Succinct data structures for range minimum queries"),
    ],
)
def test_search_never_links_a_sibling_title(monkeypatch: pytest.MonkeyPatch, listed: str, found: str) -> None:
    hit = record("doi:10.1/sibling", title=found, year=2023)
    monkeypatch.setattr(cl.crossref, "search", lambda *a: Result(Fetch.OK, (hit,)))
    links, events = _search(_dblp_group(title=listed)[1])
    assert links == [] and [e.kind for e in events] == ["search_review"]


def test_search_skips_groups_that_cannot_reach_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(cl.crossref, "search", lambda http, *a: seen.append(a) or Result(Fetch.OK, ()))
    _search(_dblp_group(year=2018)[1], min_year=2020)
    assert seen == []
    _search(_dblp_group(year=2019)[1], min_year=2020)
    assert len(seen) == 1


def test_preprint_links_once_search_joins_its_two_published_listings(monkeypatch: pytest.MonkeyPatch) -> None:
    authors = (author("Samuel Acquaviva"), author("Yewen Pu"), author("Marta Kryven"))
    title = "Communicating natural programs to humans and machines"
    arx = record("arxiv:2106.07824", source=Source.ARXIV, kind=Kind.PREPRINT, title=title, authors=authors, year=2021)
    nips = record(
        "dblp:conf/nips/AcquavivaPKS22", source=Source.DBLP, kind=Kind.INPROCEEDINGS, title=title, authors=authors
    )
    nips = dataclasses.replace(nips, year=2022)
    doi = record("doi:10.52202/068431-0270", kind=Kind.INPROCEEDINGS, title=title, authors=authors, year=2022)
    pairs = [(ME, claim(*r.ids, source=Source.DBLP, title=title, rec=r)) for r in (nips,)]
    monkeypatch.setattr(cl.crossref, "search", lambda *a: Result(Fetch.OK, (doi,)))
    kryven = identity(names=(name_key("Marta", "Kryven"),))

    def search(gs):
        return cl.search_unidentified(gs, IDLE, {ME: kryven}, 2020, {}, reg(), {}, TODAY)[:2]

    without, _ = cl.cluster(pairs, reg(arx, doi), Curated())
    assert len(without) == 2
    (g,), events = cl.cluster(pairs, reg(arx, doi), Curated(), search)
    assert g.ids == {"arxiv:2106.07824", "dblp:conf/nips/AcquavivaPKS22", "doi:10.52202/068431-0270"}
    assert {"search_linked", "fuzzy_link"} <= {e.kind for e in events}


@pytest.mark.parametrize(
    ("pre", "pub", "years"),
    [
        (("samir", "rahman"), ("mohammed samir", "masudur rahman"), (2025, 2026)),
        (("brandt", "maza"), ("brandt", "moreno maza"), (2021, 2021)),
        (("muse", "shah"), ("muse", "b shah"), (2024, 2025)),
        (("muse", "rahman"), ("muse", "rahman"), (2022, 2020)),
    ],
)
def test_byline_fit_accepts_split_surnames_and_postprints(pre, pub, years) -> None:
    assert cl._byline_fit(cl._Profile("t", years[0], pre), cl._Profile("t", years[1], pub)) == "link"


def test_byline_fit_still_refuses_other_bylines_and_distant_years() -> None:
    p = cl._Profile("t", 2021, ("brandt", "maza", "chen"))
    assert cl._byline_fit(p, cl._Profile("t", 2021, ("brandt", "lee", "kim"))) is None
    assert cl._byline_fit(p, cl._Profile("t", 2018, ("brandt", "maza", "chen"))) is None
    assert cl._byline_fit(p, cl._Profile("t", 2025, ("brandt", "maza", "chen"))) is None
    assert cl._byline_fit(cl._Profile("t", 2021, ("brandt",) * 3), cl._Profile("t", 2021, ("brandt", "x", "y"))) is None


def test_search_covers_a_listed_version_that_only_has_an_arxiv_id(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []
    monkeypatch.setattr(cl.crossref, "search", lambda http, *a: seen.append(a) or Result(Fetch.OK, ()))
    listed = record("dblp:conf/nips/S23", "arxiv:2201.00001", source=Source.DBLP, kind=Kind.INPROCEEDINGS)
    corr = record("dblp:journals/corr/S23", "arxiv:2201.00002", source=Source.DBLP, kind=Kind.PREPRINT)
    pairs = [(ME, claim(*r.ids, source=Source.DBLP, rec=r)) for r in (listed, corr)]
    groups, _ = cl.cluster(pairs, reg(), Curated())
    _search(groups)
    assert len(seen) == 1


def _searches(monkeypatch: pytest.MonkeyPatch, *hits: Record, fetch: Fetch = Fetch.OK) -> list[tuple]:
    seen: list[tuple] = []

    def fake(http, title, family, year):
        seen.append((title, family, year))
        return Result(fetch, hits if fetch is Fetch.OK else None, "timeout")

    monkeypatch.setattr(cl.crossref, "search", fake)
    return seen


def _run_search(groups, searched, today=TODAY):
    return cl.search_unidentified(groups, IDLE, {ME: identity()}, 2020, {}, reg(), searched, today)


def test_a_search_that_linked_nothing_is_kept_and_not_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _searches(monkeypatch)
    _, groups = _dblp_group()
    found, events, keep = _run_search(groups, {})
    missed = [cl.Event(cl.EventKind.SEARCH_MISSED, ME, "dblp:conf/x/S23", "")]
    assert found == [] and events == missed and len(seen) == 1
    assert keep == {"dblp:conf/x/S23": cl.Searched((TITLE, "spadon", 2023), None, TODAY)}
    later = date.fromordinal(TODAY.toordinal() + cl.SEARCH_REUSE_DAYS - 1)
    assert _run_search(groups, keep, later) == ([], missed, keep) and len(seen) == 1
    _run_search(groups, keep, date.fromordinal(TODAY.toordinal() + cl.SEARCH_REUSE_DAYS))
    assert len(seen) == 2
    _run_search(_dblp_group(year=2024)[1], keep)
    _run_search(_dblp_group(title=TITLE + " at sea")[1], keep)
    assert len(seen) == 4


def test_a_kept_review_is_reported_again_and_a_failed_search_keeps_it(monkeypatch: pytest.MonkeyPatch) -> None:
    longer = record("doi:10.1234/found", title=TITLE + " at scale", year=2023)
    seen = _searches(monkeypatch, longer)
    _, groups = _dblp_group()
    _, events, keep = _run_search(groups, {})
    assert [e.kind for e in events] == ["search_review"] and keep["dblp:conf/x/S23"].review == events[0].detail
    assert _run_search(groups, keep)[1] == events and len(seen) == 1
    _searches(monkeypatch, fetch=Fetch.FAILED)
    stale = date.fromordinal(TODAY.toordinal() + cl.SEARCH_REUSE_DAYS)
    _, events, kept = _run_search(groups, keep, stale)
    assert [e.kind for e in events] == ["search_failed"] and kept == keep


def test_one_query_is_sent_once_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    hit = record("doi:10.1234/found", year=2023)
    seen = _searches(monkeypatch, hit)
    dblp_rec = record("dblp:conf/x/S23", source=Source.DBLP, year=2023)
    crew = (author("Gabriel Spadon"), author("Ana Lima"), author("Bo Chen"))
    oa_rec = record("openalex:W9", source=Source.OPENALEX, year=2023, authors=crew)
    pairs = [(ME, claim(*r.ids, source=r.source, rec=r)) for r in (dblp_rec, oa_rec)]
    groups, _ = cl.cluster(pairs, reg(), Curated())
    assert len(groups) == 2
    found, _, _ = _run_search(groups, {})
    assert len(seen) == 1 and found == [("dblp:conf/x/S23", hit), ("openalex:W9", hit)]


@pytest.mark.parametrize(
    ("year", "count", "linked"),
    [(2024, 2, True), (2025, 2, False), (2022, 2, True), (2021, 2, False), (2023, 4, True), (2023, 5, False)],
)
def test_search_accepts_a_hit_within_a_year_and_half_the_byline(
    monkeypatch: pytest.MonkeyPatch, year: int, count: int, linked: bool
) -> None:
    by = (author("Gabriel Spadon"), *(author(f"Ana Lima{n}") for n in range(count - 1)))
    hit = record("doi:10.1234/found", year=year, authors=by)
    _searches(monkeypatch, hit)
    two = (author("Gabriel Spadon"), author("Stan Matwin"))
    dblp_rec = record("dblp:conf/x/S23", source=Source.DBLP, year=2023, authors=two)
    groups, _ = cl.cluster([(ME, claim("dblp:conf/x/S23", source=Source.DBLP, rec=dblp_rec))], reg(), Curated())
    found, events = _search(groups)
    assert (found == [("dblp:conf/x/S23", hit)]) is linked
    assert [e.kind for e in events] == ["search_linked" if linked else "search_review"]


def test_search_never_joins_two_dblp_publications(monkeypatch: pytest.MonkeyPatch) -> None:
    title = "Give more data, awareness and control to individual citizens"
    hit = record("doi:10.1007/s10676-020-09572-w", title=title, year=2021)
    _searches(monkeypatch, hit)
    tdp = record("dblp:journals/tdp/Nanni20", source=Source.DBLP, title=title, year=2020)
    ethics = record("dblp:journals/ethicsit/Nanni21", *hit.ids, source=Source.DBLP, title=title, year=2021)
    pairs = [(ME, claim(*r.ids, source=Source.DBLP, title=title, rec=r)) for r in (tdp, ethics)]
    groups, events = cl.cluster(pairs, reg(hit), Curated(), lambda gs: _search(gs))
    assert sorted(sorted(g.ids) for g in groups) == [
        ["dblp:journals/ethicsit/Nanni21", "doi:10.1007/s10676-020-09572-w"],
        ["dblp:journals/tdp/Nanni20"],
    ]
    review = [e.detail for e in events if e.kind == "search_review"]
    assert review == ["doi:10.1007/s10676-020-09572-w ratio=1.00 listed=dblp:journals/ethicsit/Nanni21"]


def test_search_covers_an_orcid_work_without_an_identifier(monkeypatch: pytest.MonkeyPatch) -> None:
    hit = record("doi:10.1007/s00415-022-11293-7", year=2023)
    _searches(monkeypatch, hit)
    pairs = [(ME, claim("orcidwork:0000-0002-1825-0097/101"))]
    kept, _, _, _ = cl.verify(pairs, reg(), {ME: identity()})
    (g,), _ = cl.cluster(kept, reg(hit), Curated(), lambda gs: _search(gs))
    assert g.ids == {"orcidwork:0000-0002-1825-0097/101", "doi:10.1007/s00415-022-11293-7"}
    work, _ = build(g, Curated())
    assert work.key == "doi:10.1007/s00415-022-11293-7" and work.excluded is None
    (bare,), _ = cl.cluster(kept, reg(), Curated())
    assert build(bare, Curated())[0].excluded == "kind:other"


@pytest.mark.parametrize(
    ("pre", "pub", "fit"),
    [
        (("boucher", "gagie", "hong", "li", "zeh"), ("hong", "boucher", "gagie", "li", "zeh"), "link"),
        (("boucher", "gagie", "hong"), ("hong", "boucher", "kim"), "propose"),
    ],
)
def test_byline_fit_links_a_reordered_byline_and_proposes_a_new_lead(pre, pub, fit) -> None:
    assert cl._byline_fit(cl._Profile("t", 2023, pre), cl._Profile("t", 2024, pub)) == fit


def test_reordered_byline_links_and_an_organiser_never_leads() -> None:
    title = "Interpreting the Effects of Quantization on LLMs"
    acl = Author("", "", literal="Association for Computational Linguistics 2025")
    deposit = record(
        "doi:10.5281/zenodo.1302573",
        source=Source.DATACITE,
        kind=Kind.OTHER,
        title=title,
        authors=(acl, author("Hassan Sajjad"), author("Manpreet Singh")),
        year=2025,
    )
    paper = record(
        "doi:10.18653/v1/2025.ijcnlp-long.123",
        kind=Kind.INPROCEEDINGS,
        title=title,
        authors=(author("Manpreet Singh"), author("Hassan Sajjad")),
        year=2025,
    )
    (g,), events = cl.cluster([], reg(deposit, paper), Curated())
    assert g.fuzzy and [e.kind for e in events] == ["fuzzy_link"]
    reordered = dataclasses.replace(paper, authors=(author("Manpreet Singh"), author("Ana Lima")))
    groups, events = cl.cluster([], reg(deposit, reordered), Curated())
    assert len(groups) == 2 and [e.kind for e in events] == ["link_proposal"]


def test_listed_version_holding_a_copy_doi_is_published_and_absorbs_its_arxiv_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    title = "Open Technical Problems in Open-Weight AI Model Risk Management"
    tmlr = record("dblp:journals/tmlr/Casper26", source=Source.DBLP, title=title, year=2026)
    listed = cl.Group("k", frozenset({*tmlr.ids, "doi:10.2139/ssrn.5705186"}), (tmlr,), ())
    assert cl._published_group(listed) and not cl._copy_group(listed)
    corr = record(
        "dblp:journals/corr/abs-2608-07514", "arxiv:2608.07514", source=Source.DBLP, kind=Kind.PREPRINT, title=title
    )
    corr = dataclasses.replace(corr, year=2026)
    arx = record("arxiv:2608.07514", source=Source.ARXIV, kind=Kind.PREPRINT, title=title, year=2026)
    ssrn = record("doi:10.2139/ssrn.5705186", kind=Kind.PREPRINT, title=title, year=2026)
    pairs = [(ME, claim(*r.ids, source=Source.DBLP, title=title, rec=r)) for r in (tmlr, corr)]
    _searches(monkeypatch, ssrn)
    (g,), _ = cl.cluster(pairs, reg(arx), Curated(), lambda gs: _search(gs))
    assert g.ids == {*tmlr.ids, *corr.ids, *ssrn.ids}


def test_copies_of_one_paper_on_two_servers_join_and_then_link_once() -> None:
    title = "Decoding poultry vocalizations with self-supervised audio models"
    arx = record("arxiv:2412.16182", source=Source.ARXIV, kind=Kind.PREPRINT, title=title, year=2024)
    bio = record("doi:10.1101/2024.12.18.629057", kind=Kind.PREPRINT, title=title, year=2024)
    ssrn = record("doi:10.2139/ssrn.4939071", kind=Kind.PREPRINT, title=title, year=2025)
    (g,), events = cl.cluster([], reg(arx, bio, ssrn), Curated())
    assert g.fuzzy and g.ids == {*arx.ids, *bio.ids, *ssrn.ids}
    assert [e.kind for e in events] == ["fuzzy_link"] * 2
    a = record("doi:10.1234/a", title=title, year=2025)
    b = record("doi:10.1234/b", title=title + " in broilers", year=2025)
    groups, _ = cl.cluster([], reg(arx, bio, a, b), Curated())
    assert sorted(sorted(g.ids) for g in groups) == [[*sorted(arx.ids | bio.ids), "doi:10.1234/a"], ["doi:10.1234/b"]]
    other = dataclasses.replace(bio, title="Decoding cattle vocalizations with self-supervised audio models")
    assert len(cl.cluster([], reg(arx, other), Curated())[0]) == 2


def test_repository_deposit_of_a_crossref_article_joins_it_and_never_leads() -> None:
    title = "Meta-analysis of genome-wide association studies of hoarding symptoms"
    by = tuple(author(n) for n in ("Nora Strom", "Dirk Smit", "Manuel Mattheisen", "Danielle Cath", "James Crowley"))
    article = record("doi:10.1038/s41398-022-02248-7", title=title, authors=by, year=2022, publisher="Springer")
    deposit = record(
        "doi:10.18452/26278",
        source=Source.DATACITE,
        source_type="Text",
        title=title,
        authors=(*by[:3], by[4], by[3]),
        year=2022,
        publisher="Humboldt-Universität zu Berlin",
    )
    claims = [(ME, claim(*r.ids, source=Source.OPENALEX, title=title)) for r in (article, deposit)]
    (g,), events = cl.cluster(claims, reg(article, deposit), Curated())
    assert g.ids == {*article.ids, *deposit.ids} and events == []
    assert build(g, Curated())[0].key == "doi:10.1038/s41398-022-02248-7"
    for other in (
        dataclasses.replace(deposit, year=2021),
        dataclasses.replace(deposit, authors=by[:2]),
        dataclasses.replace(deposit, publisher="Springer", container=("Translational Psychiatry",)),
    ):
        assert len(cl.cluster(claims, reg(article, other), Curated())[0]) == 2
    # UNC Libraries deposits under the name of the journal's publisher
    assert len(cl.cluster(claims, reg(article, dataclasses.replace(deposit, publisher="Springer")), Curated())[0]) == 1


def test_springer_living_reference_revisions_and_print_chapter_are_one_work() -> None:
    title = "Genetics of Psychiatric Disorders: Advances in Genetic Epidemiology"
    by = (author("Sara Oraki Kohshour"), author("Manuel Mattheisen"))

    def chapter(doi: str, container: str = "Tasman's Psychiatry") -> Record:
        return record(
            doi,
            kind=Kind.INCOLLECTION,
            source_type="book-chapter",
            title=title,
            authors=by,
            year=2024,
            container=(container,),
        )

    v1, v2 = chapter("doi:10.1007/978-3-030-42825-9_51-1"), chapter("doi:10.1007/978-3-030-42825-9_51-2")
    printed = chapter("doi:10.1007/978-3-030-51366-5_51")
    claims = [(ME, claim(*r.ids, title=title)) for r in (v1, v2, printed)]
    (g,), events = cl.cluster(claims, reg(v1, v2, printed), Curated())
    assert g.ids == {*v1.ids, *v2.ids, *printed.ids} and events == []
    assert build(g, Curated())[0].key == "doi:10.1007/978-3-030-51366-5_51"
    (g,), _ = cl.cluster(claims[:2], reg(v1, v2), Curated())
    assert build(g, Curated())[0].primary.ids == v2.ids
    for other in (chapter("doi:10.1007/978-3-030-51366-5_52"), chapter(min(printed.ids), container="Other")):
        groups, _ = cl.cluster([*claims[:2], (ME, claim(*other.ids))], reg(v1, v2, other), Curated())
        assert sorted(len(g.ids) for g in groups) == [1, 2]


@pytest.mark.parametrize(
    ("a", "b", "distinct"),
    [
        (
            "Meta-analysis of genome-wide association studies of hoarding symptoms in 27,651 individuals",
            "Meta-Analysis of Genome-Wide Association Studies of Hoarding Symptoms in 27 537 Individuals",
            False,
        ),
        ("Ship routing in 1,200 ports", "Ship routing in 2,200 ports", False),
        ("Ship routing with 150 vessels", "Ship routing with 300 vessels", False),
        ("Ship routing benchmark 2023", "Ship routing benchmark 2024", True),
        ("Ship routing, volume 2", "Ship routing, volume 3", True),
        ("Ship routing: Part IV", "Ship routing: Part V", True),
    ],
)
def test_only_part_volume_and_year_numbers_name_sibling_titles(a: str, b: str, distinct: bool) -> None:
    assert cl._distinct_titles(a, b) is distinct


@pytest.mark.parametrize(
    ("other", "score", "joined"),
    [
        ("Graph neural networks for vessel trajectory forecasts at seas", 0.897, False),
        ("Graph neural networks for vessel trajectory forecasting at the port", 0.902, True),
        ("Graph neural networks for vessel trajectory forecasting: Part II", 0.932, False),
    ],
)
def test_crosswalk_joins_titles_from_the_threshold_up_unless_they_are_siblings(
    other: str, score: float, joined: bool
) -> None:
    assert ratio(TITLE, other) == pytest.approx(score, abs=0.001)
    pub = record("doi:10.1234/p")
    ax = record("arxiv:2101.00001", source=Source.ARXIV, kind=Kind.PREPRINT, title=other)
    oa = record("doi:10.1234/p", "arxiv:2101.00001", "openalex:W1", source=Source.OPENALEX)
    groups, events = cl.cluster([(ME, claim(*oa.ids, source=Source.OPENALEX, rec=oa))], reg(pub, ax), Curated())
    assert (len(groups) == 1) is joined
    assert any(e.kind == "crosswalk_rejected" for e in events) is not joined


def test_searches_stop_at_the_member_request_cap_newest_first(monkeypatch: pytest.MonkeyPatch) -> None:
    http = make_http(lambda request: json_response({"status": "ok", "message": {"items": []}}))

    def spend(h, title, family, year):
        h.get(cl.crossref.HOST, "/works")
        return Result(Fetch.OK, ())

    monkeypatch.setattr(cl.crossref, "search", spend)
    monkeypatch.setattr(http_module, "MEMBER_REQUESTS", 2)
    pairs = []
    for year in (2021, 2024, 2023):
        rec = record(f"dblp:conf/x/S{year}", source=Source.DBLP, title=f"{TITLE} {year}", year=year)
        pairs.append((ME, claim(*rec.ids, source=Source.DBLP, title=rec.title, rec=rec)))
    groups = cl.cluster(pairs, reg(), Curated())[0]
    _, events, keep = cl.search_unidentified(groups, http, {ME: identity()}, 2020, {}, reg(), {}, TODAY)
    assert http.used_by(ME) == 2 and sorted(keep) == ["dblp:conf/x/S2023", "dblp:conf/x/S2024"]
    assert [(e.kind, e.id) for e in events if e.kind is cl.EventKind.SEARCH_DEFERRED] == [
        (cl.EventKind.SEARCH_DEFERRED, "dblp:conf/x/S2021")
    ]


class _Everyone(cl._Rivals):
    def of(self, p: cl._Profile, before: int, after: int) -> list[str]:
        return list(self.order)


_TITLES = (TITLE, TITLE.upper(), TITLE.replace("vessel", "ship"), "Soil bacteria in tropical farms", f"{TITLE} part 2")
_versions = st.lists(
    st.tuples(
        st.booleans(),
        st.sampled_from(_TITLES),
        st.none() | st.integers(2018, 2026),
        st.lists(st.sampled_from(("Ana Lima", "Bo Kim", "Cy Van Der Berg", "Di Berg")), max_size=3, unique=True),
    ),
    max_size=7,
)


@given(_versions)
def test_the_index_finds_the_links_that_comparing_every_pair_finds(versions) -> None:
    records = [
        record(f"arxiv:2101.{n:05d}" if copy else f"doi:10.1234/{n}", title=title, year=year,
               source=Source.ARXIV if copy else Source.CROSSREF, kind=Kind.PREPRINT if copy else Kind.ARTICLE)
        for n, (copy, title, year, _) in enumerate(versions)
    ]  # fmt: skip
    records = [
        dataclasses.replace(r, authors=tuple(map(author, names)))
        for r, (_, _, _, names) in zip(records, versions, strict=True)
    ]
    indexed = cl.cluster([], reg(*records), Curated())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cl, "_Rivals", _Everyone)
        assert cl.cluster([], reg(*records), Curated()) == indexed


def test_near_titles_under_another_lead_author_are_proposed_and_not_joined() -> None:
    a = record("arxiv:2101.00001", source=Source.ARXIV, kind=Kind.PREPRINT,
               authors=(author("Ana Lima"), author("Bo Kim")))  # fmt: skip
    b = record("doi:10.31219/osf.io/ab", kind=Kind.PREPRINT, authors=(author("Cy Berg"), author("Bo Kim")))
    groups, events = cl.cluster([], reg(a, b), Curated())
    assert len(groups) == 2
    assert [(e.kind, e.id, e.detail) for e in events] == [
        ("link_proposal", "arxiv:2101.00001", "doi:10.31219/osf.io/ab ratio=1.00")
    ]


@pytest.mark.parametrize(("shared", "groups"), [(4, 1), (3, 2)])
def test_four_shared_authors_of_five_join_versions_under_another_lead(shared: int, groups: int) -> None:
    common = tuple(author(f"{n} Shared{n}") for n in ("Ana", "Bo", "Cy", "Di"))
    rest = tuple(author(f"Ed Other{n}") for n in range(5 - shared))
    a = record("arxiv:2101.00001", source=Source.ARXIV, kind=Kind.PREPRINT, authors=(author("Flo Lead"), *common))
    b = record("doi:10.1234/b", authors=(*rest, *common[:shared]))
    found, _ = cl.cluster([], reg(a, b), Curated())
    assert len(found) == groups


@pytest.mark.parametrize(("offset", "groups"), [(-3, 2), (-2, 1), (3, 1), (4, 2)])
def test_a_paper_joins_its_copy_from_two_years_before_it_to_three_after(offset: int, groups: int) -> None:
    copy = record("arxiv:2101.00001", source=Source.ARXIV, kind=Kind.PREPRINT, year=2022)
    found, _ = cl.cluster([], reg(copy, record("doi:10.1234/b", year=2022 + offset)), Curated())
    assert len(found) == groups


def test_letters_that_trade_places_are_a_typing_slip_and_not_another_paper() -> None:
    title = "Think outside the box: Making up {} hypotheses from unreliable evidence"
    a = record("doi:10.31234/osf.io/rqexa_v1", kind=Kind.PREPRINT, title=title.format("causal"))
    b = record("dblp:conf/cogsci/D25", source=Source.DBLP, kind=Kind.INPROCEEDINGS, title=title.format("casual"))
    groups, events = cl.cluster([(ME, claim(*b.ids, source=Source.DBLP, rec=b))], reg(a), Curated())
    assert len(groups) == 1 and [e.kind for e in events] == ["fuzzy_link"]


@pytest.mark.parametrize(
    ("preprint_lead", "paper_lead", "groups"),
    [
        (Author("Ignacio Tampe", "Palma"), Author("Ignacio", "Tampe"), 1),
        (Author("Ignacio", "Tampe"), Author("Ignacio", "Tampe Palma"), 1),
        (Author("Ignacio", "Tampe"), Author("Rosa Tampe", "Palma"), 1),
        (Author("Ignacio", "Palma"), Author("Rosa", "Tampe"), 2),
    ],
)
def test_a_surname_split_two_ways_still_names_one_lead_author(
    preprint_lead: Author, paper_lead: Author, groups: int
) -> None:
    rest = (author("Marcelo Mendoza"), author("Evangelos Milios"))
    a = record("arxiv:2106.03953", source=Source.ARXIV, kind=Kind.PREPRINT, authors=(preprint_lead, *rest))
    b = record("doi:10.1007/978-3-030-82196-8_60", authors=(paper_lead, *rest))
    found, _ = cl.cluster([], reg(a, b), Curated())
    assert len(found) == groups


def test_an_openalex_record_without_an_identifier_joins_the_dblp_listing_of_its_paper() -> None:
    title = "Local Anomaly Detection In Maritime Traffic Using Visual Analytics"
    paper = record("dblp:conf/edbt/AbreuSPM21", source=Source.DBLP, title=title, year=2021)
    # OpenAlex takes one author's names the wrong way round
    swapped = (author("Spadon Gabriel"), author("Stan Matwin"))
    copy = record("openalex:W3157896710", source=Source.OPENALEX, title=f"{title}.", year=2021, authors=swapped)
    # another year, another byline or a second publication of the same year: nothing says which paper the record is
    late = record("openalex:W1", source=Source.OPENALEX, title=title, year=2023)
    crew = (author("Gabriel Spadon"), author("Ana Lima"), author("Bo Chen"))
    other = record("openalex:W2", source=Source.OPENALEX, title=title, year=2021, authors=crew)
    pairs = [(ME, claim(*r.ids, source=r.source, title=r.title, rec=r)) for r in (paper, copy, late, other)]
    groups, events = cl.cluster(pairs, reg(), Curated())
    assert sorted(sorted(g.ids) for g in groups) == [[*paper.ids, *copy.ids], ["openalex:W1"], ["openalex:W2"]]
    assert [(e.id, e.detail) for e in events] == [("openalex:W3157896710", "dblp:conf/edbt/AbreuSPM21")]
    (work,) = [build(g, Curated())[0] for g in groups if g.key == "dblp:conf/edbt/AbreuSPM21"]
    assert work.primary == paper
    journal = record("doi:10.3390/ijgi10060412", title=title, year=2022)
    pairs.append((ME, claim(*journal.ids, title=title)))
    assert _joined(pairs, reg(journal), "openalex:W3157896710") == paper.ids
    twin = dataclasses.replace(journal, year=2021)
    assert _joined(pairs, reg(twin), "openalex:W3157896710") == frozenset()


def _joined(pairs, registries: Registries, work_id: str) -> frozenset[str]:
    groups, _ = cl.cluster(pairs, registries, Curated())
    return next(g.ids for g in groups if work_id in g.ids) - {work_id}


def test_a_title_only_orcid_work_joins_the_listing_of_its_year_without_a_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cl.crossref, "search", lambda *a: pytest.fail("searched"))
    first = record("doi:10.1145/3209219.3209240", year=2017)
    second = record("doi:10.1007/s41666-018-0026-9", year=2018)
    bare = Claim(Source.ORCID, frozenset({"orcidwork:0000-0002-1825-0097/101"}), TITLE, 2018)
    pairs = [(ME, claim(*first.ids)), (ME, claim(*second.ids)), (ME, bare)]
    groups, _ = cl.cluster(pairs, reg(first, second), Curated(), lambda gs: _search(gs))
    assert sorted(sorted(g.ids) for g in groups) == [
        ["doi:10.1007/s41666-018-0026-9", "orcidwork:0000-0002-1825-0097/101"],
        ["doi:10.1145/3209219.3209240"],
    ]


def test_a_preprint_links_by_the_title_dblp_keeps_from_its_first_version() -> None:
    ax = record("arxiv:2503.08542", source=Source.ARXIV, kind=Kind.PREPRINT, year=2025,
                title="CLEV: LLM-Based Evaluation Through Lightweight Efficient Voting")  # fmt: skip
    first = "DAFE: LLM-Based Evaluation Through Dynamic Arbitration"
    corr = record("dblp:journals/corr/abs-2503-08542", "arxiv:2503.08542", source=Source.DBLP, kind=Kind.PREPRINT,
                  year=2025, title=first)  # fmt: skip
    qeios = record("doi:10.32388/b69sky", kind=Kind.PREPRINT, year=2025, title=first)
    pairs = [(ME, claim(*corr.ids, source=Source.DBLP, title=first, rec=corr)), (ME, claim(*qeios.ids, title=first))]
    (g,), _ = cl.cluster(pairs, reg(ax, qeios), Curated())
    assert g.ids == corr.ids | qeios.ids
    (_, _), events = cl.cluster([], reg(ax, qeios), Curated())
    assert events == []


def test_the_doi_of_a_sibling_paper_typed_on_arxiv_is_dropped() -> None:
    title = "Smart Contracts for SMEs and Large Companies"
    sibling = record("doi:10.1145/3654802", title="Transforming Automatically BPMN Models with Nested Trades (TABS+)")
    own = record("doi:10.1109/vcc63113.2024.10914418", title=title)
    ax = record("arxiv:2505.22619", source=Source.ARXIV, kind=Kind.PREPRINT, title=title,
                relations=frozenset({(Rel.PUBLISHED_AS, "doi:10.1145/3654802")}))  # fmt: skip
    assert _joined([], reg(sibling, own, ax), "arxiv:2505.22619") == own.ids
    # a retitled paper with no other published version keeps the DOI its authors gave
    assert _joined([], reg(sibling, ax), "arxiv:2505.22619") == sibling.ids
    other = dataclasses.replace(own, authors=(author("Ana Lima"),))
    assert _joined([], reg(sibling, other, ax), "arxiv:2505.22619") == sibling.ids


def test_a_doi_its_registry_calls_a_preprint_is_a_copy() -> None:
    first, second = "doi:10.35542/osf.io/xfcek_v1", "doi:10.35542/osf.io/xfcek_v2"
    v1 = record(first, kind=Kind.PREPRINT)
    v2 = record(second, kind=Kind.PREPRINT, relations=frozenset({(Rel.VERSION_OF, first)}))
    paper = record("doi:10.1145/3654803", year=2024)
    (g,), events = cl.cluster([], reg(v1, v2, paper), Curated())
    assert g.ids == {first, second, *paper.ids} and [e.kind for e in events] == ["fuzzy_link"]


def test_search_takes_the_published_version_over_its_preprint_and_a_sibling(monkeypatch: pytest.MonkeyPatch) -> None:
    _, groups = _dblp_group()
    preprint = record("doi:10.1101/2022.11.20.22282552", kind=Kind.PREPRINT)
    paper = record("doi:10.1111/irv.13179", title=f"The {TITLE}")
    sibling = record("doi:10.1111/irv.13180", title=f"{TITLE} in 2024")
    _searches(monkeypatch, preprint, paper, sibling)
    found, _ = _search(groups)
    assert found == [("dblp:conf/x/S23", paper)]
    # with no acceptable paper a close one still sends the preprint to review
    _searches(monkeypatch, preprint, sibling)
    found, events = _search(groups)
    assert found == [] and "rivals=doi:10.1111/irv.13180" in events[0].detail


def test_a_copy_goes_to_the_full_paper_when_the_abstract_ties_with_it() -> None:
    ax = record("arxiv:2109.02997", source=Source.ARXIV, kind=Kind.PREPRINT)
    abstract = record("doi:10.1109/dcc52660.2022.00064", kind=Kind.INPROCEEDINGS, pages="453-453")
    paper = record("doi:10.4230/lipics.esa.2022.57", source=Source.DATACITE, kind=Kind.INPROCEEDINGS,
                   pages="57:1-57:5")  # fmt: skip
    assert _joined([], reg(ax, abstract, paper), "arxiv:2109.02997") == paper.ids


def test_an_arxiv_paper_leads_the_deposit_of_it_on_researchgate() -> None:
    ax = record("arxiv:2309.10930", source=Source.ARXIV, kind=Kind.PREPRINT)
    deposit = record("doi:10.13140/rg.2.2.14141.64483", source=Source.DATACITE, kind=Kind.PREPRINT)
    (g,), _ = cl.cluster([], reg(ax, deposit), Curated())
    assert build(g, Curated())[0].primary == ax
    code = record("doi:10.5281/zenodo.21763132", source=Source.DATACITE, kind=Kind.SOFTWARE)
    (g,), _ = cl.cluster([], reg(ax, code), Curated())
    assert build(g, Curated())[0].excluded is None
    nime = record("doi:10.5281/zenodo.16946459", source=Source.DATACITE, kind=Kind.INPROCEEDINGS)
    (g,), _ = cl.cluster([], reg(ax, nime), Curated())
    assert build(g, Curated())[0].primary == nime


def test_a_title_only_orcid_work_takes_a_paper_filed_under_a_later_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    preprint = record("doi:10.31235/osf.io/t9p2c", kind=Kind.PREPRINT, year=2022)
    paper = record("doi:10.1177/14614448231176777", year=2025)
    _searches(monkeypatch, preprint, paper)
    groups, _ = cl.cluster([(ME, claim("orcidwork:0000-0002-1825-0097/7"))], reg(), Curated())
    assert _search(groups)[0] == [("orcidwork:0000-0002-1825-0097/7", paper)]
    _searches(monkeypatch, dataclasses.replace(paper, year=2027))
    assert _search(groups)[0] == []


def test_search_takes_a_listed_byline_for_the_members_name(monkeypatch: pytest.MonkeyPatch) -> None:
    # Inderscience files a compound surname under its last word, and IOS Press puts the whole name in the family name
    byline = (author("Stan Matwin"), Author("", "Spadon Gabriel"))
    hit = record("doi:10.1504/ijics.2021.117401", authors=byline)
    _searches(monkeypatch, hit)
    _, groups = _dblp_group()
    assert _search(groups)[0] == [("dblp:conf/x/S23", hit)]
    _searches(monkeypatch, dataclasses.replace(hit, authors=(author("Stan Matwin"), author("Ana Lima"))))
    assert _search(groups)[0] == []


@pytest.mark.parametrize(
    ("copy", "published", "linked"),
    [
        ("MLHOps: Machine Learning for Healthcare Operations", "MLHOps: Machine Learning Health Operations", True),
        ("COVID-19: Machine Learning for Healthcare Operations", "COVID-19: Machine Learning Health Operations", False),
        (
            "Micro-Expression-Based Facial Analysis for Pain Recognition in Cattle",
            "Micro-Expression\u2013Based Facial Analysis for Pain Recognition in Cattle: An Early-Stage Evaluation",
            True,
        ),
        ("Machine Learning in Fish Farming", "Machine Learning in Fish Farming: Ten Years of Net Pens", False),
        ("CluckTalk: An app for cow vocalization education", "MooTalk: An app for cow vocalization education", False),
    ],
)
def test_a_coined_name_or_a_new_subtitle_keeps_a_retitled_paper_together(
    copy: str, published: str, linked: bool
) -> None:
    ax = record("arxiv:2305.02474", source=Source.ARXIV, kind=Kind.PREPRINT, title=copy)
    groups, _ = cl.cluster([], reg(ax, record("doi:10.1109/access.2024.3521279", title=published)), Curated())
    assert len(groups) == (1 if linked else 2)


def test_a_chapter_reprinted_in_a_collected_volume_is_one_work() -> None:
    chapter = record("doi:10.1201/9781003495147-10", kind=Kind.INCOLLECTION, year=2024, title="Persuasive Interfaces",
                     publisher="CRC Press", pages="335-355")  # fmt: skip
    again = frozenset({"doi:10.1201/9781003584292-25"})
    reprint = dataclasses.replace(chapter, ids=again, pages="vol2:335-vol2:355")
    (g,), _ = cl.cluster([], reg(chapter, reprint), Curated())
    assert build(g, Curated())[0].primary == chapter
    for other in (
        dataclasses.replace(reprint, pages="1-21"),
        dataclasses.replace(reprint, publisher="Springer"),
        dataclasses.replace(reprint, authors=(author("Ana Lima"),)),
    ):
        assert len(cl.cluster([], reg(chapter, other), Curated())[0]) == 2


def test_a_title_only_orcid_work_joins_the_paper_its_preprint_became(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cl.crossref, "search", lambda *a: pytest.fail("searched"))
    paper = record("doi:10.3390/math14091403", title="On Parallel and Distributed N-Body Simulations", year=2026)
    early = "On Distributed Gravitational N-Body Simulations"
    ax = record("arxiv:2203.08966", source=Source.ARXIV, kind=Kind.PREPRINT, title=early, year=2022,
                relations=frozenset({(Rel.PUBLISHED_AS, "doi:10.3390/math14091403")}))  # fmt: skip
    bare = Claim(Source.ORCID, frozenset({"orcidwork:0000-0002-1825-0097/9"}), early, 2022)
    pairs = [(ME, claim(*paper.ids, title=paper.title)), (ME, bare)]
    (g,), _ = cl.cluster(pairs, reg(paper, ax), Curated(), lambda gs: _search(gs))
    assert g.ids == paper.ids | ax.ids | bare.ids


_SENTENCES = (
    "Harbour pilots still judge the drift of a loaded tanker by eye and by long habit",
    "We fit a sparse model to two winters of radar tracks and tide gauge readings",
    "The forecast stays within nine metres of the true berth in eleven of twelve trials",
    "Errors grow when ice covers the outer buoys and the gauge reports late",
    "A small panel of pilots preferred the forecast to the printed tables",
)


def _abstract(*n: int) -> bytes:
    return shingles(". ".join(_SENTENCES[i] for i in n))


def _retitled(source: Source, kind: Kind, *ids: str, title: str, n: tuple[int, ...], year: int = 2022) -> Record:
    return record(*ids, title=title, source=source, kind=kind, year=year, abstract=_abstract(*n))


@pytest.mark.parametrize(
    ("n", "title", "linked", "proposed"),
    [
        ((0, 1, 2, 3, 4), "Berthing forecasts for tankers under ice", True, False),
        ((0, 1, 2, 4), "Berthing forecasts for tankers under ice", True, False),
        ((0, 1), "Berthing forecasts for tankers under ice", False, True),
        ((4,), "Berthing forecasts for tankers under ice", False, False),
        # a yearly report repeats the text of the last one
        ((0, 1, 2, 3, 4), "Predicting where a tanker comes to rest, report 2021", False, True),
    ],
)
def test_a_retitled_paper_joins_its_preprint_by_their_abstract(
    n: tuple[int, ...], title: str, linked: bool, proposed: bool
) -> None:
    preprint = _retitled(
        Source.ARXIV, Kind.PREPRINT, "arxiv:2110.09610", title="Predicting where a tanker comes to rest, report 2020",
        n=(0, 1, 2, 3, 4),
    )  # fmt: skip
    # Elsevier deposits no abstract at Crossref, so the paper's comes from its OpenAlex record
    paper = record("doi:10.1016/j.jss.2023.111934", title=title, year=2023)
    listed = _retitled(Source.OPENALEX, Kind.ARTICLE, "openalex:W1", *paper.ids, title=title, n=n, year=2023)
    groups, events = cl.cluster([], reg(preprint, paper, openalex={min(paper.ids): listed}), Curated())
    assert (len(groups) == 1) is linked
    assert [e.kind for e in events] == ["fuzzy_link"] * linked + ["link_proposal"] * proposed


def test_an_abstract_joins_a_preprint_to_one_version_and_never_a_data_set_or_another_author() -> None:
    title = "Predicting where a tanker comes to rest"
    whole = (0, 1, 2, 3, 4)
    preprint = _retitled(Source.ARXIV, Kind.PREPRINT, "arxiv:2110.09610", title=title, n=whole)
    talk = _retitled(Source.CROSSREF, Kind.INPROCEEDINGS, "doi:10.1109/a.1", title=title, n=(0, 1, 2, 4))
    paper = _retitled(Source.CROSSREF, Kind.ARTICLE, "doi:10.1016/j.a.1", title="Tankers under ice", n=whole, year=2023)

    def joined(*records: Record) -> list[list[str]]:
        return [sorted(g.ids) for g in cl.cluster([], reg(*records), Curated())[0]]

    # the conference paper has the preprint's title, which outranks the journal version's identical abstract
    assert joined(preprint, talk, paper) == [["doi:10.1016/j.a.1"], ["arxiv:2110.09610", "doi:10.1109/a.1"]]
    renamed = dataclasses.replace(talk, title="Berthing forecasts at sea")
    assert joined(preprint, renamed, paper) == [
        ["arxiv:2110.09610", "doi:10.1016/j.a.1"],
        ["doi:10.1109/a.1"],
    ]
    data = _retitled(Source.DATACITE, Kind.DATASET, "doi:10.5281/zenodo.1", title="Radar tracks", n=whole)
    assert len(joined(data, paper)) == 2
    assert len(joined(preprint, dataclasses.replace(paper, authors=(author("Ana Lima"), author("Rui Costa"))))) == 2
