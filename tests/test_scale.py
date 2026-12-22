import cProfile
import dataclasses
import os
import pstats
import random
import subprocess
import sys
from pathlib import Path

import pytest

from citeforge import publish
from citeforge.model import EventKind
from tests.synthetic import Corpus, Outage, build, corpus, digest, serve

ROOT = Path(__file__).parents[1]


def _calls(c: Corpus, monkeypatch: pytest.MonkeyPatch) -> int:
    serve(monkeypatch, c)
    first = build(c)
    profile = cProfile.Profile()
    profile.runcall(build, c, first.state)
    return pstats.Stats(profile).total_calls  # type: ignore[attr-defined]


def test_work_grows_with_the_corpus_and_not_with_its_square(monkeypatch: pytest.MonkeyPatch) -> None:
    # function calls, unlike seconds, are the same on every machine
    small, large = (_calls(corpus(n), monkeypatch) for n in (40, 160))
    assert large < 4.5 * small


def test_every_unlinked_preprint_copy_joins_its_paper(monkeypatch: pytest.MonkeyPatch) -> None:
    c = corpus(40)
    serve(monkeypatch, c)
    result = build(c)
    counts = result.report["events"]["counts"]
    assert counts[EventKind.FUZZY_LINK] == len(c.arxiv) > 100
    assert not [k for k in result.state if k.startswith("arxiv:")]
    assert {m["status"] for m in result.report["members"].values()} == {"complete"}
    papers = sum(len(x) for x in c.dblp.values()) + len(c.crossref)
    assert len({p.name for p in result.files if p.suffix == ".bib"}) == papers


def test_the_output_does_not_depend_on_the_hash_seed() -> None:
    def seeded(seed: str) -> str:
        env = {**os.environ, "PYTHONHASHSEED": seed}
        command = [sys.executable, "-m", "tests.synthetic"]
        return subprocess.run(command, env=env, cwd=ROOT, capture_output=True, text=True, check=True).stdout  # noqa: S603

    assert seeded("1") == seeded("2") != ""


@pytest.mark.parametrize("seed", range(12))
def test_no_chain_of_outages_removes_a_file_or_leaves_a_trace(monkeypatch: pytest.MonkeyPatch, seed: int) -> None:
    rng = random.Random(seed)
    c = corpus(8, seed=seed)
    serve(monkeypatch, c)
    healthy = build(c)
    result = healthy
    for _ in range(5):
        share = rng.choice((0.1, 0.5, 1.0))
        down = Outage(
            frozenset(i for i in sorted(c.orcid | c.dblp) if rng.random() < share * rng.randrange(2)),
            frozenset(i for i in sorted(c.crossref | c.arxiv) if rng.random() < share),
        )
        serve(monkeypatch, c, down)
        result = build(c, result.state)
        assert result.exit_code == 3 and not result.stale
        assert {p: t for p, t in result.files.items() if p.suffix == ".bib"} == {
            p: t for p, t in healthy.files.items() if p.suffix == ".bib"
        }
    serve(monkeypatch, c)
    recovered = build(c, result.state)
    assert recovered.exit_code == 0 and recovered.files == healthy.files
    assert digest(build(c, recovered.state)) == digest(build(c, healthy.state))


def test_a_member_who_leaves_takes_no_file_from_anyone_else(monkeypatch: pytest.MonkeyPatch) -> None:
    c = corpus(6)
    serve(monkeypatch, c)
    before = build(c)
    gone = c.members[-1]
    after = build(dataclasses.replace(c, members=c.members[:-1]), before.state)
    kept = {p for p in before.files if p.suffix == ".bib" and p.parent != Path(gone.dirname)}
    assert {p for p in after.files if p.suffix == ".bib"} == kept
    assert not after.stale and publish.check(after.files) == []
