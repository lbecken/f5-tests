"""Regression tests for content fidelity and typographic quality.

Each of these reproduces a defect that used to be visible in converted books.
"""

import io
import os
import random
import re
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from epub2pdf import Options, convert
from epub2pdf.content import parse_document
from epub2pdf.css import StyleSheet
from epub2pdf.epub import EpubError, load_epub
from epub2pdf.fonts import FontSet, discover_fonts
from epub2pdf.judge import OllamaJudge, first_difference, parse_choice
from epub2pdf.layout import Measurer, PageSpec, Style, Typesetter, build_atoms, lay_chapter
from epub2pdf.linebreak import GLUE, HYPHEN, break_paragraph
from epub2pdf.model import (
    A_IMAGE, A_LINE, A_SPACE, Atom, Block, CandidateLayout, Chapter, ImageRef, Page, Span,
)
from epub2pdf.paginate import (
    flush_bottoms, paginate_float, paginate_greedy, paginate_optimal, run_strategy,
    score_layout,
)

LOREM = ("The harbour lay perfectly still beneath an uncharacteristically magnificent "
         "sunrise, and the lighthouse-keeper's extraordinarily melancholy daughter "
         "considered the responsibilities of international correspondence. ")

SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" width="4ex" height="2ex" '
       b'style="vertical-align: -0.5ex" viewBox="0 0 40 20">'
       b'<title>formula</title><path d="M0 0H40V20H0Z"/></svg>')


def png(w=200, h=120, color="#804040"):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


def make_epub(path, docs, files=None, nav="", ncx="", extra_meta="", language="en",
              encryption=""):
    """docs: {name: body html}. Returns the path."""
    files = dict(files or {})
    types = {"png": "image/png", "svg": "image/svg+xml", "css": "text/css"}
    items = [f'<item id="d{i}" href="{n}" media-type="application/xhtml+xml"/>'
             for i, n in enumerate(docs)]
    items += [f'<item id="f{i}" href="{n}" media-type="{types[n.rsplit(".")[-1]]}"/>'
              for i, n in enumerate(files)]
    if nav:
        items.append('<item id="nav" href="nav.xhtml" properties="nav" '
                     'media-type="application/xhtml+xml"/>')
        files["nav.xhtml"] = ('<html xmlns:epub="http://www.idpf.org/2007/ops"><body>'
                              f'<nav epub:type="toc">{nav}</nav></body></html>')
    if ncx:
        items.append('<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>')
        files["toc.ncx"] = f"<ncx><navMap>{ncx}</navMap></ncx>"
    link = '<link rel="stylesheet" href="style.css"/>' if "style.css" in files else ""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("META-INF/container.xml", """<container version="1.0"
xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>
<rootfile full-path="c.opf" media-type="application/oebps-package+xml"/></rootfiles></container>""")
        if encryption:
            zf.writestr("META-INF/encryption.xml", encryption)
        zf.writestr("c.opf", f"""<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Test Book</dc:title>
<dc:creator>Writer</dc:creator><dc:language>{language}</dc:language>{extra_meta}</metadata>
<manifest>{''.join(items)}</manifest>
<spine>{''.join(f'<itemref idref="d{i}"/>' for i in range(len(docs)))}</spine></package>""")
        for name, body in docs.items():
            zf.writestr(name, f"<html><head><title/>{link}</head><body>{body}</body></html>")
        for name, data in files.items():
            zf.writestr(name, data)
    return str(path)


def blocks_of(html, css="", images=None):
    def load(src):
        data = (images or {}).get(src)
        return ImageRef(src, png(), "PNG", *data) if data else None
    sheet = StyleSheet([css]) if css else None
    return parse_document(f"<html><body>{html}</body></html>".encode(), load, "d.xhtml",
                          stylesheets=(lambda soup: sheet) if sheet else None)


def pdf_text(path):
    from pypdf import PdfReader
    return "\n".join(p.extract_text() or "" for p in PdfReader(path).pages)


@pytest.fixture(scope="module")
def m():
    return Measurer(discover_fonts())


SPEC = PageSpec(152.4, 228.6, 16, 14, 16, 14)


# ------------------------------------------------------------------- content

def test_comments_are_not_text():
    assert [b.text() for b in blocks_of("<!-- secret --><p>a<!-- x -->b</p>")] == ["ab"]


def test_br_survives_following_text():
    b, = blocks_of("<p>one<br/>two<br/>three</p>")
    assert b.text() == "one\ntwo\nthree"


@pytest.mark.parametrize("html", [
    "<ul><li><p>one</p><p>more</p></li><li>two<ul><li>in</li></ul></li></ol>",
    "<ul><li><div><p>one</p></div><p>more</p></li><li><p>two</p><ul><li><p>in</p></li></ul></li></ul>",
])
def test_list_markers_survive_nested_blocks(html):
    got = [(b.kind, b.marker, b.level, b.text()) for b in blocks_of(html)]
    assert got == [("item", "•", 1, "one"), ("item", "", 1, "more"),
                   ("item", "•", 1, "two"), ("item", "–", 2, "in")]


def test_ordered_list_numbering():
    html = ('<ol start="5"><li>a</li><li value="9">b</li><li>c</li></ol>'
            '<ol type="a"><li>x</li></ol><ol type="I"><li>x</li><li>y</li></ol>')
    assert [b.marker for b in blocks_of(html)] == ["5.", "9.", "10.", "a.", "I.", "II."]


def test_css_classes_carry_meaning():
    css = (".it{font-style:italic} p .b{font-weight:700} .c{text-align:center} "
           ".no{display:none} @media amzn-kf8 {.x{display:none}} "
           ".sc{font-variant:small-caps} .n{font-size:.7em;vertical-align:0.3em}")
    blocks = blocks_of('<p><span class="it">i</span> <span class="b">b</span> '
                       '<span class="sc">Sc</span> <a class="n">1</a></p>'
                       '<p class="c">mid</p><p class="no">gone</p><p class="x">stay</p>', css)
    assert [b.text() for b in blocks] == ["i b Sc 1", "mid", "stay"]
    spans = {s.text: s for s in blocks[0].spans}
    assert spans["i"].italic and not spans["i"].bold
    assert spans["b"].bold and spans["Sc"].smallcaps and spans["1"].script == "super"
    assert blocks[1].align == "center"


def test_css_specificity_and_inline_style():
    css = "p.a span{font-style:italic} span{font-style:normal} .z{font-weight:bold !important}"
    b, = blocks_of('<p class="a"><span>x</span><span class="z" style="font-weight:normal">y'
                   '</span><span style="font-style:normal">z</span></p>', css)
    assert [(s.text, s.italic) for s in b.spans] == [("x", True), ("y", True), ("z", False)]


def test_scripts_quotes_and_hidden_page_numbers():
    b, = blocks_of('<p>H<sub>2</sub>O x<sup>3</sup> <q>hi</q>'
                   '<span epub:type="pagebreak" id="p7">7</span></p>')
    assert b.text() == "H2O x3 “hi”"
    assert [s.text for s in b.spans if s.script] == ["2", "3"]


def test_floated_note_label_stays_on_its_line():
    css = ".l{float:left;display:block} .v{display:block}"
    b, = blocks_of('<p><span class="l">1</span> Note text</p>', css)
    assert b.text() == "1 Note text"
    b, = blocks_of('<p><span class="v">one</span><span class="v">two</span></p>', css)
    assert b.text() == "one\ntwo"


def test_blockquote_through_div():
    b, = blocks_of("<blockquote><div>said</div></blockquote>")
    assert (b.kind, b.quote) == ("quote", 1)


def test_scene_breaks():
    blocks = blocks_of("<p>a</p><p>* * *</p><p>b</p><p>&#160;</p><p>c</p>")
    assert [b.kind for b in blocks] == ["para", "para", "para", "gap", "para"]
    assert blocks[1].align == "center"
    assert blocks[2].no_indent and blocks[4].no_indent


def test_zero_indent_everywhere_is_not_an_exception():
    css = "p{text-indent:0}"
    assert not blocks_of("<p>a</p><p>b</p>", css)[1].no_indent
    css = "p{text-indent:1em} .f{text-indent:0}"
    flags = [b.no_indent for b in blocks_of('<p>a</p><p class="f">b</p><p>c</p>', css)]
    assert flags == [False, True, False]


def test_small_images_stay_in_the_line():
    images = {"dot.png": (16, 16), "big.png": (900, 600)}
    b, = blocks_of('<p>see <img src="dot.png"/> here</p>', images=images)
    assert sum(s.image is not None for s in b.spans) == 1
    got = blocks_of('<p>see <img src="big.png"/> here</p>', images=images)
    assert [x.kind for x in got] == ["para", "image", "para"]
    assert got[1].mid_sentence and got[2].no_indent
    got = blocks_of('<p><img src="dot.png"/></p>', images=images)
    assert [x.kind for x in got] == ["image"]


def test_missing_image_prints_alt_and_warns():
    warnings = []
    blocks = parse_document(b'<body><p>x <img src="no.png" alt="A map"/></p></body>',
                            lambda s: None, warn=warnings.append)
    assert "[A map]" in blocks[0].text()
    assert "no.png" in warnings[0]


def test_table_structure():
    b, = blocks_of('<table><tr><th>A</th><th>B</th><th>C</th></tr>'
                   '<tr><td rowspan="2">1</td><td colspan="2">2</td></tr>'
                   '<tr><td>3</td><td>4</td></tr></table>')
    assert b.kind == "table"
    assert [[("".join(s.text for s in c.spans), c.colspan) for c in r] for r in b.rows] == [
        [("A", 1), ("B", 1), ("C", 1)], [("1", 1), ("2", 2)], [("", 1), ("3", 1), ("4", 1)]]


def test_layout_table_becomes_paragraphs():
    blocks = blocks_of("<table><tr><td><p>one</p><p>two</p></td></tr></table>")
    assert [b.text() for b in blocks] == ["one", "two"]


def test_pre_keeps_alignment_and_styles():
    blocks = blocks_of("<pre>\na    = 1\n\n<b>bb</b>   = 2\n</pre>")
    assert [b.text().replace("\u00a0", " ") for b in blocks] == ["a    = 1", " ", "bb   = 2"]
    assert blocks[2].spans[0].bold and blocks[0].code_cols == 8


def test_mathml_keeps_structure():
    b, = blocks_of("<p><math><mi>E</mi><mo>=</mo><mfrac><mn>1</mn><mn>2</mn></mfrac>"
                   "<msup><mi>c</mi><mn>2</mn></msup></math></p>")
    assert b.text().replace("\u00a0", "") == "E=1/2c2"
    assert b.spans[-1].script == "super"


# --------------------------------------------------------------- line breaking

def _line_text(line):
    return "".join((" " if w.space_before else "") + w.text for w in line.words)


def test_no_space_between_style_change_and_punctuation(m):
    b, = blocks_of("<p>(<i>Really</i>?) un<b>believ</b>able, <i>yes</i>.</p>")
    ts = Typesetter(m, Style())
    line, = ts.lines(b.spans, 11, 120)
    assert _line_text(line) == "(Really?) unbelievable, yes."


def test_forced_breaks_survive_first_line_indent(m):
    b = blocks_of("<p>x</p><p>alpha<br/>beta<br/>gamma</p>")[1]
    ts = Typesetter(m, Style())
    lines = ts.lines(b.spans, 11, 120, 115)
    assert [_line_text(ln) for ln in lines] == ["alpha", "beta", "gamma"]
    assert all(ln.is_last for ln in lines)          # never stretched


def test_soft_hyphens_are_invisible_unless_used(m):
    spans = [Span("inter\u00adnation\u00adal\u00adization " * 6)]
    lines = Typesetter(m, Style()).lines(spans, 11, 60)
    text = " ".join(_line_text(ln) for ln in lines)
    assert "\u00ad" not in text
    assert text.replace("- ", "").count("internationalization") == 6


@pytest.mark.parametrize("hyphenate", [True, False])
def test_lines_fit_and_lose_nothing(m, hyphenate):
    rnd = random.Random(3)
    ts = Typesetter(m, Style(hyphenate=hyphenate))
    words = LOREM.split() + ["a", "https://example.org/a/very/long/path?with=query&more=1",
                             "x" * 120, "well-known", "yes—no"]
    for width in (18, 45, 124):
        text = " ".join(rnd.choice(words) for _ in range(60))
        lines = ts.lines([Span(text)], 11, width, width - 5)
        for i, ln in enumerate(lines):
            room = width - 5 if i == 0 else width
            shrink = ln.gaps * ln.space_width * 0.25
            assert ln.natural_width - shrink <= room + 0.3
        got = "".join(_line_text(ln)[:-1] if ln.hyphenated else _line_text(ln) for ln in lines)
        assert got.replace(" ", "") == text.replace(" ", "")


def test_total_fit_beats_first_fit():
    rnd = random.Random(5)
    for _ in range(30):
        widths = [rnd.uniform(3, 22) for _ in range(60)]
        joints = [GLUE] * 60

        def demerits(lines):        # Knuth & Plass' badness, computed independently
            out, before = 0.0, 0.0
            for a, b in lines[:-1]:
                r = (100 - sum(widths[a:b]) - (b - a - 1) * 2.0) / ((b - a - 1) * 1.0)
                r = r * 2 if r < 0 else r
                out += (10 + 100 * abs(r) ** 3) ** 2 + 2500 * (abs(r - before) > 1 and a > 0)
                before = r
            return out
        greedy, start, cur = [], 0, 0.0
        for i, w in enumerate(widths):
            if i > start and cur + 2.0 + w > 100:
                greedy.append((start, i))
                start, cur = i, w
            else:
                cur += w + (2.0 if i > start else 0.0)
        greedy.append((start, 60))
        best = break_paragraph(widths, joints, 2.0, 1.0, 100, 100)
        assert [x for a, b in best for x in range(a, b)] == list(range(60))
        assert demerits(best) <= demerits(greedy) + 1e-6


def test_hyphenation_only_when_needed():
    # fits perfectly without the hyphen joint
    lines = break_paragraph([48, 50, 10, 10], [GLUE, HYPHEN, GLUE, GLUE], 2, 1, 100, 100)
    assert lines[0] == (0, 2) or lines[0] == (0, 1)
    assert sum(b - a for a, b in lines) == 4


def test_exact_fit_single_piece():
    assert break_paragraph([100.0000005], [GLUE], 2, 1, 100, 100) == [(0, 1)]


def test_language_selects_hyphenation(m):
    german = Typesetter(m, Style(language="de"))
    english = Typesetter(m, Style(language="en-US"))
    unknown = Typesetter(m, Style(language="zh"))
    word = "Donaudampfschifffahrtsgesellschaft"
    assert german._hyphen_points(word) and unknown.dic is None
    assert english._hyphen_points("correspondence")


# ----------------------------------------------------------------- pagination

def _para(n, pid, kind="para"):
    laid = type("L", (), {"block": type("B", (), {"kind": kind})()})()
    return [Atom(A_LINE, 5.0, laid=laid, para_id=pid, line_idx=i, line_count=n)
            for i in range(n)]


def test_floated_image_takes_its_caption_along():
    image = Atom(A_IMAGE, 30.0, para_id=1, line_idx=0, line_count=1, keep_with_next=True)
    caption = _para(1, 2, "caption")
    atoms = (_para(8, 0) + [Atom(A_SPACE, 3.0), image, Atom(A_SPACE, 1.5)] + caption
             + [Atom(A_SPACE, 3.0)] + _para(8, 3))
    pages, floats = paginate_float(atoms, 52.0)
    assert floats == 1
    where = {id(a): i for i, p in enumerate(pages) for a in p.atoms}
    assert where[id(image)] == where[id(caption[0])]
    drawn = [a for p in pages for a in p.atoms if a.kind != A_SPACE]
    assert len(drawn) == 8 + 1 + 1 + 8
    # no hole is left where the image used to be
    assert all(a.kind != A_SPACE for a in pages[0].atoms)


def test_float_optimal_repairs_what_floating_breaks():
    rnd = random.Random(8)
    wins = 0
    for _ in range(40):
        atoms = []
        for pid in range(12):
            atoms += _para(rnd.randint(2, 9), pid)
            if rnd.random() < 0.3:
                atoms += [Atom(A_SPACE, 3.0), Atom(A_IMAGE, rnd.uniform(12, 40)),
                          Atom(A_SPACE, 3.0)]
        atoms = [a for a in atoms]
        plain = run_strategy("float", atoms, atoms, 50.0)
        better = run_strategy("float-optimal", atoms, atoms, 50.0)
        content = lambda c: sorted(id(a) for p in c.pages for a in p.atoms if a.kind != A_SPACE)
        assert content(plain) == content(better) == sorted(
            id(a) for a in atoms if a.kind != A_SPACE)
        wins += better.score < plain.score
    assert wins > 20


def test_short_listing_is_kept_whole():
    blocks = blocks_of("<pre>a\nb\nc</pre>")
    assert [b.keep_with_next for b in blocks] == [True, True, False]
    blocks = blocks_of("<pre>" + "\n".join("x" * 20) + "</pre>")
    assert [i for i, b in enumerate(blocks) if b.keep_with_next] == [0, 18]


def test_equations_never_float():
    atoms = _para(8, 0) + [Atom(A_IMAGE, 15.0, floatable=False)] + _para(6, 1)
    assert paginate_float(atoms, 50.0)[1] == 0


def test_heading_lines_stay_together(m):
    ch = Chapter("t", [Block("para", [Span(LOREM * 3)]),
                       Block("heading", [Span("VI"), Span("", brk=True), Span("The Title")],
                             level=3, keep_with_next=True),
                       Block("para", [Span(LOREM * 3)])])
    atoms = build_atoms(lay_chapter(ch, SPEC, Style(), m), False)
    heading = [a for a in atoms if a.laid and a.laid.block.kind == "heading"]
    assert len(heading) == 2 and all(a.keep_with_next for a in heading)


def test_optimal_wins_or_ties_without_floats():
    rnd = random.Random(11)
    for _ in range(25):
        atoms = []
        for pid in range(20):
            atoms += _para(rnd.randint(1, 9), pid, rnd.choice(["para", "item", "heading"]))
            atoms[-1].hyphenated = rnd.random() < 0.2
            atoms[-1].keep_with_next = atoms[-1].laid.block.kind == "heading"
            atoms.append(Atom(A_SPACE, rnd.choice([0.5, 1.5, 4.0])))
        atoms.pop()
        scores = {s: run_strategy(s, atoms, atoms, 50.0).score
                  for s in ("greedy", "fixup", "optimal")}
        assert scores["optimal"] <= min(scores.values()) + 1e-6


def test_flush_bottoms_fills_small_gaps_only():
    def page(n, space):
        p = Page()
        for a in _para(n, 0):
            p.add(a)
        p.add(Atom(A_SPACE, space))
        p.add(_para(1, 1)[0])
        return p
    near, far, last = page(7, 4.0), page(3, 4.0), page(7, 4.0)
    flush_bottoms([near, far, last], 46.0)
    assert sum(near.heights) == pytest.approx(46.0)
    assert sum(far.heights) == pytest.approx(24.0)
    assert sum(last.heights) == pytest.approx(44.0)


# ---------------------------------------------------------------------- fonts

def test_incomplete_family_is_not_preferred(tmp_path):
    full = discover_fonts()
    if not full.embedded or full.substituted:
        pytest.skip("needs one complete serif family")
    import shutil
    shutil.copy(full.paths[""], tmp_path / "Georgia.ttf")      # regular only
    fs = discover_fonts(extra_dirs=[str(tmp_path)])
    assert not fs.substituted
    assert len(set(fs.paths.values())) == 4


def test_fallback_font_supplies_missing_glyphs(m):
    if not m.fonts.embedded:
        pytest.skip("no fonts")
    runs = m.runs("a\U0010fffdb", "")
    assert "".join(t for t, _ in runs) == "a\U0010fffdb"
    assert "\U0010fffd" in m.missing


def test_core_font_fallback_degrades(tmp_path, monkeypatch):
    conv = sys.modules["epub2pdf.convert"]       # the package exports a function of that name
    monkeypatch.setattr(conv, "discover_fonts", lambda *a: FontSet("", {}))
    src = make_epub(tmp_path / "b.epub", {"a.xhtml": "<h1>T</h1><p>“Hé” — <i>x</i> → y</p>"})
    convert(src, str(tmp_path / "o.pdf"))
    assert "Hé" in pdf_text(str(tmp_path / "o.pdf"))


# ---------------------------------------------------------------------- judge

def test_judge_answers_are_unambiguous():
    assert parse_choice("B", 3) == 1
    assert parse_choice("**C**.", 3) == 2
    assert parse_choice("I prefer candidate A because B is loose", 3) == 0
    assert parse_choice("no idea", 3) is None


def test_judge_sees_anonymous_candidates(monkeypatch):
    def cand(name, n):
        p = Page()
        for a in _para(n, 0):
            p.add(a)
        same = Page()
        same.add(_para(1, 9)[0])
        return CandidateLayout(name, [same, p])
    cands = [cand("optimal", 4), cand("optimal-shrink", 5)]
    assert first_difference(cands) == 1
    judge, sent = OllamaJudge(model="text"), []
    monkeypatch.setattr(judge, "_chat", lambda msgs: sent.append(msgs) or "B")
    assert judge.pick(cands) == "optimal-shrink"
    assert "optimal" not in sent[0][1]["content"]


# ----------------------------------------------------------------- end-to-end

def test_links_toc_and_outline(tmp_path):
    from pypdf import PdfReader
    filler = f"<p>{LOREM * 4}</p>" * 8
    src = make_epub(
        tmp_path / "b.epub",
        {"a.xhtml": f'<h1>One</h1><p>see <a href="b.xhtml#deep">there</a> and '
                    f'<a href="https://example.com/">web</a></p>{filler}'
                    f'<h2 id="s">Sub</h2>{filler}',
         "b.xhtml": f'<h1>Two</h1>{filler}<p id="deep">TARGET</p>'},
        nav='<ol><li><a href="a.xhtml">One</a><ol><li><a href="a.xhtml#s">Sub</a></li></ol>'
            '</li><li><a href="b.xhtml">Two</a></li></ol>')
    out = str(tmp_path / "o.pdf")
    report = convert(src, out, Options())
    assert report.warnings == []
    r = PdfReader(out)
    flat = lambda o: [flat(x) if isinstance(x, list) else x.title for x in o]
    assert flat(r.outline) == ["One", ["Sub"], "Two"]
    ids = {p.indirect_reference.idnum: i for i, p in enumerate(r.pages)}
    uris, hits = [], []
    for p in r.pages:
        for annot in p.get("/Annots") or []:
            a = annot.get_object()
            if "/A" in a and "/URI" in a["/A"]:
                uris.append(a["/A"]["/URI"])
            else:
                dest = a["/Dest"] if "/Dest" in a else a["/A"]["/D"]
                hits.append(ids[dest[0].idnum])
    assert uris == ["https://example.com/"]
    texts = [p.extract_text() for p in r.pages]
    target = next(i for i, t in enumerate(texts) if "TARGET" in t)
    assert target in hits
    sub = next(i for i, t in enumerate(texts) if re.search(r"^\s*Sub\s*$", t, re.M) and i > 1)
    assert sub in hits
    assert r.page_labels[1] == "i" and r.page_labels[2] == "1"
    assert r.trailer["/Root"]["/Lang"] == "en"


def test_ncx_nesting(tmp_path):
    src = make_epub(
        tmp_path / "b.epub", {"a.xhtml": '<h1>A</h1><p>x</p><h2 id="k">K</h2><p>y</p>'},
        ncx='<navPoint><navLabel><text>A</text></navLabel><content src="a.xhtml"/>'
            '<navPoint><navLabel><text>K</text></navLabel><content src="a.xhtml#k"/>'
            '</navPoint></navPoint>')
    assert [(e.title, e.target, e.level) for e in load_epub(src).toc] == [
        ("A", "a.xhtml", 0), ("K", "a.xhtml#k", 1)]


def test_book_without_toc_gets_one_from_headings(tmp_path):
    src = make_epub(tmp_path / "b.epub", {"a.xhtml": "<h1>A</h1><p>x</p><h2>B</h2><p>y</p>"})
    assert [(e.title, e.level) for e in load_epub(src).toc] == [("A", 0), ("B", 1)]


def test_anchors_of_empty_documents_move_on(tmp_path):
    src = make_epub(tmp_path / "b.epub",
                    {"a.xhtml": '<h2 id="x"></h2>', "b.xhtml": "<p>text</p>"},
                    nav='<ol><li><a href="a.xhtml#x">Part</a></li></ol>')
    book = load_epub(src)
    assert "a.xhtml#x" in book.chapters[0].blocks[0].spans[0].anchors


def test_svg_equations_are_drawn(tmp_path):
    src = make_epub(tmp_path / "b.epub",
                    {"a.xhtml": '<p>so <img src="eq.svg"/> holds</p><p><img src="eq.svg"/></p>'
                                '<p>and <svg viewBox="0 0 10 10" width="1em" height="1em">'
                                '<path d="M0 0H9V9Z"/></svg> too</p>'},
                    files={"eq.svg": SVG})
    book = load_epub(src)
    kinds = [b.kind for b in book.chapters[0].blocks]
    assert kinds == ["para", "image", "para"]
    use = book.chapters[0].blocks[0].spans[1].image
    assert use.valign_em == pytest.approx(-0.225)
    report = convert(src, str(tmp_path / "o.pdf"))
    assert report.warnings == []


def test_css_files_are_loaded(tmp_path):
    src = make_epub(tmp_path / "b.epub", {"a.xhtml": '<p>a <span class="i">b</span></p>'},
                    files={"style.css": ".i{font-style:italic}"})
    assert load_epub(src).chapters[0].blocks[0].spans[-1].italic


def test_split_files_flow_on(tmp_path):
    src = make_epub(
        tmp_path / "b.epub",
        {"a.xhtml": f"<h1>One</h1><p>{LOREM * 20}</p>", "b.xhtml": "<p>goes on</p>",
         "dedication.xhtml": "<p>For you</p>"},
        nav='<ol><li><a href="a.xhtml">One</a></li></ol>')
    chapters = load_epub(src).chapters
    assert [c.blocks[-1].text() for c in chapters] == ["goes on", "For you"]


def test_drm_is_reported(tmp_path):
    xml = ('<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
           'xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData>'
           '<enc:EncryptionMethod Algorithm="{}"/></enc:EncryptedData></encryption>')
    docs = {"a.xhtml": "<p>x</p>"}
    drm = make_epub(tmp_path / "d.epub", docs,
                    encryption=xml.format("http://www.w3.org/2001/04/xmlenc#aes256-cbc"))
    with pytest.raises(EpubError, match="DRM"):
        load_epub(drm)
    font = make_epub(tmp_path / "f.epub", docs,
                     encryption=xml.format("http://www.idpf.org/2008/embedding"))
    assert load_epub(font).chapters


def test_words_are_separated_in_the_text_layer(tmp_path):
    src = make_epub(tmp_path / "b.epub", {"a.xhtml": f"<h1>T</h1><p>{LOREM}</p>"})
    out = str(tmp_path / "o.pdf")
    convert(src, out, Options(hyphenate=False))
    assert " ".join(LOREM.split()) in " ".join(pdf_text(out).split())


def test_huge_table_row_still_prints(tmp_path):
    cell = f"<td>{LOREM * 12}</td>"
    src = make_epub(tmp_path / "b.epub", {"a.xhtml": f"<table><tr>{cell * 3}</tr></table>"})
    out = str(tmp_path / "o.pdf")
    convert(src, out, Options(hyphenate=False))
    assert pdf_text(out).count("melancholy") == 36


def test_margins_that_leave_no_room(tmp_path):
    src = make_epub(tmp_path / "b.epub", {"a.xhtml": "<p>x</p>"})
    with pytest.raises(ValueError, match="margins"):
        convert(src, str(tmp_path / "o.pdf"), Options(margins=(70, 70, 70, 70)))


def test_random_markup_never_crashes_or_loses_text(tmp_path):
    """Nest random tags; every word must reach the PDF exactly once."""
    rnd = random.Random(2024)
    counter = iter(range(10 ** 6))

    def words():
        return " ".join(f"w{next(counter)}q" for _ in range(rnd.randint(1, 12)))

    def inline(depth):
        out = words()
        for _ in range(rnd.randint(0, 2)):
            tag = rnd.choice(["b", "i", "code", "span", "a", "sup", "small"])
            out += rnd.choice(["", " "]) + f"<{tag}>{inline(depth - 1) if depth else words()}</{tag}>"
            out += rnd.choice(["", "<br/>", " "]) + words()
        return out

    def block(depth):
        kind = rnd.choice(["p", "p", "h3", "pre", "ul", "ol", "blockquote", "div",
                           "table", "dl", "figure"])
        if depth == 0 or kind in ("p", "h3", "pre"):
            kind = kind if kind in ("p", "h3", "pre") else "p"
            return f"<{kind}>{inline(1)}</{kind}>"
        kids = [rnd.choice([block(depth - 1), inline(1)]) for _ in range(rnd.randint(1, 3))]
        if kind in ("ul", "ol"):
            return f"<{kind}>" + "".join(f"<li>{k}</li>" for k in kids) + f"</{kind}>"
        if kind == "table":
            row = "".join(f"<td>{inline(1)}</td>" for _ in range(rnd.randint(1, 4)))
            return f"<table>{f'<tr>{row}</tr>'}<tr><td>{kids[0]}</td></tr></table>"
        if kind == "dl":
            return f"<dl><dt>{words()}</dt><dd>{kids[0]}</dd></dl>"
        if kind == "figure":
            return f"<figure>{kids[0]}<figcaption>{words()}</figcaption></figure>"
        return f"<{kind}>" + "".join(kids) + f"</{kind}>"

    docs = {f"c{i}.xhtml": "".join(block(3) for _ in range(12)) for i in range(8)}
    expected = [int(n) for d in docs.values() for n in re.findall(r"w(\d+)q", d)]
    src = make_epub(tmp_path / "b.epub", docs)
    out = str(tmp_path / "o.pdf")
    convert(src, out, Options(toc=False, page_size="5x8", page_numbers=False,
                              hyphenate=False, running_heads=False))
    body = re.sub(r"\s", "", pdf_text(out))
    seen = [int(n) for n in re.findall(r"w(\d+)q", body)]
    assert sorted(seen) == sorted(expected)
