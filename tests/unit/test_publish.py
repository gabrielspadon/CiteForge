import dataclasses
import io
from pathlib import Path

import pytest

from citeforge import identify, publish
from citeforge import report as report_module
from citeforge.http import Result
from citeforge.model import Claim, Decision, Fetch, Names, Source, Verdict
from citeforge.report import MARKDOWN_MAX, WEBSITE_DIR, markdown
from citeforge.sources.dblp import DblpPerson
from citeforge.sources.orcid import Affiliation, OrcidRecord
from citeforge.state import StateRow
from tests.factories import member, record, work

SP, MW = member(), member("Stan Matwin", "Matwin (rCoJeuYAAAAJ)", dblp=None)
OK = Decision(Verdict.ACCEPT, "authorship_orcid")


def row(doi: str, stem: str, **members: Decision) -> StateRow:
    w = dataclasses.replace(work(record(doi)), sources=frozenset({Source.CROSSREF, Source.ORCID}))
    return StateRow(w, Names(stem, stem.replace("-", ":")), {k.replace("_", " "): v for k, v in members.items()})


def state() -> dict[str, StateRow]:
    a = row("doi:10.1234/a", "Spadon2023-A", **{"Spadon (bfdGsGUAAAAJ)": OK, "Matwin (rCoJeuYAAAAJ)": OK})
    b = row("doi:10.1234/b", "Spadon2023-B", **{"Spadon (bfdGsGUAAAAJ)": Decision(Verdict.REVIEW, "openalex_only")})
    return {a.work.key: a, b.work.key: b}


def test_plan_and_check() -> None:
    files = publish.plan(state(), [SP, MW], [MW])
    assert set(files) == {
        Path("Spadon (bfdGsGUAAAAJ)/Spadon2023-A.bib"),
        Path("Matwin (rCoJeuYAAAAJ)/Spadon2023-A.bib"),
        Path("a2i2/Spadon2023-A.bib"),
        publish.SUMMARY,
        publish.BASELINE,
    }
    assert files[publish.SUMMARY].splitlines()[1] == "output/Matwin (rCoJeuYAAAAJ)/Spadon2023-A.bib,2,0,1,0,1,0,0,0,0"
    assert '"total": 3' in files[publish.BASELINE]
    assert publish.check(files) == []


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda f, p: f.__setitem__(p, f[p].replace("  year", "  note = {x},\n  year")), "forbidden fields"),
        (lambda f, p: f.__setitem__(p, f[p].replace("Graph", "{Graph")), "unbalanced"),
        (lambda f, p: f.__setitem__(p, f[p].replace("Graph", "Gr\x07aph")), "control character"),
        (lambda f, p: f.__setitem__(Path("a2i2/Spadon2023-A.bib"), f[p].replace("2023}", "2024}")), "differs"),
        (lambda f, p: f.__setitem__(p.with_name("Spadon2023-C.bib"), f[p]), "doi repeats"),
        (
            lambda f, p: f.__setitem__(p.with_name("Spadon2023-C.bib"), f[p].replace("10.1234/a", "10.1234/c")),
            "ID repeats",
        ),
        (
            lambda f, p: f.__setitem__(p.with_name("spadon2023-a.bib"), f[p].replace("10.1234/a", "10.1234/z")),
            "collides",
        ),
        (lambda f, p: f.__setitem__(p, f[p][:-2]), "not a CiteForge"),
        (lambda f, p: f.pop(publish.BASELINE), "baseline.json"),
        (lambda f, p: f.pop(publish.SUMMARY), "summary.csv"),
        (lambda f, p: f.__setitem__(p.with_name("S" * 61 + ".bib"), f[p]), "name longer than 60"),
        (lambda f, p: f.__setitem__(p, f[p].replace("Gabriel Spadon", "{}")), "empty name in author"),
    ],
)
def test_check_catches_violations(mutate, message: str) -> None:
    files = publish.plan(state(), [SP, MW], [MW])
    mutate(files, Path("Spadon (bfdGsGUAAAAJ)/Spadon2023-A.bib"))
    assert any(message in p for p in publish.check(files))


def test_write_replaces_and_deletes_only_stale_files(tmp_path: Path) -> None:
    out = tmp_path / "output"
    (out / "Spadon (bfdGsGUAAAAJ)").mkdir(parents=True)
    (out / "Spadon (bfdGsGUAAAAJ)/Stale2019-X.bib").write_text("old")
    (out / "Spadon (bfdGsGUAAAAJ)/Hand2019-Y.bib").write_text("not ours")
    files = publish.plan(state(), [SP, MW], [MW])
    publish.write(out, files, [Path("Spadon (bfdGsGUAAAAJ)/Stale2019-X.bib")])
    assert not (out / "Spadon (bfdGsGUAAAAJ)/Stale2019-X.bib").exists()
    assert (out / "Spadon (bfdGsGUAAAAJ)/Hand2019-Y.bib").exists()
    written = {path: path.stat().st_mtime_ns for path in out.rglob("*.bib")}
    publish.write(out, files, [])
    assert {path: path.stat().st_mtime_ns for path in out.rglob("*.bib")} == written
    planned = {p for p in files if p.suffix == ".bib"}
    assert publish.on_disk(out) == planned | {Path("Spadon (bfdGsGUAAAAJ)/Hand2019-Y.bib")}
    assert set(publish.bib_paths(state(), [SP, MW], [MW])) == planned
    (out / "Spadon (bfdGsGUAAAAJ)/Hand2019-Y.bib").unlink()
    publish.write(out, publish.plan({}, [SP], []), planned)
    assert not (out / "Spadon (bfdGsGUAAAAJ)").exists()


def test_markdown_is_capped_on_a_whole_line(monkeypatch: pytest.MonkeyPatch) -> None:
    # the website member's changes are listed in full, so they are what can push the report past the cap
    added = [[f"doi:10.1/{n}" + "x" * 120, "S"] for n in range(500)]
    members = {WEBSITE_DIR: {"status": "complete", "added": added, "removed": [], "renamed": []}}
    report = {
        "run": {"exit_code": 0, "min_year": 2020, "registry_failed": []},
        "untracked": [],
        "sources": {},
        "members": members,
        "review": [],
        "excluded": {},
        "links": {},
        "coverage": {"claimed": 0, "emitted": 0, "unexplained": 0, "items": []},
        "events": {"counts": {}, "items": []},
    }
    text = markdown(report)
    notice = f"\n\nThe report was cut at {MARKDOWN_MAX} characters.\n"
    assert text.endswith(notice) and len(text) <= MARKDOWN_MAX
    monkeypatch.setattr(report_module, "MARKDOWN_MAX", 10**9)
    assert markdown(report).startswith(text.removesuffix(notice) + "\n")


def test_identify_proposals(monkeypatch: pytest.MonkeyPatch) -> None:
    lab = "https://ror.org/01e6qks80"
    candidate = "0000-0002-1825-0097"

    def claims(n: int, source: Source) -> tuple[Claim, ...]:
        return tuple(Claim(source, frozenset({f"doi:10.1234/{k}"}), "t", 2023) for k in range(n))

    monkeypatch.setattr(
        identify.dblp, "person", lambda h, p: Result(Fetch.OK, DblpPerson((), (candidate,), claims(4, Source.DBLP)))
    )
    monkeypatch.setattr(
        identify.orcid,
        "record",
        lambda h, o: Result(
            Fetch.OK,
            OrcidRecord("G", "S", None, (), (Affiliation(lab, "Dalhousie", "employment"),), claims(3, Source.ORCID)),
        ),
    )
    monkeypatch.setattr(
        identify.openalex, "authors_by_orcid", lambda h, o: Result(Fetch.OK, {candidate: ("A1234567",)})
    )
    (p,) = identify.propose([member()], None, frozenset({lab}))  # type: ignore[arg-type]
    assert p.accept and p.overlap == 3 and p.dblp_lists and p.openalex == ("A1234567",)
    out = io.StringIO()
    identify.print_table([p], out)
    assert out.getvalue().splitlines()[1].startswith("Spadon (bfdGsGUAAAAJ)\t0000-0002-1825-0097\tA1234567\ttrue\t3")
    (none,) = identify.propose([member(dblp=None)], None, frozenset({lab}))  # type: ignore[arg-type]
    assert not none.accept and none.note == "no ORCID candidate"


def test_write_never_prunes_through_a_symlinked_member_folder(tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "Keep2020-A.bib").write_text("@misc{k}\n", encoding="utf-8")
    output = tmp_path / "output"
    output.mkdir()
    (output / SP.dirname).symlink_to(outside, target_is_directory=True)
    publish.write(output, {}, [Path(SP.dirname) / "Keep2020-A.bib"])
    assert (outside / "Keep2020-A.bib").exists()
    assert publish.on_disk(output) == frozenset()


@pytest.mark.parametrize("found", [b"\xff\xfe not text", b"@misc{k}\r\n"])
def test_write_replaces_a_file_whose_bytes_differ(tmp_path: Path, found: bytes) -> None:
    path = tmp_path / "M (x)/A2023-B.bib"
    path.parent.mkdir()
    path.write_bytes(found)
    publish.write(tmp_path, {Path("M (x)/A2023-B.bib"): "@misc{k}\n"}, [])
    assert path.read_bytes() == b"@misc{k}\n"


@pytest.mark.parametrize(
    ("value", "balanced"),
    [("a {B} c", True), (r"a \{ c", True), (r"\\{x}", True), ("a {B", False), ("}{", False), (r"\}}", False)],
)
def test_brace_balance_skips_escaped_braces(value: str, balanced: bool) -> None:
    assert publish._balanced(value) is balanced
