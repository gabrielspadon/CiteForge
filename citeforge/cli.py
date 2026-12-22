import argparse
import os
import sys
import traceback
from collections.abc import Sequence
from contextlib import closing, nullcontext
from datetime import UTC, datetime

import httpx

from citeforge import curated as curated_mod
from citeforge import identify, log, publish, report, roster, state
from citeforge.http import Http
from citeforge.run import ConfigError, Settings, run


def parser() -> argparse.ArgumentParser:
    out = argparse.ArgumentParser(prog="citeforge", description="Build per-author BibTeX from open registries.")
    out.add_argument("--input", default="data/input.csv")
    out.add_argument("--output", default="output")
    out.add_argument("--verbose", action="store_true", help="log failed, retried and skipped lookups to stderr")
    out.add_argument("--log-json", action="store_true", help="the same log as one JSON object a line")
    out.set_defaults(command="build", group="data/a2i2.csv", curated="data/curated.toml", state="state", run="run")
    sub = out.add_subparsers(dest="command")
    ident = sub.add_parser("identify", help="print ORCID and OpenAlex proposals for the roster; writes nothing")
    ident.add_argument("--input", default=argparse.SUPPRESS)
    ident.add_argument("--verbose", action="store_true", default=argparse.SUPPRESS)
    ident.add_argument("--log-json", action="store_true", default=argparse.SUPPRESS)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ns = parser().parse_args(argv)
    with log.to_stream(sys.stderr, ns.log_json) if ns.verbose or ns.log_json else nullcontext():
        return _main(ns)


def _main(ns: argparse.Namespace) -> int:
    # identify reads one author filter per ORCID, which OpenAlex serves without a key
    keyless = ns.command == "identify"
    try:
        settings = Settings.from_args(ns, os.environ, datetime.now(UTC).date(), keyless=keyless)
        return _identify(settings) if keyless else build(settings)
    except (roster.RosterError, curated_mod.CuratedError, ConfigError) as exc:
        print(f"citeforge: {exc}", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        return 1


def _identify(settings: Settings) -> int:
    members = roster.load(settings.input, strict=False)
    lab = curated_mod.load(settings.curated).lab_rors
    keys = {"api.openalex.org": settings.openalex_key}
    with open(os.devnull, "w", encoding="utf-8") as sink, closing(Http(sink, keys, members=len(members))) as http:
        proposals = identify.propose(members, http, lab)
    identify.print_table(proposals, sys.stdout)
    return 3 if any(p.failed for p in proposals) else 0


def build(settings: Settings, transport: httpx.BaseTransport | None = None) -> int:
    """Run the pipeline and write output, report and state; every input is checked before the first request."""
    members = roster.load(settings.input)
    group = roster.load_group(settings.group, members)
    curated = curated_mod.load(settings.curated)
    curated.check_members(members)
    previous = state.load(settings.state)
    begun = state.begun(settings.state)
    kept = report.works_kept(settings.state)
    # a lost state/ starts over, but a cut one would take the names and holds of the missing works with it
    if begun is None and kept not in (None, len(previous)) and (settings.state / state.STATE_FILE).exists():
        raise ValueError(f"{settings.state / state.STATE_FILE} holds {len(previous)} of {kept} works; restore it")
    existing = publish.on_disk(settings.output)
    settings.run.mkdir(parents=True, exist_ok=True)
    keys = {"api.openalex.org": settings.openalex_key}
    with (
        (settings.run / "requests.jsonl").open("w", encoding="utf-8") as sink,
        closing(Http(sink, keys, transport=transport, members=len(members))) as http,
    ):
        result = run(settings, members, group, curated, http, previous, existing, begun or frozenset())
    created = {p for p in result.files if p.suffix == ".bib"} - existing
    state.begin(settings.state, created | (begun or frozenset()))
    publish.write(settings.output, result.files, result.stale)
    report.write(result.report, settings.run, settings.state)
    state.save(settings.state, result.state)
    return result.exit_code
