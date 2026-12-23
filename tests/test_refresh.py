"""The steps of refresh.yml that push and merge the data, run against a local repository and a stand-in for gh."""

import os
import re
import subprocess
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/refresh.yml"
BOT = "41898282+github-actions[bot]@users.noreply.github.com"
BRANCH = f"data/refresh-{datetime.now(UTC):%Y-%m}"


def _step(name: str) -> str:
    step = re.split(r"\n {6}(?=\S)", WORKFLOW.read_text().split(f"- name: {name}\n")[1])[0]
    return textwrap.dedent(step.split("run: |\n")[1])


@pytest.mark.parametrize(
    ("earlier", "code", "branch", "asked"),
    [
        (None, "0", BRANCH, "create"),
        ((BOT, "data: monthly refresh"), "0", BRANCH, "edit"),
        ((BOT, "data: monthly refresh (partial)"), "3", BRANCH, "edit"),
        ((BOT, "data: monthly refresh"), "3", f"{BRANCH}-77", "create"),
        (("a@person", "Reject a namesake"), "0", f"{BRANCH}-77", "create"),
        ("unchanged", "0", None, None),
        ("gh fails", "0", BRANCH, None),
    ],
)
def test_the_data_of_a_run_is_pushed_beside_what_it_may_not_replace(
    tmp_path: Path, earlier: tuple[str, str] | str | None, code: str, branch: str | None, asked: str | None
) -> None:
    env = {"PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args: str, cwd: str = "clone") -> str:
        command = ["git", "-c", "user.name=x", "-c", "user.email=x@x", *args]
        return subprocess.run(command, cwd=tmp_path / cwd, env=env, check=True, capture_output=True, text=True).stdout  # noqa: S603

    def commit(text: str, message: str, who: str = "x@x") -> None:
        for folder in ("output", "state", "data"):
            (tmp_path / "clone" / folder).mkdir(exist_ok=True)
            (tmp_path / "clone" / folder / "file").write_text(text)
        git("add", ".")
        git("commit", "-qm", message, f"--author=x <{who}>")

    git("init", "-q", "--bare", "-b", "main", "origin.git", cwd=".")
    git("clone", "-q", "origin.git", "clone", cwd=".")
    git("switch", "-qc", "main")
    commit("main", "start")
    git("push", "-q", "origin", "main")
    if isinstance(earlier, tuple):
        git("switch", "-qc", "earlier")
        commit("earlier", earlier[1], earlier[0])
        git("push", "-q", "origin", f"earlier:{BRANCH}")
        git("switch", "-q", "main")
    git("update-ref", "-d", f"refs/remotes/origin/{BRANCH}")
    if earlier != "unchanged":
        (tmp_path / "clone/output/file").write_text("this run")
    gh = tmp_path / "bin/gh"
    gh.parent.mkdir()
    listed = (
        "exit 1" if earlier == "gh fails" else f"case $* in *'--head {BRANCH} '*) echo {'5' if earlier else ''};; esac"
    )
    gh.write_text(f'#!/bin/bash\necho "$@" >> {tmp_path}/asked\n[[ $2 != list ]] || {{ {listed}; }}\n')
    gh.chmod(0o755)
    before = git("rev-parse", BRANCH, cwd="origin.git") if isinstance(earlier, tuple) else ""
    done = subprocess.run(  # noqa: S603
        ["bash", "-c", _step("Open the data pull request")],  # noqa: S607
        cwd=tmp_path / "clone",
        env={**env, "CODE": code, "GITHUB_RUN_ID": "77", "GITHUB_OUTPUT": str(tmp_path / "outputs")},
        capture_output=True,
        text=True,
    )
    assert (done.returncode == 0) == (earlier != "gh fails"), done.stderr
    calls = [line.split()[1] for line in (tmp_path / "asked").read_text().splitlines()]
    assert calls[1:] == (["list", asked] if asked else ["list"] if branch else [])
    if branch is not None:
        assert git("show", f"{branch}:output/file", cwd="origin.git") == "this run"
    if done.returncode == 0:
        told = (tmp_path / "outputs").read_text() if branch else ""
        assert told == (f"branch={branch}\nhead={git('rev-parse', branch, cwd='origin.git')}" if branch else "")
        assert (tmp_path / "outputs").exists() == bool(branch)
    if before and branch != BRANCH:
        assert git("rev-parse", BRANCH, cwd="origin.git") == before


@pytest.mark.parametrize(
    ("replies", "merged"),
    [
        (["success"], True),
        (["", "", "success"], True),
        (["exit 1", "success"], True),
        (["failure"], False),
        (["cancelled"], False),
        ([""], False),
    ],
)
def test_a_refresh_is_merged_only_after_its_tests_pass(tmp_path: Path, replies: list[str], merged: bool) -> None:
    lines = "\n".join(
        f"{n}) {reply if reply.startswith('exit') else f'echo {reply}'};;" for n, reply in enumerate(replies)
    )
    stand_ins = {
        "gh": f"""echo "$GH_TOKEN $*" >> {tmp_path}/asked
[[ $1 == run ]] || exit 0
n=$(cat {tmp_path}/n 2>/dev/null || echo 0); echo $((n + 1)) > {tmp_path}/n
case $n in
{lines}
esac""",
        "sleep": "",
    }
    for name, body in stand_ins.items():
        (tmp_path / name).write_text(f"#!/bin/bash\n{body}\n")
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(  # noqa: S603
        ["bash", "-c", _step("Merge a complete refresh once its tests pass")],  # noqa: S607
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "BOT_TOKEN": "bot",
            "GH_TOKEN": "job",
            "BRANCH": BRANCH,
            "HEAD": "abc",
        },
        capture_output=True,
        text=True,
    )
    asked = (tmp_path / "asked").read_text().splitlines()
    assert (done.returncode == 0) == merged, done.stderr
    assert all("--commit abc" in line for line in asked if line.startswith("job run"))
    assert [line for line in asked if "merge" in line] == (
        [f"bot pr merge {BRANCH} --squash --match-head-commit abc"] if merged else []
    )
