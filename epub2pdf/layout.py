"""Measurement and line breaking: Blocks -> LaidBlocks -> Atoms.

All geometry is in millimetres (fpdf2's default unit). Spans are cut into
measured pieces (words, syllables, inline images), linebreak.py picks the
breaks, and the result is flattened into the Atom stream that paginate.py
distributes over pages.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Tuple

import pyphen
from fpdf import FPDF

from .fonts import FontSet, coverage, fallback_paths
from .linebreak import EMERGENCY, GLUE, HYPHEN, NONE, ZERO, break_paragraph
from .model import (
    A_IMAGE, A_LINE, A_SPACE, A_STRUT, Atom, Block, Chapter, ImageUse, LaidBlock,
    LaidCell, LaidRow, Line, Note, Span, Word,
)

PT_TO_MM = 25.4 / 72.0

PAGE_SIZES = {          # (width mm, height mm)
    "a4": (210.0, 297.0),
    "a5": (148.0, 210.0),
    "letter": (215.9, 279.4),
    "6x9": (152.4, 228.6),   # common trade book size
    "5x8": (127.0, 203.2),
}

SCRIPT_SCALE = 0.66          # super/subscript size
SMALLCAP_SCALE = 0.8
BASELINE = 0.72              # baseline position within a line box
NOTE_SCALE = 0.82            # footnote size relative to the body


@dataclass
class PageSpec:
    width: float
    height: float
    margin_top: float
    margin_right: float
    margin_bottom: float
    margin_left: float
    gutter: float = 0.0          # extra inner margin, for binding

    @property
    def text_width(self) -> float:
        return self.width - self.margin_left - self.margin_right - self.gutter

    @property
    def text_height(self) -> float:
        return self.height - self.margin_top - self.margin_bottom


@dataclass
class Style:
    font_size: float = 11.0        # pt, body text
    line_height: float = 1.45      # multiple of font size
    justify: bool = True
    first_indent: float = 5.0      # mm, paragraph first-line indent
    para_spacing: float = 0.0      # mm between paragraphs (book style: 0 + indent)
    hyphenate: bool = True
    language: str = "en"
    chapter_drop: float = 0.1      # fraction of the page left above a chapter title
    heading_scale: Dict[int, float] = field(default_factory=lambda: {
        1: 1.9, 2: 1.5, 3: 1.25, 4: 1.1, 5: 1.0, 6: 1.0,
    })

    @property
    def leading(self) -> float:
        return self.font_size * PT_TO_MM * self.line_height

    def for_notes(self) -> "Style":
        """Footnotes: smaller, tighter, no space between paragraphs."""
        return replace(self, font_size=self.font_size * NOTE_SCALE, para_spacing=0.0,
                       line_height=min(self.line_height, 1.32),
                       first_indent=self.first_indent * 0.7)


class Measurer:
    """Registers fonts on an FPDF instance and measures strings with a cache."""

    FAMILY = "book"
    MONO = "bookmono"

    def __init__(self, fonts: FontSet):
        self.fonts = fonts
        self.fallbacks: List[str] = []           # font files pulled in on demand
        self.missing: Dict[str, int] = {}        # characters no font can draw
        self._cache: Dict[Tuple[str, float, str], Tuple[float, bool]] = {}
        self._char_font: Dict[Tuple[str, str], str] = {}
        self.pdf = FPDF(unit="mm")
        self.shaping = fonts.embedded
        if self.shaping:
            try:
                self.pdf.set_text_shaping(True)
            except Exception:                    # uharfbuzz not installed
                self.shaping = False
            self.pdf.set_text_shaping(False)
        self.register(self.pdf)

    def register(self, pdf: FPDF) -> None:
        """Register the discovered fonts on any FPDF instance."""
        if self.fonts.embedded:
            for style, path in self.fonts.paths.items():
                pdf.add_font(self.FAMILY, style, path)
            for style, path in self.fonts.mono_paths.items():
                pdf.add_font(self.MONO, style, path)
            for i, path in enumerate(self.fallbacks):
                pdf.add_font(f"fallback{i}", "", path)

    def font_for(self, style_key: str) -> Tuple[str, str]:
        """style key -> (fpdf family, fpdf style)."""
        if "#" in style_key:
            return f"fallback{style_key.split('#')[1]}", ""
        mono = "M" in style_key
        style = style_key.replace("M", "")
        if not self.fonts.embedded:
            return ("courier" if mono else "times"), style
        if mono and not self.fonts.mono_paths:
            return "courier", style
        return (self.MONO if mono else self.FAMILY), style

    def sanitize(self, text: str) -> str:
        """Core PDF fonts only cover Latin-1; degrade gracefully."""
        if self.fonts.embedded:
            return text
        for fancy, plain in (("“", '"'), ("”", '"'), ("‘", "'"), ("’", "'"),
                             ("—", "--"), ("–", "-"), ("…", "..."), ("•", "·")):
            text = text.replace(fancy, plain)
        return text.encode("latin-1", "replace").decode("latin-1")

    def _measure(self, text: str, style_key: str, size: float) -> Tuple[float, bool]:
        key = (text, size, style_key)
        hit = self._cache.get(key)
        if hit is None:
            family, style = self.font_for(style_key)
            self.pdf.set_font(family, style, size)
            clean = self.sanitize(text)
            w = self.pdf.get_string_width(clean)
            shaped = False
            if self.shaping and len(clean) > 1 and family != "courier":
                self.pdf.set_text_shaping(True)
                kerned = self.pdf.get_string_width(clean)
                self.pdf.set_text_shaping(False)
                shaped = abs(kerned - w) > 1e-4
                w = kerned
            hit = self._cache[key] = (w, shaped)
        return hit

    def width(self, text: str, style_key: str, size: float) -> float:
        return self._measure(text, style_key, size)[0]

    def needs_shaping(self, text: str, style_key: str, size: float) -> bool:
        """True if kerning or ligatures change how this string is set."""
        return self._measure(text, style_key, size)[1]

    # -- glyph coverage ------------------------------------------------------

    def _key_for_char(self, ch: str, style_key: str) -> str:
        hit = self._char_font.get((ch, style_key))
        if hit is not None:
            return hit
        family, style = self.font_for(style_key)
        path = (self.fonts.mono_paths if family == self.MONO else self.fonts.paths).get(style, "")
        out = style_key
        if ord(ch) not in coverage(path):
            for path in fallback_paths():
                if ord(ch) in coverage(path):
                    if path not in self.fallbacks:
                        self.pdf.add_font(f"fallback{len(self.fallbacks)}", "", path)
                        self.fallbacks.append(path)
                    out = f"#{self.fallbacks.index(path)}"
                    break
            else:
                self.missing[ch] = self.missing.get(ch, 0) + 1
        self._char_font[(ch, style_key)] = out
        return out

    def runs(self, text: str, style_key: str) -> List[Tuple[str, str]]:
        """Split *text* wherever another font has to supply the glyphs."""
        if not self.fonts.embedded or text.isascii():
            return [(text, style_key)]
        out: List[Tuple[str, str]] = []
        for ch in text:
            key = self._key_for_char(ch, style_key)
            if out and out[-1][1] == key:
                out[-1] = (out[-1][0] + ch, key)
            else:
                out.append((ch, key))
        return out


# ------------------------------------------------------------------ pieces --

_SPLIT = re.compile(r"( +)")
_INVISIBLE = re.compile("[\u200c\u200d\u200e\u200f\u202a-\u202e\u2060\ufeff]")
# A line may end after these when more text follows directly.
_AFTER_DASH = re.compile(r"(?<=[^\W\d_]-)(?=[^\W\d_])|(?<=[—–…])(?=[^\W_])|(?<=\u200b)|(?<=\u2010)(?=\w)")
_AFTER_URL = re.compile(r"(?<=[/?&=#._-])(?=\w)")
_ALPHA = re.compile(r"[^\W\d_]{6,}")
_CJK = re.compile("([\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef\u3000-\u303f])")
_NO_LINE_START = set("、。，．！？）」』】〉》：；ーぁぃぅぇぉっゃゅょ")


def _hyphenator(language: str) -> Optional[pyphen.Pyphen]:
    lang = language.replace("-", "_")
    lang = "en_US" if lang.lower() in ("", "en", "und") else pyphen.language_fallback(lang)
    return pyphen.Pyphen(lang=lang, left=2, right=3) if lang else None


class Typesetter:
    """Turns spans into lines for one style and language."""

    def __init__(self, m: Measurer, style: Style):
        self.m = m
        self.style = style
        self.dic = _hyphenator(style.language) if style.hyphenate else None
        self._syllables: Dict[str, List[int]] = {}
        self._small: Optional[Typesetter] = None

    def sized(self, style: Style) -> "Typesetter":
        """The same language and fonts for another style (kept for reuse)."""
        if self._small is None or self._small.style != style:
            self._small = Typesetter(self.m, style)
            self._small._syllables = self._syllables
        return self._small

    def _hyphen_points(self, token: str) -> List[int]:
        pts = self._syllables.get(token)
        if pts is None:
            pts = []
            if self.dic is not None:
                for m in _ALPHA.finditer(token):
                    pts += [m.start() + int(p) for p in self.dic.positions(m.group(0))]
            self._syllables[token] = pts
        return pts

    def _token_pieces(self, token: str, mono: bool) -> List[Tuple[str, int]]:
        """One space-free token -> [(text, joint that follows)]."""
        soft = []
        if "\u00ad" in token:
            plain = ""
            for ch in token:
                if ch == "\u00ad":
                    soft.append(len(plain))
                else:
                    plain += ch
            token = plain
        cuts: Dict[int, int] = {}
        if not mono and (self.style.hyphenate or soft):
            for p in soft or self._hyphen_points(token):
                if 0 < p < len(token):
                    cuts[p] = HYPHEN
        if "://" in token or "www." in token or (mono and len(token) > 15):
            cuts = {m.start(): ZERO for m in _AFTER_URL.finditer(token)}
        for m in _AFTER_DASH.finditer(token):
            if 0 < m.start() < len(token):
                cuts[m.start()] = ZERO
        for m in _CJK.finditer(token):
            for p in (m.start(), m.end()):
                if 0 < p < len(token) and token[p] not in _NO_LINE_START \
                        and token[p - 1] not in "「『（【〈《":
                    cuts[p] = ZERO
        out, start = [], 0
        for p in sorted(cuts):
            out.append((token[start:p].replace("\u200b", ""), cuts[p]))
            start = p
        out.append((token[start:].replace("\u200b", ""), NONE))
        return [(t, j) for t, j in out if t]

    def _clean(self, text: str, key: str) -> str:
        text = _INVISIBLE.sub("", text).replace("\u2011", "-").replace("\t", " ")
        for ch in "\u2007\u2009\u200a\u202f":          # fixed-width spaces
            if ch in text and self.m.fonts.embedded:
                family, style = self.m.font_for(key)
                if ord(ch) not in coverage(self.m.fonts.paths.get(style, "")):
                    text = text.replace(ch, "\u00a0")
        return text

    def pieces(self, spans: List[Span], size: float, avail: float
               ) -> List[Tuple[List[Word], List[int]]]:
        """-> one (pieces, joints) pair per forced line."""
        m = self.m
        segments: List[Tuple[List[Word], List[int]]] = [([], [])]

        def put(word: Word, joint: int) -> None:
            segments[-1][0].append(word)
            segments[-1][1].append(joint)

        def space() -> None:
            words, joints = segments[-1]
            if joints:
                joints[-1] = GLUE

        pending: List[str] = []
        for sp in spans:
            if sp.brk:
                pending += sp.anchors
                segments.append(([], []))
                continue
            if sp.image is not None:
                put(self._inline_image(sp, size, avail), NONE)
                continue
            f_size, rise = size, 0.0
            if sp.script:
                f_size = size * SCRIPT_SCALE
                rise = size * PT_TO_MM * (0.33 if sp.script == "super" else -0.14)
            key = sp.style_key
            anchors = pending + list(sp.anchors)
            notes = list(sp.notes)
            pending = []
            for token in _SPLIT.split(self._clean(sp.text, key)):
                if not token:
                    continue
                if token[0] == " ":
                    space()
                    continue
                for text, joint in self._token_pieces(token, sp.mono):
                    runs = m.runs(text, key)
                    if sp.smallcaps:
                        runs = [(t, k, low) for r, k in runs for t, low in _smallcaps(r)]
                    else:
                        runs = [(t, k, False) for t, k in runs]
                    for ri, (t, k, low) in enumerate(runs):
                        s = f_size * (SMALLCAP_SCALE if low else 1.0)
                        t = t.upper() if low else t
                        j = joint if ri == len(runs) - 1 else NONE
                        for chunk, cj in self._fit_chunks(t, k, s, avail, j):
                            put(Word(chunk, k, m.width(chunk, k, s), s, rise,
                                     href=sp.href, anchors=anchors, notes=notes), cj)
                            anchors, notes = [], []
            pending = anchors
        if pending:
            for words, _ in reversed(segments):
                if words:
                    words[-1].anchors = words[-1].anchors + pending
                    break
        return [seg for seg in segments]

    def _fit_chunks(self, text: str, key: str, size: float, avail: float,
                    joint: int) -> List[Tuple[str, int]]:
        """Cut a piece wider than the whole measure into pieces that fit."""
        if self.m.width(text, key, size) <= avail:
            return [(text, joint)]
        out, cur = [], ""
        for ch in text:
            if cur and self.m.width(cur + ch, key, size) > avail:
                out.append((cur, EMERGENCY))
                cur = ""
            cur += ch
        return out + [(cur, joint)]

    def _inline_image(self, sp: Span, size: float, avail: float) -> Word:
        em = size * PT_TO_MM
        w, h = (v * em for v in sp.image.em_size())
        if w > avail:
            w, h = avail, h * avail / w
        return Word("", "", w, size, rise=sp.image.valign_em * em, href=sp.href,
                    image=sp.image, height=h, anchors=list(sp.anchors))

    # ---------------------------------------------------------------- lines --

    def lines(self, spans: List[Span], size: float, avail: float,
              first_avail: Optional[float] = None, mode: str = "justify",
              line_height: float = 0.0) -> List[Line]:
        m = self.m
        space = m.width(" ", "", size)
        hyphen = m.width("-", "", size)
        out: List[Line] = []
        narrowest = min(avail, first_avail or avail)
        for si, (words, joints) in enumerate(self.pieces(spans, size, narrowest)):
            if not words:
                if si and out:               # <br/><br/>: an empty line
                    out.append(Line([], 0.0, space, True))
                continue
            first = first_avail if first_avail is not None and not out else avail
            for start, end in break_paragraph([w.width for w in words], joints, space,
                                              hyphen, first, avail, mode):
                out.append(self._line(words[start:end], joints[start:end], space,
                                      last=end == len(words), line_height=line_height))
        while out and not out[-1].words:
            out.pop()
        return out

    def _line(self, pieces: List[Word], joints: List[int], space: float,
              last: bool, line_height: float) -> Line:
        m = self.m
        words: List[Word] = []
        glue = False
        for i, p in enumerate(pieces):
            prev = words[-1] if words else None
            if (prev is not None and not glue and not p.anchors and not p.notes
                    and p.image is None
                    and prev.image is None and prev.style_key == p.style_key
                    and prev.size == p.size and prev.rise == p.rise
                    and prev.href == p.href):
                prev.text += p.text          # rejoin syllables: keeps kerning
            else:
                words.append(Word(p.text, p.style_key, p.width, p.size, p.rise,
                                  glue and bool(words), p.href, p.image, p.height,
                                  p.anchors, p.notes))
            glue = joints[i] == GLUE
        hyphenated = not last and joints[-1] == HYPHEN
        if hyphenated:
            words[-1].text += "-"
        line = Line(words, 0.0, space, last, hyphenated=hyphenated)
        for w in words:
            if w.image is None:
                w.width = m.width(w.text, w.style_key, w.size)
            else:
                line.above = max(line.above, w.height + w.rise - line_height * BASELINE)
                line.below = max(line.below, -w.rise - line_height * (1 - BASELINE))
            line.gaps += w.space_before
            line.natural_width += w.width + (space if w.space_before else 0.0)
        return line


def _smallcaps(text: str) -> List[Tuple[str, bool]]:
    """Split into runs of (text, is_lowercase)."""
    out: List[Tuple[str, bool]] = []
    for ch in text:
        low = ch.islower() and ch.upper() != ch
        if out and out[-1][1] == low:
            out[-1] = (out[-1][0] + ch, low)
        else:
            out.append((ch, low))
    return out


# ----------------------------------------------------------------- laying --

QUOTE_INDENT = 7.0
ITEM_INDENT = 6.5


def lay_block(blk: Block, spec: PageSpec, style: Style, ts: Typesetter) -> LaidBlock:
    m = ts.m
    lb = LaidBlock(block=blk)
    size = style.font_size
    kind = blk.kind
    em = style.font_size * PT_TO_MM
    body_align = "justify" if style.justify else "left"
    mode = ""

    lb.indent_left = QUOTE_INDENT * blk.quote + min(blk.indent_em * em, spec.text_width * 0.3)
    lb.indent_right = QUOTE_INDENT if blk.quote else 0.0
    if blk.align in ("center", "right"):
        lb.indent_left = lb.indent_right

    if kind == "heading":
        size = style.font_size * style.heading_scale.get(blk.level, 1.0)
        lb.space_before = size * PT_TO_MM * (1.6 if blk.level <= 2 else 1.1)
        lb.space_after = size * PT_TO_MM * 0.7
        lb.align = blk.align or "left"
        mode = "balance"
    elif kind == "quote":
        lb.space_before = lb.space_after = 2.0
        lb.align = blk.align or body_align
        # Consecutive quoted paragraphs read as one block: see build_atoms.
        if not blk.no_indent and blk.align == "" and not blk.indent_em:
            lb.first_indent = style.first_indent * 0.7
    elif kind == "item":
        lb.indent_left += ITEM_INDENT * max(blk.level, 1)
        lb.align = blk.align or body_align
        lb.space_before = lb.space_after = 0.8
    elif kind == "code":
        lb.indent_left += 4.0
        lb.align = "left"
        size = style.font_size * 0.85
        # Shrink a listing slightly rather than wrap it.
        need = m.width("0", "M", size) * blk.code_cols
        have = spec.text_width - lb.indent_left - lb.indent_right
        if need > have:
            size *= max(have / need, 0.75)
        if blk.edge in ("first", "only"):
            lb.space_before = 2.0
        if blk.edge in ("last", "only"):
            lb.space_after = 2.0
    elif kind == "caption":
        size = style.font_size * 0.9
        lb.align = blk.align or "center"
        lb.space_before, lb.space_after = 1.5, 3.0
    elif kind in ("rule", "gap"):
        lb.space_before = lb.space_after = 4.0 if kind == "rule" else style.leading / 2.0
        lb.line_height = 1.0
        return lb
    elif kind == "table":
        lb.space_before = lb.space_after = 3.0
        return _lay_table(lb, spec, style, ts)
    elif kind == "image" and blk.image is not None:
        lb.image_w, lb.image_h = _image_size(blk.image, spec, style)
        lb.space_before = lb.space_after = 3.0
        lb.indent_left = lb.indent_right = 0.0
        return lb
    else:
        lb.align = blk.align or body_align
        lb.space_before = lb.space_after = style.para_spacing / 2.0
        verse = sum(s.brk for s in blk.spans) >= 2
        if not blk.no_indent and not blk.align and not blk.indent_em and not verse:
            lb.first_indent = style.first_indent
        if blk.align and blk.no_indent and len(blk.text().strip()) < 16:
            lb.space_before = lb.space_after = style.leading / 2.0    # scene break

    lb.font_size = size
    lb.line_height = size * PT_TO_MM * style.line_height
    if kind == "heading":
        lb.line_height = size * PT_TO_MM * min(style.line_height, 1.25)
    avail = spec.text_width - lb.indent_left - lb.indent_right
    mode = mode or ("justify" if lb.align == "justify" else
                    "balance" if lb.align == "center" else "ragged")
    lb.lines = ts.lines(blk.spans, size, avail, avail - lb.first_indent, mode,
                        lb.line_height)
    return lb


def _image_size(use: ImageUse, spec: PageSpec, style: Style) -> Tuple[float, float]:
    """Display size in mm. Explicit sizes win; otherwise 96 dpi for raster
    images and body-relative em for vector art (equations)."""
    ref = use.ref
    ratio = ref.px_h / ref.px_w if ref.px_w else 1.0
    if use.w_pct:
        w = spec.text_width * use.w_pct / 100.0
        w = min(w, ref.px_w / 72.0 * 25.4) if ref.fmt != "SVG" else w
        h = w * ratio
    elif use.w_em or use.h_em or ref.fmt == "SVG":
        em = style.font_size * PT_TO_MM
        w, h = (v * em for v in use.em_size())
    else:
        w, h = ref.px_w / 96.0 * 25.4, ref.px_h / 96.0 * 25.4
    # cap to the text area, leaving headroom so a big image still shares its
    # page with a couple of text lines
    scale = min(1.0, spec.text_width / w, spec.text_height * 0.88 / h)
    return w * scale, h * scale


def _lay_table(lb: LaidBlock, spec: PageSpec, style: Style, ts: Typesetter) -> LaidBlock:
    """Automatic column widths between the narrowest and the widest each
    column's content can use."""
    rows = lb.block.rows
    n_cols = max(sum(c.colspan for c in r) for r in rows)
    pad = 1.6
    total = spec.text_width - lb.indent_left - lb.indent_right
    for scale in (0.92, 0.82, 0.72):
        size = style.font_size * scale
        lo, hi = [0.0] * n_cols, [0.0] * n_cols
        spanning = []
        for row in rows:
            c = 0
            for cell in row:
                mins, maxs = 0.0, 0.0
                for words, joints in ts.pieces(cell.spans, size, total):
                    run = line = 0.0
                    for w, j in zip(words, joints):
                        run += w.width
                        line += w.width
                        mins = max(mins, run)
                        if j in (GLUE, ZERO, EMERGENCY):
                            run = 0.0
                        if j == GLUE:
                            line += ts.m.width(" ", "", size)
                    maxs = max(maxs, line)
                if cell.colspan == 1:
                    lo[c], hi[c] = max(lo[c], mins + 2 * pad), max(hi[c], maxs + 2 * pad)
                else:
                    spanning.append((c, cell.colspan, mins + 2 * pad, maxs + 2 * pad))
                c += cell.colspan
        for c, span, mins, maxs in spanning:
            for arr, need in ((lo, mins), (hi, maxs)):
                short = need - sum(arr[c:c + span])
                if short > 0:
                    for k in range(c, min(c + span, n_cols)):
                        arr[k] += short / span
        if sum(lo) <= total:
            break
    if sum(hi) <= total:
        cols = hi
    elif sum(lo) < total:
        # Columns that want little get all of it; the wide ones share the rest.
        room, cols = total - sum(lo), list(lo)
        by_want = sorted(range(n_cols), key=lambda c: hi[c] - lo[c])
        for k, c in enumerate(by_want):
            extra = min(hi[c] - lo[c], room / (n_cols - k))
            cols[c] += extra
            room -= extra
    else:
        cols = [l * total / sum(lo) for l in lo]
    left = lb.indent_left + (total - sum(cols)) / 2.0
    lb.font_size = size
    lb.line_height = size * PT_TO_MM * min(style.line_height, 1.3)
    for row in rows:
        c, x, cells = 0, left, []
        for cell in row:
            w = sum(cols[c:c + cell.colspan])
            lines = ts.lines(cell.spans, size, max(w - 2 * pad, 2.0), mode="ragged",
                             line_height=lb.line_height)
            cells.append(LaidCell(x + pad, max(w - 2 * pad, 2.0), lines,
                                  cell.align or "left", cell.header))
            c, x = c + cell.colspan, x + w
        height = max((_lines_height(cell.lines, lb.line_height) for cell in cells), default=0.0)
        lb.rows.append(LaidRow(cells, height + 1.8, all(c.header for c in cells if c.lines)))
    return lb


def _lines_height(lines: List[Line], line_height: float) -> float:
    return sum(line_height + ln.above + ln.below for ln in lines)


def _table_as_paragraphs(blk: Block) -> List[Block]:
    """Fallback for tables with rows taller than a page."""
    out = []
    for row in blk.rows:
        for cell in row:
            if cell.spans:
                out.append(Block(kind="para", spans=cell.spans, no_indent=True))
    if out:
        out[0].anchors = blk.anchors + out[0].anchors
    return out


def lay_chapter(ch: Chapter, spec: PageSpec, style: Style, m: Measurer,
                ts: Optional[Typesetter] = None) -> List[LaidBlock]:
    ts = ts or Typesetter(m, style)
    out: List[LaidBlock] = []
    small = style.for_notes()
    for note in _notes_of(ch):
        note_ts = ts.sized(small)
        note.laid = [lay_block(b, spec, small, note_ts) for b in note.blocks]
    for b in ch.blocks:
        lb = lay_block(b, spec, style, ts)
        if b.kind == "table" and any(r.height > spec.text_height * 0.8 for r in lb.rows):
            out += [lay_block(p, spec, style, ts) for p in _table_as_paragraphs(b)]
        else:
            out.append(lb)
    return out


def _notes_of(ch: Chapter) -> List[Note]:
    spans = [s for b in ch.blocks for s in b.spans]
    spans += [s for b in ch.blocks for row in b.rows for cell in row for s in cell.spans]
    return [n for s in spans for n in s.notes]


# ------------------------------------------------------------------ atoms --

RULE_HEIGHT = 2.0
MAX_REPEAT = 30.0            # mm; a taller table header is not shown again


def build_atoms(laid: List[LaidBlock], allow_image_shrink: bool,
                min_image_scale: float = 0.6, chapter_drop: float = 0.0,
                float_min_height: float = 0.0) -> List[Atom]:
    """Flatten laid blocks into the paginatable atom stream.

    Inter-block vertical space becomes discardable A_SPACE glue. Image atoms
    optionally carry shrink capacity so the optimizer can trade image size
    against page breaks. Images lower than *float_min_height* never float.
    """
    atoms: List[Atom] = []
    pending_space = 0.0
    prev: Optional[LaidBlock] = None

    if chapter_drop > 0 and laid and laid[0].block.kind == "heading" \
            and laid[0].block.level <= 2:
        atoms.append(Atom(kind=A_STRUT, height=chapter_drop, keep_with_next=True))

    for pid, lb in enumerate(laid):
        blk, kind = lb.block, lb.block.kind
        before = lb.space_before
        if prev is not None and kind == prev.block.kind == "quote" \
                and lb.first_indent and blk.quote == prev.block.quote:
            before = pending_space = 0.0      # paragraphs of one quotation
        pending_space = max(pending_space, before)
        if pending_space > 0 and any(a.kind != A_STRUT for a in atoms):
            atoms.append(Atom(kind=A_SPACE, height=pending_space))
        pending_space = lb.space_after
        prev = lb
        if kind == "gap":
            continue
        if kind == "image":
            shrink = lb.image_h * (1.0 - min_image_scale) if allow_image_shrink else 0.0
            if lb.image_h < float_min_height:
                shrink = 0.0                  # equations keep their type size
            atoms.append(Atom(kind=A_IMAGE, height=lb.image_h, shrink=shrink,
                              laid=lb, para_id=pid, line_count=1, line_idx=0,
                              keep_with_next=blk.keep_with_next or _caption_follows(laid, pid),
                              floatable=(not blk.mid_sentence and not blk.keep_with_next
                                         and lb.image_h >= float_min_height)))
        elif kind == "rule":
            atoms.append(Atom(kind=A_LINE, height=RULE_HEIGHT, laid=lb,
                              para_id=pid, line_idx=0, line_count=1))
        elif kind == "table":
            n = len(lb.rows)
            head = next((i for i, row in enumerate(lb.rows) if not row.header), n)
            repeat = [Atom(kind=A_LINE, height=row.height, laid=lb, para_id=pid, line_idx=i,
                           line_count=n, keep_with_next=True, echo=True)
                      for i, row in enumerate(lb.rows[:head])]
            if head == n or sum(a.height for a in repeat) > MAX_REPEAT:
                repeat = []
            for i, row in enumerate(lb.rows):
                atoms.append(_call_notes(
                    Atom(kind=A_LINE, height=row.height, laid=lb, para_id=pid,
                         line_idx=i, line_count=n,
                         keep_with_next=n > 1 and (i < max(head, 1) or i == n - 2) and i < n - 1,
                         repeat=repeat if i > head else []),
                    [ln for c in row.cells for ln in c.lines]))
        else:
            n = len(lb.lines)
            for i, line in enumerate(lb.lines):
                # Headings and captions never split; a heading also stays with
                # the text it introduces.
                if kind in ("heading", "caption"):
                    keep = i < n - 1 or blk.keep_with_next
                else:
                    keep = blk.keep_with_next and i == n - 1
                atoms.append(_call_notes(
                    Atom(kind=A_LINE, height=lb.line_height + line.above + line.below,
                         laid=lb, para_id=pid, line_idx=i, line_count=n,
                         keep_with_next=keep, hyphenated=line.hyphenated), [line]))
    return atoms


def _call_notes(atom: Atom, lines: List[Line]) -> Atom:
    """Hang the footnotes called in *lines* on their atom."""
    notes = [n for ln in lines for w in ln.words for n in w.notes if n.laid]
    for k, note in enumerate(notes):
        run = build_atoms(note.laid, allow_image_shrink=False)
        for i, a in enumerate(run):
            a.note_pos, a.note_left = i, len(run) - 1 - i
        # Earlier notes must be complete; of the last one, two lines are
        # enough, and the rest may continue on the next page.
        start = len(atom.notes)
        atom.notes += run
        atom.notes_need = start + (len(run) if len(run) <= 3 else 2)
    return atom


def _caption_follows(laid: List[LaidBlock], pid: int) -> bool:
    return pid + 1 < len(laid) and laid[pid + 1].block.kind == "caption"
