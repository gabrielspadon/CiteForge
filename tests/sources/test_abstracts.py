"""Every source's abstract comes out as the same text.shingles, whatever markup it arrives in."""

import json
from typing import Any

import pytest

from citeforge.sources import arxiv, crossref, datacite, openalex
from citeforge.text import overlap, shingles

WORDS = (
    "Digital twins of the harbour promise earlier warnings & fewer collisions, yet the évidence is thin. We track 412 "
    "vessels over two winters, compare each forecast with the radar log, and report where the twin misleads its pilot."
)
XML = WORDS.replace("&", "&amp;")


def _openalex(index: Any) -> bytes:
    item = {"id": "https://openalex.org/W4000000001", "title": "T", "abstract_inverted_index": index}
    return openalex.parse_work(item).abstract


def _positions(text: str) -> dict[str, list[int]]:
    index: dict[str, list[int]] = {}
    for n, word in enumerate(text.split()):
        index.setdefault(word, []).append(n)
    return dict(sorted(index.items()))


def test_the_four_sources_agree_on_one_abstract() -> None:
    first, rest = XML.split(". ")
    body = f"<jats:p>{first}.</jats:p><jats:p><jats:italic>{rest}</jats:italic></jats:p>"
    jats = f"<jats:title>Abstract</jats:title>\n{body}"
    work = {"DOI": "10.1234/a", "type": "journal-article", "title": ["T"], "abstract": jats}
    feed = (
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:o="http://a9.com/-/spec/opensearch/1.1/">'
        "<o:totalResults>1</o:totalResults><entry><id>http://arxiv.org/abs/2101.00001v2</id><title>T</title>"
        f"<summary>  {XML.replace('. ', '.\n')}\n</summary><author><name>Ana Lima</name></author></entry></feed>"
    )
    descriptions = [
        {"descriptionType": "TechnicalInfo", "description": "14 pages"},
        {"descriptionType": "Abstract", "description": XML},
    ]
    deposit = {"titles": [{"title": "T"}], "descriptions": descriptions}
    (entry,) = arxiv.parse_feed(feed.encode())
    plain = shingles(WORDS)
    assert arxiv.parse_entry(entry, frozenset()).abstract == plain
    assert datacite.parse_work("doi:10.5281/zenodo.1", json.loads(json.dumps(deposit))).abstract == plain
    assert _openalex(_positions(WORDS)) == plain
    assert overlap(crossref.parse_work(work).abstract, plain) > 0.95  # its heading adds one run of two words


@pytest.mark.parametrize(
    "index",
    [None, {}, [], "text", {"a": 3}, {"a": [None, 1, "x"]}, _positions("No abstract available.")],
)
def test_an_absent_short_or_malformed_abstract_is_none_at_all(index: object) -> None:
    assert _openalex(index) == b""
    assert overlap(b"", shingles(WORDS)) == overlap(b"", b"") == 0.0
