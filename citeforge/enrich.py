from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from citeforge.http import REDIRECT_BLOCKED, Batch, Http
from citeforge.ids import ids_of
from citeforge.model import VERSION_RELS, Fetch, Record, Registries
from citeforge.sources import arxiv, crossref, datacite, doiorg, openalex

REGISTERED = frozenset({"crossref", "datacite"})
NOTHING = Batch({}, frozenset(), frozenset())


@dataclass(frozen=True, slots=True)
class Ahead:
    """What each registry answered, failures included, before it was known which works are claimed."""

    crossref: Batch = NOTHING
    datacite: Batch = NOTHING
    arxiv: Batch = NOTHING


def ahead(ids: Iterable[str], http: Http) -> Ahead:
    """Ask for works likely to be claimed; fetch reads the answers it wants, so the others leave no trace."""
    ids = sorted(set(ids))
    # an old arXiv id has two spellings and its record carries those asked for together, so fetch asks for them
    preprints = [i for i in ids_of(ids, "arxiv") if "/" not in i]
    with ThreadPoolExecutor(max_workers=1) as pool:
        ax = pool.submit(arxiv.by_id, http, preprints)
        cr = crossref.by_doi(http, ids_of(ids, "doi"))
        dc = datacite.by_doi(http, sorted(cr.missing | cr.failed))
        return Ahead(cr, dc, ax.result())


def _ask(lookup: Callable[[Http, Sequence[str]], Batch], http: Http, ids: Sequence[str], had: Batch) -> Batch:
    """The answers for ids and no others: those had holds, and lookup's for the rest."""
    rest = [i for i in ids if i not in had.found and i not in had.missing and i not in had.failed]
    new = lookup(http, rest) if rest else NOTHING
    found = {**had.found, **new.found}
    return Batch(
        found={i: found[i] for i in ids if i in found},
        missing=(had.missing | new.missing).intersection(ids),
        failed=(had.failed | new.failed).intersection(ids),
    )


def _by_doi(http: Http, dois: Sequence[str], had: Ahead) -> tuple[dict[str, Record], set[str], set[str], set[str]]:
    found: dict[str, Record] = {}
    dead: set[str] = set()
    failed: set[str] = set()
    unlisted: set[str] = set()
    cr = _ask(crossref.by_doi, http, dois, had.crossref)
    found |= cr.found
    rest = sorted(cr.missing | cr.failed)
    dc = _ask(datacite.by_doi, http, rest, had.datacite)
    found |= dc.found
    failed |= (cr.failed - dc.found.keys()) | (dc.failed - cr.failed)
    unknown = sorted(dc.missing - cr.failed)
    if unknown:
        agencies = doiorg.agency(http, unknown)
        if agencies.value is None:
            failed |= set(unknown)
        else:
            for work_id in unknown:
                agency = agencies.value.get(work_id, "")
                if agency is None:
                    dead.add(work_id)
                elif agency.strip().lower() == "datacite":
                    # the DataCite API serves findable DOIs only, so a registered or draft one stays absent
                    unlisted.add(work_id)
                elif not agency:
                    failed.add(work_id)
                else:
                    # a Crossref DOI its API leaves out is an alias doi.org redirects to its primary DOI, or lag
                    res = doiorg.csl(http, work_id)
                    if res.value is not None:
                        found[work_id] = res.value
                    elif res.fetch is Fetch.NOT_FOUND:
                        dead.add(work_id)
                    elif res.reason != REDIRECT_BLOCKED or agency.strip().lower() in REGISTERED:
                        # an agency whose CSL host is off the allow-list fails the same way on every run
                        failed.add(work_id)
    return found, dead, failed, unlisted


def _versions(records: Iterable[Record], kind: str) -> set[str]:
    return set(ids_of((t for r in records for rel, t in r.relations if rel in VERSION_RELS), kind))


def fetch(ids: Iterable[str], http: Http, have: Mapping[str, Record], had: Ahead) -> Registries:
    ids = sorted(set(ids))
    dois = ids_of(ids, "doi")
    found, dead, failed, unlisted = _by_doi(http, dois, had)
    preprints = sorted({*ids_of(ids, "arxiv"), *_versions(found.values(), "arxiv")})
    ax = _ask(arxiv.by_id, http, preprints, had.arxiv)
    found |= ax.found
    dead |= ax.missing
    failed |= ax.failed
    # the version of record an arXiv entry names may be listed nowhere else
    later = sorted(_versions(ax.found.values(), "doi") - set(dois))
    if later:
        more = _by_doi(http, later, had)
        found |= more[0]
        dead |= more[1]
        failed |= more[2]
        unlisted |= more[3]
    oa = openalex.works_by_doi(http, [d for d in (*dois, *later) if d not in have and d not in dead])
    return Registries(
        found=found,
        dead=frozenset(dead),
        failed=frozenset(failed | oa.failed),
        unlisted=frozenset(unlisted),
        openalex={**have, **oa.found},
    )
