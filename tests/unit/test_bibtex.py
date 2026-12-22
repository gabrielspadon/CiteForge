import dataclasses
import re
from pathlib import Path

import bibtexparser
import pytest
from bibtexparser.middlewares.names import parse_single_name_into_parts
from hypothesis import given, settings
from hypothesis import strategies as st
from pylatexenc.latex2text import LatexNodes2Text

from citeforge import publish
from citeforge.bibtex import assign_names, escape, preprint_server, protect, read_entry, render
from citeforge.ids import is_preprint_doi
from citeforge.model import Author, Kind, Names, Source
from citeforge.tables import PREPRINT_SERVERS, PUBLISHER_NAMES
from citeforge.text import clean
from tests.factories import author, bib_problems, record, work

printable = st.text(
    st.characters(categories=["L", "N", "P", "S"], exclude_characters="\\\u02c6\u2010\u2011"), min_size=1, max_size=40
).map(lambda s: s.strip())
LIGATURES = ("--", "``", "''", "!`", "?`")
_latex = LatexNodes2Text()


def parse(text: str) -> dict[str, str]:
    library = bibtexparser.parse_string(text)
    assert not library.failed_blocks
    (entry,) = library.entries
    return {"ENTRYTYPE": entry.entry_type, "ID": entry.key, **{field.key: field.value for field in entry.fields}}


def split_authors(value: str) -> list[str]:
    depth, parts, cur = 0, [], ""
    tokens = re.split(r"(\{|\}| and )", value)
    for tok in tokens:
        if tok == "{":
            depth += 1
        elif tok == "}":
            depth -= 1
        if tok == " and " and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += tok
    return [*parts, cur]


@given(printable.filter(lambda s: not any(lig in s for lig in LIGATURES)))
def test_escape_round_trips_through_latex(s: str) -> None:
    # TeX typesets these ligatures as dashes and quotes, which is the intended reading of such titles.
    assert _latex.latex_to_text(escape(s, "title")).replace("\u02c6", "^") == s


@given(st.text(st.characters(categories=["L", "N", "Zs"], include_characters="-"), max_size=40))
def test_protect_only_adds_braces(t: str) -> None:
    assert protect(t).replace("{", "").replace("}", "") == t


def test_protect_cases() -> None:
    assert protect("COVID-19 and mRNA in R-index of iPhone users") == (
        "{COVID-19} and {mRNA} in {R}-index of {iPhone} users"
    )
    assert protect("Physics-Informed models, SAR.") == "Physics-Informed models, {SAR}."
    assert protect("A study") == "A study"


def test_escape_fields() -> None:
    assert escape("10.1000/a_b{c}", "doi") == "10.1000/a_b{c}"
    assert escape("https://x.org/a{b}", "url") == "https://x.org/a%7Bb%7D"
    assert escape("50% & $5 #1 a_b ~ ^", "title") == r"50\% \& \$5 \#1 a\_b \textasciitilde{} \textasciicircum{}"


def test_render_article_shape_and_website_parse() -> None:
    r = record(
        "doi:10.1016/j.oceaneng.2024.118303",
        title="Enhancing short-term vessel trajectory prediction with AIS &amp; SAR",
        authors=(
            author("Md Mahbub Alam"),
            author("Gabriel Spadon"),
            Author("", "", literal="The ATLAS Collaboration"),
            Author("Ana", "Pérez García"),
            Author("Luis", "da Silva"),
        ),
        container=("Ocean Engineering",),
        publisher="Elsevier BV",
        volume="308",
        pages="118303\u2013118310",
        url="https://example.org/ignored",
        year=2024,
    )
    text = render(work(r), Names("Alam2024-EnhancingShort", "Alam2024:EnhancingShortTermVessel"))
    assert text == (
        "@article{Alam2024:EnhancingShortTermVessel,\n"
        "  title = {Enhancing short-term vessel trajectory prediction with {AIS} \\& {SAR}},\n"
        "  author = {Md Mahbub Alam and Gabriel Spadon and {The ATLAS Collaboration} and Ana {Pérez García}"
        " and Luis {da Silva}},\n"
        "  year = {2024},\n"
        "  journal = {Ocean Engineering},\n"
        "  publisher = {Elsevier},\n"
        "  volume = {308},\n"
        "  pages = {118303--118310},\n"
        "  doi = {10.1016/j.oceaneng.2024.118303}\n"
        "}\n"
    )
    entry = parse(text)
    assert entry["ENTRYTYPE"] == "article"
    assert len(split_authors(entry["author"])) == 5
    assert read_entry(text)["doi"] == "10.1016/j.oceaneng.2024.118303"


@pytest.mark.parametrize(
    ("given", "family", "first", "last"),
    [
        ("Sandra", "Van der Auwera", "Sandra", "Van der Auwera"),
        ("Beatriz", "Treviño-de la Garza", "Beatriz", "Treviño-de la Garza"),
        ("Lorena", "Fernández de la Cruz", "Lorena", "Fernández de la Cruz"),
        ("Ludger", "Tebartz van Elst", "Ludger", "Tebartz van Elst"),
        ("Jose Miguel", "Caldas-de-Almeida", "Jose Miguel", "Caldas-de-Almeida"),
        ("Luis", "da Silva", "Luis", "da Silva"),
        ("Padmanabhan Jagannathan Prajesh,", "Prajesh", "Padmanabhan Jagannathan Prajesh", "Prajesh"),
        ("Ana, Maria", "Lima", "Ana, Maria", "Lima"),
        ("Jan van", "Dijk", "Jan", "van Dijk"),
        ("Mary", "Smith-Jones", "Mary", "Smith-Jones"),
        ("Gabriel", "Spadon", "Gabriel", "Spadon"),
    ],
)
def test_every_author_slot_reads_back_as_the_given_and_family_names(
    given: str, family: str, first: str, last: str
) -> None:
    other = Author("Stan", "Matwin")
    text = render(work(record("doi:10.1234/a", authors=(Author(given, family), other))), Names("A2023-A", "A2023:A"))
    names = split_authors(parse(text)["author"])
    assert len(names) == 2
    parts = parse_single_name_into_parts(names[0])
    assert not parts.von and not parts.jr
    assert " ".join(parts.first).strip("{}") == first and " ".join(parts.last).strip("{}") == last
    # BibTeX splits on hyphens too, so a hyphenated family with a lowercase part must be one brace group
    if "-" in family and any(w[:1].islower() for w in re.split(r"[ -]", family)):
        assert f"{{{family}}}" in names[0]


def test_render_preprint_and_eprint() -> None:
    pre = record(
        "arxiv:2310.18948",
        source=Source.ARXIV,
        kind=Kind.PREPRINT,
        primary_class="cs.LG",
        url="https://arxiv.org/abs/2310.18948",
    )
    text = render(work(pre), Names("Spadon2023-X", "Spadon2023:X"))
    e = read_entry(text)
    assert e["ENTRYTYPE"] == "misc"
    assert e["howpublished"] == "arXiv"
    assert e["eprint"] == "2310.18948" and e["archiveprefix"] == "arXiv" and e["primaryclass"] == "cs.LG"
    assert e["url"] == "https://arxiv.org/abs/2310.18948"
    pub = record(
        "doi:10.1016/j.oceaneng.2024.117234",
        kind=Kind.INPROCEEDINGS,
        container=("Lecture Notes in Computer Science", "Discovery Science"),
        article_number="e12",
    )
    e = read_entry(render(work(pub, eprint=pre), Names("S", "S")))
    assert e["booktitle"] == "Discovery Science"
    assert e["eprint"] == "2310.18948"
    assert e["pages"] == "e12"
    assert "url" not in e and "howpublished" not in e
    series = ("Advances in Educational Technologies and Instructional Design",
              "Cognitive and Affective Perspectives on Immersive Technology in Education")  # fmt: skip
    chapter = record("doi:10.4018/978-1-7998-3250-8.ch011", kind=Kind.INCOLLECTION, container=series)
    assert read_entry(render(work(chapter), Names("S", "S")))["booktitle"] == series[1]
    dblp = dataclasses.replace(chapter, source=Source.DBLP)
    assert read_entry(render(work(dblp), Names("S", "S")))["booktitle"] == series[0]


@pytest.mark.parametrize(
    ("pages", "number", "want"),
    [
        ("S41-S42", None, "S41--S42"),  # 10.1016/j.biopsych.2025.02.113
        ("D690-D699", None, "D690--D699"),  # 10.1093/nar/gkac920
        ("A164-A164", None, "A164"),  # 10.1121/10.0007998
        ("568-584.e23", None, "568--584"),  # 10.1016/j.cell.2019.12.036
        ("e0225353", None, "e0225353"),  # 10.1371/journal.pone.0225353
        ("e1209242025", None, "e1209242025"),  # 10.1523/jneurosci.1209-24.2025
        ("e45105-e45105", "v11i1e45105", "e45105"),  # 10.2196/45105
        ("e0017921", "e00179-21", "e00179-21"),  # 10.1128/cmr.00179-21, pages from OpenAlex
        (None, "btad552", "btad552"),  # 10.1093/bioinformatics/btad552
        ("92-119", "135403", "92--119"),  # 10.1504/ijsami.2024.135403
        ("83", "94810", "83"),  # 10.1504/ijsami.2018.094810
        ("e00211-19", "e00211-19", "e00211-19"),  # 10.1128/msystems.00211-19
        ("408-1-408-12", None, "408--1--408--12"),  # 10.2352/ei.2022.34.1.vda-408
        (None, "hed.70353", None),  # 10.1002/hed.70353, the tail of its DOI
        ("2025.11.07.685935", None, None),
        ("123456789012", None, None),
    ],
)
def test_pages_and_article_numbers(pages: str | None, number: str | None, want: str | None) -> None:
    r = record("doi:10.1234/p", pages=pages, article_number=number)
    assert read_entry(render(work(r), Names("a", "a"))).get("pages") == want


def test_publisher_correction_names_one_journal() -> None:
    def publisher(journal: str) -> str:
        r = record("doi:10.1234/p", container=(journal,), publisher="Springer Science and Business Media LLC")
        return read_entry(render(work(r), Names("a", "a")))["publisher"]

    assert publisher("Veterinary Sciences") == "MDPI"
    # 10.1038/s44433-026-00004-x
    assert publisher("npj Veterinary Sciences") == "Springer Science and Business Media LLC"


@settings(max_examples=60)
@given(st.text(min_size=1, max_size=60), st.lists(st.text(max_size=20), min_size=1, max_size=4))
def test_every_render_parses(title: str, names: list[str]) -> None:
    authors = tuple(Author(n[:3], n[3:] or "X") for n in names)
    text = render(work(record("doi:10.1234/z", title=title, authors=authors)), Names("a", "Key2023:A"))
    entry = parse(text)
    assert entry["ID"] == "Key2023:A"
    named = [a for a in authors if clean(a.family) or clean(a.given)]
    if named:
        assert len(split_authors(entry["author"])) == len(named)
    else:
        assert "author" not in entry
    read_entry(text)


def test_blank_authors_are_skipped_and_checked() -> None:
    authors = (Author("   ", " "), Author("", "", literal=" "), Author("Gabriel", "Spadon"))
    text = render(work(record("doi:10.1234/z", authors=authors)), Names("a", "a"))
    assert read_entry(text)["author"] == "Gabriel Spadon"
    files = {Path("M (x)/a.bib"): text.replace("Gabriel Spadon", " and Gabriel Spadon")}
    assert "M (x)/a.bib: empty name in author" in publish.check(files)


def _w(doi: str, title: str, family: str = "Spadon", year: int = 2023):
    return work(record(f"doi:{doi}", title=title, authors=(Author("G", family),), year=year))


def test_assign_names_collisions() -> None:
    ws = [
        _w("10.1234/a", "Vessel trajectory prediction"),
        _w("10.1234/b", "Vessel trajectory clustering"),
        _w("10.1234/c", "Ocean analogs"),
        _w("10.1234/d", "Ocean analogs"),
        _w("10.1234/e", "Ocean analogs", family="Müller-Lüdenscheidt"),
        _w("10.1234/f", "Determining topic evolution and sentiment polarity for albinism in online health communities"),
        _w("10.1234/g", "Determining topic evolution and sentiment polarity for albinism in online health communities"),
    ]
    names = assign_names(ws, {})
    assert names["doi:10.1234/a"].stem == "Spadon2023-VesselTrajectoryPrediction"
    assert names["doi:10.1234/b"].stem == "Spadon2023-VesselTrajectoryClustering"
    assert names["doi:10.1234/c"].stem == "Spadon2023-OceanAnalogs"
    assert names["doi:10.1234/d"].stem == "Spadon2023-OceanAnalogsb"
    assert names["doi:10.1234/e"].stem == "MullerLudenscheidt2023-OceanAnalogs"
    assert names["doi:10.1234/f"].stem == "Spadon2023-DeterminingTopic"
    assert names["doi:10.1234/g"].stem == "Spadon2023-DeterminingTopicb"
    assert names["doi:10.1234/a"].citekey == "Spadon2023:VesselTrajectoryPrediction"


def test_citekeys_unique_when_titles_share_four_words() -> None:
    a = _w("10.1101/2024.03.06.24303776", "Genome-wide association study of hoarding symptoms", "Strom", 2024)
    ocd = "Genome-wide association study of obsessive-compulsive symptoms"
    b = _w("10.1038/s41380-024-02489-6", ocd, "Strom", 2024)
    c = _w("10.1101/2024.07.03.24309466", ocd, "Strom", 2024)
    names = assign_names([a, b, c], {})
    assert len({n.citekey.casefold() for n in names.values()}) == 3
    assert names[a.key].citekey == "Strom2024:GenomeWideAssociationStudyHoarding"
    shared = Names("Strom2024-Old", "Strom2024:GenomeWideAssociationStudy")
    kept = assign_names([a, b], {b.key: shared, a.key: dataclasses.replace(shared, stem="Strom2024-Older")})
    assert kept[b.key] == shared
    assert kept[a.key] == Names("Strom2024-Older", "Strom2024:GenomeWideAssociationStudyb")


@pytest.mark.parametrize(("pattern", "server"), PREPRINT_SERVERS)
def test_every_preprint_pattern_names_its_server(pattern: str, server: str) -> None:
    doi = "10.1101/2024.03.06.24303776" if server == "bioRxiv" else pattern.replace("\\", "") + "x1"
    r = record(f"doi:{doi}", kind=Kind.PREPRINT, container=("Some Container",))
    assert is_preprint_doi(doi)
    assert preprint_server(r) == server


def test_assign_names_keeps_previous_until_base_changes() -> None:
    w = _w("10.1234/a", "Vessel trajectory prediction")
    prev = {"doi:10.1234/a": Names("Spadon2023-Old", "Spadon2023:Old")}
    assert assign_names([w], prev)["doi:10.1234/a"].stem == "Spadon2023-Old"
    moved = _w("10.1234/a", "Vessel trajectory prediction", year=2024)
    assert assign_names([moved], prev)["doi:10.1234/a"].stem == "Spadon2024-VesselTrajectory"


def test_assign_names_fallbacks_and_cap() -> None:
    group = work(
        record(
            "doi:10.1234/g", authors=(Author("", "", literal="COVID-19 Genomics UK Consortium"),), title="", year=None
        )
    )
    long = _w("10.1234/l", " ".join(["Supercalifragilistic"] * 10), family="Wolfeschlegelsteinhausenbergerdorff")
    names = assign_names([group, long], {})
    assert names["doi:10.1234/g"].stem == "Covid19Genomics0000"
    assert len(names["doi:10.1234/l"].stem) <= 60


titles = st.lists(
    st.sampled_from(["Ocean analogs", "Vessel tracks", "Vessel tracks at sea", "AIS", ""]), min_size=1, max_size=8
)


@given(titles, st.randoms())
def test_assign_names_unique_deterministic_stable(ts: list[str], rnd) -> None:
    ws = [_w(f"10.1234/{i}", t) for i, t in enumerate(ts)]
    names = assign_names(ws, {})
    stems = [n.stem.casefold() for n in names.values()]
    assert len(set(stems)) == len(stems)
    shuffled = ws[:]
    rnd.shuffle(shuffled)
    assert assign_names(shuffled, {}) == names
    unrelated = _w("10.1234/zz", "Unrelated", family="Other")
    assert {k: v for k, v in assign_names([*ws, unrelated], names).items() if k != unrelated.key} == names
    for n in names.values():
        assert re.fullmatch(r"[A-Za-z0-9]+-?[A-Za-z0-9]*", n.stem)


_texts = st.text(max_size=12)
_people = st.lists(st.builds(Author, _texts, _texts, st.none() | _texts), max_size=3).map(tuple)


@settings(max_examples=150, deadline=None)
@given(
    st.sampled_from(list(Kind)),
    st.fixed_dictionaries({
        f: st.none() | _texts
        for f in ("event", "publisher", "volume", "number", "pages", "article_number", "url", "language", "school",
                  "institution", "howpublished", "primary_class", "degree")
    }),
    _texts,
    st.lists(_texts, max_size=2).map(tuple),
    _people,
    _people,
    st.booleans(),
)  # fmt: skip
def test_any_record_renders_a_valid_entry(kind, fields, title, container, authors, editors, with_doi) -> None:
    ids = ("doi:10.1234/z", "arxiv:2310.18948") if with_doi else ("arxiv:2310.18948",)
    r = record(*ids, kind=kind, title=title or "T", container=container, editors=editors, **fields)
    r = dataclasses.replace(r, authors=authors)
    assert bib_problems(r) == []


def test_cold_spring_harbor_journal_keeps_its_publisher_and_a_research_square_article_drops_it() -> None:
    gr = record("doi:10.1101/gr.095612.109", container=("Genome Research",), publisher="Cold Spring Harbor Laboratory")
    assert "publisher = {Cold Spring Harbor Laboratory}" in render(
        work(gr), Names("Beiko2009-GenGIS", "Beiko2009:GenGIS")
    )
    rs = record("doi:10.21203/rs.3.rs-1/v1", container=("Some Journal",), publisher="Research Square")
    assert "publisher" not in render(work(rs), Names("Lima2023-X", "Lima2023:X"))


_words = st.lists(st.sampled_from(("Sea", "Ice", "Drift", "Noise")), min_size=1, max_size=5).map(" ".join)


@given(st.lists(_words, min_size=1, max_size=8))
def test_a_stem_takes_words_until_no_other_title_starts_the_same(titles: list[str]) -> None:
    works = [work(record(f"doi:10.1234/{n}", title=t)) for n, t in enumerate(titles)]
    names = assign_names(works, {})
    for w, title in zip(works, titles, strict=True):
        mine, others = title.split(), [t.split() for t in titles if t != title]
        n = min(2, len(mine))
        while n < len(mine) and any(o[:n] == mine[:n] for o in others):
            n += 1
        assert names[w.key].stem.startswith(f"Spadon2023-{''.join(mine[:n])}")


def test_an_honorific_is_no_part_of_a_name_and_a_language_code_is_normalised() -> None:
    r = record("doi:10.1234/a", language="ng", title="A framework for games.",
               authors=(Author("Dr. Marzia", "Zaman"), Author("Dr.Jaume", "Manero"), Author("MS", "Lee")))  # fmt: skip
    entry = read_entry(render(work(r), Names("A2023-X", "A2023:X")))
    assert entry["author"] == "Marzia Zaman and Jaume Manero and M. S. Lee"
    assert (entry["language"], entry["title"]) == ("english", "A framework for games")


def _entry(**kw) -> dict[str, str]:
    return read_entry(render(work(record("doi:10.1234/a", **kw)), Names("A2023-X", "A2023:X")))


def test_greek_letters_and_signs_are_set_as_math() -> None:
    # the default fonts of pdfTeX, XeTeX and LuaTeX hold none of these, and stop or print a gap
    assert _entry(title="Identifying a novel β-lactamase")["title"] == r"Identifying a novel {$\beta$}-lactamase"
    assert _entry(title="μ-PBWT and ΔFosB")["title"] == r"{{$\mu$}-PBWT} and {{$\Delta$}FosB}"
    assert _entry(container=("Faster ϕ queries",))["journal"] == r"Faster {$\phi$} queries"
    assert _entry(title="Ανάλυση δεδομένων")["title"] == "Ανάλυση δεδομένων"
    assert _entry(authors=(Author("Τουσαρ", "Σαρμα"),))["author"] == "Τουσαρ Σαρμα"  # noqa: RUF001


@pytest.mark.parametrize(
    ("given", "family", "expected"),
    [
        ("Fanny-Ève", "Bordeleau", r"Fanny-{\`E}ve Bordeleau"),
        ("Gültekin", "Ünal", r"Gültekin {\"U}nal"),
        ("Ana", "Ávila Santos", r"Ana {{\'A}vila Santos}"),
        ("Juan Pablo", "Sandoval\u2010Alcocer", "Juan Pablo Sandoval-Alcocer"),
        ("Carole\u2010Anne", "Gillis", "Carole-Anne Gillis"),
        ("Yuhao \u201cLeo\u201d", "Lin", "Yuhao ``Leo'' Lin"),
        ("Paul F.", "O\u2019Reilly", "Paul F. O'Reilly"),
    ],
)
def test_bibtex_can_abbreviate_an_accented_or_hyphenated_name(given: str, family: str, expected: str) -> None:
    assert _entry(authors=(Author(given, family),))["author"] == expected


def test_a_thesis_and_a_report_name_the_school_and_institution_that_issued_them() -> None:
    thesis = _entry(kind=Kind.PHDTHESIS, publisher="University of British Columbia")
    assert thesis["school"] == "University of British Columbia" and "publisher" not in thesis
    report = _entry(kind=Kind.TECHREPORT, publisher="Zenodo", institution="Dalhousie University")
    assert report["institution"] == "Dalhousie University" and report["publisher"] == "Zenodo"
    assert _entry(kind=Kind.TECHREPORT, publisher="Zenodo")["institution"] == "Zenodo"


@pytest.mark.parametrize(
    ("given", "family", "expected"),
    [
        # BibTeX abbreviates a word to one letter, so "A.B." lost its B and "{Marcelo de Almeida}" its A
        ("A.B.", "Siddique", "A. B. Siddique"),
        ("Andre C.P.L.", "Carvalho", "Andre C. P. L. Carvalho"),
        ("Alberto RM", "Martinez", "Alberto R. M. Martinez"),
        ("Beatriz SR.", "Oliveira", "Beatriz S. R. Oliveira"),
        ("SR", "Marder", "S. R. Marder"),
        ("JI", "Yingjie", "JI Yingjie"),
        ("Olga YU", "Fedorenko", "Olga YU Fedorenko"),
        ("John III", "Doe", "John III Doe"),
        ("PGC", "ANX", "PGC ANX"),
        ("Marcelo de Almeida", "Maia", "Marcelo {de} Almeida Maia"),
        ("Carol-anne", "Moulton", "{Carol-anne} Moulton"),
        # a particle or an initial on the wrong side of the split
        ("Andre van der", "Hoek", "Andre {van der Hoek}"),
        ("Ronnie de", "Souza Santos", "Ronnie {de Souza Santos}"),
        ("Franceli", "L. Cibrian", "Franceli L. Cibrian"),
        ("Ashfaq", "A. Zamil Adib", "Ashfaq A. {Zamil Adib}"),
        ("Samuel Bruno", "da S. Sousa", "Samuel Bruno {da S. Sousa}"),
        # capitals
        ("CARLOS EDUARDO DE CARVALHO", "DANTAS", "Carlos Eduardo {de} Carvalho Dantas"),
        ("DIBYENDU", "DAS", "Dibyendu Das"),  # a whole surname, not a particle
        ("PHAM VAN", "DAI", "Pham Van Dai"),
        ("DO KYUNG", "KIM", "Do Kyung Kim"),
        ("JO\u00c3O", "DA SILVA", "Jo\u00e3o {da Silva}"),
        ("AZ\u0130Z", "G\u00dcL", "Aziz G\u00fcl"),
        ("MJ", "ADAMSON", "M. J. Adamson"),
        ("MARY", "NG", "Mary Ng"),
        ("YA. YA.", "KANEPS", "Ya. Ya. Kaneps"),
        ("MD Mijanur", "Rahman", "MD Mijanur Rahman"),
        ("MD. SHAHIDUL", "ISLAM", "Md. Shahidul Islam"),
        ("Evangelos", "milios", "Evangelos Milios"),
        ("X", "LI", "X LI"),
        ("darren", "steeves", "{darren} {steeves}"),
        # a group split into a given and a family name
        ("Wellcome Trust", "Case-Control Consortium", "{Wellcome Trust Case-Control Consortium}"),
        ("Eduard", "Study", "Eduard Study"),
    ],
)
def test_a_name_is_split_where_a_style_can_abbreviate_it(given: str, family: str, expected: str) -> None:
    assert _entry(authors=(Author(given, family),))["author"] == expected


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # the acronym is the name, the word that closes the compound is not
        ("An AI-Driven and LLM-Based Coach", "An {AI}-Driven and {LLM}-Based Coach"),
        ("A GNN-Transformer-Based Model on VeReMi-Extension", "A {GNN-Transformer}-Based Model on {VeReMi-Extension}"),
        ("Human\u2013Computer Interaction with AR/VR", "Human\u2013Computer Interaction with {AR}/{VR}"),
        ("Attention-Deficit/Hyperactivity Disorder", "Attention-Deficit/Hyperactivity Disorder"),
        ("Ketos—A Tool", "Ketos—A Tool"),
        # single letters and names in a title-case title
        ("When Can I Use Subclade K? A Study", "When Can {I} Use Subclade {K}? A Study"),
        ("Pain in New Brunswick and the North Atlantic", "Pain in {New} {Brunswick} and the {North} {Atlantic}"),
        ("A New Method for Alzheimer's Disease", "A New Method for {Alzheimer's} Disease"),
        ("A New Bayesian Approach to Item Response", "A New {Bayesian} Approach to Item Response"),
        ("Effects of Acid Deposition on Sugar Maple Decline", "Effects of Acid Deposition on Sugar Maple Decline"),
        ("A Python-Based Bayesian Toolkit", "A {Python}-Based {Bayesian} Toolkit"),
        # a capital inside a sentence-case title is a name whether or not a table holds it
        ("Monitoring harmful algae blooms in Darlings Lake using clustering: The case of ponds",
         "Monitoring harmful algae blooms in {Darlings} {Lake} using clustering: The case of ponds"),
    ],
)  # fmt: skip
def test_protect_braces_what_sentence_case_would_lower(title: str, expected: str) -> None:
    assert protect(title) == expected


@pytest.mark.parametrize(
    ("deposited", "printed"),
    [
        ("ICLR", "ICLR"),
        ("NIME 2021", "NIME 2021"),
        ("PLOS ONE", "PLOS ONE"),
        ("DIGITAL HEALTH", "Digital Health"),
        ("MATERIALS TRANSACTIONS", "Materials Transactions"),
        ("REVISTA NERA", "REVISTA NERA"),
        ("INTERNATIONAL CONFERENCE ON MULTIMODAL INTERACTION", "International Conference on Multimodal Interaction"),
        ("Serious Games and Applications for Health(SeGAH)", "Serious Games and Applications for Health (SeGAH)"),
        ("J. Mach. Learn. Res.", "Journal of Machine Learning Research"),
    ],
)
def test_venue_spelling(deposited: str, printed: str) -> None:
    assert _entry(container=(deposited,))["journal"] == printed


def test_one_publisher_has_one_spelling() -> None:
    assert _entry(publisher="Association for Computing Machinery (ACM)")["publisher"] == "ACM"
    assert _entry(publisher="ACM")["publisher"] == "ACM"
    assert not set(PUBLISHER_NAMES.values()) & PUBLISHER_NAMES.keys()
    preprint = record("openalex:W1", kind=Kind.PREPRINT,
                      container=("Zenodo (CERN European Organization for Nuclear Research)",))  # fmt: skip
    assert preprint_server(preprint) == "Zenodo"


def test_a_new_stem_is_long_enough_to_read_and_an_old_one_stays() -> None:
    a = _w("10.1234/a", "“I Let Depression and Anxiety Drown Me”: A study", "Oduntan")
    b = _w("10.1234/b", "It’s not the arrow, it’s the archer", "Lia")  # noqa: RUF001
    names = assign_names([a, b], {})
    assert names[a.key].stem == "Oduntan2023-ILetDepression"
    assert names[b.key].stem == "Lia2023-ItsNotArrow"
    old = {b.key: Names("Lia2023-ItS", "Lia2023:ItSNotArrow")}
    assert assign_names([a, b], old)[b.key] == old[b.key]


@pytest.mark.parametrize(
    ("tag", "printed"),
    [
        ("en", "english"),
        ("ru", "russian"),
        ("pt-BR", "portuguese"),
        ("fre", "french"),
        ("Hausa", "hausa"),
        ("xx", None),
    ],
)
def test_a_language_is_written_as_the_styles_know_it(tag: str, printed: str | None) -> None:
    # biblatex prints a bare code in the reference ("Title. en. In: ..."), and IEEEtran warns of each one
    assert _entry(language=tag).get("language") == printed


@pytest.mark.parametrize("family", ["Rodrigues Jr", "Rodrigues, Jr.", "Rodrigues III", "Rodrigues"])
def test_a_suffix_a_source_adds_to_the_surname_renames_no_file(family: str) -> None:
    w = work(record("doi:10.3390/app12157618", title="CPAP Adherence", authors=(Author("Jose F.", family),)))
    before = Names("Rodrigues2023-CpapAdherence", "Rodrigues2023:CpapAdherence")
    assert assign_names([w], {w.key: before}) == {w.key: before}


def test_a_file_named_with_the_suffix_keeps_its_name() -> None:
    w = work(record("doi:10.1016/j.ins.2020.09.024", authors=(Author("Jose F.", "Rodrigues-Jr"),)))
    before = Names("RodriguesJr2023-LigDoctor", "RodriguesJr2023:LigDoctor")
    assert assign_names([w], {w.key: before}) == {w.key: before}
    assert assign_names([w], {})[w.key].stem.startswith("Rodrigues2023-")
