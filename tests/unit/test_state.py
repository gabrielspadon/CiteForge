import dataclasses
import json
import os
import stat
from datetime import date
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from citeforge.model import Decision, Names, Rel, Source, Verdict
from citeforge.state import Searched, StateRow, atomic_write, decode, encode, load, save
from tests.factories import author, record, work


def row(doi: str) -> StateRow:
    r = record(
        f"doi:{doi}",
        "openalex:W1",
        authors=(author("José Müller", orcid="0000-0002-1825-0097", rors=("https://ror.org/01e6qks80",)),),
        relations=frozenset({(Rel.HAS_PREPRINT, "arxiv:2101.00001")}),
        container=("Ocean Engineering",),
    )
    eprint = record("arxiv:2101.00001", source=Source.ARXIV, primary_class="cs.LG")
    w = work(r, eprint=eprint, key=f"doi:{doi}")
    return StateRow(
        w,
        Names("Muller2023-GraphNeural", "Muller2023:GraphNeuralNetworksVessel"),
        {"Spadon (bfdGsGUAAAAJ)": Decision(Verdict.ACCEPT, "authorship_orcid", frozenset({"x"}))},
        {"Ye (4OQaVGUAAAAJ)": 1},
        {"dblp:conf/x/S23": Searched(("Graph networks", "muller", None), "doi:10.1/x ratio=0.90", date(2026, 6, 1))},
    )


def test_round_trip_and_sorted_atomic_save(tmp_path: Path) -> None:
    a, b = row("10.2/b"), row("10.1/a")
    assert decode(encode(a)) == a
    assert '"family": "Müller"' in encode(a)
    save(tmp_path, {b.work.key: b, a.work.key: a})
    lines = (tmp_path / "works.jsonl").read_text(encoding="utf-8").splitlines()
    assert [decode(line).work.key for line in lines] == ["doi:10.1/a", "doi:10.2/b"]
    assert load(tmp_path) == {"doi:10.1/a": b, "doi:10.2/b": a}
    assert not list(tmp_path.glob(".*tmp"))


def test_a_row_written_before_searches_were_kept_reads_with_none() -> None:
    old = json.loads(encode(row("10.1/a")))
    del old["searches"]
    assert decode(json.dumps(old)).searches == {}


def test_missing_state_is_empty(tmp_path: Path) -> None:
    assert load(tmp_path) == {}


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85", "\x1c", "\r"])
def test_a_line_separator_inside_a_value_does_not_split_its_row(tmp_path: Path, separator: str) -> None:
    a = row("10.1/a")
    school = f"Faculty{separator}of Science"
    a = dataclasses.replace(a, work=dataclasses.replace(a.work, primary=record("doi:10.1/a", school=school)))
    save(tmp_path, {a.work.key: a})
    assert load(tmp_path) == {a.work.key: a}


@given(
    title=st.text(max_size=40),
    year=st.none() | st.integers(1000, 2999),
    names=st.lists(st.tuples(st.text(max_size=8), st.text(min_size=1, max_size=8)), max_size=3),
    evidence=st.frozensets(st.text(max_size=8), max_size=3),
    missing=st.dictionaries(st.text(max_size=8), st.integers(0, 3), max_size=2),
)
def test_any_row_survives_a_round_trip_on_one_line(title, year, names, evidence, missing) -> None:
    r = record("doi:10.1/a", title=title, year=year, authors=tuple(author(f"{g} {f}") for g, f in names))
    before = StateRow(work(r), Names("A", "B"), {"M (x)": Decision(Verdict.REVIEW, "no_year", evidence)}, missing)
    line = encode(before)
    assert "\n" not in line and decode(line) == before


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("{not json}\n", "works.jsonl:1: unreadable state row"),
        ('\n{"work": {}}\n', "works.jsonl:2: unreadable state row"),
        (f"{encode(row('10.1/a'))}\n" * 2, "works.jsonl:2: work doi:10.1/a repeats"),
    ],
)
def test_a_damaged_state_file_stops_the_run_at_its_line(tmp_path: Path, text: str, message: str) -> None:
    (tmp_path / "works.jsonl").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load(tmp_path)


def test_an_abstract_never_reaches_the_state() -> None:
    r = record("doi:10.1/a")
    line = encode(StateRow(work(dataclasses.replace(r, abstract=b"\x01\x02\x03\x04")), Names("A", "B")))
    assert "abstract" not in line and decode(line).work.primary == r


def test_a_written_file_follows_the_umask_and_a_failed_write_leaves_nothing(tmp_path: Path) -> None:
    old = os.umask(0o027)
    try:
        atomic_write(tmp_path / "a/b.bib", "x\n")
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "a/b.bib").stat().st_mode) == 0o640
    with pytest.raises(UnicodeEncodeError):
        atomic_write(tmp_path / "a/b.bib", "\ud800")
    assert [p.name for p in (tmp_path / "a").iterdir()] == ["b.bib"]
    assert (tmp_path / "a/b.bib").read_text() == "x\n"
