"""Render paginated chapters to the final PDF (fpdf2).

Pagination decided *what* goes on each page; this module only draws: words
(justified, kerned), images, tables, rules, footnotes, running heads, folios,
cover, printed TOC, the PDF outline and the links between them.
"""

from __future__ import annotations

import io
import re
from typing import Dict, List, Optional, Sequence, Set, Tuple

from fpdf import FPDF
from fpdf.enums import PageLayout

from .content import _roman
from .layout import BASELINE, Measurer, PageSpec, PT_TO_MM, Style, Typesetter
from .model import (
    A_IMAGE, A_LINE, A_SPACE, Atom, Chapter, ImageRef, LaidBlock, Line, Page, Span, TocEntry,
)
from .paginate import NOTE_GAP, note_area

FOOTER_SIZE = 9.0
HEAD_SIZE = 9.0
HEAD_ROOM = 11.0        # mm; a smaller top margin has no space for running heads
TOC_TITLE = "Contents"
EXTERNAL = ("http://", "https://", "mailto:")


class Renderer:
    def __init__(self, spec: PageSpec, style: Style, m: Measurer,
                 page_numbers: bool = True, ts: Optional[Typesetter] = None,
                 toc_depth: int = 2, running_heads: bool = True,
                 page_height: float = 0.0):
        self.spec = spec
        self.style = style
        self.m = m
        self.ts = ts or Typesetter(m, style)
        self.page_numbers = page_numbers
        self.toc_depth = toc_depth
        self.running_heads = running_heads and spec.margin_top >= HEAD_ROOM
        self.page_height = page_height or spec.text_height      # footnotes end here
        self.left = spec.margin_left                # of the current page's text area
        self.dropped: Set[str] = set()              # targets removed on purpose
        self.broken_links = 0
        self._links: Dict[str, int] = {}              # target -> fpdf link id
        self._placed: Dict[str, int] = {}             # target -> body page number
        self._outline: Dict[str, List[TocEntry]] = {}
        self._outline_level = -1
        self._echo = False                            # drawing a repeated table header

    # ------------------------------------------------------------- helpers --

    def _new_pdf(self) -> FPDF:
        pdf = FPDF(unit="mm", format=(self.spec.width, self.spec.height))
        pdf.set_auto_page_break(False)
        pdf.set_margins(self.spec.margin_left, self.spec.margin_top,
                        self.spec.margin_right)
        pdf.c_margin = 0
        self.m.register(pdf)
        return pdf

    def _add_page(self, pdf: FPDF, **kw) -> None:
        """New page. The binding margin is on the left of odd (right-hand)
        pages and on the right of even ones."""
        pdf.add_page(**kw)
        self.left = self.spec.margin_left + (self.spec.gutter if pdf.page % 2 else 0.0)

    def _text(self, pdf: FPDF, x: float, baseline: float, text: str,
              style_key: str, size: float, space_after: bool = False) -> None:
        """Draw a run on its baseline. A real space character follows words, so
        that copying text and screen readers see word boundaries."""
        family, style = self.m.font_for(style_key)
        pdf.set_font(family, style, size)
        clean = self.m.sanitize(text)
        tail = " " if space_after and "#" not in style_key else ""
        if self.m.needs_shaping(text, style_key, size):
            h = size * PT_TO_MM
            pdf.set_text_shaping(True)
            pdf.set_xy(x, baseline - 0.8 * h)      # cell() puts the baseline at 0.8h
            pdf.cell(pdf.epw, h, clean + tail)
            pdf.set_text_shaping(False)
        else:
            pdf.text(x, baseline, clean + tail)

    def _draw_line(self, pdf: FPDF, line: Line, x0: float, avail: float,
                   align: str, baseline: float, height: float) -> None:
        extra = 0.0
        if align == "justify" and not line.is_last and line.gaps:
            extra = (avail - line.natural_width) / line.gaps
            if extra > 3.0 * line.space_width:       # hopeless line: leave it ragged
                extra = 0.0
        elif line.is_last and align == "justify" and line.gaps \
                and line.natural_width > avail:
            extra = (avail - line.natural_width) / line.gaps
        elif align == "center":
            x0 += (avail - line.natural_width) / 2.0
        elif align == "right":
            x0 += avail - line.natural_width

        x = x0
        link_from: Optional[float] = None
        for i, w in enumerate(line.words):
            if w.space_before:
                x += line.space_width + extra
            for anchor in w.anchors:
                self._place(pdf, anchor, baseline - height)
            if w.image is not None:
                self._image(pdf, w.image.ref, x, baseline - w.rise - w.height,
                            w.width, w.height, w.image.alt)
            else:
                following = line.words[i + 1] if i + 1 < len(line.words) else None
                self._text(pdf, x, baseline - w.rise, w.text, w.style_key, w.size,
                           space_after=(following.space_before if following
                                        else not line.hyphenated))
            if w.href:
                link_from = x if link_from is None else link_from
                more = i + 1 < len(line.words) and line.words[i + 1].href == w.href
                if not more:
                    self._link(pdf, w.href, link_from, baseline - 0.75 * height,
                               x + w.width - link_from, height)
                    link_from = None
            x += w.width

    def _image(self, pdf: FPDF, ref: ImageRef, x: float, y: float, w: float,
               h: float, alt: str = "") -> None:
        pdf.image(io.BytesIO(ref.data), x=x, y=y, w=w, h=h, alt_text=alt or None)

    # -------------------------------------------------- links and the outline --

    def _link(self, pdf: FPDF, href: str, x: float, y: float, w: float, h: float) -> None:
        if href.startswith(EXTERNAL):
            pdf.link(x, y, w, h, href)
            return
        target = href if href in self._placed else href.split("#")[0]
        if target in self._links:
            pdf.link(x, y, w, h, self._links[target])
        elif self._placed and not {href, target} & self.dropped:
            self.broken_links += 1

    def _place(self, pdf: FPDF, anchor: str, y: float) -> None:
        """*anchor* is being drawn here: bind its links and outline entries."""
        if self._echo:
            return
        link = self._links.get(anchor)
        if link is not None:
            pdf.set_link(link, y=max(0.0, y - 2.0), page=pdf.page)
        for entry in self._outline.pop(anchor, ()):
            level = min(entry.level, self._outline_level + 1)
            pdf.set_y(max(0.0, y - 2.0))
            pdf.start_section(entry.title, level=level)
            self._outline_level = level

    @staticmethod
    def _anchors_of(atom: Atom) -> List[str]:
        lb = atom.laid
        if lb is None or atom.echo:
            return []
        out = list(lb.block.anchors) if atom.line_idx == 0 else []
        if atom.kind == A_LINE:
            lines: List[Line] = []
            if lb.rows:
                lines = [ln for c in lb.rows[atom.line_idx].cells for ln in c.lines]
            elif atom.line_idx < len(lb.lines):
                lines = [lb.lines[atom.line_idx]]
            for ln in lines:
                for w in ln.words:
                    out += w.anchors
        return out

    def _index_anchors(self, pdf: FPDF, chapters: Sequence[Tuple[Chapter, List[Page]]]) -> None:
        pageno = 0
        for _ch, pages in chapters:
            for page in pages:
                pageno += 1
                for atom in page.atoms + page.notes:
                    for anchor in self._anchors_of(atom):
                        self._placed.setdefault(anchor, pageno)
        # page 1 is provisional: _place() binds each link when it is drawn
        self._links = {a: pdf.add_link(page=1) for a in self._placed}

    def _resolve(self, entry: TocEntry) -> Optional[str]:
        for target in (entry.target, entry.target.split("#")[0]):
            if target in self._placed:
                return target
        return None

    # --------------------------------------------------------------- atoms --

    def _draw_atom(self, pdf: FPDF, atom: Atom, y: float, h: float) -> None:
        lb = atom.laid
        if lb is None:
            return
        self._echo = atom.echo
        if atom.line_idx == 0:
            for anchor in lb.block.anchors:
                self._place(pdf, anchor, y)
        left = self.left
        if atom.kind == A_IMAGE and lb.block.image is not None:
            w = lb.image_w * (h / lb.image_h) if lb.image_h > 0 else lb.image_w
            x = left + (self.spec.text_width - w) / 2.0
            self._image(pdf, lb.block.image.ref, x, y, w, h, lb.block.image.alt)
        elif atom.kind == A_LINE and lb.rows:
            self._draw_row(pdf, lb, atom.line_idx, y, h)
        elif atom.kind == A_LINE and lb.block.kind == "rule":
            cx = left + self.spec.text_width / 2.0
            half = self.spec.text_width * 0.15
            pdf.set_line_width(0.2)
            pdf.line(cx - half, y + h / 2.0, cx + half, y + h / 2.0)
        elif atom.kind == A_LINE and atom.line_idx < len(lb.lines):
            line = lb.lines[atom.line_idx]
            baseline = y + line.above + lb.line_height * BASELINE
            indent = lb.indent_left + (lb.first_indent if atom.line_idx == 0 else 0.0)
            if atom.line_idx == 0 and lb.block.marker:
                # markers hang, right-aligned, so "9." and "10." line up
                marker = lb.block.marker
                mw = self.m.width(marker, "", lb.font_size)
                self._text(pdf, left + lb.indent_left - 1.8 - mw, baseline, marker,
                           "", lb.font_size, space_after=True)
            self._draw_line(pdf, line, left + indent,
                            self.spec.text_width - indent - lb.indent_right,
                            lb.align, baseline, lb.line_height)

    def _draw_row(self, pdf: FPDF, lb: LaidBlock, index: int, y: float, h: float) -> None:
        row = lb.rows[index]
        x0 = self.left + row.cells[0].x - 1.6
        x1 = self.left + row.cells[-1].x + row.cells[-1].width + 1.6
        header_end = index + 1 < len(lb.rows) and row.header and not lb.rows[index + 1].header
        for rule_y, width in ((y, 0.3 if index == 0 else 0.0),
                              (y + h, 0.3 if index == len(lb.rows) - 1 else
                               0.15 if header_end else 0.0)):
            if width:
                pdf.set_line_width(width)
                pdf.line(x0, rule_y, x1, rule_y)
        for cell in row.cells:
            cy = y + 0.9
            for line in cell.lines:
                baseline = cy + line.above + lb.line_height * BASELINE
                self._draw_line(pdf, line, self.left + cell.x, cell.width,
                                cell.align, baseline, lb.line_height)
                cy += lb.line_height + line.above + line.below

    def _draw_cover(self, pdf: FPDF, cover: ImageRef) -> None:
        pdf.add_page(label_prefix="Cover")
        scale = min(self.spec.width / cover.px_w, self.spec.height / cover.px_h)
        w, h = cover.px_w * scale, cover.px_h * scale
        self._image(pdf, cover, (self.spec.width - w) / 2.0,
                    (self.spec.height - h) / 2.0, w, h, "Cover")

    def _draw_title_page(self, pdf: FPDF, book) -> None:
        self._add_page(pdf, label_prefix="Title")
        y = self.spec.height * 0.3
        for text, key, scale in ((book.title, "B", 2.2), (book.author, "I", 1.3)):
            if not text:
                continue
            size = self.style.font_size * scale
            lh = size * PT_TO_MM * 1.25
            for line in self.ts.lines([Span(text, bold=key == "B", italic=key == "I")],
                                      size, self.spec.text_width, mode="balance"):
                self._draw_line(pdf, line, self.left, self.spec.text_width,
                                "center", y + lh, lh)
                y += lh
            y += 8

    # ----------------------------------------------------------------- TOC --

    def _draw_toc(self, pdf: FPDF, entries: List[TocEntry]) -> None:
        spec, size = self.spec, self.style.font_size
        line_h = size * PT_TO_MM * 1.5
        bottom = spec.height - spec.margin_bottom
        dot_w = self.m.width(" .", "", size)
        num_col = self.m.width("0" * len(str(max(self._placed.values(), default=1))), "", size)
        page = 0
        y = bottom

        def new_page() -> float:
            nonlocal page
            page += 1
            if page == 1:
                self._add_page(pdf, label_style="r", label_prefix="", label_start=1)
            else:
                self._add_page(pdf)
            self._folio(pdf, _roman(page))
            if page > 1:
                return spec.margin_top
            self._text(pdf, self.left, spec.margin_top + size * 1.5 * PT_TO_MM,
                       TOC_TITLE, "B", size * 1.5)
            return spec.margin_top + 16

        for entry in entries:
            target = self._resolve(entry)
            num = str(self._placed[target])
            indent = 5.0 * entry.level
            lines = self.ts.lines([Span(entry.title)], size,
                                  spec.text_width - indent - num_col - 8,
                                  mode="ragged")
            if y + line_h * len(lines) > bottom + 1e-6:
                y = new_page()
            top, right = y, self.left + spec.text_width
            for i, line in enumerate(lines):
                base = y + line_h * BASELINE
                x = self.left + indent + (4.0 if i else 0.0)
                self._draw_line(pdf, line, x, spec.text_width, "left", base, line_h)
                if i == len(lines) - 1:
                    num_w = self.m.width(num, "", size)
                    end = x + line.natural_width + 2
                    dots = int((right - num_col - 1.5 - end) / dot_w)
                    if dots > 1:          # right-aligned, so leaders line up
                        self._text(pdf, right - num_col - 1.5 - dots * dot_w, base,
                                   " ." * dots, "", size)
                    self._text(pdf, right - num_w, base, num, "", size)
                y += line_h
            pdf.link(self.left, top, spec.text_width, y - top, self._links[target])

    # ---------------------------------------------------------------- book --

    def render_book(self, book, chapters: Sequence[Tuple[Chapter, List[Page]]],
                    toc: bool = True) -> FPDF:
        pdf = self._new_pdf()
        pdf.set_title(book.title)
        if book.author:
            pdf.set_author(book.author)
        pdf.set_creator("epub2pdf-smart")
        if book.language:
            pdf.set_lang(book.language)
        pdf.viewer_preferences = _display_title()
        self.dropped = book.dropped

        self._index_anchors(pdf, chapters)
        entries = [e for e in book.toc if self._resolve(e)]
        for e in entries:
            self._outline.setdefault(self._resolve(e), []).append(e)

        if book.cover is not None:
            self._draw_cover(pdf, book.cover)
        elif book.title and book.title.lower() not in _opening_text(chapters):
            self._draw_title_page(pdf, book)

        printed = [e for e in entries if e.level < self.toc_depth]
        if toc and len(printed) > 1:
            self._draw_toc(pdf, printed)
        if entries:
            pdf.page_mode = "USE_OUTLINES"
        if self.spec.gutter > 0:
            # printed double-sided: page 1 is a right-hand page
            pdf.page_layout = PageLayout.TWO_PAGE_RIGHT
            if pdf.page % 2:
                pdf.add_page()

        heads = self._heads(book, chapters, entries) if self.running_heads else {}
        pageno = 1
        for _ch, pages in chapters:
            for page in pages:
                if pageno == 1:
                    self._add_page(pdf, label_style="D", label_prefix="", label_start=1)
                else:
                    self._add_page(pdf)
                self._finish_page(pdf, page, str(pageno))
                if pageno in heads:
                    self._head(pdf, heads[pageno])
                pageno += 1
        return pdf

    def _finish_page(self, pdf: FPDF, page: Page, folio: str) -> None:
        y = self.spec.margin_top
        for atom, h in zip(page.atoms, page.heights):
            self._draw_atom(pdf, atom, y, h)
            y += h
        if page.notes:
            self._draw_notes(pdf, page)
        self._folio(pdf, folio)

    def _draw_notes(self, pdf: FPDF, page: Page) -> None:
        """Footnotes end on the line where a full page of text would end."""
        y = self.spec.margin_top
        if page.atoms:
            small = self.style.for_notes().leading
            y += self.page_height - note_area(page) + NOTE_GAP
            y += (self.style.leading - small) * (1.0 - BASELINE)   # align last baselines
            pdf.set_line_width(0.2)
            rule_y = y - NOTE_GAP * 0.35
            pdf.line(self.left, rule_y, self.left + self.spec.text_width * 0.22, rule_y)
        for atom in page.notes:
            self._draw_atom(pdf, atom, y, atom.height)
            y += atom.height

    # -------------------------------------------------------- running heads --

    def _heads(self, book, chapters: Sequence[Tuple[Chapter, List[Page]]],
               entries: List[TocEntry]) -> Dict[int, str]:
        """Page number -> running head: the book on left-hand pages, the
        chapter on right-hand ones. Pages that open a chapter have none."""
        starts: Dict[int, str] = {}
        for e in entries:
            # "II" or "Chapter 4" says something on top of a chapter only
            if e.level == 0 or (e.level == 1 and re.search(r"[^\W\d_]{4}", _BARE.sub("", e.title))):
                starts[self._placed[self._resolve(e)]] = e.title
        heads: Dict[int, str] = {}
        pageno = 0
        for ch, pages in chapters:
            title = ch.title
            if not title:                    # unlisted: a title page, a dedication...
                first = next((b for b in ch.blocks[:3] if b.kind == "heading"), None)
                title = " ".join(first.text().split()) if first else ""
            for i, page in enumerate(pages):
                pageno += 1
                opening = i == 0 or self._opens_section(page, pageno, entries)
                title = starts.get(pageno, title)
                content = [a for a in page.atoms if a.kind != A_SPACE]
                plate = len(content) == 1 and content[0].kind == A_IMAGE
                if title and not opening and not plate:
                    text = title if pageno % 2 or not book.title else book.title
                    heads[pageno] = text
        return heads

    def _opens_section(self, page: Page, pageno: int, entries: List[TocEntry]) -> bool:
        """Does the page begin with a heading that the contents list?"""
        first = next((a for a in page.atoms if a.kind == A_LINE), None)
        if first is None or first.laid is None or first.laid.block.kind != "heading":
            return False
        here = set(self._anchors_of(first))
        return any(self._resolve(e) in here for e in entries
                   if e.level <= 1 and self._placed[self._resolve(e)] == pageno)

    def _head(self, pdf: FPDF, text: str) -> None:
        line = self._one_line(text, HEAD_SIZE, self.spec.text_width * 0.9)
        baseline = self.spec.margin_top - max(4.5, self.spec.margin_top * 0.36)
        self._draw_line(pdf, line, self.left, self.spec.text_width, "center",
                        baseline, HEAD_SIZE * PT_TO_MM)

    def _one_line(self, text: str, size: float, avail: float) -> Line:
        """Set *text* in italics on one line, shortened at a word if need be."""
        words = text.split()
        while True:
            shown = " ".join(words)
            if len(shown) < len(" ".join(text.split())):
                shown = shown.rstrip(" ,;:.-–—") + "…"
            line = self.ts.lines([Span(shown, italic=True)], size, 10_000.0, mode="ragged")[0]
            if line.natural_width <= avail or len(words) < 2:
                return line
            words.pop()

    def _folio(self, pdf: FPDF, folio: str) -> None:
        if folio and self.page_numbers:
            w = self.m.width(folio, "", FOOTER_SIZE)
            self._text(pdf, self.left + (self.spec.text_width - w) / 2.0,
                       self.spec.height - self.spec.margin_bottom / 2.0,
                       folio, "", FOOTER_SIZE)

    # --------------------------------------------------------- judge assist --

    def render_pages_png(self, pages: Sequence[Page], dpi: int = 60) -> List[bytes]:
        """Rasterize candidate pages for the vision judge. Requires pymupdf;
        returns [] if it is not installed."""
        try:
            import pymupdf
        except ImportError:
            return []
        pdf = self._new_pdf()
        for page in pages:
            self._add_page(pdf)
            self._finish_page(pdf, page, "")
        with pymupdf.open(stream=bytes(pdf.output()), filetype="pdf") as doc:
            return [p.get_pixmap(dpi=dpi).tobytes("png") for p in doc]


# What is left of a title without this is its actual wording.
_BARE = re.compile(r"^\W*(?:(?:chapter|part|book|section|letter|canto|act|scene)\b\W*)?"
                   r"(?:[\divxlc]+\b)?\W*", re.I)


def _display_title():
    from fpdf.prefs import ViewerPreferences
    return ViewerPreferences(display_doc_title=True)


def _opening_text(chapters: Sequence[Tuple[Chapter, List[Page]]]) -> str:
    return " ".join(" ".join(b.text().split())
                    for b in chapters[0][0].blocks[:12]).lower()
