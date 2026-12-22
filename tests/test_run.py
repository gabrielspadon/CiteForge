import dataclasses
import functools
import json
import os
import re
import runpy
import shutil
import sys
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from citeforge import cli, run, works
from citeforge.bibtex import read_entry
from citeforge.http import Batch, Http, Result
from citeforge.model import Claim, Decision, Fetch, Kind, Record, Rel, Source, Status, Verdict
from citeforge.report import markdown
from citeforge.sources import crossref, datacite, dblp, doiorg, openalex, orcid
from citeforge.sources.dblp import DblpPerson
from tests.conftest import FakeClock
from tests.factories import record, work
from tests.world import (
    INPUT,
    MATWIN,
    MW,
    SP,
    SP_OA,
    SPADON,
    SPADON_ORCID,
    STRANGER_ORCID,
    YE,
    YE_AUTHOR,
    YE_ORCID,
    World,
    cr,
    default_world,
    install,
    person,
    repo,
    tree,
)


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = repo(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setenv("OPENALEX_API_KEY", "test-key")
    monkeypatch.delenv("CITEFORGE_MIN_YEAR", raising=False)
    return root


def outputs(root: Path) -> dict[str, bytes]:
    return {
        **{f"output/{k}": v for k, v in tree(root / "output").items()},
        **{f"state/{k}": v for k, v in tree(root / "state").items()},
    }


def test_first_run_end_to_end(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    files = sorted(p.relative_to(workdir / "output").as_posix() for p in (workdir / "output").rglob("*.bib"))
    spadon = [f for f in files if f.startswith(SPADON)]
    assert f"{SPADON}/Spadon2024-PhysicsInformed.bib" in spadon
    assert f"{SPADON}/Spadon2023-MaritimeTraffic.bib" in spadon
    assert len(spadon) == 8
    assert not any("Editorial" in f or "Soil" in f or "Old" in f for f in files)
    assert [f for f in files if f.startswith(YE)] == [f"{YE}/Ye2024-WirelessChannel.bib"]
    gnn = (workdir / "output" / SPADON / "Spadon2024-PhysicsInformed.bib").read_text(encoding="utf-8")
    assert gnn == (workdir / "output" / MATWIN / "Spadon2024-PhysicsInformed.bib").read_text(encoding="utf-8")
    assert gnn == (workdir / "output/a2i2/Spadon2024-PhysicsInformed.bib").read_text(encoding="utf-8")
    entry = read_entry(gnn)
    assert entry["eprint"] == "2310.18948" and entry["doi"] == "10.1016/j.oceaneng.2024.117234"
    assert entry["pages"] == "1--10"
    assert "{AIS}" in entry["title"]
    baseline = json.loads((workdir / "output/baseline.json").read_text())
    assert baseline["authors"] == {SPADON: 8, MATWIN: 2, YE: 1, "a2i2": 8}
    assert baseline["total"] == 19
    summary = (workdir / "output/summary.csv").read_text().splitlines()
    assert summary[0] == "file_path,trust_hits,openalex,orcid,dblp,crossref,datacite,csl,arxiv,curated"
    assert len(summary) == 12
    report = json.loads((workdir / "state/report.json").read_text())
    assert "timing" not in report and "timing" in json.loads((workdir / "run/report.json").read_text())
    assert report["members"][SPADON]["status"] == "complete"
    assert report["coverage"]["unexplained"] == 0
    reasons = {i["id"]: i["reason"] for i in report["coverage"]["items"]}
    assert reasons["doi:10.1234/editorial"] == "kind:editorial"
    assert "doi:10.1234/old" not in reasons
    assert reasons["doi:10.1234/wrong"] == "doi_detached"
    assert any(d["id"] == "doi:10.1234/wrong" for d in report["links"]["doi_detached"])
    assert (workdir / "run/report.md").read_text().startswith("## CiteForge refresh")
    rows = [json.loads(line) for line in (workdir / "state/works.jsonl").read_text().splitlines()]
    namesake = next(r for r in rows if r["work"]["key"] == "doi:10.1234/namesake")
    assert namesake["members"][SPADON]["rule"] == "orcid_contra"
    old = next(r for r in rows if r["work"]["key"] == "doi:10.1234/old")
    assert old["members"][SPADON]["rule"] == "out_of_window"


def test_rerun_and_shuffled_roster_are_byte_identical(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())
    assert cli.main([]) == 0
    assert cli.main([]) == 0
    first = outputs(workdir)
    assert cli.main([]) == 0
    assert outputs(workdir) == first
    header, *rows = INPUT.strip().split("\n")
    (workdir / "data/input.csv").write_text("\n".join([header, *reversed(rows)]) + "\n", encoding="utf-8")
    assert cli.main([]) == 0
    assert outputs(workdir) == first


def _assert_outage_kept_everything(workdir: Path, before: dict[str, bytes]) -> dict:
    assert tree(workdir / "output") == before
    report = json.loads((workdir / "state/report.json").read_text())
    assert all(m["removed"] == [] for m in report["members"].values())
    assert "shrink_guard" not in report["events"]["counts"]
    assert report["members"][SPADON]["status"] == "partial:registry"
    assert report["run"]["exit_code"] == 3 and report["run"]["registry_failed"]
    return report


def test_crossref_outage_removes_nothing_and_exits_3(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = tree(workdir / "output")
    world.crossref_down = True
    world.calls.clear()
    assert cli.main([]) == 3
    # once for the works of the last run, once for a DOI no work of it holds
    assert world.calls["crossref.by_doi"] == 2
    report = _assert_outage_kept_everything(workdir, before)
    assert report["events"]["counts"]["pending"] >= 1
    assert "### Registry lookups failed" in (workdir / "run/report.md").read_text()


def test_openalex_donor_outage_keeps_a_file_whose_kind_it_supplied(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    doi, title = "doi:10.5555/other-typed", "Vessel emissions inventories from terrestrial AIS"
    world.crossref[doi] = cr(doi, title, (SP,), source_type="other", kind=Kind.OTHER)
    world.orcid_works[SPADON_ORCID].append(Claim(Source.ORCID, frozenset({doi}), title, 2024))
    install(monkeypatch, world)
    oa = record(doi, "openalex:W555", title=title, authors=(SP_OA,), source=Source.OPENALEX, year=2024,
                source_type="article", container=("Ocean Engineering",))  # fmt: skip
    monkeypatch.setattr(
        openalex, "works_by_doi", lambda http, ids: Batch({doi: oa} if doi in ids else {}, frozenset(), frozenset())
    )
    path = workdir / "output" / SPADON / "Spadon2024-VesselEmissions.bib"
    assert cli.main([]) == 0 and path.exists()
    monkeypatch.setattr(openalex, "works_by_doi", lambda http, ids: Batch({}, frozenset(), frozenset(ids)))
    for _ in range(3):
        assert cli.main([]) == 3
        assert path.exists()
    assert removed(workdir, SPADON) == {}
    assert status(workdir, SPADON) == "partial:registry"


def test_crossref_503_marks_the_host_down_and_exits_3(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_by_doi = crossref.by_doi
    install(monkeypatch, default_world())
    assert cli.main([]) == 0
    before = tree(workdir / "output")
    monkeypatch.setattr(crossref, "by_doi", real_by_doi)
    clock = FakeClock()
    unavailable = httpx.MockTransport(lambda r: httpx.Response(503, headers={"retry-after": "600"}))
    monkeypatch.setattr(cli, "Http", functools.partial(Http, clock=clock, sleep=clock.sleep))
    args = cli.parser().parse_args([])
    assert cli.build(run.Settings.from_args(args, os.environ, date(2026, 12, 1)), transport=unavailable) == 3
    report = _assert_outage_kept_everything(workdir, before)
    assert report["sources"]["api.crossref.org"]["down"] == "retry_after 600s"


def test_search_failure_keeps_the_linked_doi_and_ships_one_file(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    linked = cr("doi:10.1145/3580305.1", "Maritime traffic graphs at scale", (SP, MW), year=2023)
    world.crossref[min(linked.ids)] = linked
    monkeypatch.setattr(crossref, "search", lambda *a: Result(Fetch.OK, (linked,)))
    assert cli.main([]) == 0

    def maritime() -> list[str]:
        folder = workdir / "output" / SPADON
        return sorted(p.name for p in folder.glob("*.bib") if "Maritime traffic" in p.read_text(encoding="utf-8"))

    assert maritime() == ["Spadon2023-MaritimeTraffic.bib"]
    assert "10.1145/3580305.1" in (workdir / "output" / SPADON / "Spadon2023-MaritimeTraffic.bib").read_text()
    first = tree(workdir / "output")
    monkeypatch.setattr(crossref, "search", lambda *a: Result(Fetch.FAILED, None, "down"))
    assert cli.main([]) == 0
    assert tree(workdir / "output") == first
    rows = [json.loads(line) for line in (workdir / "state/works.jsonl").read_text().splitlines()]
    assert "dblp:conf/kdd/SpadonM23" not in {r["work"]["key"] for r in rows}


def test_search_outage_on_a_new_group_marks_the_member_partial(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())
    monkeypatch.setattr(crossref, "search", lambda *a: Result(Fetch.FAILED, None, "down"))
    assert cli.main([]) == 3
    report = json.loads((workdir / "state/report.json").read_text())
    assert report["members"][SPADON]["status"] == "partial:crossref"


def test_dblp_challenge_keeps_every_entry_and_exits_3(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = set(tree(workdir / "output"))
    world.dblp_challenge = True
    world.orcid_works.clear()
    world.orcid_works.update({k: [] for k in ("0000-0002-1825-0097", "0000-0001-5109-3700")})
    assert cli.main([]) == 3
    assert set(tree(workdir / "output")) == before
    report = json.loads((workdir / "state/report.json").read_text())
    assert report["members"][SPADON]["status"].startswith("partial")


def test_missing_counter_and_shrink_guard(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    spadon_dir = workdir / "output" / SPADON
    world.orcid_works["0000-0002-1825-0097"] = [
        c for c in world.orcid_works["0000-0002-1825-0097"] if "bulk0" not in min(c.ids)
    ]
    assert cli.main([]) == 0
    assert (spadon_dir / "Spadon2022-OceanAnalogStudyNumber0.bib").exists()
    assert cli.main([]) == 0
    assert not (spadon_dir / "Spadon2022-OceanAnalogStudyNumber0.bib").exists()
    world.orcid_works["0000-0002-1825-0097"] = world.orcid_works["0000-0002-1825-0097"][:1]
    assert cli.main([]) == 0
    assert cli.main([]) == 3
    assert len(list(spadon_dir.glob("*.bib"))) == 7
    report = json.loads((workdir / "state/report.json").read_text())
    assert report["events"]["counts"]["shrink_guard"] == 1


@pytest.mark.parametrize(
    ("listed", "dropped", "guarded"),
    [(8, 1, False), (8, 4, False), (12, 5, True), (24, 5, True), (25, 5, False)],
)
def test_shrink_guard_holds_at_least_five_removals_above_a_fifth(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, listed: int, dropped: int, guarded: bool
) -> None:
    world = default_world()
    bulk = listed - 2
    for n in range(bulk):
        doi = f"doi:10.1234/bulk{n}"
        world.crossref[doi] = cr(doi, f"Ocean analog study number {n} on sea ice", (SP,), year=2022)
    world.orcid_works[SPADON_ORCID] = [c for c in world.orcid_works[SPADON_ORCID] if "bulk" not in min(c.ids)] + [
        Claim(Source.ORCID, frozenset({f"doi:10.1234/bulk{n}"}), f"Ocean analog study number {n} on sea ice", 2022)
        for n in range(bulk)
    ]
    install(monkeypatch, world)
    assert cli.main([]) == 0
    spadon_dir = workdir / "output" / SPADON
    assert len(list(spadon_dir.glob("*.bib"))) == listed
    gone = {f"doi:10.1234/bulk{n}" for n in range(dropped)}
    world.orcid_works[SPADON_ORCID] = [c for c in world.orcid_works[SPADON_ORCID] if not c.ids & gone]
    assert cli.main([]) == 0
    assert cli.main([]) == (3 if guarded else 0)
    assert len(list(spadon_dir.glob("*.bib"))) == (listed if guarded else listed - dropped)
    report = json.loads((workdir / "state/report.json").read_text())
    assert ("shrink_guard" in report["events"]["counts"]) is guarded
    assert len(report["members"][SPADON]["removed"]) == (0 if guarded else dropped)


def test_preprints_published_in_one_month_are_no_loss_to_the_shrink_guard(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    copies = [f"arxiv:2401.0000{n}" for n in range(6)]
    for n, copy in enumerate(copies):
        world.arxiv[copy] = Record(
            Source.ARXIV,
            frozenset({copy}),
            Kind.PREPRINT,
            "arxiv",
            f"Sea ice kinematics number {n}",
            (YE_AUTHOR,),
            year=2024,
        )
        world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({copy}), world.arxiv[copy].title, 2024))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    for n, copy in enumerate(copies):
        doi, title = f"doi:10.1234/ice{n}", world.arxiv[copy].title
        world.crossref[doi] = cr(doi, title, (YE_AUTHOR,), relations=frozenset({(Rel.HAS_PREPRINT, copy)}))
        world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({doi}), title, 2024))
    assert cli.main([]) == 0
    assert removed(workdir, YE) == {copy: f"merged_into:doi:10.1234/ice{n}" for n, copy in enumerate(copies)}
    entries = [v for k, v in bibs(workdir).items() if k.startswith(YE) and b"kinematics" in v]
    assert len(entries) == 6 and all(b"10.1234/ice" in v for v in entries)


def test_files_no_state_owns_survive_a_cold_run_with_an_outage(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = tree(workdir / "output")
    legacy = workdir / "output" / SPADON / "Spadon2019-LegacyEntry.bib"
    legacy.write_text("@article{Spadon2019:Legacy,\n  title = {Legacy},\n  year = {2019}\n}\n", encoding="utf-8")
    shutil.rmtree(workdir / "state")
    world.crossref_down = True
    assert cli.main([]) == 3
    after = tree(workdir / "output")
    assert {k for k in before if k.endswith(".bib")} <= set(after)
    assert legacy.exists()
    report = json.loads((workdir / "state/report.json").read_text())
    assert f"{SPADON}/Spadon2019-LegacyEntry.bib" in report["untracked"]
    assert "### Files no run wrote, kept in place" in (workdir / "run/report.md").read_text()


def test_a_file_on_disk_without_state_survives_a_failed_orcid_listing(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch, default_world())
    monkeypatch.setattr(orcid, "record", lambda http, o: Result(Fetch.FAILED, None, "http_503"))
    old = workdir / "output" / SPADON / "Old.bib"
    old.parent.mkdir(parents=True)
    old.write_text("@misc{Old,\n  title = {Old}\n}\n", encoding="utf-8")
    assert cli.main([]) == 3
    assert old.read_text(encoding="utf-8") == "@misc{Old,\n  title = {Old}\n}\n"


def test_a_complete_run_keeps_unowned_files_and_replaces_one_it_now_writes(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch, default_world())
    folder = workdir / "output" / SPADON
    folder.mkdir(parents=True)
    (folder / "Spadon2024-PhysicsInformed.bib").write_text("v1 bytes\n", encoding="utf-8")
    (folder / "Hand2021-Placed.bib").write_text("@misc{Hand,\n  title = {Hand}\n}\n", encoding="utf-8")
    assert cli.main([]) == 3
    assert (folder / "Spadon2024-PhysicsInformed.bib").read_text(encoding="utf-8").startswith("@article{")
    assert (folder / "Hand2021-Placed.bib").exists()
    report = json.loads((workdir / "state/report.json").read_text())
    assert report["untracked"] == [f"{SPADON}/Hand2021-Placed.bib"]
    assert all(m["status"] == "complete" for n, m in report["members"].items() if n in (SPADON, MATWIN, YE))
    (folder / "Hand2021-Placed.bib").unlink()
    assert cli.main([]) == 0


def test_over_cap_carries_previous_decisions(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = tree(workdir / "output")
    monkeypatch.setattr("citeforge.run.PER_YEAR_CAP", 0)
    assert cli.main([]) == 3
    assert tree(workdir / "output") == before
    assert json.loads((workdir / "state/report.json").read_text())["members"][SPADON]["status"] == "over_cap"


@pytest.mark.parametrize(
    ("env", "setup", "message"),
    [
        ({"OPENALEX_API_KEY": ""}, None, "OPENALEX_API_KEY"),
        ({"CITEFORGE_MIN_YEAR": "twenty"}, None, "CITEFORGE_MIN_YEAR"),
        ({"CITEFORGE_MIN_YEAR": "²⁰²⁰"}, None, "CITEFORGE_MIN_YEAR"),
        ({}, ("data/input.csv", INPUT.replace("true,\n", "maybe,\n", 1)), "Enabled must be"),
        ({}, ("data/curated.toml", "[[accept]]\nmember = 'Nobody (x)'\nid = 'doi:10.1234/x'\n"), "unknown members"),
        ({}, ("data/a2i2.csv", "Name\nA\nB\nC\n"), "group members"),
    ],
)
def test_config_errors_exit_2_before_any_request(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], env, setup, message
) -> None:
    world = default_world()
    install(monkeypatch, world)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    if setup:
        (workdir / setup[0]).write_text(setup[1], encoding="utf-8")
    assert cli.main([]) == 2
    assert message in capsys.readouterr().err
    assert sum(world.calls.values()) == 0
    assert not (workdir / "output").exists()


def test_rolling_window_and_key_file(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())
    monkeypatch.delenv("OPENALEX_API_KEY")
    (workdir / "keys").mkdir()
    (workdir / "keys/OpenAlex.key").write_text("file-key\n")
    monkeypatch.setenv("CITEFORGE_MIN_YEAR", "")
    assert cli.main([]) == 0
    assert json.loads((workdir / "state/report.json").read_text())["run"]["min_year"] >= 2020


def test_unhandled_error_exits_1(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())

    def boom(*args, **kwargs):
        raise RuntimeError("adapter bug")

    monkeypatch.setattr("citeforge.sources.crossref.by_doi", boom)
    assert cli.main([]) == 1
    assert not (workdir / "state/works.jsonl").exists()


def removed(root: Path, member: str) -> dict[str, str]:
    report = json.loads((root / "state/report.json").read_text())
    return dict(report["members"][member]["removed"])


def status(root: Path, member: str) -> str:
    return json.loads((root / "state/report.json").read_text())["members"][member]["status"]


def test_dblp_challenge_keeps_every_entry_past_the_missing_runs(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = {f for f in tree(workdir / "output") if f.startswith((SPADON, MATWIN))}
    world.dblp_challenge = True
    for _ in range(3):
        assert cli.main([]) == 3
    assert before <= set(tree(workdir / "output"))
    assert status(workdir, MATWIN) == "partial:dblp"


def test_curated_reject_after_publication_removes_the_file(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())
    assert cli.main([]) == 0
    path = workdir / "output" / YE / "Ye2024-WirelessChannel.bib"
    assert path.exists()
    with (workdir / "data/curated.toml").open("a", encoding="utf-8") as f:
        f.write(f"\n[[reject]]\nmember = '{YE}'\nid = 'doi:10.1234/ye'\n")
    assert cli.main([]) == 0
    assert not path.exists()
    assert removed(workdir, YE) == {"doi:10.1234/ye": "curated"}


def test_curated_rejections_apply_past_the_guard_the_cap_and_a_failed_listing(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    bulk = [f"doi:10.1234/bulk{n}" for n in range(6)]
    with (workdir / "data/curated.toml").open("a", encoding="utf-8") as f:
        for n, doi in enumerate(bulk):
            f.write(f'\n[[reject]]\nmember = "{SPADON if n % 2 else "*"}"\nid = "{doi}"\nreason = "namesake"\n')
    first = tree(workdir)
    assert cli.main([]) == 0
    reasons = {doi: "curated" if n % 2 else "curated:namesake" for n, doi in enumerate(bulk)}
    assert removed(workdir, SPADON) == reasons
    assert not [k for k in bibs(workdir) if "OceanAnalog" in k]
    for trouble in ("cap", "listing"):
        for path, body in first.items():
            (workdir / path).parent.mkdir(exist_ok=True)
            (workdir / path).write_bytes(body)
        with monkeypatch.context() as patch:
            if trouble == "cap":
                patch.setattr("citeforge.run.PER_YEAR_CAP", 0)
            else:
                patch.setattr(orcid, "record", lambda http, o: Result(Fetch.FAILED, None, "http_error"))
            assert cli.main([]) == 3
        assert removed(workdir, SPADON) == reasons
        assert not [k for k in bibs(workdir) if "OceanAnalog" in k]


def test_curated_accept_fetches_a_work_no_listing_returns(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    doi = "doi:10.1109/temscon.2025.1"
    world.crossref[doi] = cr(
        doi, "Collaborative innovation in early-stage startups", (person("Xiang Ye", STRANGER_ORCID),)
    )
    install(monkeypatch, world)
    with (workdir / "data/curated.toml").open("a", encoding="utf-8") as f:
        f.write(f"\n[[accept]]\nmember = '{YE}'\nid = '{doi}'\n")
    assert cli.main([]) == 0
    assert any(doi.removeprefix("doi:") in p.read_text() for p in (workdir / "output" / YE).glob("*.bib"))


def test_work_absorbed_into_a_doi_is_removed_as_merged(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    old = "dblp:conf/kdd/SpadonM23"
    conf = world.dblp_claims["192/1659"][0]
    assert conf.ids == {old} and conf.record is not None
    doi = "doi:10.1234/kdd23"
    world.crossref[doi] = cr(doi, conf.title, (SP, MW), year=2023, container=("Proceedings of KDD",))
    rec = dataclasses.replace(conf.record, ids=conf.ids | {doi})
    world.dblp_claims["192/1659"][0] = world.dblp_claims["m/StanMatwin"][0] = dataclasses.replace(
        conf, ids=rec.ids, record=rec
    )
    assert cli.main([]) == 0
    assert removed(workdir, SPADON) == {old: f"merged_into:{doi}"}
    assert doi.removeprefix("doi:") in (workdir / "output" / SPADON / "Spadon2023-MaritimeTraffic.bib").read_text()


def test_held_doi_review_keeps_the_earlier_file(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    ye = world.crossref["doi:10.1234/ye"]
    world.crossref["doi:10.1234/ye"] = dataclasses.replace(
        ye, authors=(dataclasses.replace(ye.authors[0], orcid=None),)
    )
    install(monkeypatch, world)
    assert cli.main([]) == 0
    path = workdir / "output" / YE / "Ye2024-WirelessChannel.bib"
    assert path.exists()
    claim = world.orcid_works[YE_ORCID][0]
    world.orcid_works[YE_ORCID] = [
        dataclasses.replace(claim, title="Channel estimation for wireless links with attention models")
    ]
    for _ in range(3):
        assert cli.main([]) == 0
        assert path.exists()
    report = json.loads((workdir / "state/report.json").read_text())
    assert report["events"]["counts"]["doi_review"] == 1


def test_retraction_after_publication_removes_the_file(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    world.crossref["doi:10.1234/ye"] = dataclasses.replace(world.crossref["doi:10.1234/ye"], status=Status.RETRACTED)
    assert cli.main([]) == 0
    assert not (workdir / "output" / YE / "Ye2024-WirelessChannel.bib").exists()
    assert removed(workdir, YE) == {"doi:10.1234/ye": "status:retracted"}


def test_missing_and_future_years_are_held_for_review(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    undated = dataclasses.replace(cr("doi:10.1234/undated", "An undated note on sea ice", (SP,)), year=None)
    world.crossref["doi:10.1234/undated"] = undated
    world.orcid_works[SPADON_ORCID].append(
        Claim(Source.ORCID, frozenset({"doi:10.1234/undated"}), "An undated note on sea ice", None)
    )
    future = Record(
        Source.DBLP,
        frozenset({"dblp:conf/x/Matwin99"}),
        Kind.INPROCEEDINGS,
        "inproceedings",
        "Vessel routing in a later decade",
        authors=(MW,),
        year=2999,
        container=("X",),
    )
    world.dblp_claims["m/StanMatwin"] = [
        *world.dblp_claims["m/StanMatwin"],
        Claim(Source.DBLP, future.ids, future.title, 2999, record=future),
    ]
    install(monkeypatch, world)
    assert cli.main([]) == 0
    rows = {r["work"]["key"]: r for r in map(json.loads, (workdir / "state/works.jsonl").read_text().splitlines())}
    assert rows["doi:10.1234/undated"]["members"][SPADON]["verdict"] == "review"
    assert rows["doi:10.1234/undated"]["members"][SPADON]["rule"] == "no_year"
    assert rows["dblp:conf/x/Matwin99"]["members"][MATWIN]["rule"] == "future_year"
    files = tree(workdir / "output")
    assert not any("Undated" in f or "Later" in f for f in files)


def test_registry_outage_holds_new_works_as_pending(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = tree(workdir / "output")
    world.crossref_down = True
    doi = "doi:10.1234/late"
    world.crossref[doi] = cr(doi, "A late paper on sea ice", (SP,))
    late = Record(Source.DBLP, frozenset({doi, "dblp:journals/x/Spadon24"}), Kind.ARTICLE, "article",
                  "A late paper on sea ice", authors=(SP,), year=2024, container=("X",))  # fmt: skip
    world.dblp_claims["192/1659"] = [
        *world.dblp_claims["192/1659"],
        Claim(Source.DBLP, late.ids, late.title, 2024, record=late),
    ]
    for _ in range(3):
        assert cli.main([]) == 3
        assert tree(workdir / "output") == before
    report = json.loads((workdir / "state/report.json").read_text())
    assert ["pending", SPADON, "doi:10.1234/late", "pending:registry"] in report["events"]["items"]
    world.crossref_down = False
    assert cli.main([]) == 0
    assert (workdir / "output" / SPADON / "Spadon2024-LatePaperSea.bib").exists()


def test_unknown_or_failed_profiles_hold_removals_and_exit_3(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())
    assert cli.main([]) == 0
    path = workdir / "output" / YE / "Ye2024-WirelessChannel.bib"
    real = orcid.record
    monkeypatch.setattr(
        orcid, "record", lambda http, o: Result(Fetch.NOT_FOUND, None, "not_found") if o == YE_ORCID else real(http, o)
    )
    for _ in range(3):
        assert cli.main([]) == 3
        assert path.exists()
    assert status(workdir, YE) == "no_profile"
    world_down = default_world()
    world_down.dblp_challenge = True
    install(monkeypatch, world_down)
    monkeypatch.setattr(orcid, "record", lambda http, o: Result(Fetch.FAILED, None, "timeout"))
    before = set(tree(workdir / "output"))
    for _ in range(3):
        assert cli.main([]) == 3
    assert set(tree(workdir / "output")) == before
    assert status(workdir, SPADON) == "partial:dblp,orcid"


def test_openalex_lookup_failure_keeps_openalex_only_works(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (workdir / "data/input.csv").write_text(INPUT.replace(",A5023888391,", ",,"), encoding="utf-8")
    world = default_world()
    doi = "doi:10.1234/oaonly"
    world.crossref[doi] = cr(doi, "Sea ice drift from vessel tracks", (SP_OA,), year=2023)
    oa = Record(Source.OPENALEX, frozenset({doi, "openalex:W9"}), Kind.ARTICLE, "article",
                "Sea ice drift from vessel tracks", authors=(SP_OA,), year=2023)  # fmt: skip
    world.openalex_claims.append(Claim(Source.OPENALEX, oa.ids, oa.title, 2023, record=oa))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    path = workdir / "output" / SPADON / "Spadon2023-SeaIceDrift.bib"
    assert path.exists()
    monkeypatch.setattr(openalex, "authors_by_orcid", lambda http, o: Result(Fetch.FAILED, None, "down"))
    for _ in range(3):
        assert cli.main([]) == 3
        assert path.exists()
    assert status(workdir, SPADON).startswith("partial") and "openalex" in status(workdir, SPADON)


def test_warm_run_reuses_search_links_and_writes_the_same_bytes(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    doi = "doi:10.1145/kdd23"
    found = cr(doi, "Maritime traffic graphs at scale", (SP, MW), year=2023, container=("Proceedings of KDD",))
    install(monkeypatch, world)
    world.crossref[doi] = found
    searches = []
    monkeypatch.setattr(crossref, "search", lambda http, t, f, y: searches.append(t) or Result(Fetch.OK, (found,)))
    assert cli.main([]) == 0
    cold = outputs(workdir)
    assert len(searches) == 1
    rows = {r["work"]["key"]: r for r in map(json.loads, (workdir / "state/works.jsonl").read_text().splitlines())}
    assert "dblp:conf/kdd/SpadonM23" in rows[doi]["work"]["aliases"]
    assert cli.main([]) == 0
    warm = outputs(workdir)
    assert cli.main([]) == 0
    assert len(searches) == 1 and outputs(workdir) == warm
    assert {k: v for k, v in warm.items() if k != "state/report.json"} == {
        k: v for k, v in cold.items() if k != "state/report.json"
    }


def test_a_search_linked_doi_is_fetched_again_and_its_retraction_applies(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    doi = "doi:10.1145/3580305.1"
    early = cr(doi, "Maritime traffic graphs at scale", (SP, MW), year=2023, volume=None, pages=None)
    install(monkeypatch, world)
    world.crossref[doi] = early
    asked: list[str] = []
    real = crossref.by_doi
    monkeypatch.setattr(crossref, "by_doi", lambda http, ids: (asked.extend(ids), real(http, ids))[1])
    monkeypatch.setattr(crossref, "search", lambda *a: Result(Fetch.OK, (early,)))
    assert cli.main([]) == 0
    path = workdir / "output" / SPADON / "Spadon2023-MaritimeTraffic.bib"
    assert path.exists()
    world.crossref[doi] = dataclasses.replace(early, volume="17", pages="1-9")
    asked.clear()
    assert cli.main([]) == 0
    assert doi in asked and "17" in read_entry(path.read_text())["volume"]
    world.crossref[doi] = dataclasses.replace(world.crossref[doi], status=Status.RETRACTED)
    assert cli.main([]) == 0
    assert not path.exists()


def test_affiliation_emails_never_reach_state_report_or_output(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    gnn = "doi:10.1016/j.oceaneng.2024.117234"
    home = "Dalhousie University, Halifax, Canada. Electronic address: someone@example.org"
    raw = {
        "DOI": gnn.removeprefix("doi:"),
        "type": "journal-article",
        "title": [world.crossref[gnn].title],
        "author": [
            {"given": "Gabriel", "family": "Spadon", "ORCID": f"https://orcid.org/{SPADON_ORCID}",
             "affiliation": [{"name": home}]},
            {"given": "Stan", "family": "Matwin", "affiliation": [{"name": "E-mail: other.person@example.org"}]},
        ],
        "issued": {"date-parts": [[2024]]},
    }  # fmt: skip
    world.crossref[gnn] = dataclasses.replace(world.crossref[gnn], authors=crossref.parse_work(raw).authors)
    install(monkeypatch, world)
    assert cli.main([]) == 0
    written = {**outputs(workdir), **{f"run/{k}": v for k, v in tree(workdir / "run").items()}}
    email = re.compile(rb"[\w.+-]+@[\w-]+\.\w")
    assert [k for k, v in written.items() if email.search(v)] == []
    assert b"Dalhousie University, Halifax, Canada." in written["state/works.jsonl"]


def test_orcid_work_without_an_identifier_is_searched_and_counted(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    title = "Soft-sensing approach for predicting bovine respiratory disease"
    listed = world.crossref["doi:10.1016/j.oceaneng.2024.117234"].title
    bare = [
        Claim(Source.ORCID, frozenset({f"orcidwork:{SPADON_ORCID}/{n}"}), t, 2024)
        for n, t in ((1, title), (2, listed.upper()))
    ]
    world.orcid_works[SPADON_ORCID] += bare
    install(monkeypatch, world)
    assert cli.main([]) == 0
    coverage = json.loads((workdir / "state/report.json").read_text())["coverage"]
    assert {"member": SPADON, "id": "", "title": title, "reason": "search_missed"} in coverage["items"]
    assert not [i for i in coverage["items"] if i["title"] == bare[1].title]  # joined its listed DOI by title
    assert coverage["unexplained"] == 0
    assert coverage["claimed"] == coverage["emitted"] + len(coverage["items"])
    assert f"{SPADON}: {title} (search_missed)" in (workdir / "run/report.md").read_text()
    assert world.calls["crossref.search"] == 2  # the DOI-less KDD listing and the unlisted ORCID work


def test_a_title_only_orcid_work_found_by_search_joins_the_openalex_doi_and_ships(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    doi, title = "doi:10.1093/ofid/ofac564", "Comparison of viral loads in the nasal mucosa of vessel crews"
    found = cr(doi, title, (person("Gabriel Spadon"), MW), year=2023, container=("Open Forum Infectious Diseases",))
    world.crossref[doi] = found
    oa_author = person("Gabriel Spadon", openalex="A5023888391")
    oa = record(doi, "openalex:W9", title=title, authors=(oa_author, MW), source=Source.OPENALEX, year=2023)
    world.openalex_claims.append(Claim(Source.OPENALEX, oa.ids, title, 2023, record=oa))
    world.orcid_works[SPADON_ORCID].append(Claim(Source.ORCID, frozenset({f"orcidwork:{SPADON_ORCID}/7"}), title, 2023))
    install(monkeypatch, world)
    monkeypatch.setattr(crossref, "search", lambda http, t, f, y: Result(Fetch.OK, (found,) if t == title else ()))
    assert cli.main([]) == 0
    rows = {r["work"]["key"]: r for r in map(json.loads, (workdir / "state/works.jsonl").read_text().splitlines())}
    assert rows[doi]["members"][SPADON]["rule"] == "orcid_claim"
    assert f"orcidwork:{SPADON_ORCID}/7" in rows[doi]["work"]["aliases"]
    assert any(doi.removeprefix("doi:") in p.read_text() for p in (workdir / "output" / SPADON).glob("*.bib"))
    coverage = json.loads((workdir / "state/report.json").read_text())["coverage"]
    assert not [i for i in coverage["items"] if i["title"] == title]


def test_a_search_outage_on_a_title_only_orcid_work_is_unexplained_and_partial(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    title = "Soft-sensing approach for predicting bovine respiratory disease"
    world.orcid_works[SPADON_ORCID].append(Claim(Source.ORCID, frozenset({f"orcidwork:{SPADON_ORCID}/8"}), title, 2024))
    install(monkeypatch, world)
    monkeypatch.setattr(crossref, "search", lambda *a: Result(Fetch.FAILED, None, "http_503"))
    assert cli.main([]) == 3
    report = json.loads((workdir / "state/report.json").read_text())
    assert report["members"][SPADON]["status"] == "partial:crossref"
    assert {"member": SPADON, "id": "", "title": title, "reason": "search_failed"} in report["coverage"]["items"]


def test_a_search_that_linked_nothing_is_not_repeated_next_run(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    cold = world.calls["crossref.search"]
    rows = [json.loads(line) for line in (workdir / "state/works.jsonl").read_text().splitlines()]
    assert cold > 0 and sum(len(r["searches"]) for r in rows) == cold
    assert cli.main([]) == 0
    assert world.calls["crossref.search"] == cold


TODAY = date(2026, 6, 1)


@given(
    st.sampled_from(Verdict),
    st.one_of(st.none(), st.integers(1990, 2030)),
    st.integers(2015, 2027),
    st.sampled_from([Source.CROSSREF, Source.DBLP]),
)
def test_window_keeps_exactly_the_years_from_min_year(verdict, year, min_year, source) -> None:
    s = run.Settings(Path(), Path(), Path(), Path(), Path(), Path(), min_year, TODAY, "k")
    w = work(record("doi:10.1234/x", source=source, year=year))
    out = run._windowed(Decision(verdict, "orcid_doi"), w, s)
    if verdict is Verdict.REJECT:
        assert out == Decision(verdict, "orcid_doi")
    elif year is not None and year < min_year:
        assert (out.verdict, out.rule) == (Verdict.REJECT, "out_of_window")
    elif verdict is Verdict.REVIEW:
        assert out.verdict is Verdict.REVIEW and out.rule == "orcid_doi"
    elif year is None or (year > TODAY.year + 1 and source is Source.DBLP):
        assert (out.verdict, out.rule) == (Verdict.REVIEW, "no_year" if year is None else "future_year")
    else:
        assert out == Decision(verdict, "orcid_doi")


def test_window_boundary_and_unpublishable_reviews(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    away = (person("Gabriel Spadon", rors=("https://ror.org/02xyz0000",)),)
    titles = {
        "doi:10.1234/y2020": ("Sea ice drift observed in the first window year", 2020, ()),
        "doi:10.1234/y2019": ("Sea ice drift observed a year before the window", 2019, ()),
        "doi:10.1234/r2019": ("Vessel noise measured a year before the window", 2019, away),
        "doi:10.1234/rnote": ("Vessel noise in a short note", 2024, away),
    }
    for doi, (title, year, authors) in titles.items():
        world.crossref[doi] = cr(doi, title, authors or (SP,), year=year)
        world.orcid_works[SPADON_ORCID].append(Claim(Source.ORCID, frozenset({doi}), title, year))
    world.crossref["doi:10.1234/rnote"] = dataclasses.replace(
        world.crossref["doi:10.1234/rnote"], source_type="other", kind=Kind.OTHER
    )
    install(monkeypatch, world)
    assert cli.main([]) == 0
    assert (workdir / "output" / SPADON / "Spadon2020-SeaIceDrift.bib").exists()
    assert not any("2019" in f for f in tree(workdir / "output"))
    rows = {r["work"]["key"]: r for r in map(json.loads, (workdir / "state/works.jsonl").read_text().splitlines())}
    assert rows["doi:10.1234/y2019"]["members"][SPADON]["rule"] == "out_of_window"
    assert rows["doi:10.1234/r2019"]["members"][SPADON]["rule"] == "out_of_window"
    assert rows["doi:10.1234/rnote"]["members"][SPADON]["verdict"] == "review"
    assert rows["doi:10.1234/rnote"]["work"]["excluded"] == "kind:other"
    review = json.loads((workdir / "state/report.json").read_text())["review"]
    assert not {"doi:10.1234/r2019", "doi:10.1234/rnote"} & {i["id"] for i in review}


def test_arxiv_copy_of_a_thesis_ships_as_the_thesis(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    thesis = "doi:10.11606/t.55.2021.tde-01092021-104851"
    title = "From cities to series: complex networks and deep learning for improved spatial and temporal analytics"
    raw = {
        "DOI": thesis.removeprefix("doi:"),
        "type": "dissertation",
        "title": [title],
        "author": [{"given": "Gabriel", "family": "Spadon", "ORCID": f"https://orcid.org/{SPADON_ORCID}"}],
        "institution": [{"name": "Universidade de São Paulo"}],
        "approved": {"date-parts": [[2021, 7, 12]]},
    }
    world.crossref[thesis] = crossref.parse_work(raw)
    preprint = Record(Source.ARXIV, frozenset({"arxiv:2206.01176"}), Kind.PREPRINT, "arxiv", title, authors=(SP,),
                      year=2022, relations=frozenset({(Rel.PUBLISHED_AS, thesis)}))  # fmt: skip
    world.arxiv[min(preprint.ids)] = preprint
    world.orcid_works[SPADON_ORCID].append(Claim(Source.ORCID, preprint.ids, title, 2022))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    (path,) = (workdir / "output" / SPADON).glob("Spadon2021-*.bib")
    entry = read_entry(path.read_text(encoding="utf-8"))
    assert entry["ENTRYTYPE"] == "phdthesis"
    assert (entry["doi"], entry["year"]) == (thesis.removeprefix("doi:"), "2021")
    assert entry["school"] == "Universidade de São Paulo"


def test_a_deprecated_orcid_names_its_primary_id_in_the_report(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())
    real = orcid.record
    primary = "0000-0002-9079-593X"

    def record(http: Http, orcid_id: str) -> Result:
        return Result(Fetch.FAILED, None, f"deprecated:{primary}") if orcid_id == YE_ORCID else real(http, orcid_id)

    monkeypatch.setattr(orcid, "record", record)
    assert cli.main([]) == 3
    stable = json.loads((workdir / "state/report.json").read_text())
    assert ["orcid_status", YE, YE_ORCID, f"deprecated:{primary}"] in stable["events"]["items"]
    assert f"{YE}: {YE_ORCID} is deprecated:{primary}" in (workdir / "run/report.md").read_text()


@pytest.mark.parametrize("step", ["state.atomic_write", "publish.atomic_write", "report.write", "state.save"])
@pytest.mark.parametrize("next_month", ["as before", "as killed", "failing"])
def test_a_run_killed_while_it_writes_leaves_nothing_behind(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, step: str, next_month: str
) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before, calls = bibs(workdir), Counter()
    renamed, unlisted = "doi:10.1234/bulk0", world.orcid_works[YE_ORCID]
    old = world.crossref[renamed]
    world.crossref[renamed] = dataclasses.replace(old, authors=(MW, SP))
    world.orcid_works[YE_ORCID] = []
    assert cli.main([]) == 0  # Ye's paper goes in the next run without it
    module, name = step.split(".")
    write = getattr(sys.modules[f"citeforge.{module}"], name)

    def killed(*args: Any) -> None:
        calls[step] += 1
        if calls[step] > (3 if step == "publish.atomic_write" else 0):
            raise KeyboardInterrupt
        write(*args)

    world.crossref[renamed] = dataclasses.replace(old, authors=(person("Ana Lima"), SP))
    with monkeypatch.context() as patch:
        patch.setattr(f"citeforge.{step}", killed)
        with pytest.raises(KeyboardInterrupt):
            cli.main([])
    if next_month != "as killed":
        world.crossref[renamed] = old
        world.orcid_works[YE_ORCID] = unlisted
    world.crossref_down = next_month == "failing"
    assert cli.main([]) == (3 if next_month == "failing" else 0)
    assert json.loads((workdir / "state/report.json").read_text())["untracked"] == []
    assert json.loads((workdir / "output/baseline.json").read_text())["total"] == len(bibs(workdir))
    if next_month != "as killed":
        assert len(bibs(workdir)) == len(before)
    assert not (workdir / "state/begun.json").exists()


@pytest.mark.parametrize("cut", ["empty", "a line short", "half a line"])
def test_a_cut_state_file_stops_the_run_and_changes_nothing(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    install(monkeypatch, default_world())
    assert cli.main([]) == 0
    path = workdir / "state/works.jsonl"
    whole = path.read_bytes()
    lines = whole.splitlines(keepends=True)
    path.write_bytes({"empty": b"", "a line short": b"".join(lines[:-1]), "half a line": whole[:-40]}[cut])
    before = tree(workdir)
    assert cli.main([]) == 1
    assert tree(workdir) == before
    path.write_bytes(whole)
    assert cli.main([]) == 0


def test_the_folder_of_a_member_who_left_is_kept_and_reported(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())
    assert cli.main([]) == 0
    folder = workdir / "output" / YE
    before = tree(folder)
    (workdir / "data/input.csv").write_text(INPUT.replace(f"{YE_ORCID},,true,", f"{YE_ORCID},,false,Left"))
    assert cli.main([]) == 3
    assert tree(folder) == before
    report = json.loads((workdir / "state/report.json").read_text())
    assert report["untracked"] == [f"{YE}/{name}" for name in before]


def test_an_override_with_a_bad_year_stops_the_run_before_any_request(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    install(monkeypatch, world)
    with (workdir / "data/curated.toml").open("a", encoding="utf-8") as f:
        f.write('\n[[override]]\nid = "doi:10.1234/ye"\nfield = "year"\nvalue = "20x4"\n')
    assert cli.main([]) == 2
    assert sum(world.calls.values()) == 0


def test_a_preprint_copy_is_not_shipped_while_its_paper_is_held(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    title = "Wireless channel estimation with transformers"
    copy = dataclasses.replace(world.arxiv["arxiv:2310.18948"], ids=frozenset({"arxiv:2401.00001"}), title=title,
                               authors=world.crossref["doi:10.1234/ye"].authors, year=2024)  # fmt: skip
    world.arxiv["arxiv:2401.00001"] = copy
    world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, copy.ids, title, 2024))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = tree(workdir / "output")
    assert [k for k in before if k.startswith(YE)] == [f"{YE}/Ye2024-WirelessChannel.bib"]
    world.crossref_down = True
    assert cli.main([]) == 3
    assert tree(workdir / "output") == before
    items = json.loads((workdir / "state/report.json").read_text())["events"]["items"]
    assert ["pending", YE, "arxiv:2401.00001", "pending:registry"] in items


def test_the_module_runs_as_a_program(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("sys.argv", ["citeforge", "--help"])
    with pytest.raises(SystemExit) as stop:
        runpy.run_module("citeforge", run_name="__main__")
    assert stop.value.code == 0 and "identify" in capsys.readouterr().out


def test_institutions_shown_by_certain_works_settle_an_openalex_only_one(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    away = "https://ror.org/02nr0ka47"
    here = person("Gabriel Spadon", SPADON_ORCID, rors=(away,))
    for n in range(3):
        doi = f"doi:10.1234/bulk{n}"
        world.crossref[doi] = dataclasses.replace(world.crossref[doi], authors=(here,))
    doi, title = "doi:10.1234/oaonly", "Sea ice drift from vessel tracks"
    named = person("Gabriel Spadon", openalex="A5023888391", rors=(away,))
    world.crossref[doi] = cr(doi, title, (person("Gabriel Spadon"),), year=2023)
    oa = record(doi, "openalex:W9", title=title, authors=(named,), source=Source.OPENALEX, year=2023)
    world.openalex_claims.append(Claim(Source.OPENALEX, oa.ids, title, 2023, record=oa))
    install(monkeypatch, world)

    def rule() -> str:
        rows = [json.loads(line) for line in (workdir / "state/works.jsonl").read_text().splitlines()]
        return next(r["members"][SPADON]["rule"] for r in rows if r["work"]["key"] == doi)

    assert cli.main([]) == 0
    assert rule() == "openalex_affil"
    world.crossref["doi:10.1234/bulk0"] = dataclasses.replace(world.crossref["doi:10.1234/bulk0"], authors=(SP,))
    assert cli.main([]) == 0
    assert rule() == "openalex_affil"  # a doubt about a published work never undoes it
    shutil.rmtree(workdir / "state")
    shutil.rmtree(workdir / "output")
    assert cli.main([]) == 0
    assert rule() == "openalex_only"


def test_one_failed_lookup_of_a_new_work_marks_only_its_member(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    doi = "doi:10.1234/new"
    world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({doi}), "A new channel model", 2024))
    monkeypatch.setattr(crossref, "by_doi", lambda http, ids: Batch(
        {i: world.crossref[i] for i in ids if i in world.crossref}, frozenset(), frozenset(ids) - world.crossref.keys()
    ))  # fmt: skip
    assert cli.main([]) == 3
    assert (status(workdir, YE), status(workdir, SPADON)) == ("partial:registry", "complete")


def test_a_new_first_author_renames_the_file_and_the_report_says_so(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    doi = "doi:10.1234/ye"
    lead = person("Ana Lima")
    world.crossref[doi] = dataclasses.replace(world.crossref[doi], authors=(lead, *world.crossref[doi].authors))
    assert cli.main([]) == 0
    member = json.loads((workdir / "state/report.json").read_text())["members"][YE]
    assert member["renamed"] == [[doi, "Ye2024-WirelessChannel", "Lima2024-WirelessChannel"]]
    assert member["added"] == member["removed"] == []
    assert [p.name for p in (workdir / "output" / YE).iterdir()] == ["Lima2024-WirelessChannel.bib"]


@pytest.mark.parametrize(("per_year", "state"), [(2, "complete"), (1, "over_cap")])
def test_the_cap_counts_every_year_of_the_window(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, per_year: int, state: str
) -> None:
    install(monkeypatch, default_world())
    monkeypatch.setattr("citeforge.run.PER_YEAR_CAP", per_year)
    monkeypatch.setenv("CITEFORGE_MIN_YEAR", str(datetime.now(UTC).year - 3))
    world = default_world()
    year = datetime.now(UTC).year
    for n in range(8):
        doi = f"doi:10.1234/cap{n}"
        world.crossref[doi] = cr(doi, f"Harbour traffic survey number {n}", (YE_AUTHOR,), year=year)
        world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({doi}), world.crossref[doi].title, year))
    world.orcid_works[YE_ORCID] = world.orcid_works[YE_ORCID][1:]
    install(monkeypatch, world)
    assert cli.main([]) == (0 if state == "complete" else 3)
    assert status(workdir, YE) == state


def test_a_claim_from_the_first_year_of_the_window_is_counted(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    world.orcid_works[YE_ORCID] = [
        Claim(Source.ORCID, frozenset({f"doi:10.1234/w{year}"}), f"Work of {year}", year) for year in (2019, 2020)
    ]
    install(monkeypatch, world)
    cli.main([])
    items = json.loads((workdir / "state/report.json").read_text())["coverage"]["items"]
    assert [i["id"] for i in items if i["member"] == YE] == ["doi:10.1234/w2020"]


def test_two_groups_under_one_key_stop_the_run(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())
    real = works.build
    same = work(record("doi:10.1234/same"))
    monkeypatch.setattr(works, "build", lambda g, c: (same, real(g, c)[1]))
    assert cli.main([]) == 1
    assert not (workdir / "output").exists()


@pytest.mark.parametrize(("value", "kept"), [("1899", False), ("1900", True), ("next", True), ("after", False)])
def test_min_year_bounds(monkeypatch: pytest.MonkeyPatch, workdir: Path, value: str, kept: bool) -> None:
    raw = {"next": str(TODAY.year + 1), "after": str(TODAY.year + 2)}.get(value, value)
    args = cli.parser().parse_args([])
    env = {"CITEFORGE_MIN_YEAR": raw, "OPENALEX_API_KEY": "k"}
    if kept:
        assert run.Settings.from_args(args, env, TODAY).min_year == int(raw)
    else:
        with pytest.raises(run.ConfigError, match="is not a year"):
            run.Settings.from_args(args, env, TODAY)


def test_over_cap_keeps_the_last_run_whatever_this_one_found(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = tree(workdir / "output")
    world.orcid_works[SPADON_ORCID] = world.orcid_works[SPADON_ORCID][:-1]
    for n in range(8):
        doi = f"doi:10.1234/flood{n}"
        world.crossref[doi] = cr(doi, f"Flood of vessel papers volume {n}", (SP,), year=2023)
        world.orcid_works[SPADON_ORCID].append(Claim(Source.ORCID, frozenset({doi}), world.crossref[doi].title, 2023))
    monkeypatch.setattr("citeforge.run.PER_YEAR_CAP", 1)
    for _ in range(3):
        assert cli.main([]) == 3
        assert tree(workdir / "output") == before
    assert status(workdir, SPADON) == "over_cap"


def test_a_plan_with_a_problem_writes_nothing(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install(monkeypatch, default_world())
    monkeypatch.setattr("citeforge.publish.check", lambda files: ["a.bib: doi repeats b.bib"])
    assert cli.main([]) == 1
    assert "PlanError: a.bib: doi repeats b.bib" in capsys.readouterr().err
    assert not (workdir / "output").exists() and not (workdir / "state").exists()


def test_the_report_explains_each_claim_that_did_not_ship(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    reviewed, rejected, dead = "doi:10.1234/reviewed", "doi:10.1234/rejected", "doi:10.1234/dead"
    world.crossref[reviewed] = cr(
        reviewed, "Graph networks for ship trajectory forecasts at sea", (person("Xiang Ye"),)
    )
    world.crossref[rejected] = cr(rejected, "Sea ice in winter", (person("Xiang Ye", STRANGER_ORCID),))
    titles = {reviewed: "Graph neural networks for vessel trajectory forecasting", rejected: "Sea ice in winter",
              dead: "A paper that was never registered"}  # fmt: skip
    world.orcid_works[YE_ORCID] += [Claim(Source.ORCID, frozenset({d}), t, 2024) for d, t in titles.items()]
    install(monkeypatch, world)
    monkeypatch.setattr(doiorg, "agency", lambda http, ids: Result(Fetch.OK, dict.fromkeys(ids)))
    assert cli.main([]) == 0
    coverage = json.loads((workdir / "state/report.json").read_text())["coverage"]
    assert {i["id"]: i["reason"] for i in coverage["items"] if i["member"] == YE} == {
        reviewed: "doi_review", rejected: "reject:orcid_contra", dead: "doi_dead",
    }  # fmt: skip


def test_the_markdown_lists_five_items_and_counts_the_rest(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())
    assert cli.main([]) == 0
    lines = (workdir / "run/report.md").read_text().splitlines()
    added = lines.index(next(line for line in lines if line.startswith("### Added")))
    assert lines[added] == "### Added (3)" and lines[added + 5] == ""  # the website member is listed on its own
    assert not [line for line in lines if line.startswith("### Members not complete")]
    report = json.loads((workdir / "run/report.json").read_text())
    report["review"] = [
        {"member": YE, "id": f"doi:10.1234/{n}", "rule": "no_year", "title": f"T{n}"} for n in range(7)
    ]  # fmt: skip
    text = markdown(report)
    assert "### Review (7)" in text and "T4" in text and "T5" not in text and "- and 2 more" in text


BIRCH, ALDER = "Ye (4OQaVGUAAAAJ)", MATWIN


def _pair(world: World, paper: str, copy: str, *, title: str = "Learning how ice moves") -> None:
    """A paper of Xiang Ye and Stan Matwin whose arXiv copy, under another title, only the paper's record names."""
    authors = (YE_AUTHOR, MW)
    world.crossref[paper] = cr(paper, "Sea ice kinematics from drifting buoys", authors,
                               relations=frozenset({(Rel.HAS_PREPRINT, copy)}))  # fmt: skip
    world.arxiv[copy] = Record(Source.ARXIV, frozenset({copy}), Kind.PREPRINT, "arxiv", title, authors, year=2024)


def _dblp(key: str, title: str, *ids: str) -> Claim:
    r = Record(Source.DBLP, frozenset({key, *ids}), Kind.INPROCEEDINGS, "inproceedings", title, (YE_AUTHOR, MW),
               year=2024, container=("ICE",))  # fmt: skip
    return Claim(Source.DBLP, r.ids, title, 2024, record=r)


def _fail(monkeypatch: pytest.MonkeyPatch, world: World, doi: str) -> None:
    def by_doi(http: Http, ids: Sequence[str]) -> Batch:
        found = {i: world.crossref[i] for i in ids if i in world.crossref and i != doi}
        return Batch(found, frozenset(ids) - found.keys() - {doi}, frozenset({doi}) & set(ids))

    monkeypatch.setattr(crossref, "by_doi", by_doi)


def bibs(root: Path) -> dict[str, bytes]:
    return {k: v for k, v in tree(root / "output").items() if k.endswith(".bib")}


def test_a_held_paper_costs_another_member_no_file(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    paper, copy, key = "doi:10.1234/ice", "arxiv:2401.00007", "dblp:conf/ice/YeM24"
    _pair(world, paper, copy)
    world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({paper}), world.crossref[paper].title, 2024))
    world.crossref[paper] = dataclasses.replace(world.crossref[paper], authors=(YE_AUTHOR,))
    world.dblp_claims["m/StanMatwin"] = [_dblp(key, "Learning how ice moves")]
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = bibs(workdir)
    assert any(k.startswith(f"{ALDER}/") for k in before)
    world.dblp_claims["m/StanMatwin"] = [_dblp(key, "Learning how ice moves", copy)]
    _fail(monkeypatch, world, paper)
    for _ in range(3):
        assert cli.main([]) == 3
        assert bibs(workdir) == before
    assert status(workdir, ALDER) == status(workdir, BIRCH) == "partial:registry"


def test_a_copy_two_papers_name_stays_with_the_held_one(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    copy = "arxiv:2401.00007"
    papers = ("doi:10.1234/ice-a", "doi:10.1234/ice-b")
    for n, doi in enumerate(papers):
        _pair(world, doi, copy)
        world.crossref[doi] = dataclasses.replace(world.crossref[doi], title=f"Ice drift from {('buoys', 'radar')[n]}")
        world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({doi}), world.crossref[doi].title, 2024))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = bibs(workdir)
    for doi in papers:
        _fail(monkeypatch, world, doi)
        assert cli.main([]) == 3
        assert bibs(workdir) == before


def test_a_failed_listing_never_trades_a_paper_for_its_copy(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    csv = INPUT.replace(f"4OQaVGUAAAAJ,,{YE_ORCID}", f"4OQaVGUAAAAJ,https://dblp.org/pid/7/7,{YE_ORCID}")
    (workdir / "data/input.csv").write_text(csv, encoding="utf-8")
    world = default_world()
    paper, copy, title = "doi:10.5281/thesis.7", "arxiv:2401.00007", "Sea ice kinematics from drifting buoys"
    _pair(world, paper, copy, title=title)
    issued = dataclasses.replace(world.crossref.pop(paper), source=Source.DATACITE,
                                 relations=frozenset({(Rel.VERSION_OF, copy)}))  # fmt: skip
    world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({paper}), title, 2024))
    world.dblp_claims["7/7"] = [_dblp("dblp:journals/corr/abs-2401-00007", title, copy)]
    world.dblp_claims["m/StanMatwin"] = []
    install(monkeypatch, world)
    names = {"192/1659": "Gabriel Spadon", "m/StanMatwin": "Stan Matwin", "7/7": "Xiang Ye"}
    monkeypatch.setattr(
        dblp, "person", lambda h, p: Result(Fetch.OK, DblpPerson((names[p],), (), tuple(world.dblp_claims[p])))
    )
    monkeypatch.setattr(datacite, "by_doi", lambda h, ids: Batch(
        {i: issued for i in ids if i == paper}, frozenset(ids) - {paper}, frozenset()
    ))  # fmt: skip
    assert cli.main([]) == 0
    before = bibs(workdir)
    assert sum(b"kinematics" in v for v in before.values()) == 1
    real = orcid.record
    monkeypatch.setattr(
        orcid, "record", lambda h, o: Result(Fetch.FAILED, None, "http_error") if o == YE_ORCID else real(h, o)
    )
    for _ in range(3):
        assert cli.main([]) == 3
        assert bibs(workdir) == before
    assert removed(workdir, YE) == {}


def test_a_published_copy_moves_to_its_paper_even_when_the_paper_is_in_doubt(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    paper, copy, title = "doi:10.1234/ice", "arxiv:2401.00007", "Sea ice kinematics from drifting buoys"
    away = person("Xiang Ye", rors=("https://ror.org/02nr0ka47",), affiliations=("Elsewhere University",))
    _pair(world, paper, copy, title=title)
    later = dataclasses.replace(world.crossref.pop(paper), authors=(away,))
    world.arxiv[copy] = dataclasses.replace(world.arxiv[copy], authors=(person("Xiang Ye"),))
    world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({copy}), title, 2024))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    assert any(b"2401.00007" in v for k, v in bibs(workdir).items() if k.startswith(YE))
    world.crossref[paper] = later
    world.arxiv[copy] = dataclasses.replace(world.arxiv[copy], relations=frozenset({(Rel.PUBLISHED_AS, paper)}))
    for _ in range(3):
        assert cli.main([]) == 0
        (entry,) = [v for k, v in bibs(workdir).items() if k.startswith(YE) and b"kinematics" in v]
        assert b"10.1234/ice" in entry and b"2401.00007" in entry


def test_a_copy_of_a_paper_only_a_former_member_had_is_published(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    paper, copy = "doi:10.1234/ice", "arxiv:2401.00007"
    _pair(world, paper, copy)
    world.crossref[paper] = dataclasses.replace(world.crossref[paper], authors=(YE_AUTHOR,))
    world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({paper}), world.crossref[paper].title, 2024))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    left = INPUT.replace(f"{YE_ORCID},,true,", f"{YE_ORCID},,false,Left")
    (workdir / "data/input.csv").write_text(left, encoding="utf-8")
    world.dblp_claims["m/StanMatwin"].append(_dblp("dblp:conf/ice/YeM24", "Learning how ice moves", copy))
    _fail(monkeypatch, world, paper)
    assert cli.main([]) == 3
    assert any(b"2401.00007" in v for k, v in bibs(workdir).items() if k.startswith(MATWIN))


def test_an_over_cap_member_still_moves_to_the_paper_of_a_preprint(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    paper, copy, title = "doi:10.1234/ice", "arxiv:2401.00007", "Sea ice kinematics from drifting buoys"
    _pair(world, paper, copy, title=title)
    published = world.crossref.pop(paper)
    world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({copy}), title, 2024))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    world.crossref[paper] = published
    world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({paper}), title, 2024))
    monkeypatch.setattr("citeforge.run.PER_YEAR_CAP", 0)
    assert cli.main([]) == 3
    assert status(workdir, YE) == "over_cap"
    (entry,) = [v for k, v in bibs(workdir).items() if k.startswith(YE) and b"kinematics" in v]
    assert b"10.1234/ice" in entry


def test_a_preprint_one_member_keeps_waits_with_its_paper_for_the_whole_group(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    paper, copy, title = "doi:10.1234/ice", "arxiv:2401.00007", "Learning how ice moves"
    world.arxiv[copy] = Record(Source.ARXIV, frozenset({copy}), Kind.PREPRINT, "arxiv", title, (SP, MW), year=2024)
    world.orcid_works[SPADON_ORCID].append(Claim(Source.ORCID, frozenset({copy}), title, 2024))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = bibs(workdir)
    # the paper's record leaves Spadon out, and a failed lookup of another work of his holds his removals
    published = cr(paper, "Sea ice kinematics", (MW,), relations=frozenset({(Rel.HAS_PREPRINT, copy)}))
    world.crossref[paper] = published
    listed = _dblp("dblp:conf/ice/M24", published.title, paper)
    assert listed.record is not None
    record = dataclasses.replace(listed.record, authors=(MW,))
    world.dblp_claims["m/StanMatwin"] = [*world.dblp_claims["m/StanMatwin"], dataclasses.replace(listed, record=record)]
    _fail(monkeypatch, world, "doi:10.1234/bulk0")
    for _ in range(2):
        assert cli.main([]) == 3
        assert bibs(workdir) == before
    install(monkeypatch, world)
    assert cli.main([]) == 0
    group = [v for k, v in bibs(workdir).items() if k.startswith("a2i2") and b"2401.00007" in v]
    assert len(group) == 1 and b"10.1234/ice" in group[0]


def test_a_retraction_waits_for_a_member_whose_listing_is_down(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = bibs(workdir)
    gnn = "doi:10.1016/j.oceaneng.2024.117234"
    world.crossref[gnn] = dataclasses.replace(world.crossref[gnn], status=Status.RETRACTED)
    down = {"192/1659"}
    real = dblp.person
    monkeypatch.setattr(
        dblp, "person", lambda h, p: Result(Fetch.FAILED, None, "challenge") if p in down else real(h, p)
    )
    assert cli.main([]) == 3
    assert bibs(workdir) == before
    assert removed(workdir, SPADON) == removed(workdir, MATWIN) == {}
    down.clear()
    assert cli.main([]) == 0
    assert removed(workdir, SPADON) == removed(workdir, MATWIN) == {gnn: "status:retracted"}


def test_a_guard_that_holds_month_after_month_leaves_the_state_as_it_was(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    world.orcid_works[SPADON_ORCID] = world.orcid_works[SPADON_ORCID][:1]
    assert cli.main([]) == 0
    assert cli.main([]) == 3
    held = (workdir / "state/works.jsonl").read_bytes()
    assert cli.main([]) == 3
    assert (workdir / "state/works.jsonl").read_bytes() == held


def _maritime_doi(world: World) -> Claim:
    """The DOI of the paper DBLP lists by its own key alone, as ORCID would claim it."""
    doi, title = "doi:10.1234/kdd23", "Maritime traffic graphs at scale"
    world.crossref[doi] = cr(doi, title, (SP, MW), year=2023, container=("Proceedings of KDD",))
    return Claim(Source.ORCID, frozenset({doi}), title, 2023)


def _maritime(root: Path) -> list[bytes]:
    return [v for k, v in bibs(root).items() if k.startswith(SPADON) and b"Maritime traffic" in v]


def test_a_new_doi_waits_while_the_listing_that_had_the_paper_is_down(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = bibs(workdir)
    claim = _maritime_doi(world)
    world.orcid_works[SPADON_ORCID].append(claim)
    world.dblp_challenge = True
    for _ in range(2):
        assert cli.main([]) == 3
        assert bibs(workdir) == before
    report = json.loads((workdir / "state/report.json").read_text())
    reasons = {i["id"]: i["reason"] for i in report["coverage"]["items"]}
    assert reasons[min(claim.ids)] == "pending:same_title"
    world.dblp_challenge = False
    monkeypatch.setattr(crossref, "search", lambda *a: Result(Fetch.OK, (world.crossref[min(claim.ids)],)))
    assert cli.main([]) == 0
    (entry,) = _maritime(workdir)
    assert b"10.1234/kdd23" in entry


@pytest.mark.parametrize("why", ["failed", "deferred"])
@pytest.mark.parametrize("first", ["dblp", "doi"])
def test_a_title_search_that_did_not_run_ships_no_second_file(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, why: str, first: str
) -> None:
    world = default_world()
    claim, later = _maritime_doi(world), world.dblp_claims
    if first == "doi":
        world.orcid_works[SPADON_ORCID].append(claim)
        world.dblp_claims = {pid: claims[1:] for pid, claims in later.items()}
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = bibs(workdir)
    assert len(_maritime(workdir)) == 1
    world.dblp_claims = later
    if first == "dblp":
        world.orcid_works[SPADON_ORCID].append(claim)
    with monkeypatch.context() as patch:
        if why == "failed":
            patch.setattr(crossref, "search", lambda *a: Result(Fetch.FAILED, None, "down"))
        else:
            patch.setattr(Http, "can_spend", lambda self: False)
        assert cli.main([]) == (3 if why == "failed" else 0)
    assert bibs(workdir) == before
    monkeypatch.setattr(crossref, "search", lambda *a: Result(Fetch.OK, (world.crossref[min(claim.ids)],)))
    assert cli.main([]) == 0
    (entry,) = _maritime(workdir)
    assert b"10.1234/kdd23" in entry


def test_a_failed_listing_does_not_strip_the_preprint_from_a_paper(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    claim, copy = _maritime_doi(world), "arxiv:2306.00007"
    paper = world.crossref[min(claim.ids)]
    named = frozenset({(Rel.PUBLISHED_AS, min(claim.ids))})  # by the arXiv record alone
    world.arxiv[copy] = Record(
        Source.ARXIV, frozenset({copy}), Kind.PREPRINT, "arxiv", paper.title, (SP, MW), year=2023, relations=named
    )
    world.orcid_works[SPADON_ORCID].append(Claim(Source.ORCID, frozenset({copy}), paper.title, 2023))
    (listed, *others) = world.dblp_claims["m/StanMatwin"]
    assert listed.record is not None
    record = dataclasses.replace(listed.record, ids=listed.ids | claim.ids)
    listed = dataclasses.replace(listed, ids=record.ids, record=record)
    world.dblp_claims = {pid: [listed, *others] for pid in world.dblp_claims}
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = bibs(workdir)
    assert b"2306.00007" in _maritime(workdir)[0]
    monkeypatch.setattr(orcid, "record", lambda http, o: Result(Fetch.FAILED, None, "http_error"))
    assert cli.main([]) == 3
    assert bibs(workdir) == before


def test_a_work_under_review_does_not_hold_every_other_removal(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    title = world.dblp_claims["192/1659"][0].title
    found = Record(Source.OPENALEX, frozenset({"openalex:W9"}), Kind.ARTICLE, "article", title, (SP_OA, MW), year=2023)
    world.openalex_claims.append(Claim(Source.OPENALEX, found.ids, title, 2023, record=found))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = bibs(workdir)
    assert len(_maritime(workdir)) == 1
    # DBLP drops the paper, which leaves an OpenAlex record alone to review, and ORCID drops another one
    world.dblp_claims = {pid: claims[1:] for pid, claims in world.dblp_claims.items()}
    world.orcid_works[SPADON_ORCID] = [c for c in world.orcid_works[SPADON_ORCID] if "doi:10.1234/bulk0" not in c.ids]
    assert cli.main([]) == 0
    assert bibs(workdir) == before
    assert cli.main([]) == 0
    assert status(workdir, SPADON) == "complete"
    assert removed(workdir, SPADON) == {"doi:10.1234/bulk0": "missing"}


def test_a_search_past_the_budget_ships_no_second_file_after_an_outage(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    claim = _maritime_doi(world)
    world.orcid_works[SPADON_ORCID].append(claim)
    install(monkeypatch, world)
    monkeypatch.setattr(crossref, "search", lambda *a: Result(Fetch.OK, (world.crossref[min(claim.ids)],)))
    assert cli.main([]) == 0
    before = bibs(workdir)
    world.dblp_challenge = True  # the DOI goes on without its DBLP key
    assert cli.main([]) == 3
    world.dblp_challenge = False
    monkeypatch.setattr(Http, "can_spend", lambda self: False)
    assert cli.main([]) == 0
    assert bibs(workdir) == before


@pytest.mark.parametrize("by", [SPADON_ORCID, YE_ORCID])
def test_a_search_that_missed_runs_again_once_anyone_lists_the_doi(
    workdir: Path, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    claim = _maritime_doi(world)
    world.orcid_works[by].append(claim)
    hits: list[Record] = []
    monkeypatch.setattr(crossref, "search", lambda *a: Result(Fetch.OK, tuple(hits)))
    assert cli.main([]) == 0
    state = (workdir / "state/works.jsonl").read_bytes()
    assert cli.main([]) == 0
    assert (workdir / "state/works.jsonl").read_bytes() == state
    hits.append(world.crossref[min(claim.ids)])
    assert cli.main([]) == 0
    assert len(_maritime(workdir)) == 1


def test_the_roster_size_reaches_the_request_budget(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, default_world())
    sizes: list[int] = []

    def http(*args: Any, members: int, **kw: Any) -> Http:
        sizes.append(members)
        return Http(*args, members=members, **kw)

    monkeypatch.setattr(cli, "Http", http)
    assert cli.main([]) == 0
    assert sizes == [3]


def test_a_listing_that_gains_a_doi_moves_its_file_while_another_listing_is_down(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    title, doi, key = "Maritime traffic graphs at scale", "doi:10.1234/kdd23", "dblp:conf/kdd/SpadonM23"
    world.crossref[doi] = cr(doi, title, (SP, MW), year=2023, container=("Proceedings of KDD",))
    for pid in ("192/1659", "m/StanMatwin"):
        conf, gnn = world.dblp_claims[pid]
        assert conf.record is not None
        moved = dataclasses.replace(conf.record, ids=conf.ids | {doi})
        world.dblp_claims[pid] = [dataclasses.replace(conf, ids=moved.ids, record=moved), gnn]
    monkeypatch.setattr(orcid, "record", lambda http, o: Result(Fetch.FAILED, None, "http_error"))
    assert cli.main([]) == 3
    assert status(workdir, SPADON) == "partial:orcid"
    assert removed(workdir, SPADON) == {key: f"merged_into:{doi}"}
    (entry,) = [v for k, v in bibs(workdir).items() if k.startswith(SPADON) and b"Maritime traffic" in v]
    assert b"10.1234/kdd23" in entry


def _paper_and_copy(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[World, str, str]:
    """A DataCite paper only ORCID lists, and its preprint, which DBLP lists too; the paper's record links them."""
    csv = INPUT.replace(f"4OQaVGUAAAAJ,,{YE_ORCID}", f"4OQaVGUAAAAJ,https://dblp.org/pid/7/7,{YE_ORCID}")
    (workdir / "data/input.csv").write_text(csv, encoding="utf-8")
    world = default_world()
    paper, copy, title = "doi:10.4230/lipics.ice.7", "arxiv:2401.00007", "Sea ice kinematics from drifting buoys"
    _pair(world, paper, copy, title=title)
    issued = dataclasses.replace(world.crossref.pop(paper), source=Source.DATACITE,
                                 relations=frozenset({(Rel.VERSION_OF, copy)}))  # fmt: skip
    world.orcid_works[YE_ORCID].append(Claim(Source.ORCID, frozenset({paper}), title, 2024))
    world.dblp_claims["7/7"] = [_dblp("dblp:journals/corr/abs-2401-00007", title, copy)]
    install(monkeypatch, world)
    names = {"192/1659": "Gabriel Spadon", "m/StanMatwin": "Stan Matwin", "7/7": "Xiang Ye"}
    monkeypatch.setattr(
        dblp, "person", lambda h, p: Result(Fetch.OK, DblpPerson((names[p],), (), tuple(world.dblp_claims[p])))
    )
    monkeypatch.setattr(datacite, "by_doi", lambda h, ids: Batch(
        {i: issued for i in ids if i == paper}, frozenset(ids) - {paper}, frozenset()
    ))  # fmt: skip
    return world, paper, copy


def test_a_paper_its_listing_drops_waits_a_run_before_its_preprint_replaces_it(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, paper, copy = _paper_and_copy(workdir, monkeypatch)
    assert cli.main([]) == 0
    before = bibs(workdir)
    listed = world.orcid_works[YE_ORCID].pop()
    assert cli.main([]) == 0
    assert bibs(workdir) == before
    assert status(workdir, YE) == "complete"
    world.orcid_works[YE_ORCID].append(listed)
    assert cli.main([]) == 0  # back in time, so the count starts again
    world.orcid_works[YE_ORCID].pop()
    assert cli.main([]) == 0
    assert bibs(workdir) == before
    assert cli.main([]) == 0
    assert removed(workdir, YE) == {paper: f"merged_into:{copy}"}
    (entry,) = [v for k, v in bibs(workdir).items() if k.startswith(YE) and b"kinematics" in v]
    assert b"2401.00007" in entry and b"10.4230" not in entry


def test_a_dropped_paper_is_kept_for_as_long_as_another_lookup_of_its_member_fails(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, _, _ = _paper_and_copy(workdir, monkeypatch)
    assert cli.main([]) == 0
    before = bibs(workdir)
    world.orcid_works[YE_ORCID].pop()
    _fail(monkeypatch, world, "doi:10.1234/ye")
    for _ in range(4):
        assert cli.main([]) == 3
        assert bibs(workdir) == before
    assert status(workdir, YE) == "partial:registry"


def test_the_wait_for_a_dropped_paper_costs_a_co_author_no_file(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world, _, copy = _paper_and_copy(workdir, monkeypatch)
    key = "dblp:conf/ice/M24"
    world.dblp_claims["m/StanMatwin"] = [_dblp(key, "Learning how ice moves")]
    assert cli.main([]) == 0
    before = {k: v for k, v in bibs(workdir).items() if k.startswith((MATWIN, "a2i2"))}
    assert any(b"Learning how ice moves" in v for v in before.values())
    world.orcid_works[YE_ORCID].pop()
    world.dblp_claims["m/StanMatwin"] = [_dblp(key, "Learning how ice moves", copy)]
    assert cli.main([]) == 0
    assert {k: v for k, v in bibs(workdir).items() if k.startswith((MATWIN, "a2i2"))} == before
    assert (removed(workdir, MATWIN), status(workdir, MATWIN)) == ({}, "complete")


def test_a_preprint_openalex_merged_away_is_followed_to_its_chapter(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = default_world()
    old, new = "doi:10.2139/ssrn.3607894", "doi:10.4324/9780429342677-16"
    byline = (person("Lucie Guibault"), SP_OA)
    paper = cr(old, "Copyright in the Public Interest: a disability framework", byline, kind=Kind.PREPRINT)
    world.crossref[old] = paper
    listed = record(old, "openalex:W31", title=paper.title, authors=byline, source=Source.OPENALEX, year=2024)
    world.openalex_claims.append(Claim(Source.OPENALEX, listed.ids, paper.title, 2024, record=listed))
    install(monkeypatch, world)
    assert cli.main([]) == 0
    chapter = cr(new, "Copyright in the public interest", byline, kind=Kind.INCOLLECTION, container=("Disability",))
    world.crossref[new] = chapter
    world.openalex_claims.pop()
    held = dataclasses.replace(listed, ids=frozenset({new, "openalex:W32"}), title=chapter.title)
    world.openalex_holds |= {old: held, new: held}
    (name,) = [k for k, v in bibs(workdir).items() if k.startswith(SPADON) and b"ssrn.3607894" in v]
    assert cli.main([]) == 0
    assert removed(workdir, SPADON) == {old: f"merged_into:{new}"}
    for _ in range(3):
        assert b"9780429342677-16" in bibs(workdir)[name]
        assert not any(b"ssrn.3607894" in v for v in bibs(workdir).values())
        assert cli.main([]) == 0


def test_a_failed_lookup_of_a_lost_work_holds_its_member(workdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = default_world()
    install(monkeypatch, world)
    assert cli.main([]) == 0
    before = bibs(workdir)
    world.orcid_works[SPADON_ORCID] = [c for c in world.orcid_works[SPADON_ORCID] if "bulk0" not in min(c.ids)]
    monkeypatch.setattr(openalex, "works_holding", lambda http, ids: Batch({}, frozenset(), frozenset(ids)))
    for _ in range(3):
        assert cli.main([]) == 3
        assert bibs(workdir) == before
    assert status(workdir, SPADON) == "partial:openalex"
