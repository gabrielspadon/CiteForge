"""The committed corpus and metadata agree with the code that maintains them."""

import re
import tomllib
from pathlib import Path

from citeforge import publish, roster, state
from citeforge.http import USER_AGENT

ROOT = Path(__file__).parents[1]


def test_the_committed_state_accounts_for_every_committed_file() -> None:
    rows = state.load(ROOT / "state")
    members = roster.load(ROOT / "data/input.csv")
    files = publish.plan(rows, members, roster.load_group(ROOT / "data/a2i2.csv", members))
    assert publish.check(files) == []
    on_disk = publish.on_disk(ROOT / "output")
    assert {p for p in files if p.suffix == ".bib"} <= on_disk
    # files of a person who left the roster stay until someone deletes them, so only current folders must match
    folders = {m.dirname for m in members}
    assert {p.stem for p in on_disk if p.parent.name in folders} <= {row.names.stem for row in rows.values()}
    lines = (ROOT / "state/works.jsonl").read_text(encoding="utf-8").removesuffix("\n").split("\n")
    assert [state.encode(rows[k]) for k in sorted(rows)] == lines


def test_the_version_is_the_same_everywhere_it_is_written() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert f'\nversion: "{version}"\n' in (ROOT / "CITATION.cff").read_text()
    assert re.findall(r"version   = \{(.+?)\}", (ROOT / "README.md").read_text()) == [version]
    assert USER_AGENT.startswith(f"CiteForge/{version.rpartition('.')[0]} ")
