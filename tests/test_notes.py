"""Footnotes, repeated table headers, running heads and binding margins."""

import os
import random
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_quality import LOREM, make_epub

from epub2pdf import Options, convert
from epub2pdf.epub import load_epub
from epub2pdf.fonts import discover_fonts
from epub2pdf.layout import Measurer, PageSpec, Style, build_atoms, lay_chapter
from epub2pdf.model import A_LINE, A_SPACE, Atom, Block, LaidBlock
from epub2pdf.notes import place_notes
from epub2pdf.paginate import (
    STRATEGIES, _materialize, _note_pages, _trim, note_area, paginate_optimal, run_strategy,
    score_layout,
)


@pytest.fixture(scope="module")
def m():
    return Measurer(discover_fonts())


def pages_text(path):
    pymupdf = pytest.importorskip("pymupdf")
    with pymupdf.open(path) as doc:
        return [" ".join(p.get_text().split()) for p in doc]


def placed(tmp_path, docs, nav="", at_foot=True, nonlinear=()):
    path = make_epub(tmp_path / "b.epub", docs, nav=nav)
    if nonlinear:
        mark_nonlinear(path, docs, nonlinear)
    book = load_epub(path)
    place_notes(book, at_foot=at_foot)
    return book


def mark_nonlinear(path, docs, names):
    import zipfile
    with zipfile.ZipFile(path) as zf:
        files = {n: zf.read(n) for n in zf.namelist()}
    for name in names:
        ref = f'idref="d{list(docs).index(name)}"'
        files["c.opf"] = files["c.opf"].replace(ref.encode(), (ref + ' linear="no"').encode())
    with zipfile.ZipFile(path, "w") as zf:
        for n, data in files.items():
            zf.writestr(n, data)


def texts(book):
    return [b.text() for ch in book.chapters for b in ch.blocks]


def notes(book):
    spans = [s for ch in book.chapters for b in ch.blocks
             for s in b.spans + [s for row in b.rows for c in row for s in c.spans]]
    return [(n.label, " | ".join(b.text() for b in n.blocks).replace("\u2009", " "))
            for s in spans for n in s.notes]


# ---------------------------------------------------------------- detection --

CALL = '<p>Before <a id="r1" href="#n1">[1]</a> after.</p>'

MARKUPS = {
    "epub3 aside": ('<p>Before<a epub:type="noteref" href="#n1">1</a> after.</p>'
                    '<aside id="n1" epub:type="footnote"><p>1. The note.</p></aside>'),
    "hidden aside": ('<p>Before<a epub:type="noteref" href="#n1">1</a> after.</p>'
                     '<aside hidden="hidden" id="n1" epub:type="footnote">The note.</aside>'),
    "proofreaders": ('<p>Before<a id="A1"></a><a href="#F1" class="fnanchor">[1]</a> after.</p>'
                     '<div class="footnote"><p><a id="F1"></a><a href="#A1"><span class="label">'
                     '[1]</span></a> The note.</p></div>'),
    "return link": (CALL + '<p><a id="n1"><!-- Note --></a></p>'
                    '<p class="foot">1 (<a href="#r1">return</a>)<br/> [ The note.]</p>'),
    "no class at all": CALL + '<div id="n1">1 The note. <a href="#r1">↩</a></div>',
    "target ends the previous paragraph": (
        CALL + '<p>Other text. <a id="n1"></a></p><p class="foot">1 (<a href="#r1">return</a>) '
        'The note.</p>'),
    "brackets outside the link": (
        '<p>Before [<a id="r1" href="#n1">1</a>] after.</p>'
        '<p><a id="n1" href="#r1">1</a>. The note.</p>'),
    "superscript": ('<p>Before<sup id="r1"><a href="#n1">1</a></sup> after.</p>'
                    '<ol><li id="n1">The note.<a href="#r1">^</a></li></ol>'),
}


@pytest.mark.parametrize("name", MARKUPS)
def test_note_markup_styles(tmp_path, name):
    book = placed(tmp_path, {"c.xhtml": MARKUPS[name]})
    assert notes(book) == [("1", "1 The note.")]
    assert texts(book)[0] == "Before1 after."
    assert [t for t in texts(book)[1:] if t != "Other text."] == []
    call = next(s for s in book.chapters[0].blocks[0].spans if s.notes)
    assert call.script == "super" and call.text == "1"


def test_endnote_chapter_moves_and_vanishes(tmp_path):
    docs = {"c1.xhtml": "<h1>One</h1>" + CALL.replace("#n1", "n.xhtml#n1"),
            "c2.xhtml": "<h1>Two</h1><p>Text</p>",
            "n.xhtml": '<h1>Notes</h1><h2>To chapter one</h2><ol><li id="n1"><p>First '
                       'paragraph.</p><p>Second. <a href="c1.xhtml#r1">back</a></p></li></ol>'}
    nav = "<ol>" + "".join(f'<li><a href="{n}">{t}</a></li>' for n, t in
                           (("c1.xhtml", "One"), ("c2.xhtml", "Two"), ("n.xhtml", "Notes"))) + "</ol>"
    book = placed(tmp_path, docs, nav)
    assert notes(book) == [("1", "1 First paragraph. | Second.")]
    assert [ch.title for ch in book.chapters] == ["One", "Two"]
    assert [e.title for e in book.toc] == ["One", "Two"]


def test_uncalled_notes_and_their_title_stay(tmp_path):
    book = placed(tmp_path, {"c.xhtml": CALL + (
        '<h2>Notes</h2><p id="n1">1 <a href="#r1">↩</a> Called.</p><p>2 Nobody calls me.</p>')})
    assert notes(book) == [("1", "1 Called.")]
    assert texts(book) == ["Before1 after.", "Notes", "2 Nobody calls me."]


def test_second_call_is_a_plain_link(tmp_path):
    book = placed(tmp_path, {"c.xhtml": CALL + '<p>Again<a href="#n1">1</a>.</p>'
                             '<div class="footnote" id="n1">1 The note.</div>'})
    assert len(notes(book)) == 1
    again = book.chapters[0].blocks[1].spans[1]
    assert (again.text, again.script, again.href, again.notes) == ("1", "super", "c.xhtml#n1", [])


NOT_NOTES = {
    "contents list": '<p><a id="t1" href="#c1">1</a> The start</p><p id="c1">'
                     '<a href="#t1">1</a> In the beginning.</p>',
    "cross reference": '<p>See equation <a href="#e5">(5)</a> there.</p><p id="e5">x = y</p>',
    "chapter link": '<p>See chapter <a id="x" href="#h">2</a>.</p><h2 id="h"><a href="#x">2</a></h2>',
    "page numbers": '<p>Ahab, <a href="#p12">12</a></p><p>Some<a id="p12"></a> text</p>',
}


@pytest.mark.parametrize("name", NOT_NOTES)
def test_other_links_are_not_notes(tmp_path, name):
    before = placed(tmp_path, {"c.xhtml": NOT_NOTES[name]}, at_foot=False)
    after = placed(tmp_path, {"c.xhtml": NOT_NOTES[name]})
    assert notes(after) == [] and texts(after) == texts(before)


def test_text_run_into_a_note_is_not_buried(tmp_path):
    """Some books forget to close a note: the story then goes on inside it."""
    html = (CALL + '<p class="foot" id="n1">1 (<a href="#r1">return</a>) Short. The story goes '
            'on <a id="r2" href="#n2">2</a> here.</p><p class="foot" id="n2">2 '
            '(<a href="#r2">return</a>) Real note.</p>')
    book = placed(tmp_path, {"c.xhtml": html})
    assert notes(book) == [("2", "2 Real note.")]
    assert "The story goes on2 here." in texts(book)[1]


def test_letter_label_is_not_confused_with_the_first_word(tmp_path):
    book = placed(tmp_path, {"c.xhtml": '<p>Text<a id="r" href="#n">a</a></p>'
                             '<p class="note" id="n">A man. <a href="#r">↩</a></p>'})
    assert notes(book) == [("a", "a A man.")]


@pytest.mark.parametrize("raw, clean", [
    ("[ All of it.]", "All of it."), ("[Footnote 1: See there.]", "See there."),
    ("[Ed.] Not a wrapper.]", "[Ed.] Not a wrapper.]"), ("[Editor's voice.]", "[Editor's voice.]"),
    ("[ One.] And more [two.]", "[ One.] And more [two.]")])
def test_plain_text_wrappers(tmp_path, raw, clean):
    book = placed(tmp_path, {"c.xhtml": CALL + f'<p class="foot" id="n1">1 '
                             f'(<a href="#r1">return</a>) {raw}</p>'})
    assert notes(book) == [("1", "1 " + clean)]


def test_documents_outside_the_reading_order(tmp_path):
    docs = {"c.xhtml": CALL.replace("#n1", "n.xhtml#n1") + "<p>Text</p>",
            "n.xhtml": '<p id="n1">1 The note. <a href="c.xhtml#r1">↩</a></p>',
            "ad.xhtml": "<p>Nobody links here</p>"}
    hidden = ("n.xhtml", "ad.xhtml")
    book = placed(tmp_path, docs, nonlinear=hidden)
    assert notes(book) == [("1", "1 The note.")] and len(book.chapters) == 1
    kept = placed(tmp_path, docs, nonlinear=hidden, at_foot=False)
    assert [ch.src for ch in kept.chapters] == ["c.xhtml", "n.xhtml"]


# --------------------------------------------------------------- pagination --

def line(h=5.0, notes=(), **kw):
    """An atom calling notes of the given line counts."""
    atom = Atom(A_LINE, h, laid=LaidBlock(Block("para")), **kw)
    for n in notes:
        run = [Atom(A_LINE, 4.0, laid=LaidBlock(Block("para")), line_idx=i, line_count=n,
                    note_pos=i, note_left=n - 1 - i) for i in range(n)]
        atom.notes_need = len(atom.notes) + (n if n <= 3 else 2)
        atom.notes += run
    return atom


def stream(rnd, paragraphs, density=0.25, longest=14):
    atoms = []
    for p in range(paragraphs):
        if atoms:
            atoms.append(Atom(A_SPACE, rnd.choice([1.0, 2.0])))
        n = rnd.randint(1, 7)
        for i in range(n):
            called = [rnd.randint(1, longest) for _ in range(rnd.choice([1, 1, 2]))] \
                if rnd.random() < density else []
            atoms.append(line(notes=called, line_idx=i, line_count=n, para_id=p))
    return atoms


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_notes_share_the_page_with_their_call(strategy):
    rnd = random.Random(strategy)
    for _ in range(40):
        atoms = stream(rnd, 12)
        pages = run_strategy(strategy, atoms, atoms, 100.0).pages
        assert [id(a) for p in pages for a in p.atoms if a.kind == A_LINE] \
            == [id(a) for a in atoms if a.kind == A_LINE]
        assert [id(n) for p in pages for n in p.notes] == [id(n) for a in atoms for n in a.notes]
        for p in pages:
            assert sum(p.heights) + note_area(p) <= 100.0 + 1e-6
            assert p.used == pytest.approx(sum(p.heights) + note_area(p))
            here = {id(n) for n in p.notes}
            for a in p.atoms:
                for n in a.notes:
                    if n.note_pos == 0 or (n.note_pos == 1 and n.note_left):
                        assert id(n) in here


def test_optimal_is_optimal_with_notes():
    """Compare with every possible way to break a short chapter."""
    rnd, height, compared, split = random.Random(7), 40.0, 0, 0

    def legal(page, carry):
        need, called = min(2, len(carry)), list(carry)
        for a in page.atoms:
            if a.notes:
                need = len(called) + a.notes_need
                called += a.notes
        return len(page.notes) >= need and sum(page.heights) + note_area(page) <= height + 1e-6

    def explore(atoms, start, pages):
        carry = pages[-1].deferred if pages else []
        if start == len(atoms):
            yield _note_pages(pages, height)
            return
        if carry:
            yield from explore(atoms, start, pages + [_materialize([], height, carry)])
        for end in range(start + 1, len(atoms) + 1):
            if end < len(atoms) and atoms[end].kind == A_SPACE:
                continue
            page = _materialize(_trim(atoms[start:end]), height, carry)
            if not legal(page, carry):
                break
            yield from explore(atoms, end, pages + [page])

    for _ in range(170):
        atoms = stream(rnd, 3, density=0.35, longest=9)
        if len(atoms) > 13:
            continue
        scores = [score_layout(pages, height)[0] for pages in explore(atoms, 0, [])]
        if scores:
            compared += 1
            pages = paginate_optimal(atoms, height)
            split += any(p.deferred for p in pages)
            assert score_layout(pages, height)[0] == pytest.approx(min(scores))
    assert compared > 30 and split > 5


def test_note_longer_than_everything():
    atoms = [line(notes=[70])]
    for name in STRATEGIES:
        pages = run_strategy(name, atoms, atoms, 60.0).pages
        assert sum(len(p.notes) for p in pages) == 70 and not pages[-1].deferred
        assert all(len(p.notes) >= 2 for p in pages)


def table(rows, header=1):
    cells = lambda tag, t: f"<tr><{tag}>{t}</{tag}><{tag}>{t} b</{tag}></tr>"
    return ("<table>" + "".join(cells("th", f"Head{i}") for i in range(header))
            + "".join(cells("td", f"Row{i}") for i in range(rows)) + "</table>")


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_table_header_repeats(m, tmp_path, strategy):
    book = placed(tmp_path, {"c.xhtml": f"<p>{LOREM * 3}</p>{table(70)}<p>{LOREM}</p>"})
    atoms = build_atoms(lay_chapter(book.chapters[0], PageSpec(127, 203, 16, 14, 16, 14),
                                    Style(), m), False)
    pages = run_strategy(strategy, atoms, atoms, 150.0).pages
    assert len(pages) >= 3
    for p in pages:
        assert sum(p.heights) <= 150.0 + 1e-6
        rows = [a for a in p.atoms if a.laid is not None and a.laid.rows]
        if rows:
            assert rows[0].laid.rows[rows[0].line_idx].header
    seen = [a.line_idx for p in pages for a in p.atoms
            if a.laid is not None and a.laid.rows and not a.echo]
    assert seen == list(range(71))


def test_narrow_columns_are_not_squeezed(m, tmp_path):
    rows = "".join(f"<tr><td>Port {i}</td><td>{LOREM}</td></tr>" for i in range(3))
    book = placed(tmp_path, {"c.xhtml": f"<table>{rows}</table>"})
    lb = lay_chapter(book.chapters[0], PageSpec(127, 203, 16, 14, 16, 14), Style(), m)[0]
    assert all(len(r.cells[0].lines) == 1 for r in lb.rows)


# ---------------------------------------------------------------- chapters --

def chapter_starts(tmp_path, body, entries):
    nav = "<ol>" + "".join(f'<li><a href="c.xhtml#{i}">{t}</a></li>' for i, t in entries) + "</ol>"
    book = load_epub(make_epub(tmp_path / "b.epub", {"c.xhtml": body}, nav=nav))
    return [(ch.title, ch.blocks[0].text(), ch.blocks[-1].kind) for ch in book.chapters]


def test_chapters_sharing_a_file_start_new_pages(tmp_path):
    text = f"<p>{LOREM * 20}</p>"
    body = (f'<h1 id="t">Title</h1><h2 id="p">Part One</h2><h3 id="a">First</h3>{text}<hr/>'
            f'<h3 id="b">Second</h3>{text}<h4 id="x">Not listed</h4>{text}<h3 id="c">Third</h3>{text}')
    entries = [("p", "Part One"), ("a", "First"), ("b", "Second"), ("c", "Third")]
    assert chapter_starts(tmp_path, body, entries) == [
        ("Part One", "Title", "para"), ("Second", "Second", "para"), ("Third", "Third", "para")]


def test_short_poems_keep_running_on(tmp_path):
    poem = "<p>Four short lines<br/>of verse</p>"
    body = "".join(f'<h2 id="p{i}">Poem {i}</h2>{poem * 3}' for i in range(9))
    assert len(chapter_starts(tmp_path, body, [(f"p{i}", f"Poem {i}") for i in range(9)])) == 1


# --------------------------------------------------------------------- pdf --

def sample(tmp_path):
    docs = {"c1.xhtml": f'<h1>The Harbour</h1><p>{LOREM}Call<a id="r" href="n.xhtml#n">[1]</a> '
                        f'{LOREM * 9}</p><p>{LOREM * 40}</p>',
            "c2.xhtml": f"<h1>The Island</h1><p>{LOREM * 40}</p>",
            "n.xhtml": '<h1>Notes</h1><p id="n">1 Xylophone. <a href="c1.xhtml#r">↩</a></p>'}
    nav = ('<ol><li><a href="c1.xhtml">The Harbour</a></li><li><a href="c2.xhtml">The Island'
           '</a></li><li><a href="n.xhtml">Notes</a></li></ol>')
    return make_epub(tmp_path / "b.epub", docs, nav=nav)


def test_footnotes_in_the_pdf(tmp_path):
    src, out = sample(tmp_path), str(tmp_path / "o.pdf")
    report = convert(src, out, Options(page_size="5x8"))
    body = pages_text(out)[2:]                       # after title page and contents
    assert report.footnotes == 1 and report.warnings == []
    assert "Xylophone" in body[0] and sum("Xylophone" in t for t in body) == 1
    assert body[0].index("Xylophone") > body[0].index("correspondence")
    report = convert(src, out, Options(page_size="5x8", footnotes=False))
    body = pages_text(out)[2:]
    assert report.footnotes == 0 and "Xylophone" in body[-1] and "Notes" in body[-1]


def test_running_heads(tmp_path):
    src, out = sample(tmp_path), str(tmp_path / "o.pdf")
    convert(src, out, Options(page_size="5x8"))
    body = pages_text(out)[2:]
    island = next(i for i, t in enumerate(body) if "The Island The harbour" in t)
    assert island >= 3
    for i, t in enumerate(body):
        title = "The Harbour" if i < island else "The Island"
        if i in (0, island):
            assert "Test Book" not in t and t.count(title) == 1       # just the heading
        else:
            assert ("Test Book" in t, title in t) == ((False, True) if i % 2 == 0 else (True, False))
    convert(src, out, Options(page_size="5x8", running_heads=False))
    assert not any("Test Book" in t for t in pages_text(out)[2:])


def test_gutter_mirrors_margins(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    src, out = sample(tmp_path), str(tmp_path / "o.pdf")
    convert(src, out, Options(page_size="5x8", gutter=10.0, toc=False))
    with pymupdf.open(out) as doc:
        labels = [p.get_label() for p in doc]
        assert labels.index("1") % 2 == 0                 # a right-hand page
        left = [min((w[0] for w in p.get_text("words")), default=0) * 25.4 / 72 for p in doc]
    first = labels.index("1")
    assert left[first] == pytest.approx(24.0, abs=0.6)
    assert left[first + 1] == pytest.approx(14.0, abs=0.6)
