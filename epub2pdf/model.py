"""Shared data model for the conversion pipeline.

The pipeline transforms an EPUB through these representations:

    EPUB file
      -> Book (metadata + Chapters)             epub.py
      -> Chapter.blocks: list[Block]            content.py  (semantic blocks)
      -> LaidBlock / Line                       layout.py   (measured lines)
      -> list[Atom]                             layout.py   (paginatable units)
      -> list[Page]                             paginate.py (fixed pages)
      -> PDF                                    render.py
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Set, Tuple


# ---------------------------------------------------------------- semantic --

@dataclass
class ImageRef:
    """An image extracted from the EPUB: PNG/JPEG bytes, or SVG source that is
    embedded as vectors."""
    name: str            # unique name within the book
    data: bytes
    fmt: str             # "PNG", "JPEG" or "SVG"
    px_w: float
    px_h: float
    valign_em: float = 0.0   # baseline shift declared by the SVG root (MathJax)


@dataclass
class ImageUse:
    """One <img> occurrence: the image plus the size the book asks for."""
    ref: ImageRef
    w_em: Optional[float] = None
    h_em: Optional[float] = None
    w_pct: Optional[float] = None    # % of the measure
    valign_em: float = 0.0
    alt: str = ""

    def em_size(self) -> Tuple[float, float]:
        """Display size in em (1em == 16 CSS px), ignoring percentages."""
        ratio = self.ref.px_h / self.ref.px_w if self.ref.px_w else 1.0
        if self.w_em and self.h_em:
            return self.w_em, self.h_em
        if self.h_em:
            return self.h_em / ratio if ratio else self.h_em, self.h_em
        w = self.w_em or self.ref.px_w / 16.0
        return w, w * ratio


@dataclass(eq=False)
class Scope:
    """A source element with an id or a note-like role, and the blocks it
    produced. notes.py uses it to tell where a footnote ends."""
    ids: List[str]
    noteish: bool
    blocks: List["Block"]


@dataclass(eq=False)
class Note:
    """A footnote taken out of the text; it is set below the line citing it."""
    label: str
    blocks: List["Block"]
    laid: List["LaidBlock"] = field(default_factory=list)


@dataclass
class Span:
    """A run of text with a single style, a forced break or an inline image."""
    text: str
    bold: bool = False
    italic: bool = False
    mono: bool = False
    smallcaps: bool = False
    script: str = ""                 # "" | "super" | "sub"
    href: str = ""                   # external URL or internal "path#id" target
    brk: bool = False                # forced line break (text is empty)
    image: Optional[ImageUse] = None
    anchors: List[str] = field(default_factory=list)   # link targets located here
    notes: List[Note] = field(default_factory=list)    # footnotes called here

    @property
    def style_key(self) -> str:
        return ("B" if self.bold else "") + ("I" if self.italic else "") + ("M" if self.mono else "")

    def same_format(self, o: "Span") -> bool:
        return (self.bold == o.bold and self.italic == o.italic
                and self.mono == o.mono and self.smallcaps == o.smallcaps
                and self.script == o.script and self.href == o.href
                and not self.brk and not o.brk
                and self.image is None and o.image is None)


@dataclass
class Cell:
    spans: List[Span] = field(default_factory=list)
    colspan: int = 1
    header: bool = False
    align: str = ""


@dataclass
class Block:
    """A block-level element in reading order."""
    kind: str                       # heading | para | quote | item | code | image | caption | rule | table | gap
    spans: List[Span] = field(default_factory=list)
    level: int = 0                  # heading level (1-6) or list nesting depth
    align: str = ""                 # "" = default for kind; left | center | right | justify
    marker: str = ""                # list item marker ("•", "3.")
    image: Optional[ImageUse] = None
    no_indent: bool = False         # suppress first-line indent (first para after heading)
    keep_with_next: bool = False    # avoid page break right after this block
    quote: int = 0                  # blockquote nesting depth
    indent_em: float = 0.0          # extra left indent requested by the book's CSS
    anchors: List[str] = field(default_factory=list)
    rows: List[List[Cell]] = field(default_factory=list)   # tables
    code_cols: int = 0              # longest line of the enclosing <pre>
    edge: str = ""                  # code: "first" | "last" | "only" line of its <pre>
    mid_sentence: bool = False      # image lifted out of a running paragraph: never float
    trailing: List[str] = field(default_factory=list)      # anchors after the last word
    source: str = ""                # innermost source element, "tag class class"
    scopes: List[Scope] = field(default_factory=list)      # innermost first

    def text(self) -> str:
        return "".join("\n" if s.brk else s.text for s in self.spans)


@dataclass
class TocEntry:
    title: str
    target: str                     # "path" or "path#id"
    level: int = 0


@dataclass
class Chapter:
    title: str                      # from EPUB nav/NCX, may be ""
    blocks: List[Block] = field(default_factory=list)
    src: str = ""                   # spine href, for diagnostics
    linear: bool = True             # False: outside the reading order (linear="no")


@dataclass
class Book:
    title: str
    author: str
    language: str
    chapters: List[Chapter]
    cover: Optional[ImageRef] = None
    toc: List[TocEntry] = field(default_factory=list)
    dropped: Set[str] = field(default_factory=set)     # targets that left with their notes
    warnings: List[str] = field(default_factory=list)


# ---------------------------------------------------------------- measured --

@dataclass
class Word:
    """A run drawn with one font setting. Consecutive words are separated by
    inter-word space only when space_before is set."""
    text: str
    style_key: str
    width: float                    # mm
    size: float = 0.0               # pt
    rise: float = 0.0               # mm above the baseline
    space_before: bool = True
    href: str = ""
    image: Optional[ImageUse] = None
    height: float = 0.0             # mm, inline images only
    anchors: List[str] = field(default_factory=list)
    notes: List[Note] = field(default_factory=list)


@dataclass
class Line:
    words: List[Word]
    natural_width: float            # mm, including inter-word spaces at natural width
    space_width: float              # mm, natural width of one inter-word space
    is_last: bool                   # last line of its paragraph (never justified)
    gaps: int = 0                   # number of stretchable inter-word spaces
    hyphenated: bool = False
    above: float = 0.0              # extra height needed by tall inline content
    below: float = 0.0


@dataclass
class LaidCell:
    x: float                        # mm from the left edge of the text area
    width: float
    lines: List[Line]
    align: str
    header: bool


@dataclass
class LaidRow:
    cells: List[LaidCell]
    height: float
    header: bool = False


@dataclass
class LaidBlock:
    """A Block after line breaking: geometry attached."""
    block: Block
    lines: List[Line] = field(default_factory=list)
    line_height: float = 0.0        # mm per line
    font_size: float = 0.0          # pt
    indent_left: float = 0.0        # mm
    indent_right: float = 0.0       # mm
    first_indent: float = 0.0       # mm, extra indent of first line
    space_before: float = 0.0       # mm
    space_after: float = 0.0        # mm
    align: str = "justify"
    image_w: float = 0.0            # mm, display size for image blocks
    image_h: float = 0.0
    rows: List[LaidRow] = field(default_factory=list)


# ------------------------------------------------------------- paginatable --

# Atom kinds
A_LINE = "line"
A_IMAGE = "image"
A_SPACE = "space"     # inter-block glue: dropped when it falls at a page top
A_STRUT = "strut"     # rigid space that survives at a page top (chapter drop)


@dataclass
class Atom:
    kind: str
    height: float                   # mm at natural size
    shrink: float = 0.0             # mm the atom may lose (images under shrink policy)
    laid: Optional[LaidBlock] = None
    line_idx: int = -1              # index of the line within its block
    line_count: int = 0             # total lines in its block
    para_id: int = -1               # id of the owning block
    keep_with_next: bool = False    # forbid a page break right after this atom
    hyphenated: bool = False        # line ends in a hyphen
    floatable: bool = True          # images: may leave their reading position
    repeat: List["Atom"] = field(default_factory=list)  # table header to show again
                                    # when a page starts with this row
    echo: bool = False              # such a repeated row: carries no links or notes
    # footnotes called in this atom, as one run of atoms
    notes: List["Atom"] = field(default_factory=list)
    notes_need: int = 0             # how many of them must share the page with the call
    # for atoms *of* a footnote: atoms before and after it in the same note
    note_pos: int = 0
    note_left: int = 0


@dataclass
class Page:
    """One output page: atoms plus the display height chosen for each."""
    atoms: List[Atom] = field(default_factory=list)
    heights: List[float] = field(default_factory=list)  # actual height used per atom
    used: float = 0.0               # mm consumed, footnotes included
    notes: List[Atom] = field(default_factory=list)     # foot of the page
    deferred: List[Atom] = field(default_factory=list)  # note lines left for the next page

    def add(self, atom: Atom, height: Optional[float] = None) -> None:
        h = atom.height if height is None else height
        self.atoms.append(atom)
        self.heights.append(h)
        self.used += h


@dataclass
class CandidateLayout:
    """The result of one pagination strategy applied to one chapter."""
    strategy: str
    pages: List[Page]
    score: float = 0.0
    issues: List[str] = field(default_factory=list)   # human-readable problems found by the scorer
