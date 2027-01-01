"""XHTML content document -> semantic Block stream.

Publisher typography (fonts, sizes, colours, margins) is ignored: the point of
this converter is to re-typeset the book consistently. Styling that carries
*meaning* is kept, whether it comes from tags, inline styles or stylesheet
classes: see css.py for the exact list of properties.
"""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass, replace
from typing import Callable, List, Optional

from bs4 import BeautifulSoup, NavigableString, Tag, XMLParsedAsHTMLWarning
from bs4.element import PreformattedString

from .css import StyleSheet, computed, length
from .model import Block, Cell, ImageRef, ImageUse, Scope, Span

# XHTML and NCX are deliberately read with the forgiving HTML parser: real
# books contain undeclared entities and unclosed tags that an XML parser rejects.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

BLOCK_TAGS = {
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "ul", "ol", "li",
    "pre", "div", "figure", "figcaption", "table", "hr", "section", "article",
    "aside", "header", "footer", "main", "dl", "dt", "dd", "address", "center",
    "fieldset", "details", "summary", "hgroup",
}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
SKIP_TAGS = {"script", "style", "head", "title", "meta", "link", "nav",
             "template", "audio", "video", "iframe", "rp", "rt"}
BOLD_TAGS = {"b", "strong"}
ITALIC_TAGS = {"i", "em", "cite", "dfn", "var"}
MONO_TAGS = {"code", "tt", "kbd", "samp", "pre"}

_WS = re.compile(r"[ \t\r\n\f\v]+")
_SCENE_BREAK = re.compile(r"^(?:[*•·⁂∗✻❦§#~=]|[-–—_])(?:[\s\u00a0]*[*•·⁂∗✻❦§#~=–—_-]){0,14}$")
_CAPTION_CLASS = re.compile(r"caption|figure-?text|legend", re.I)

# Class names, epub:type and role values that mark notes.
NOTEISH = re.compile(r"(?:foot|end|rear|side)-?_?notes?\b|\bfoot\b|\bnotes?\b|\bfn", re.I)

# An image larger than this (in em) cannot sit inside a line of text.
MAX_INLINE_EM = (22.0, 3.2)

ImageLoader = Callable[[str], Optional[ImageRef]]
LinkResolver = Callable[[str], str]


@dataclass(frozen=True)
class Ctx:
    """Inherited state while walking down the tree."""
    bold: bool = False
    italic: bool = False
    mono: bool = False
    smallcaps: bool = False
    script: str = ""
    transform: str = ""
    href: str = ""
    align: str = ""
    quote: int = 0
    lists: int = 0
    pre: bool = False
    noindent: bool = False
    indent_em: float = 0.0
    caption: bool = False

    @property
    def kind(self) -> str:
        return "item" if self.lists else "quote" if self.quote else "para"


class _Collector:
    """Accumulates inline content, flushing it into Blocks at block boundaries."""

    def __init__(self, load_image: ImageLoader, resolve: LinkResolver,
                 doc_path: str = "", css: Optional[dict] = None,
                 raw: str = "", warn: Optional[Callable[[str], None]] = None):
        self.load_image = load_image
        self.resolve = resolve
        self.doc_path = doc_path
        self.css = css or {}
        self.raw = raw
        self.warn = warn or (lambda msg: None)
        self.blocks: List[Block] = []
        self.spans: List[Span] = []
        self.anchors: List[str] = []       # ids waiting for the next content
        self.list_stack: List[dict] = []
        self.marker = ""                   # list marker waiting for its item
        self.after_heading = False
        self.resuming = False              # text continues after a display equation
        self.svg_seen = 0
        self.total_text = 1
        self.honor_noindent = True

    def props(self, tag: Tag) -> dict:
        return computed(tag, self.css)

    # -- inline ------------------------------------------------------------

    def _push(self, span: Span) -> None:
        if self.anchors:
            span.anchors, self.anchors = self.anchors, []
        self.spans.append(span)

    def add_text(self, text: str, ctx: Ctx) -> None:
        if ctx.pre:
            self._add_pre(text, ctx)
            return
        text = _WS.sub(" ", text)
        if not text or (text == " " and not self.spans):
            return
        if ctx.transform == "uppercase":
            text = text.upper()
        elif ctx.transform == "lowercase":
            text = text.lower()
        elif ctx.transform == "capitalize":
            text = re.sub(r"(^|[\s\u00a0])(\w)", lambda m: m.group(1) + m.group(2).upper(), text)
        span = Span(text, bold=ctx.bold, italic=ctx.italic, mono=ctx.mono,
                    smallcaps=ctx.smallcaps, script=ctx.script, href=ctx.href)
        last = self.spans[-1] if self.spans else None
        if text == " " or (last and not self.anchors and last.same_format(span)):
            if last and last.same_format(span):
                last.text += text
            else:
                self.spans.append(span)      # bare space: keep ids for real text
            return
        self._push(span)

    def _add_pre(self, text: str, ctx: Ctx) -> None:
        # Spaces become no-break spaces so the line breaker keeps alignment.
        for i, part in enumerate(text.replace("\r\n", "\n").split("\n")):
            if i:
                self.flush("code", keep_empty=True)
            if part:
                self._push(Span(part.expandtabs(4).replace(" ", "\u00a0"),
                                bold=ctx.bold, italic=ctx.italic, mono=True,
                                href=ctx.href))

    def add_break(self) -> None:
        # Forced line break inside a paragraph, honored by the line breaker.
        self.spans.append(Span("", brk=True))

    def add_image(self, use: ImageUse, ctx: Ctx) -> None:
        self._push(Span("", image=use, href=ctx.href))

    def _take_spans(self) -> List[Span]:
        spans, self.spans = self.spans, []

        def blank(s: Span) -> bool:
            return s.image is None and not s.text.strip()

        lost: List[str] = []
        while spans and blank(spans[0]):
            lost += spans.pop(0).anchors
        while spans and blank(spans[-1]):
            lost += spans.pop().anchors
        if spans:
            spans[0].text = spans[0].text.lstrip(" ")
            spans[-1].text = spans[-1].text.rstrip(" ")
            spans[0].anchors = lost + spans[0].anchors
        else:
            self.anchors = lost + self.anchors
        return spans

    # -- blocks ------------------------------------------------------------

    def append(self, blk: Block) -> None:
        if self.anchors:
            if blk.spans:
                blk.trailing = self.anchors
            blk.anchors, self.anchors = blk.anchors + self.anchors, []
        self.blocks.append(blk)

    def flush(self, kind: str = "para", ctx: Ctx = Ctx(), keep_empty: bool = False,
              level: int = 0, align: str = "") -> None:
        if kind == "code":
            spans, self.spans = self.spans, []
            if spans or keep_empty:
                self.append(Block(kind="code", spans=spans or [Span("\u00a0", mono=True)],
                                  indent_em=ctx.indent_em))
            return
        had_nbsp = any("\u00a0" in s.text for s in self.spans)
        spans = self._take_spans()
        if not spans:
            # <p>&nbsp;</p> is the classic hand-made scene break.
            if had_nbsp and self.blocks and self.blocks[-1].kind != "gap":
                self.append(Block(kind="gap"))
                self.after_heading = True
            return

        run: List[Span] = []
        pieces: List[object] = []
        has_text = any(s.text.strip() for s in spans)
        for s in spans:
            if s.image is not None:
                w, h = s.image.em_size()
                if (not has_text or w > MAX_INLINE_EM[0] or h > MAX_INLINE_EM[1]
                        or (s.image.w_pct or 0) > 50):
                    if any(r.text.strip() or r.image for r in run):
                        pieces.append(run)
                    pieces.append(s)
                    run = []
                    continue
            run.append(s)
        if any(r.text.strip() or r.image for r in run):
            pieces.append(run)

        split = has_text and len(pieces) > 1
        for n, piece in enumerate(pieces):
            if isinstance(piece, Span):
                self.append(Block(kind="image", image=piece.image, align="center",
                                  anchors=list(piece.anchors), mid_sentence=split,
                                  keep_with_next=kind == "heading"))
                self.after_heading = False
                continue
            while piece and piece[0].brk:
                piece.pop(0)
            while piece and piece[-1].brk:
                piece.pop()
            self._text_block(kind, piece, ctx, level, align, continued=split and n > 0)

    def _text_block(self, kind: str, spans: List[Span], ctx: Ctx, level: int,
                    align: str, continued: bool) -> None:
        blk = Block(kind=kind, spans=spans, align=align or ctx.align,
                    quote=ctx.quote, indent_em=ctx.indent_em)
        if kind == "heading":
            blk.level = level
            blk.keep_with_next = True
            self.after_heading = True
        else:
            if self.blocks and self.blocks[-1].kind == "image" and kind == "para" \
                    and not self.blocks[-1].mid_sentence \
                    and (ctx.caption or (blk.align == "center" and len(blk.text()) < 250)):
                blk.kind, blk.align = "caption", blk.align or "center"
            if kind == "item":
                blk.level = ctx.lists
                blk.marker, self.marker = self.marker, ""
            blk.no_indent = (self.after_heading or self.resuming or ctx.noindent
                             or continued)
            self.after_heading = self.resuming = False
            if blk.kind in ("para", "quote") and _SCENE_BREAK.match(blk.text().strip()):
                blk.align, blk.no_indent, self.after_heading = "center", True, True
        self.append(blk)

    def emit_rule(self) -> None:
        self.append(Block(kind="rule"))
        self.after_heading = True


# ------------------------------------------------------------------- walk --

def _roman(n: int) -> str:
    out = ""
    for v, s in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"),
                 (90, "xc"), (50, "l"), (40, "xl"), (10, "x"), (9, "ix"),
                 (5, "v"), (4, "iv"), (1, "i")):
        while n >= v:
            out, n = out + s, n - v
    return out


def _marker(lst: dict, n: int, depth: int) -> str:
    style = lst["style"]
    if style == "none":
        return ""
    if not lst["ordered"]:
        return "•" if depth % 2 else "–"
    if style in ("a", "lower-alpha", "lower-latin") and 0 < n <= 26:
        return chr(96 + n) + "."
    if style in ("A", "upper-alpha", "upper-latin") and 0 < n <= 26:
        return chr(64 + n) + "."
    if style in ("i", "lower-roman") and n > 0:
        return _roman(n) + "."
    if style in ("I", "upper-roman") and n > 0:
        return _roman(n).upper() + "."
    return f"{n}."


def _int(value, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _inherit(ctx: Ctx, name: str, tag: Tag, css: dict, col: _Collector) -> Ctx:
    """Context for the children of *tag*: tag semantics, then CSS."""
    kw: dict = {}
    if name in BOLD_TAGS or name in HEADINGS or name in ("dt", "th"):
        kw["bold"] = True
    if name in ITALIC_TAGS:
        kw["italic"] = True
    if name in MONO_TAGS:
        kw["mono"] = True
    if name == "sup":
        kw["script"] = "super"
    elif name == "sub":
        kw["script"] = "sub"
    elif name == "center":
        kw["align"] = "center"

    weight = css.get("font-weight", "")
    if re.match(r"bold|[6-9]00", weight):
        kw["bold"] = True
    elif weight in ("normal", "400", "300") and name not in HEADINGS:
        kw["bold"] = False
    style = css.get("font-style", "")
    if style in ("italic", "oblique"):
        kw["italic"] = True
    elif style == "normal":
        kw["italic"] = False
    if "small-caps" in (css.get("font-variant", "") + css.get("font-variant-caps", "")):
        kw["smallcaps"] = True
    if re.search(r"\bmono|courier|consolas", css.get("font-family", "").split(",")[0]):
        kw["mono"] = True
    if css.get("text-transform") in ("uppercase", "lowercase", "capitalize", "none"):
        kw["transform"] = css["text-transform"]
    if name not in BLOCK_TAGS and "vertical-align" in css:
        raised, _ = length(css["vertical-align"])
        if css["vertical-align"] in ("super", "text-top") or (raised or 0) > 0.1:
            kw["script"] = "super"
        elif css["vertical-align"] == "sub" or (raised or 0) < -0.1:
            kw["script"] = "sub"

    if name in BLOCK_TAGS:
        align = (tag.get("align") or css.get("text-align") or "").lower()
        if align in ("center", "right"):
            kw["align"] = align
        elif align in ("left", "justify", "start"):
            # A stylesheet's left/justify is just the book's body setting, and
            # the user's --no-justify decides that; only an explicit inline
            # style is a request about this very block.
            kw["align"] = align if "text-align" in (tag.get("style") or "") and align == "left" else ""
        em, pct = length(css.get("text-indent"))
        if em is not None or pct is not None:
            kw["noindent"] = (em or pct or 0) <= 0 and col.honor_noindent
        if name not in ("ul", "ol", "li", "blockquote", "dd", "table", "section", "article"):
            shift = 0.0
            for prop in ("margin-left", "padding-left"):
                em, pct = length(css.get(prop))
                shift += max(0.0, em or 0.0) + max(0.0, (pct or 0.0) * 0.3)
            # A margin around (nearly) the whole document is a page margin.
            if shift and len(tag.get_text()) < 0.6 * col.total_text:
                kw["indent_em"] = min(ctx.indent_em + shift, 8.0)
        if any(_CAPTION_CLASS.search(c) for c in tag.get("class") or []):
            kw["caption"] = True
    if name == "a" and tag.get("href"):
        kw["href"] = col.resolve(tag["href"])
    return replace(ctx, **kw) if kw else ctx


def _image_use(tag: Tag, css: dict, ref: ImageRef) -> ImageUse:
    use = ImageUse(ref, alt=(tag.get("alt") or "").strip(), valign_em=ref.valign_em)
    w_em, w_pct = length(css.get("width") or tag.get("width"))
    h_em, _ = length(css.get("height") or tag.get("height"))
    use.w_em = w_em if w_em and w_em > 0 else None
    use.h_em = h_em if h_em and h_em > 0 else None
    use.w_pct = w_pct
    shift, _ = length(css.get("vertical-align"))
    if shift is not None:
        use.valign_em = shift
    elif css.get("vertical-align") == "middle":
        use.valign_em = 0.25 - use.em_size()[1] / 2.0
    return use


def _walk_image(tag: Tag, src: str, css: dict, col: _Collector, ctx: Ctx) -> None:
    alt = (tag.get("alt") or "").strip()
    ref = col.load_image(src) if src else None
    if len(alt) == 1 and alt.isalpha() and (col.spans == [] or not col.spans[-1].text.strip()):
        col.add_text(alt, ctx)          # picture of a drop cap: keep the word whole
    elif ref is not None:
        col.add_image(_image_use(tag, css, ref), ctx)
    else:
        col.warn(f"{col.doc_path or 'document'}: image {src or '(no src)'} could not "
                 f"be used" + (f"; printed its description: {alt[:60]!r}" if alt else ""))
        if alt:
            col.add_text(f"[{alt}]", replace(ctx, italic=True))


def _walk_svg(tag: Tag, css: dict, col: _Collector, ctx: Ctx) -> None:
    index, col.svg_seen = col.svg_seen, col.svg_seen + 1
    img = tag.find(["image", "img"])
    if img is not None:
        _walk_image(img, img.get("href") or img.get("xlink:href") or "", {}, col, ctx)
        return
    # Inline vector art. HTML parsers lowercase viewBox & co., so go back to
    # the original source for the markup.
    found = re.findall(r"<svg\b.*?</svg\s*>", col.raw, re.S)
    if index < len(found):
        ref = col.load_image("inline-svg:" + found[index])
        if ref is not None:
            col.add_image(_image_use(tag, css, ref), ctx)
            return
    col.warn(f"{col.doc_path or 'document'}: inline SVG could not be rendered")


def _walk_math(node: Tag, col: _Collector, ctx: Ctx) -> None:
    """MathML linearised: scripts are kept, fractions become a/b."""
    kids = [c for c in node.children if isinstance(c, Tag)]
    name = node.name.split(":")[-1]
    scripts = {"msup": ("super",), "msub": ("sub",), "msubsup": ("sub", "super"),
               "munderover": ("sub", "super"), "munder": ("sub",), "mover": ("super",)}
    if name in ("annotation", "annotation-xml"):
        return
    if name in ("mi", "mn", "mo", "mtext", "ms"):
        text = _WS.sub(" ", node.get_text()).strip()
        single = name == "mi" and len(text) == 1
        pad = "\u00a0" if name == "mo" and text in tuple("=+<>≤≥≠≈→×−") else ""
        col.add_text(pad + text + pad, replace(ctx, italic=True) if single else ctx)
    elif name in scripts and kids:
        _walk_math(kids[0], col, ctx)
        for kid, script in zip(kids[1:], scripts[name]):
            _walk_math(kid, col, replace(ctx, script=script))
    elif name == "mfrac" and len(kids) == 2:
        for i, kid in enumerate(kids):
            if i:
                col.add_text("/", ctx)
            wrap = len(kid.get_text(strip=True)) > 1
            col.add_text("(" if wrap else "", ctx)
            _walk_math(kid, col, ctx)
            col.add_text(")" if wrap else "", ctx)
    elif name == "msqrt":
        col.add_text("√(", ctx)
        for kid in kids:
            _walk_math(kid, col, ctx)
        col.add_text(")", ctx)
    else:
        for kid in kids:
            _walk_math(kid, col, ctx)


def _walk_table(table: Tag, css: dict, col: _Collector, ctx: Ctx) -> None:
    rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
    grid: List[List[Cell]] = []
    subs: List[_Collector] = []
    usable = table.find("table") is None
    carry: dict = {}                       # column -> rows still covered
    for tr in rows:
        cells: List[Cell] = []
        column = 0

        def fill() -> None:
            nonlocal column
            while carry.get(column, 0) > 0:
                carry[column] -= 1
                cells.append(Cell())
                column += 1

        for td in tr.find_all(["td", "th"], recursive=False):
            fill()
            sub = _Collector(col.load_image, col.resolve, col.doc_path, warn=col.warn)
            sub.css, sub.raw, sub.total_text = col.css, col.raw, col.total_text
            sub.svg_seen, sub.honor_noindent = col.svg_seen, col.honor_noindent
            sub.anchors, col.anchors = col.anchors, []
            tctx = _inherit(replace(ctx, align="", noindent=True, indent_em=0.0,
                                    bold=ctx.bold), td.name, td, col.props(td), col)
            tcss = (td.get("align") or col.props(td).get("text-align") or "").lower()
            _walk(td, sub, tctx)
            sub.flush("para", tctx)
            col.anchors, sub.anchors = sub.anchors, []
            col.svg_seen = sub.svg_seen
            if any(b.kind in ("image", "table", "code") for b in sub.blocks):
                usable = False
            subs.append(sub)
            spans: List[Span] = []
            for b in sub.blocks:
                if spans and b.spans:
                    spans.append(Span("", brk=True))
                if b.marker:
                    spans.append(Span(b.marker + " "))
                spans += b.spans
            colspan = max(1, min(_int(td.get("colspan"), 1), 40))
            for c in range(column, column + colspan):
                carry[c] = max(0, _int(td.get("rowspan"), 1) - 1)
            cells.append(Cell(spans, colspan, td.name == "th",
                              tcss if tcss in ("center", "right") else ""))
            column += colspan
        fill()
        if any(c.spans for c in cells):
            grid.append(cells)

    caption = table.find("caption")
    if caption is not None:
        cctx = replace(ctx, align="center")
        _walk(caption, col, cctx)
        col.flush("caption", cctx)
        if grid and col.blocks and col.blocks[-1].kind == "caption":
            col.blocks[-1].keep_with_next = True
    if usable and grid and max(sum(c.colspan for c in r) for r in grid) > 1:
        col.append(Block(kind="table", rows=grid, quote=ctx.quote, no_indent=True))
    else:                                  # table used for page layout
        for sub in subs:
            for b in sub.blocks:
                col.append(b)
    col.after_heading = True


def _walk(node: Tag, col: _Collector, ctx: Ctx) -> None:
    for child in node.children:
        if isinstance(child, NavigableString):
            # Comments, CDATA, doctypes and processing instructions are all
            # NavigableStrings too, and none of them is book text.
            if not isinstance(child, PreformattedString):
                col.add_text(str(child), ctx)
            continue
        if not isinstance(child, Tag):
            continue
        name = (child.name or "").lower()
        ident = child.get("id") or (child.get("name") if name == "a" else None)
        if ident:
            col.anchors.append(f"{col.doc_path}#{ident}")
        if name in SKIP_TAGS:
            continue

        css = col.props(child)
        role = f"{child.get('epub:type') or ''} {child.get('role') or ''}"
        if "pagebreak" in role:            # page numbers of the print edition
            continue
        hidden = (css.get("display") == "none" or css.get("visibility") == "hidden"
                  or child.has_attr("hidden"))
        if hidden and not re.search(r"(foot|end|rear)notes?", role):
            continue
        if css.get("position") in ("absolute", "fixed") and len(child.get_text()) <= 12 \
                and child.find(["img", "svg"]) is None:
            continue                       # page number hung in the margin

        if name == "br":
            if ctx.pre:
                col.flush("code", ctx, keep_empty=True)
            else:
                col.add_break()
        elif name in ("img", "image"):
            src = child.get("src") or child.get("href") or child.get("xlink:href") or ""
            _walk_image(child, src, css, col, ctx)
        elif name == "svg":
            _walk_svg(child, css, col, ctx)
        elif name == "math" or name.endswith(":math"):
            if child.get("altimg") and col.load_image(child["altimg"]):
                _walk_image(child, child["altimg"], css, col, ctx)
            else:
                _walk_math(child, col, ctx)
        elif name == "hr":
            col.flush(ctx.kind, ctx)
            col.emit_rule()
        elif name == "q":
            col.add_text("“", ctx)
            _walk(child, col, _inherit(ctx, name, child, css, col))
            col.add_text("”", ctx)
        elif name not in BLOCK_TAGS:
            inner = _inherit(ctx, name, child, css, col)
            # a floated label (note numbers, drop caps) reads as inline text
            display = "" if css.get("float") in ("left", "right") else css.get("display")
            if display in ("block", "table") and child.find(["img", "svg", "math"]) \
                    and not ctx.pre and ctx.align != "center" \
                    and len(child.get_text(strip=True)) < 60:
                _walk_display(child, col, ctx, inner)
            elif display == "table-cell" and col.spans and not ctx.pre:
                col.add_text("\u00a0" * 6, ctx)       # equation number beside it
                _walk(child, col, inner)
            elif display == "block" and name == "span":
                # <span class="line"> is how many books mark up verse.
                if any(s.text.strip() or s.image for s in col.spans) and not col.spans[-1].brk:
                    col.add_break()
                _walk(child, col, inner)
                if any(s.text.strip() or s.image for s in col.spans) and not col.spans[-1].brk:
                    col.add_break()
            else:
                _walk(child, col, inner)
        else:
            col.flush(ctx.kind, ctx)       # text before this block
            col.resuming = False
            inner = _inherit(ctx, name, child, css, col)
            start = len(col.blocks)
            _walk_block(child, name, css, col, ctx, inner)
            _record_source(child, name, ident, role, col, start)


def _record_source(child: Tag, name: str, ident: Optional[str], role: str,
                   col: _Collector, start: int) -> None:
    """Remember which element the blocks came from, for notes.py."""
    made = col.blocks[start:]
    source = " ".join([name] + list(child.get("class") or []))
    for b in made:
        b.source = b.source or source
    noteish = bool(NOTEISH.search(f"{source} {ident or ''} {role}"))
    if made and (ident or noteish or name in ("li", "aside", "dd")):
        scope = Scope([f"{col.doc_path}#{ident}"] if ident else [], noteish, made)
        for b in made:
            b.scopes.append(scope)


def _walk_display(child: Tag, col: _Collector, ctx: Ctx, inner: Ctx) -> None:
    """A displayed equation inside a paragraph: centred on its own line, after
    which the paragraph carries on without a new indent."""
    col.flush(ctx.kind, ctx)
    start = len(col.blocks)
    display = replace(inner, align="center", noindent=True)
    _walk(child, col, display)
    col.flush(ctx.kind, display)
    for b in col.blocks[start:]:
        b.mid_sentence = True
    col.after_heading, col.resuming = False, True


def _walk_block(child: Tag, name: str, css: dict, col: _Collector, ctx: Ctx,
                inner: Ctx) -> None:
    if name in HEADINGS:
        level = int(name[1])
        _walk(child, col, inner)
        col.flush("heading", inner, level=level,
                  align=inner.align or ("center" if name == "h1" else ""))
    elif name == "blockquote":
        inner = replace(inner, quote=ctx.quote + 1)
        _walk(child, col, inner)
        col.flush(inner.kind, inner)
    elif name == "pre" or (css.get("white-space") == "pre" and inner.mono):
        start = len(col.blocks)
        _walk(child, col, replace(inner, pre=True))
        col.flush("code", inner)
        lines = [b for b in col.blocks[start:] if b.kind == "code"]
        blank = [not b.text().strip("\u00a0 ") for b in lines]
        while blank and blank[-1]:
            col.blocks.remove(lines.pop())
            blank.pop()
        while blank and blank[0]:
            col.anchors += lines[0].anchors
            col.blocks.remove(lines.pop(0))
            blank.pop(0)
        cols = max((len(b.text()) for b in lines), default=0)
        for i, b in enumerate(lines):
            b.code_cols = cols
            # short listings stay whole, long ones break away from their ends
            b.keep_with_next = i < len(lines) - 1 and (
                len(lines) <= 8 or i == 0 or i == len(lines) - 2)
        if lines:
            lines[0].edge = "first"
            lines[-1].edge = "last" if len(lines) > 1 else "only"
        col.after_heading = False
    elif name in ("ul", "ol"):
        col.list_stack.append({
            "ordered": name == "ol", "n": _int(child.get("start"), 1) - 1,
            "style": child.get("type") or css.get("list-style-type") or ""})
        _walk(child, col, replace(inner, lists=ctx.lists + 1))
        col.flush(ctx.kind, ctx)
        col.list_stack.pop()
    elif name == "li":
        inner = replace(inner, lists=max(ctx.lists, 1))
        lst = col.list_stack[-1] if col.list_stack else {"ordered": False, "n": 0, "style": ""}
        lst["n"] = _int(child.get("value"), lst["n"] + 1)
        style = css.get("list-style-type")
        col.marker = "" if style == "none" else _marker(lst, lst["n"], inner.lists)
        _walk(child, col, inner)
        col.flush("item", inner)
        col.marker = ""
    elif name == "figcaption":
        inner = replace(inner, align="center", caption=False)
        _walk(child, col, inner)
        col.flush("caption", inner)
    elif name == "table":
        _walk_table(child, css, col, inner)
    elif name == "dt":
        _walk(child, col, inner)
        col.flush("para", replace(inner, noindent=True))
        if col.blocks:
            col.blocks[-1].keep_with_next = True
    elif name == "dd":
        inner = replace(inner, quote=ctx.quote + 1)
        _walk(child, col, inner)
        col.flush(inner.kind, inner)
    else:
        # p, div, section...: a container whose stray text is a paragraph.
        _walk(child, col, inner)
        col.flush(inner.kind, inner)


def parse_document(data: bytes, load_image: ImageLoader, doc_path: str = "",
                   resolve: Optional[LinkResolver] = None,
                   stylesheets: Optional[Callable[[BeautifulSoup], StyleSheet]] = None,
                   carry: Optional[List[str]] = None,
                   warn: Optional[Callable[[str], None]] = None) -> List[Block]:
    """Parse one content document.

    *carry* holds link targets that found no content in earlier documents; they
    attach to the first content here. Targets still homeless at the end of this
    document are left in it for the next one.
    """
    soup = BeautifulSoup(data, "html.parser")
    css = stylesheets(soup).resolve(soup) if stylesheets else {}
    body = soup.find("body") or soup
    raw = ""
    if body.find("svg"):
        raw = data.decode(soup.original_encoding or "utf-8", "replace")
        raw = raw[max(0, raw.find("<body")):]
    col = _Collector(load_image, resolve or (lambda href: href), doc_path, css, raw, warn)
    col.total_text = max(1, len(body.get_text()))
    # "text-indent: 0" marks an exception only if most paragraphs are indented;
    # web-style books set it everywhere and separate paragraphs by white space.
    paras = body.find_all("p")
    indents = [length(col.props(p).get("text-indent")) for p in paras]
    flat = sum((em if em is not None else pct if pct is not None else 1) <= 0
               for em, pct in indents)
    col.honor_noindent = flat <= 0.5 * len(paras)
    if carry is not None:
        col.anchors = carry + ([doc_path] if doc_path else [])
    if body.get("id"):
        col.anchors.append(f"{doc_path}#{body['id']}")
    ctx = _inherit(Ctx(), "body", body, col.props(body), col) if body is not soup else Ctx()
    _walk(body, col, replace(ctx, align=""))
    col.flush()
    if carry is not None:
        carry[:] = col.anchors
    while col.blocks and col.blocks[-1].kind == "gap":
        col.blocks.pop()
    return col.blocks
