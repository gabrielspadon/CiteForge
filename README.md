# CiteForge

[![Tests](https://github.com/gabrielspadon/CiteForge/actions/workflows/tests.yml/badge.svg)](https://github.com/gabrielspadon/CiteForge/actions/workflows/tests.yml)

CiteForge builds one BibTeX file per publication for every person on a roster. It lists each
person's works from ORCID, OpenAlex and DBLP, takes the metadata from the registry that
issued the identifier (Crossref, DataCite, the doi.org content service for other agencies,
and arXiv), finds the DOI of a work listed without one by a Crossref title search, joins
preprints to their published versions, and decides authorship from ORCID, DBLP,
affiliation and co-author evidence. Every decision and every request is recorded, each request with the
member it was made for, and no member's lookups go past 25 requests in a run.

## Install

Python 3.14 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/gabrielspadon/CiteForge.git && cd CiteForge
uv sync
```

OpenAlex needs an API key, read from `OPENALEX_API_KEY` or from `keys/OpenAlex.key`
(gitignored). No other source needs a key.

## Input

`data/input.csv` has one row per person.

```csv
Name,Scholar Link,DBLP Link,ORCID,OpenAlex,Enabled,Exclusion Reason
Gabriel Spadon,https://scholar.google.com/citations?user=bfdGsGUAAAAJ,https://dblp.org/pid/192/1659,0000-0001-8437-4349,,true,
Example Author,,,,,false,Left the lab
```

- `ORCID` and `OpenAlex` take `;`-separated lists. ORCID iDs are checksum-validated, and an
  OpenAlex id looks like `A5073978680`.
- An enabled row needs an ORCID or a DBLP pid. A disabled row needs a reason.
- The Scholar link is used only to name the output folder.
- Any malformed row stops the run before a request is sent.

`data/a2i2.csv` lists the A2I2 group by name. Its folder holds the union of its members' files.

`citeforge identify` prints proposed ORCID and OpenAlex ids for rows that lack them, from
DBLP and OpenAlex evidence, and writes nothing. A person checks each proposal before it goes
into the roster.

## Run

```bash
uv run citeforge                            # data/input.csv -> output/
uv run citeforge --input authors.csv --output results
```

When a citation is missing, `--verbose` logs every lookup that failed, was retried, was skipped or
found nothing to stderr, with the source and the query or DOI. `--log-json` writes the same log as
one JSON object a line. Without either option nothing is logged. A program that imports the package
reads the same lines from the `citeforge` logger.

```bash
uv run citeforge --verbose 2> run.log
grep 10.1000/example run.log
```

`CITEFORGE_MIN_YEAR` sets the first year kept (default 2020). An empty value keeps the last 7
years.

| Exit | Meaning |
|---|---|
| 0 | complete |
| 1 | unexpected error, traceback on stderr |
| 2 | bad input, curated file or key, before any request |
| 3 | written, but a person was partial, a source or registry lookup failed, a guard held removals, or an untracked file was kept |

## Outputs

```
output/
├── baseline.json                       {"total": N, "authors": {folder: count}}
├── summary.csv                         one row per file with the sources that contributed
├── a2i2/
└── Spadon (bfdGsGUAAAAJ)/
    └── Spadon2024-PhysicsInformed.bib
state/
├── works.jsonl                         every work, its names and per-person decisions
└── report.json                         sources, statuses, review list, links, coverage
run/                                    requests.jsonl and report.md, not committed
```

A work has the same file name and the same bytes in every folder it appears in. A name, once
given, is kept while the first author's family name and the year stay the same.

A preprint whose title changed still joins its paper when at least half of the two-word runs in
their two abstracts are the same. From 30% to 50% the pair is listed for review as a
`link_proposal`. No abstract is written to `state/` or `output/`.

`state/works.jsonl` is the memory between runs. When a source fails, the person is marked
partial: works can be added but none are removed. When a registry or OpenAlex lookup fails for
a work, that work keeps its last decision and record, no preprint copy of it is published in
its place, and every person it touches reads `partial:registry`. A person whose ORCID, DBLP pid
or OpenAlex id is not found anywhere reads `no_profile` and is held the same way.

A work the listings stop returning is looked up in OpenAlex, which may have merged it into its
published version, and followed there. One found nowhere keeps its file for one more run. That
also holds when only its preprint is still listed: the preprint takes over in the second run
without the paper, and not while a listing or lookup of that person is failing.

A new work waits, and is reported as `pending:same_title`, while a person has a file of the
same title that may be the same work: the title search that joins the two did not run, or no
source confirmed the file in this run.

A run that is killed while it writes leaves `state/begun.json`, which names the files it was
adding, so the next run still owns them. A `state/works.jsonl` that holds fewer works than
`report.json` says stops the run with exit 1 before any request.

A file is removed only with complete listings and a named reason, and never when a person would
lose at least 5 entries that are also more than 20% of their entries at once. A curated
rejection is the exception and applies at once. Only a file an earlier run wrote is ever
removed. A `.bib` file no state row accounts for (a first run, a lost `state/`, a file placed
by hand, the folder of a person who left the roster) stays where it is, is listed under
`untracked` in the report, and makes the run exit 3.

## Capacity

Requests to one host go out one at a time, at the rate the service documents for a caller without
an e-mail address, and different hosts are asked in parallel. A run's length is therefore set by
the slowest host and not by the machine. The works the last run knew are looked up while the
members' listings are still being read; an answer no listing asks for is dropped. Each host's
request budget grows with every 100 people on the roster.

Everything after the replies arrive grows in step with the corpus. A preprint is compared only
with works that share one of its authors within the years a version can appear, and
`tests/test_scale.py` fails if the work starts to grow with the square of the corpus.

## Curated decisions

`data/curated.toml` holds every human decision, keyed by work id (`doi:`, `arxiv:`, `pmid:`,
`dblp:`, `openalex:` or `manual:`).

```toml
[lab]
ror = ["https://ror.org/01e6qks80"]

[[accept]]
member = "Ye (4OQaVGUAAAAJ)"
id = "doi:10.1109/ojvt.2021.3097560"

[[reject]]                 # member "*" excludes the work for everyone
member = "*"
id = "doi:10.2172/1991087"
reason = "namesake"

[[link]]
preprint = "arxiv:2310.18948"
published = "doi:10.1016/j.oceaneng.2024.117234"

[[override]]
id = "doi:10.1234/example"
field = "booktitle"
value = "Proceedings of the Example Conference"

[[author]]                 # a byline entry the registry has wrong; an empty list drops it
id = "arxiv:2301.01141"
name = "Xuemin"
names = ["Xuemin Shen"]

[[record]]                 # a work no registry holds
id = "manual:spadon-2021-thesis"
kind = "phdthesis"
title = "Thesis title"
authors = ["Gabriel Spadon"]
year = 2021
school = "Universidade de São Paulo"
members = ["Spadon (bfdGsGUAAAAJ)"]
```

Each run's `run/report.md` lists the cases held for review with a ready `[[accept]]` and
`[[reject]]` line to paste.

## Monthly refresh

`.github/workflows/refresh.yml` runs on the 2nd of each month and opens a
`data: monthly refresh YYYY-MM` pull request with `run/report.md` as its body. When the run was
complete and the tests pass on that pull request, the workflow merges it. The pull request of a
partial run stays open and the workflow fails. The runs on the 3rd and 4th repeat the refresh, so a
complete one replaces the partial data and is merged. It pushes, opens and merges
the pull request with the `CITEFORGE_BOT_TOKEN` secret, a fine-grained token for this repository
with contents and pull-request write access, because GitHub runs no workflow on a pull request
made with `GITHUB_TOKEN`.

## Development

```bash
just test     # uv run pytest
just cov      # the same with branch coverage, which CI holds at 97% or more
just lint     # ruff check, ruff format --check, pyrefly check
```

Tests never open a socket. HTTP replies come from recorded responses under
`tests/fixtures/http/` and hand-made failure payloads under `tests/fixtures/synthetic/`.
`tests/golden/` holds labelled real cases, and `tests/synthetic.py` generates a corpus of any size
for the scale, determinism and outage tests.

## Citation

```bibtex
@software{CiteForge2026:GSpadon,
  author    = {Spadon, Gabriel},
  title     = {CiteForge: Trust-Based Metadata Aggregation for Scholarly Publications},
  year      = {2026},
  version   = {2.0.0},
  url       = {https://github.com/gabrielspadon/CiteForge},
  license   = {AGPL-3.0-or-later}
}
```

See also [CITATION.cff](CITATION.cff).

## License

GNU Affero General Public License v3.0 or later. See [LICENSE](LICENSE).
