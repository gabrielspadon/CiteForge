import io
import json
import logging
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from citeforge import cli, log
from citeforge.http import CIRCUIT_FAILURES, HOSTS
from citeforge.sources import crossref, openalex
from tests.conftest import json_response, make_http
from tests.test_run import workdir  # noqa: F401

CROSSREF = HOSTS["api.crossref.org"]
OPENALEX = HOSTS["api.openalex.org"]


@pytest.fixture
def seen(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO, logger="citeforge")
    return lambda: [getattr(r, "fields") for r in caplog.records if r.name == "citeforge"]  # noqa: B009


def test_a_failed_source_is_retried_then_failed_then_skipped(seen) -> None:
    http = make_http(lambda _: json_response({}, 503))
    for _ in range(CIRCUIT_FAILURES + 1):
        http.get(CROSSREF, "/works/10.1000/a%20b")
    lines = seen()
    assert [f["outcome"] for f in lines[:4]] == ["retried", "retried", "retried", "failed"]
    assert {f["source"] for f in lines} == {"crossref"}
    assert {f["query"] for f in lines} == {"/works/10.1000/a b"}
    assert lines[3]["reason"] == "http_error" and lines[3]["status"] == 503
    assert [f["outcome"] for f in lines].count("down") == 1
    assert lines[-1]["outcome"] == "skipped" and lines[-1]["detail"] == "circuit after 503"


def test_a_lost_connection_names_its_exception_and_never_the_key(seen) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {request.url}")

    make_http(refuse, keys={OPENALEX.name: "s3cret"}).get(OPENALEX, "/works", {"filter": "doi:10.1000/x"})
    failed = seen()[-1]
    assert failed["source"] == "openalex" and "doi:10.1000/x" in failed["query"]
    assert failed["detail"].startswith("ConnectError: refused")
    assert "s3cret" not in str(seen())


def test_an_absent_record_and_a_bad_retry_after_are_logged(seen) -> None:
    make_http(lambda _: json_response({}, 404)).get(CROSSREF, "/works/10.1000/gone")
    assert seen()[-1]["outcome"] == "not_found"
    replies = iter([json_response({}, 503, {"retry-after": "soon"}), json_response({})])
    make_http(lambda _: next(replies)).get(CROSSREF, "/works/10.1000/late")
    assert [f["reason"] for f in seen()[1:]] == ["bad_retry_after", "http_error"]


def test_an_unreadable_crossref_reply_names_its_dois(seen) -> None:
    batch = crossref.by_doi(make_http(lambda _: json_response({"status": "failed"})), ["doi:10.1000/x"])
    assert batch.failed == {"doi:10.1000/x"}
    (line,) = seen()
    assert (line["source"], line["reason"]) == ("crossref", "parse_error")
    assert "10.1000/x" in line["query"] and line["detail"] == "not a Crossref work response"


def test_an_unusable_openalex_work_is_named(seen) -> None:
    page = {"results": [{"doi": "https://doi.org/10.1000/x"}, {"id": "https://openalex.org/W1"}], "meta": {}}
    res = openalex.list_works(make_http(lambda _: json_response(page)), ["A1"], 2020)
    assert res.value == ()
    assert [(f["outcome"], f["query"]) for f in seen()] == [
        ("skipped", "https://doi.org/10.1000/x"),
        ("skipped", "https://openalex.org/W1"),
    ]


def test_text_and_json_lines() -> None:
    text, lines = io.StringIO(), io.StringIO()
    with log.to_stream(text, as_json=False), log.to_stream(lines, as_json=True):
        log.note("failed", "crossref", "a\nb", "timeout", member=None, status=503)
        log.logger.info("plain")
    log.note("failed", "crossref", "later", "timeout")
    assert text.getvalue().splitlines()[0].endswith(r'WARNING crossref failed reason=timeout status=503 query="a\nb"')
    first, second = map(json.loads, lines.getvalue().splitlines())
    assert first | {"t": ""} == {
        "t": "",
        "level": "WARNING",
        "source": "crossref",
        "outcome": "failed",
        "reason": "timeout",
        "status": 503,
        "query": "a\nb",
    }
    assert second["message"] == "plain"
    assert log.logger.level == logging.NOTSET


def test_the_package_is_quiet_until_asked() -> None:
    code = "from citeforge.log import note; note('failed', 'crossref', 'q', 'timeout')"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, check=True)  # noqa: S603
    assert done.stdout == done.stderr == b""


@pytest.mark.parametrize(
    ("argv", "err"),
    [
        ([], ""),
        (["--verbose"], "WARNING crossref failed reason=timeout query=doi:10.1000/x\n"),
        (["--log-json"], '"reason": "timeout", "query": "doi:10.1000/x"}\n'),
        (["identify", "--verbose"], "WARNING crossref failed reason=timeout query=doi:10.1000/x\n"),
    ],
)
def test_the_command_logs_to_stderr_only_when_asked(
    argv: list[str],
    err: str,
    workdir: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def failing(_: object) -> int:
        log.note("failed", "crossref", "doi:10.1000/x", "timeout")
        return 3

    monkeypatch.setattr(cli, "build", failing)
    monkeypatch.setattr(cli, "_identify", failing)
    assert cli.main(argv) == 3
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.endswith(err) and bool(out.err) is bool(err)
