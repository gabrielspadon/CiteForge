import json
import os
import platform
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from citeforge.ids import is_bare
from citeforge.model import Claim, Decision, Event, EventKind, Verdict, Work
from citeforge.publish import publishable
from citeforge.state import StateRow, atomic_write
from citeforge.text import ratio

LISTED_TITLE = 0.90
SEARCH_OUTCOMES = frozenset(
    {EventKind.SEARCH_MISSED, EventKind.SEARCH_REVIEW, EventKind.SEARCH_DEFERRED, EventKind.SEARCH_FAILED}
)

WEBSITE_DIR = "Spadon (bfdGsGUAAAAJ)"
MARKDOWN_MAX = 60_000
SHOW = 5
VOLATILE = ("timing",)


@dataclass(frozen=True, slots=True)
class RunData:
    min_year: int
    stages: Mapping[str, float]
    sources: Mapping[str, Mapping[str, int | float]]
    down: Mapping[str, str]
    statuses: Mapping[str, str]
    listings: Mapping[str, Mapping[str, int]]
    fetch: Mapping[str, Mapping[str, str]]
    decisions: Mapping[str, Mapping[str, Decision]]
    changes: Mapping[str, Mapping[str, list]]
    works: Mapping[str, Work]
    state: Mapping[str, StateRow]
    held: Sequence[tuple[str, Claim]]
    events: Sequence[Event]
    orcid_claims: Mapping[str, Sequence[Claim]]
    registry_failed: frozenset[str]
    untracked: Sequence[str]
    exit_code: int


def _toml_line(section: str, member: str, work_id: str) -> str:
    return f'[[{section}]]\nmember = {json.dumps(member, ensure_ascii=False)}\nid = "{work_id}"'


def _coverage(data: RunData) -> dict[str, Any]:
    """Say what became of every work a member's ORCID record claims."""
    owner = {a: k for k, w in sorted(data.works.items()) for a in w.aliases}
    held = {(m, i) for m, c in data.held for i in c.ids}
    dropped = {(e.member, e.id): e.kind for e in data.events if e.kind in (EventKind.DOI_DETACHED, EventKind.DOI_DEAD)}
    pending = {(e.member, e.id): e.detail for e in data.events if e.kind is EventKind.PENDING}
    searches = {e.id: e.kind for e in data.events if e.kind in SEARCH_OUTCOMES}

    def reason(member: str, c: Claim, key: str, titles: Sequence[str]) -> str:
        work, d = data.works.get(key), data.decisions.get(member, {}).get(key)
        if is_bare(c.ids) and (work is None or is_bare(work.aliases)):
            # a work with no identifier is explained by the member's list holding it by title, or by its search
            listed = any(ratio(c.title, t) >= LISTED_TITLE for t in titles)
            return "no_identifier" if listed else searches.get(key, "unmatched")
        if work is not None and work.excluded:
            return work.excluded
        if d is not None:
            return f"{d.verdict.value}:{d.rule}"
        if (member, key) in pending:
            return pending[(member, key)]
        if any((member, i) in held for i in c.ids):
            return "doi_review"
        return min((dropped[(member, i)] for i in c.ids if (member, i) in dropped), default="unmatched")

    items = []
    claimed = 0
    for member, claims in sorted(data.orcid_claims.items()):
        mine = data.decisions.get(member, {})
        shipped = {k for k, d in mine.items() if publishable(d, data.works.get(k))}
        titles = [data.works[k].primary.title for k in shipped]
        claimed += len(claims)
        for c in sorted(claims, key=lambda c: sorted(c.ids)):
            key = next((owner[i] for i in sorted(c.ids) if i in owner), "")
            if key in shipped:
                continue
            # a put-code means nothing to a reader, so a work without an identifier shows its title
            shown = "" if is_bare(c.ids) else key or min(c.ids, default="")
            items.append({"member": member, "id": shown, "title": c.title, "reason": reason(member, c, key, titles)})
    unexplained = sum(1 for i in items if i["reason"] == "unmatched")
    return {"claimed": claimed, "emitted": claimed - len(items), "unexplained": unexplained, "items": items}


def build(data: RunData) -> dict[str, Any]:
    members: dict[str, Any] = {}
    review = []
    for member, status in sorted(data.statuses.items()):
        mine = data.decisions.get(member, {})
        accepted = Counter(d.rule for k, d in mine.items() if publishable(d, data.works.get(k)))
        changes = data.changes.get(member, {})
        members[member] = {
            "status": status,
            "listings": dict(sorted(data.listings.get(member, {}).items())),
            "fetch": dict(sorted(data.fetch.get(member, {}).items())),
            "accepted_by_rule": dict(sorted(accepted.items())),
            "added": [list(x) for x in changes.get("added", [])],
            "removed": [list(x) for x in changes.get("removed", [])],
            "renamed": [list(x) for x in changes.get("renamed", [])],
        }
        for key, d in sorted(mine.items()):
            if d.verdict is Verdict.REVIEW and data.works[key].excluded is None:
                review.append(
                    {
                        "member": member,
                        "id": key,
                        "title": data.works[key].primary.title,
                        "rule": d.rule,
                        "evidence": sorted(d.evidence),
                        "accept": _toml_line("accept", member, key),
                        "reject": _toml_line("reject", member, key),
                    }
                )
    by_kind = Counter(e.kind for e in data.events)

    def events_of(kind: EventKind) -> list[dict[str, str | None]]:
        return [{"member": e.member, "id": e.id, "detail": e.detail} for e in data.events if e.kind == kind]

    return {
        "run": {
            "commit": os.environ.get("GITHUB_SHA"),
            "python": platform.python_version(),
            "min_year": data.min_year,
            "exit_code": data.exit_code,
            "registry_failed": sorted(data.registry_failed),
            "works": len(data.state),
        },
        "untracked": list(data.untracked),
        "timing": dict(data.stages),
        "sources": {h: {**dict(v), "down": data.down.get(h)} for h, v in sorted(data.sources.items())},
        "members": members,
        "review": review,
        "excluded": dict(sorted(Counter(r.work.excluded for r in data.state.values() if r.work.excluded).items())),
        "links": {
            "doi_detached": events_of(EventKind.DOI_DETACHED),
            "doi_dead": events_of(EventKind.DOI_DEAD),
            "fuzzy": events_of(EventKind.FUZZY_LINK),
            "proposals": events_of(EventKind.LINK_PROPOSAL),
        },
        "coverage": _coverage(data),
        "events": {
            "counts": dict(sorted(by_kind.items())),
            "items": [[e.kind, e.member, e.id, e.detail] for e in data.events],
        },
    }


def _list(title: str, items: Sequence[str], limit: int | None = SHOW) -> list[str]:
    if not items:
        return []
    shown = items if limit is None else items[:limit]
    lines = [f"### {title} ({len(items)})", "", *(f"- {i}" for i in shown)]
    if len(items) > len(shown):
        lines.append(f"- and {len(items) - len(shown)} more")
    return [*lines, ""]


def markdown(report: Mapping[str, Any]) -> str:
    members = report["members"]
    total_added = sum(len(m["added"]) for m in members.values())
    total_removed = sum(len(m["removed"]) for m in members.values())
    lines = [
        "## CiteForge refresh",
        "",
        f"Exit code {report['run']['exit_code']}, window from {report['run']['min_year']}, "
        f"{total_added} files added and {total_removed} removed across {len(members)} members.",
        "",
    ]
    down = [f"{h}: {v['down']}" for h, v in report["sources"].items() if v.get("down")]
    lines += _list("Hosts down", down, None)
    lines += _list("Registry lookups failed", report["run"]["registry_failed"])
    lines += _list("Files no run wrote, kept in place", report["untracked"])
    partial = [f"{m}: {v['status']}" for m, v in members.items() if v["status"] != "complete"]
    lines += _list("Members not complete", partial, None)
    orcid_status = [f"{m}: {i} is {d}" for k, m, i, d in report["events"]["items"] if k == EventKind.ORCID_STATUS]
    lines += _list("ORCID records to fix in the roster", orcid_status, None)
    site = members.get(WEBSITE_DIR)
    if site:
        changes = [f"added {k} as {stem}" for k, stem in site["added"]]
        changes += [f"removed {k} ({reason})" for k, reason in site["removed"]]
        changes += [f"renamed {k} from {a} to {b}" for k, a, b in site["renamed"]]
        lines += _list(f"Changes in {WEBSITE_DIR}", changes, None)
    for name in ("added", "removed", "renamed"):
        items = [f"{m}: {' '.join(map(str, x))}" for m, v in members.items() if m != WEBSITE_DIR for x in v[name]]
        lines += _list(name.capitalize(), items)
    lines += _list("Review", [f"{r['member']}: {r['id']} ({r['rule']}) {r['title']}" for r in report["review"]])
    lines += _list("Excluded", [f"{k}: {v}" for k, v in report["excluded"].items()])
    for name, items in report["links"].items():
        lines += _list(name.replace("_", " ").capitalize(), [f"{i['id']} {i['detail']}" for i in items])
    cov = report["coverage"]
    lines += [f"Coverage: {cov['emitted']} of {cov['claimed']} ORCID-claimed works emitted, "
              f"{cov['unexplained']} unexplained.", ""]  # fmt: skip
    lines += _list("Not emitted", [f"{i['member']}: {i['id'] or i['title']} ({i['reason']})" for i in cov["items"]])
    text = "\n".join(lines)
    if len(text) > MARKDOWN_MAX:
        notice = f"\n\nThe report was cut at {MARKDOWN_MAX} characters.\n"
        text = text[: MARKDOWN_MAX - len(notice)].rsplit("\n", 1)[0] + notice
    return text


def works_kept(state_dir: Path) -> int | None:
    """How many works the last run that wrote a report left in the state."""
    path = state_dir / "report.json"
    return json.loads(path.read_text(encoding="utf-8"))["run"].get("works") if path.exists() else None


def write(report: Mapping[str, Any], run_dir: Path, state_dir: Path) -> None:
    stable = {k: v for k, v in report.items() if k not in VOLATILE}
    atomic_write(state_dir / "report.json", json.dumps(stable, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    atomic_write(run_dir / "report.json", json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    atomic_write(run_dir / "report.md", markdown(report))
