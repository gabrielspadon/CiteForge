import argparse
import dataclasses
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from citeforge import authorship, cluster, discover, enrich, publish, report, resolve, works
from citeforge.bibtex import assign_names
from citeforge.curated import Curated
from citeforge.http import HOSTS, Http, on_behalf_of
from citeforge.ids import first_id, ids_of, is_copy_id
from citeforge.model import (
    REGISTRIES,
    Claim,
    Decision,
    Event,
    EventKind,
    Fetch,
    Group,
    Identity,
    Listing,
    Member,
    Names,
    Record,
    Registries,
    Source,
    Verdict,
    Work,
)
from citeforge.sources import openalex
from citeforge.state import Searched, State, StateRow
from citeforge.text import title_key

MAX_WORKERS = 8
SINCE_SLACK_YEARS = 2
ROLLING_WINDOW_YEARS = 7
PER_YEAR_CAP = 50
SHRINK_SHARE = 0.20
SHRINK_MIN = 5
MISSING_RUNS = 2
EMPTY_NAMES = Names("", "")


class ConfigError(ValueError):
    pass


@dataclasses.dataclass(frozen=True, slots=True)
class Settings:
    input: Path
    output: Path
    group: Path
    curated: Path
    state: Path
    run: Path
    min_year: int
    today: date
    openalex_key: str

    @classmethod
    def from_args(cls, ns: argparse.Namespace, env: Mapping[str, str], today: date, keyless: bool = False) -> Settings:
        raw = env.get("CITEFORGE_MIN_YEAR")
        if raw is None:
            min_year = 2020
        elif not raw.strip():
            min_year = today.year - (ROLLING_WINDOW_YEARS - 1)
        elif raw.strip().isdecimal() and 1900 <= int(raw) <= today.year + 1:
            min_year = int(raw)
        else:
            raise ConfigError(f"CITEFORGE_MIN_YEAR={raw!r} is not a year")
        key = env.get("OPENALEX_API_KEY", "").strip()
        key_file = Path("keys/OpenAlex.key")
        if not key and key_file.is_file():
            key = key_file.read_text(encoding="utf-8").strip()
        if not key and not keyless:
            raise ConfigError("set OPENALEX_API_KEY or write keys/OpenAlex.key")
        for path in (ns.input, ns.group, ns.curated):
            if not Path(path).is_file():
                raise ConfigError(f"{path} does not exist")
        paths = (Path(p) for p in (ns.input, ns.output, ns.group, ns.curated, ns.state, ns.run))
        return cls(*paths, min_year=min_year, today=today, openalex_key=key)


@dataclasses.dataclass(frozen=True, slots=True)
class RunResult:
    state: dict[str, StateRow]
    files: dict[Path, str]
    stale: frozenset[Path]
    report: dict
    exit_code: int


def _claim_order(pair: tuple[str, Claim]) -> tuple[str, str, list[str], str]:
    member, c = pair
    return member, c.source.value, sorted(c.ids), c.title


class _Timer:
    def __init__(self) -> None:
        self.stages: dict[str, float] = {}
        self._start = self._last = time.monotonic()

    def mark(self, name: str) -> None:
        now = time.monotonic()
        self.stages[name] = round(now - self._last, 3)
        self._last = now

    def finish(self) -> None:
        self.stages["total"] = round(time.monotonic() - self._start, 3)


def _collect(
    s: Settings, members: Sequence[Member], curated: Curated, http: Http
) -> tuple[dict[str, Identity], dict[str, Listing], list[Event]]:
    def one(m: Member) -> tuple[Identity, Listing, tuple[Event, ...]]:
        with on_behalf_of(m.dirname):
            identity, orcid_result, dblp_result, openalex_lookup, events = resolve.resolve(m, http, curated.lab_rors)
            since = s.min_year - SINCE_SLACK_YEARS
            listing = discover.discover(identity, orcid_result, dblp_result, openalex_lookup, http, since)
        return identity, listing, events

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        resolved = list(pool.map(one, members))
    identities = {i.member.dirname: i for i, _, _ in resolved}
    listings = {listing.member: listing for _, listing, _ in resolved}
    return identities, listings, [e for _, _, events in resolved for e in events]


def _recover(
    listings: Mapping[str, Listing], identities: Mapping[str, Identity], previous: State, http: Http
) -> tuple[dict[str, Listing], tuple[tuple[str, str], ...]]:
    """Add the published works no listing returned this run that OpenAlex still files under the member.

    Its author listing leaves some works out, above all after it merges a preprint into the published version. The
    second value pairs each such preprint with the DOI that took it in.
    """
    claimed = {i for lst in listings.values() for c in lst.claims for i in c.ids}
    lost: dict[str, list[str]] = {}
    for row in previous.values():
        names = [n for n in row.members if n in listings and publish.emitted(row, n) and identities[n].openalex]
        if names and not row.work.aliases & claimed and (doi := first_id(row.work.primary.ids, "doi")):
            lost[doi] = [n for n in names if _held_because(listings[n], False) is None]
    now = openalex.works_holding(http, [doi for doi, names in lost.items() if names])
    extra: dict[str, dict[str, Claim]] = defaultdict(dict)
    unread: set[str] = set()
    merged: set[tuple[str, str]] = set()
    for doi, names in lost.items():
        record = now.found.get(doi)
        for name in names:
            if doi in now.failed:
                unread.add(name)
            elif record is not None and any(a.openalex in identities[name].openalex for a in record.authors):
                extra[name][min(record.ids)] = Claim(Source.OPENALEX, record.ids, record.title, record.year, record)
                if doi not in record.ids and is_copy_id(doi) and (paper := first_id(record.ids, "doi")):
                    merged.add((doi, paper))
    recovered = {
        name: dataclasses.replace(
            lst,
            claims=(*lst.claims, *(c for _, c in sorted(extra.get(name, {}).items()))),
            fetch={**lst.fetch, Source.OPENALEX: Fetch.FAILED} if name in unread else lst.fetch,
        )
        for name, lst in listings.items()
    }
    return recovered, tuple(sorted(merged))


def _enrich(
    pairs: Sequence[tuple[str, Claim]],
    linked: Mapping[str, Record],
    curated: Curated,
    http: Http,
    ahead: enrich.Ahead,
) -> Registries:
    wanted = {i for _, c in pairs for i in ids_of(c.ids, "doi", "arxiv")}
    # a curated accept names a work no listing may return, such as a paper filed under a namesake's ORCID
    wanted |= {i for link in curated.links for i in link} | {i for _, i in curated.accept}
    wanted |= {i for _, c in pairs for a in c.ids & linked.keys() for i in ids_of(linked[a].ids, "doi")}
    have = {
        i: c.record
        for _, c in pairs
        if c.source is Source.OPENALEX and c.record is not None
        for i in ids_of(c.record.ids, "doi")
    }
    return enrich.fetch(wanted, http, have, ahead)


def _cases(
    works_of: Iterable[tuple[Work, Group]], identities: Mapping[str, Identity], curated: Curated
) -> dict[str, dict[str, list[Claim]]]:
    """Every work each member could be an author of, with the member's own claims to it."""
    by_orcid = {o: m for m, i in identities.items() for o in i.orcids}
    by_openalex = {a: m for m, i in identities.items() for a in i.openalex}
    by_id: dict[str, set[str]] = defaultdict(set)
    for member, work_id in curated.accept | curated.reject.keys():
        by_id[work_id].add(member)
    for work_id, named in curated.record_members.items():
        by_id[work_id] |= named
    out: dict[str, dict[str, list[Claim]]] = {m: {} for m in identities}
    for w, g in works_of:
        for member, c in g.claims:
            out[member].setdefault(w.key, []).append(c)
        named = {m for i in w.aliases & by_id.keys() for m in by_id[i]} & identities.keys()
        for byline in authorship.bylines(w, (c for _, c in g.claims)):
            for a in byline:
                named |= {m for m in (by_orcid.get(a.orcid or ""), by_openalex.get(a.openalex or "")) if m}
        for member in named:
            out[member].setdefault(w.key, [])
    return out


def _decide(
    s: Settings, by_key: Mapping[str, Work], group_of: Mapping[str, Group], identities: Mapping[str, Identity],
    curated: Curated,
) -> dict[str, dict[str, Decision]]:  # fmt: skip
    """Judge every case, then judge again with the institutions and co-authors a member's certain works show."""
    cases = _cases(((w, group_of[k]) for k, w in by_key.items()), identities, curated)

    def judge(identity: Identity) -> dict[str, Decision]:
        return {
            k: authorship.decide(identity, by_key[k], claims, curated, group_of[k].records)
            for k, claims in cases[identity.member.dirname].items()
        }

    out: dict[str, dict[str, Decision]] = {}
    for member, identity in identities.items():
        mine = judge(identity)
        accepted = ((by_key[k], d.rule) for k, d in mine.items() if d.verdict is Verdict.ACCEPT)
        learned = resolve.learn(identity, accepted)
        if learned != identity:
            mine = judge(learned)
        out[member] = {k: _windowed(d, by_key[k], s) for k, d in mine.items()}
    return out


def _windowed(d: Decision, w: Work, s: Settings) -> Decision:
    if d.verdict is Verdict.REJECT:
        return d
    if w.year is not None and w.year < s.min_year:
        return Decision(Verdict.REJECT, "out_of_window", d.evidence | {d.rule})
    if d.verdict is Verdict.REVIEW:
        return d
    if w.year is None:
        return Decision(Verdict.REVIEW, "no_year", d.evidence | {d.rule})
    if w.year > s.today.year + 1 and w.primary.source not in REGISTRIES:
        return Decision(Verdict.REVIEW, "future_year", d.evidence | {d.rule})
    return d


def _held_because(listing: Listing, registry_failed: bool) -> str | None:
    """Why removals are held for this member this run, or None when every listing and registry lookup came back."""
    failed = sorted(s.value for s, f in listing.fetch.items() if f is Fetch.FAILED)
    if registry_failed:
        failed.append("registry")
    if failed:
        return "partial:" + ",".join(failed)
    if Fetch.OK not in listing.fetch.values():
        return "no_profile"
    return None


@dataclasses.dataclass(frozen=True, slots=True)
class _Corpus:
    """This run's works beside the rows each member had last run."""

    works: Mapping[str, Work]
    owner: Mapping[str, str]  # alias -> work key
    failed: frozenset[str]  # aliases a registry lookup failed for
    blocked: frozenset[str]  # works a failure left without their registry record or without their earlier links
    unjudged: frozenset[str]  # those, and the works that would replace a row some member keeps
    waiting: Mapping[str, str]  # work left out one more run -> why, though no source failed
    held: frozenset[str]  # rows a member keeps as they were, so everyone who had them does
    previous: State
    rows: Mapping[str, Mapping[str, StateRow]]  # member -> work key -> row naming the member


@dataclasses.dataclass(slots=True)
class _Settled:
    decisions: dict[str, Decision]
    works: dict[str, Work] = dataclasses.field(default_factory=dict)
    removals: dict[str, str] = dataclasses.field(default_factory=dict)
    missing: dict[str, int] = dataclasses.field(default_factory=dict)
    pending: dict[str, str] = dataclasses.field(default_factory=dict)
    had: int = 0
    held_because: str | None = None
    over_cap: bool = False
    shrink_held: int = 0


def _unjoined(
    works: Mapping[str, Work], rows: Mapping[str, Mapping[str, StateRow]],
    decisions: Mapping[str, Mapping[str, Decision]], doubted: Collection[str],
) -> set[str]:  # fmt: skip
    """New works that would ship beside another file of the same member and title, while the two may be one work.

    That is open for a work whose title search did not run, and for a file no source confirmed this run.
    """
    out: set[str] = set()
    for name, mine in decisions.items():
        before = rows.get(name, {})
        files = {k: row.work for k, row in before.items() if publish.emitted(row, name)}
        files |= {k: works[k] for k, d in mine.items() if publish.publishable(d, works[k])}
        same: dict[str, set[str]] = defaultdict(set)
        for k, w in files.items():
            same[title_key(w.primary.title)].add(k)
        for keys in same.values():
            if len(keys) > 1 and not keys.isdisjoint(doubted):
                new = keys - before.keys()
                out |= new if new != keys else new.intersection(doubted)
    return out


def _corpus(
    works: Sequence[Work],
    previous: State,
    listings: Mapping[str, Listing],
    decisions: Mapping[str, Mapping[str, Decision]],
    failed: frozenset[str],
    unsearched: frozenset[str],
    kept: frozenset[str],
) -> _Corpus:
    by_key = {w.key: w for w in works}
    owner = {a: w.key for w in works for a in w.aliases}
    unlisted = {name for name, listing in listings.items() if _held_because(listing, False)}
    lookup_failed = {name for name, mine in decisions.items() if any(by_key[k].aliases & failed for k in mine)}
    rows: dict[str, dict[str, StateRow]] = defaultdict(dict)
    emitters: dict[str, set[str]] = {}
    for k, row in previous.items():
        for name in row.members:
            rows[name][k] = row
        emitters[k] = {name for name in row.members if name in listings and publish.emitted(row, name)}
        if row.work.aliases & failed:
            lookup_failed |= emitters[k]
    holder: dict[str, str] = {}
    waiting: set[str] = set()
    for k, row in previous.items():
        heirs = {owner[a] for a in row.work.aliases if a in owner}
        # a row is held by its own failed lookup, or when it is gone and a member it belongs to has a failed listing
        stays = bool(row.work.aliases & failed and row.members.keys() & listings.keys())
        if k not in owner:
            copies = set() if is_copy_id(k) else {h for h in heirs if is_copy_id(h)}
            # giving way to a preprint also takes that member's every lookup, and a second run without the paper
            stays |= bool(emitters[k] & (unlisted | lookup_failed if copies else unlisted))
            if not stays and any(row.missing.get(name, 0) + 1 < MISSING_RUNS for name in emitters[k]):
                waiting |= copies
        if stays:
            holder.update(dict.fromkeys(row.work.aliases, k))

    # a held row still stands for all its aliases, so a work that took one of them, such as its preprint, waits
    def waits(w: Work) -> bool:
        return any(holder[a] != w.key for a in w.aliases & holder.keys())

    blocked = {w.key for w in works if (w.primary.source not in REGISTRIES and w.aliases & failed) or waits(w)}
    for k in sorted(kept):
        aliases = previous[k].work.aliases
        if {owner[a] for a in aliases if a in owner} - {k} - waiting:
            holder.update(dict.fromkeys(aliases, k))
        # the version kept does not stand for the rows that merged into the new one, so those stay beside it
        merged = by_key[k].aliases - aliases if k in by_key else frozenset()
        for other in sorted(a for a in merged & previous.keys() if emitters[a]):
            holder.update(dict.fromkeys(previous[other].work.aliases, other))
    unjudged = blocked | {w.key for w in works if waits(w)}
    # only the listing that failed may name the preprint, so a paper that had one keeps its entry
    unjudged |= {
        k
        for k in by_key.keys() & emitters.keys()
        if emitters[k] & unlisted and (copy := previous[k].work.eprint) and copy.ids.isdisjoint(owner)
    }
    held = kept | frozenset(holder.values())
    why = dict.fromkeys(_unjoined(by_key, rows, decisions, held | unsearched), "pending:same_title")
    why |= dict.fromkeys(waiting, "pending:paper_missing")
    why = {k: reason for k, reason in why.items() if k not in unjudged}
    return _Corpus(by_key, owner, failed, frozenset(blocked), frozenset(unjudged), why, held, previous, rows)


def _removal_reason(
    name: str, k: str, row: StateRow, out: _Settled, corpus: _Corpus, held_ids: frozenset[str], hold: bool
) -> str | None:
    """Why the member loses a work it had last run, or None to keep it; counts a run the work went missing."""
    now, w = out.decisions.get(k), corpus.works.get(k)
    heir = next((corpus.owner[a] for a in (k, *sorted(row.work.aliases)) if a in corpus.owner), None)
    if k in corpus.held and (w.excluded is not None if w else heir is not None and heir not in corpus.waiting):
        return None
    if w is None and heir is not None and publish.publishable(out.decisions.get(heir), corpus.works[heir]):
        return f"merged_into:{heir}"
    if hold or corpus.owner.get(k) in corpus.waiting:
        return None
    if w is not None and w.excluded is not None:
        return w.excluded
    if w is None and k in corpus.owner:
        return f"merged_into:{corpus.owner[k]}"
    if now is not None:
        return now.rule if now.verdict is Verdict.REJECT else None
    if row.work.aliases & held_ids:
        return None
    out.missing[k] = min(row.missing.get(name, 0) + 1, MISSING_RUNS)
    return "missing" if out.missing[k] >= MISSING_RUNS else None


def _rejected(
    name: str, rows: Mapping[str, StateRow], corpus: _Corpus, curated: Curated
) -> dict[str, tuple[Decision, str]]:
    """The rows a person rejected, each with its reason; no source confirms that, so no failure or guard holds it."""
    out = {}
    for k, row in rows.items():
        aliases = row.work.aliases | (corpus.works[corpus.owner[k]].aliases if k in corpus.owner else frozenset())
        d = curated.decision(name, aliases)
        if d is not None and d.verdict is Verdict.REJECT:
            out[k] = d, curated.excluded(aliases) or d.rule
    return out


def _settle(
    name: str, mine: Mapping[str, Decision], listing: Listing, held_ids: frozenset[str], corpus: _Corpus, cap: int,
    curated: Curated,
) -> _Settled:  # fmt: skip
    """Apply the failure rules: what a failed source, a cap or the shrink guard keeps from the last run."""
    rows = dict(corpus.rows.get(name, {}))
    rejected = _rejected(name, rows, corpus, curated)
    ruled_out = {k: why for k, (_, why) in rejected.items() if publish.emitted(rows.pop(k), name)}
    before = {k: row for k, row in rows.items() if publish.emitted(row, name)}
    out = _Settled(dict(mine), had=len(before))
    lost = {k for k in mine.keys() | before.keys() if k in corpus.works and corpus.works[k].aliases & corpus.failed}
    lost |= {k for k, row in before.items() if row.work.aliases & corpus.failed}
    touched = mine.keys() | {corpus.owner[a] for row in before.values() for a in row.work.aliases if a in corpus.owner}
    out.held_because = _held_because(listing, bool(lost or touched & corpus.blocked))
    out.over_cap = sum(publish.publishable(d, corpus.works[k]) for k, d in mine.items()) > cap
    if out.over_cap:
        out.decisions = {k: row.members[name] for k, row in rows.items()}
        out.works = {k: row.work for k, row in rows.items() if k not in corpus.works}
    withheld = corpus.unjudged | corpus.waiting.keys()
    for k in sorted(withheld & out.decisions.keys() - rejected.keys()):
        if k not in rows:
            del out.decisions[k]
            out.pending[k] = corpus.waiting.get(k, "pending:registry")
            continue
        out.works[k] = corpus.previous[k].work
        out.decisions[k] = rows[k].members[name]
    # a work that moved to another key keeps its verdict there while the new one is only in doubt
    for k, row in sorted(before.items()):
        heir = corpus.owner.get(k, k)
        now = out.decisions.get(heir, mine.get(heir))
        settled = now is not None and (
            now.verdict is Verdict.REJECT or (now.verdict is Verdict.ACCEPT and heir in out.decisions)
        )
        if heir != k and not settled and heir not in withheld and k not in lost:
            out.decisions[heir] = row.members[name]
    kept: dict[str, Decision] = {}
    for k, row in sorted(before.items()):
        if k in lost:
            kept[k] = row.members[name]
            out.works[k] = row.work
        elif not publish.publishable(out.decisions.get(k), corpus.works.get(k)):
            hold = out.held_because is not None or out.over_cap
            if (reason := _removal_reason(name, k, row, out, corpus, held_ids, hold)) is not None:
                out.removals[k] = reason
                if k not in corpus.works:
                    out.decisions.pop(k, None)
                    out.works.pop(k, None)
                continue
            kept[k] = row.members[name]
            if k not in corpus.works or corpus.works[k].excluded is not None:
                out.works[k] = row.work
    # a work that moved to another key keeps its file there, so only the others count as losses
    moved = {f"merged_into:{k}" for k, d in out.decisions.items() if publish.publishable(d, corpus.works.get(k))}
    lost_now = {k for k, reason in out.removals.items() if reason not in moved}
    if len(lost_now) >= SHRINK_MIN and len(lost_now) > SHRINK_SHARE * len(before):
        out.shrink_held = len(lost_now)
        kept |= {k: before[k].members[name] for k in lost_now}
        gone = {k for k in lost_now if k not in corpus.works or corpus.works[k].excluded is not None}
        out.works |= {k: before[k].work for k in gone}
        out.removals = {k: reason for k, reason in out.removals.items() if k not in lost_now}
    out.decisions |= kept | {k: d for k, (d, _) in rejected.items() if k in corpus.works}
    out.removals |= ruled_out
    out.missing = {k: n for k, n in out.missing.items() if k not in out.removals}
    return out


def _next_state(
    all_works: Mapping[str, Work], settled: Mapping[str, _Settled], previous: State, searched: Mapping[str, Searched]
) -> dict[str, StateRow]:
    members: dict[str, dict[str, Decision]] = defaultdict(dict)
    missing: dict[str, dict[str, int]] = defaultdict(dict)
    for name, mine in sorted(settled.items()):
        for k, d in mine.decisions.items():
            members[k][name] = d
        for k, count in mine.missing.items():
            missing[k][name] = count
    emitted = [w for k, w in sorted(all_works.items()) if any(publish.publishable(d, w) for d in members[k].values())]
    prev_names = {k: row.names for k, row in previous.items() if row.names.stem}
    names = assign_names(emitted, prev_names)
    return {
        k: StateRow(
            work=w,
            names=names.get(k) or prev_names.get(k) or EMPTY_NAMES,
            members=members[k],
            missing=missing.get(k, {}),
            searches={a: searched[a] for a in sorted(w.aliases) if a in searched},
        )
        for k, w in sorted(all_works.items())
        if members[k]
    }


def _stems(state: State) -> dict[str, dict[str, str]]:
    """The file stem of every work each member has a file for."""
    out: dict[str, dict[str, str]] = defaultdict(dict)
    for k, row in state.items():
        for name in row.members:
            if publish.emitted(row, name):
                out[name][k] = row.names.stem
    return out


def _changes(settled: Mapping[str, _Settled], previous: State, state: State) -> dict[str, dict[str, list]]:
    before, after = _stems(previous), _stems(state)
    out: dict[str, dict[str, list]] = {}
    for name, mine in settled.items():
        old, new = before.get(name, {}), after.get(name, {})
        out[name] = {
            "removed": sorted(mine.removals.items()),
            "added": sorted((k, new[k]) for k in new.keys() - old.keys()),
            "renamed": sorted((k, old[k], new[k]) for k in new.keys() & old.keys() if old[k] != new[k]),
        }
    return out


def run(
    s: Settings,
    members: Sequence[Member],
    group: Sequence[Member],
    curated: Curated,
    http: Http,
    previous: State,
    existing: frozenset[Path],
    begun: frozenset[Path] = frozenset(),
) -> RunResult:
    """Build the next state and its files; `existing` is every .bib on disk, `begun` what a stopped run was adding."""
    timer = _Timer()
    members = sorted(members, key=lambda m: m.dirname)
    names = {m.dirname for m in members}
    known = {a for row in previous.values() if names & row.members.keys() for a in row.work.aliases}
    # the registries sit idle while the listings are read, and nearly every work claimed is one of the last run's
    with ThreadPoolExecutor(max_workers=1) as pool:
        asked = pool.submit(enrich.ahead, known, http)
        identities, listings, events = _collect(s, members, curated, http)
        listings, merged = _recover(listings, identities, previous, http)
        curated = dataclasses.replace(curated, links=(*curated.links, *merged))
        ahead = asked.result()
    timer.mark("resolve_discover")

    pairs = sorted(((lst.member, c) for lst in listings.values() for c in lst.claims), key=_claim_order)
    linked = cluster.previous_links(previous)
    reg = _enrich(pairs, linked, curated, http, ahead)
    events += [Event(EventKind.DOI_UNLISTED, None, i, "") for i in sorted(reg.unlisted)]
    timer.mark("enrich")

    kept, held, ev, reg = cluster.verify(pairs, reg, identities)
    events += ev
    held_ids: dict[str, set[str]] = defaultdict(set)
    for member, c in held:
        held_ids[member] |= c.ids
    earlier = {a: x for row in previous.values() for a, x in row.searches.items()}
    searched: dict[str, Searched] = {}

    def search(gs: Sequence[Group]) -> tuple[list[tuple[str, Record]], list[Event]]:
        found, ev, keep = cluster.search_unidentified(gs, http, identities, s.min_year, linked, reg, earlier, s.today)
        searched.update(keep)
        return found, ev

    groups, ev = cluster.cluster(kept, reg, curated, search)
    events += ev
    for name in sorted({e.member for e in ev if e.kind is EventKind.SEARCH_FAILED and e.member in listings}):
        listing = listings[name]
        listings[name] = dataclasses.replace(listing, fetch={**listing.fetch, Source.CROSSREF: Fetch.FAILED})
    timer.mark("cluster")

    built = [works.build(g, curated) for g in groups]
    events += [e for _, ev in built for e in ev]
    current = works.apply_links([w for w, _ in built])
    by_key = {w.key: w for w in current}
    if len(by_key) != len(current):
        raise RuntimeError("two groups built the same work key")
    group_of = {w.key: g for w, g in zip(current, groups, strict=True)}
    decisions = _decide(s, by_key, group_of, identities, curated)
    timer.mark("decide")

    not_run = (EventKind.SEARCH_FAILED, EventKind.SEARCH_DEFERRED)
    unsearched = frozenset(w.key for e in events if e.kind in not_run for w in current if e.id in w.aliases)
    cap = PER_YEAR_CAP * (s.today.year - s.min_year + 1)
    # a file has one version for everyone, so what one member keeps as it was is settled again for all the others
    keeps: frozenset[str] = frozenset()
    while True:
        corpus = _corpus(current, previous, listings, decisions, reg.failed, unsearched, keeps)
        settled = {
            name: _settle(name, decisions[name], listings[name], frozenset(held_ids[name]), corpus, cap, curated)
            for name in listings
        }
        more = {k for name, mine in settled.items() for k in mine.works if publish.emitted(previous[k], name)}
        if more <= keeps:
            break
        keeps |= more
    for name, mine in settled.items():
        events += [Event(EventKind.PENDING, name, k, why) for k, why in mine.pending.items()]
        if mine.shrink_held:
            detail = f"{mine.shrink_held} of {mine.had} removals held"
            events.append(Event(EventKind.SHRINK_GUARD, name, None, detail))
    all_works = {**by_key, **{k: w for mine in settled.values() for k, w in mine.works.items()}}
    all_works |= {k: previous[k].work for k in corpus.unjudged | corpus.waiting.keys() if k in previous}
    timer.mark("failure_rules")

    state = _next_state(all_works, settled, previous, searched)
    files = publish.plan(state, members, group, s.output.name or "output")
    if problems := publish.check(files):
        raise publish.PlanError("; ".join(problems[:20]))
    owned = publish.bib_paths(previous, members, group).keys() | begun
    # a file no state row ever emitted (a first run, a lost state/, a hand-placed file) is kept and reported
    untracked = sorted(p.as_posix() for p in existing - owned - files.keys())
    timer.mark("publish_plan")

    def status(mine: _Settled) -> str:
        if mine.over_cap:
            return "over_cap"
        shipped = any(publish.publishable(d, all_works[k]) for k, d in mine.decisions.items())
        return mine.held_because or ("complete" if shipped else "no_works_in_window")

    down = {h: r for h in sorted(HOSTS) if (r := http.down(HOSTS[h]))}
    incomplete = any(mine.held_because or mine.over_cap or mine.shrink_held for mine in settled.values())
    exit_code = 3 if incomplete or down or reg.failed or untracked else 0
    data = report.RunData(
        min_year=s.min_year,
        stages=timer.stages,
        sources=http.stats(),
        down=down,
        statuses={name: status(mine) for name, mine in settled.items()},
        listings={n: dict(Counter(c.source.value for c in lst.claims)) for n, lst in listings.items()},
        fetch={n: {src.value: f.value for src, f in lst.fetch.items()} for n, lst in listings.items()},
        decisions={name: mine.decisions for name, mine in settled.items()},
        changes=_changes(settled, previous, state),
        works=all_works,
        state=state,
        held=held,
        events=sorted(events, key=lambda e: (e.kind, e.member or "", e.id or "", e.detail)),
        orcid_claims={
            n: [c for c in lst.claims if c.source is Source.ORCID and (c.year is None or c.year >= s.min_year)]
            for n, lst in listings.items()
        },
        registry_failed=reg.failed,
        untracked=untracked,
        exit_code=exit_code,
    )
    timer.finish()
    return RunResult(state, files, frozenset(owned - files.keys()), report.build(data), exit_code)
