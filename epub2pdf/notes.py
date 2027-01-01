"""Footnotes: find them, take them out of the text, attach them to their call.

EPUBs mark notes in many ways (epub:type, a dozen class names, a chapter of
endnotes, nothing at all), but nearly all of them share one structure: a short
label in running text links to a passage that links back. That structure is
what we look for; markup only serves as additional evidence.

Each note found moves from its place in the book to the Span that calls it
(Span.notes). The layout then sets it at the foot of the page holding that
span. Notes nobody calls stay where they are.
"""

from __future__ import annotations

import re
from typing import Dict, Iterator, List, NamedTuple, Optional, Set, Tuple

from .content import NOTEISH
from .model import Block, Book, Chapter, Note, Span

_CORE = r"\d{1,4}[a-z]{0,2}|[a-z]{1,2}|[ivxlcdm]{1,7}|[*†‡§¶‖#]{1,4}|[⁰¹²³⁴⁵⁶⁷⁸⁹]{1,4}"
_LABEL = re.compile(rf"^[\[(<{{]?\s*(?P<word>(?:foot|end)?note\.?\s*|fn\.?\s*)?"
                    rf"(?P<core>{_CORE})\s*[\])>}}]?[.:]?$", re.I)
# What a link from the note back to its call says.
_BACK = re.compile(r"^\W*(?:(?:go\s+)?back(?:\s+to\s+\w+)?|return(?:\s+to\s+\w+)?|jump\s+up|"
                   r"(?:foot|end)?note|\d{1,4}[a-z]{0,2}|[a-z]{1,2}|[ivxlcdm]{1,7})?\W*$", re.I)
_NOTES_TITLE = re.compile(r"^\W*(?:(?:foot|end)\s?-?notes?|notes?)\W*$", re.I)

MAX_NOTE_CHARS = 20000       # longer than this, it is a chapter and not a note


class _Call(NamedTuple):
    spans: List[Span]        # the whole container, for context
    first: int               # the linked run is spans[first:last]
    last: int
    target: str
    block: Block
    label: "re.Match"


def _containers(blk: Block) -> Iterator[List[Span]]:
    if blk.rows:
        for row in blk.rows:
            for cell in row:
                yield cell.spans
    else:
        yield blk.spans


def _spans(blk: Block) -> Iterator[Span]:
    for spans in _containers(blk):
        yield from spans


def _anchors(blk: Block) -> Set[str]:
    return set(blk.anchors).union(*(s.anchors for s in _spans(blk)))


def _calls(blk: Block) -> Iterator[_Call]:
    """Links in *blk* that look like references to a note."""
    if blk.kind == "code":
        return
    seen_text = False
    for spans in _containers(blk):
        i = 0
        while i < len(spans):
            href = spans[i].href
            if "#" not in href or "://" in href:
                seen_text = seen_text or bool(spans[i].text.strip())
                i += 1
                continue
            j = i
            while j < len(spans) and spans[j].href == href:
                j += 1
            label = _LABEL.match("".join(s.text for s in spans[i:j]).strip())
            # A note is called *from* something: a label that opens its
            # paragraph is a note's own number or an entry of a contents list.
            if label and seen_text:
                yield _Call(spans, i, j, href, blk, label)
            seen_text = True
            i = j


def _extent(blk: Block, target: str, chapter: Chapter, index: int,
            others: Set[int], caller: Block) -> Optional[List[Block]]:
    """All blocks of the note that starts at *blk*, or None if it is no note."""
    def fine(blocks: List[Block]) -> bool:
        return (all(b.kind not in ("heading", "table") for b in blocks)
                and not any(b is caller for b in blocks)
                and not any(id(b) in others for b in blocks if b is not blk)
                and sum(len(b.text()) for b in blocks) <= MAX_NOTE_CHARS)

    best = [blk]
    if not fine(best):
        return None
    for scope in blk.scopes:
        named = target in scope.ids
        tag = scope.noteish or named or scope.blocks[0].source.split(" ")[0] in ("li", "dd")
        if tag and scope.blocks[0] is blk:
            if fine(scope.blocks):
                best = scope.blocks
            elif named:
                return None          # the link means this whole element: too much
    if len(best) == 1 and NOTEISH.search(blk.source):
        # <p class="footnote"> followed by more of the same: further paragraphs
        for b in chapter.blocks[index + 1:]:
            if b.source != blk.source or not fine([b]) or _opens_with_label(b):
                break
            best = best + [b]
    return best


def _opens_with_label(blk: Block) -> bool:
    """Does this paragraph start a note of its own (one that nobody calls)?"""
    return bool(re.match(r"\s*(?:[\[(]?\d{1,4}[a-z]?[\])]?[.:]?\s|[*†‡§]|\[)", blk.text()))


def _plain(label: str) -> str:
    return label.strip("[](){}<>.: ").lower()


def _clean_note(blocks: List[Block], label: str, callers: Set[str]) -> str:
    """Remove the note's own number and its links back. Returns where the
    first of those links went."""
    back, numbered = "", False
    for b in blocks:
        for spans in _containers(b):
            i = 0
            while i < len(spans):
                href, j = spans[i].href, i + 1
                while j < len(spans) and spans[j].href == href:
                    j += 1
                if href in callers:
                    if _BACK.match("".join(s.text for s in spans[i:j])):
                        back = back or href
                        if b is blocks[0] and not "".join(s.text for s in spans[:i]).strip(" [("):
                            numbered = True      # that link was the number itself
                        for s in spans[i:j]:
                            b.anchors += s.anchors
                        del spans[i:j]
                        _close_brackets(spans, i)
                        continue
                i = j
    first = blocks[0]
    text = "".join(s.text for s in first.spans)
    lead = None
    if not numbered:
        digits = re.match(r"\d+", label)
        own = re.escape(_plain(label)) + (f"|{digits.group()}[a-z]?" if digits else "")
        # A bare letter may just as well be the first word: "A man..."
        mark = (rf"(?:{own})[.:)\]]?" if not label.isalpha() else
                rf"(?:[\[(](?:{own})[\])]|(?:{own})[.:)])")
        lead = re.match(rf"\s*[\[(]?\s*{mark}[\])]?[.:]?(?=[\s\u00a0\[“\"(]|$)", text, re.I)
    start = lead.end() if lead else 0
    _strip_front(first, start + re.match(r"(?:[.:)\]]*(?=\s))?[\s\u00a0]*", text[start:]).end())
    last = blocks[-1]
    while last.spans and last.spans[-1].image is None and not last.spans[-1].text.strip():
        last.anchors += last.spans.pop().anchors
    if last.spans:
        last.spans[-1].text = last.spans[-1].text.rstrip()
    _unwrap(blocks, _plain(label))
    return back


def _unwrap(blocks: List[Block], label: str) -> None:
    """Books converted from plain text delimit notes as "[ text]" or
    "[Footnote 7: text]". Other brackets may mean something, so they stay."""
    text = "".join(s.text for b in blocks for s in b.spans)
    lead = re.match(rf"\[(?:\s+|(?:foot)?note\s+{re.escape(label)}\s*[:.]\s*)", text, re.I)
    if not lead or not text.endswith("]"):
        return
    depth = 0
    for i, ch in enumerate(text):
        depth += (ch == "[") - (ch == "]")
        if depth == 0:
            if i < len(text) - 1:
                return                   # closes early: not around the whole note
            break
    if depth == 0 and blocks[-1].spans:
        blocks[-1].spans[-1].text = blocks[-1].spans[-1].text[:-1].rstrip()
        _strip_front(blocks[0], lead.end())


def _close_brackets(spans: List[Span], i: int) -> None:
    """Tidy "(" + removed link + ")"."""
    if 0 < i < len(spans):
        before, after = spans[i - 1].text.rstrip(), spans[i].text.lstrip()
        if before[-1:] + after[:1] in ("()", "[]"):
            spans[i - 1].text, spans[i].text = before[:-1], after[1:]


def _strip_front(blk: Block, count: int) -> None:
    """Drop *count* characters, plus white space and line breaks after them."""
    while blk.spans:
        s = blk.spans[0]
        if s.image is not None:
            return
        s.text, count = s.text[count:], max(0, count - len(s.text))
        if not count:
            s.text = s.text.lstrip(" \u00a0")
        if s.text:
            return
        blk.anchors += s.anchors
        del blk.spans[0]


def _mark_call(call: _Call) -> None:
    """Set the reference as a superscript tight against the preceding word."""
    run = call.spans[call.first:call.last]
    if call.label.group("word"):             # "see note 3" stays as it is
        return
    core = call.label.group("core")
    run[0].text = core
    for s in run:
        if s is not run[0]:
            s.text = ""
        # * and the daggers are drawn raised already, ¹ is a raised character
        s.script = "super" if core[0].isalnum() and core[0] not in "⁰¹²³⁴⁵⁶⁷⁸⁹" else ""
    before = call.spans[call.first - 1] if call.first else None
    after = call.spans[call.last] if call.last < len(call.spans) else None
    if before is not None and after is not None \
            and before.text[-1:] + after.text[:1] in ("[]", "()"):
        before.text, after.text = before.text[:-1], after.text[1:]
    i = call.first - 1
    while i >= 0 and call.spans[i].image is None and not call.spans[i].brk:
        call.spans[i].text = call.spans[i].text.rstrip(" \u00a0")
        if call.spans[i].text:
            break
        i -= 1


def _index(book: Book) -> Dict[str, Tuple[Chapter, int]]:
    where: Dict[str, Tuple[Chapter, int]] = {}
    for ch in book.chapters:
        for i, b in enumerate(ch.blocks):
            for a in _anchors(b):
                where.setdefault(a, (ch, i))
            # An empty target after the last word of a paragraph is meant for
            # the note that follows it.
            if b.trailing and i + 1 < len(ch.blocks) and _opens_with_label(ch.blocks[i + 1]):
                where.update({a: (ch, i + 1) for a in b.trailing})
    return where


def attach_notes(book: Book) -> int:
    """Move every note that is called in the text to its (first) call.
    Returns the number of notes moved."""
    where = _index(book)
    calls = [c for ch in book.chapters if ch.linear for b in ch.blocks for c in _calls(b)
             if c.target in where]

    def landing(c: _Call) -> Block:
        chapter, i = where[c.target]
        return chapter.blocks[i]

    targets = {id(landing(c)) for c in calls}
    callers: Dict[str, Set[str]] = {}        # note target -> anchors near its calls
    for c in calls:
        callers.setdefault(c.target, set()).update(_anchors(c.block))
    # Blocks calling genuine notes are text, even if they look like a note:
    # some books run the next paragraph into one.
    calling = {id(c.block) for c in calls
               if any(s.href in callers[c.target] for s in _spans(landing(c)))}

    moved: Dict[int, Note] = {}              # id(block) -> the note it went into
    rejected: Set[str] = set()
    for c in calls:
        if c.target in rejected or id(c.block) in moved:
            continue
        chapter, i = where[c.target]
        blk = chapter.blocks[i]
        if id(blk) in moved:                 # called again: a plain link
            _mark_call(c)
            continue
        extent = _extent(blk, c.target, chapter, i, targets, c.block)
        evidence = extent is not None and (
            any(s.noteish for s in blk.scopes) or NOTEISH.search(blk.source)
            or any(s.href in callers[c.target] and _BACK.match(s.text)
                   for b in extent for s in _spans(b)))
        label = c.label.group("core")
        if not evidence or any(id(b) in calling for b in extent) or not _has_body(extent, label, callers[c.target]):
            rejected.add(c.target)
            continue
        note = Note(label, extent)
        back = _clean_note(extent, label, callers[c.target])
        _set_label(note, (c.spans[c.first].anchors or c.block.anchors or [back])[0])
        for b in extent:
            moved[id(b)] = note
        c.spans[c.first].notes.append(note)
        _mark_call(c)
    if moved:
        _sweep(book, moved)
    return len({id(n) for n in moved.values()})


def _has_body(blocks: List[Block], label: str, callers: Set[str]) -> bool:
    """Is there anything in the note besides its number and links back?"""
    text = "".join(s.text for b in blocks for s in _spans(b)
                   if not (s.href in callers and _BACK.match(s.text)))
    return (any(b.image for b in blocks) or any(s.image for b in blocks for s in b.spans)
            or re.sub(r"[\W_]+", "", text).lower() not in ("", re.sub(r"\W+", "", label).lower()))


def _set_label(note: Note, back: str) -> None:
    """Uniform note paragraphs, the first one led by the label."""
    for b in note.blocks:
        if b.kind in ("item", "quote", "caption"):
            b.kind = "para"
        b.marker, b.quote, b.level, b.indent_em = "", 0, 0, 0.0
        b.align = b.align if b.kind == "image" else ""
        b.no_indent = b is note.blocks[0]
        b.keep_with_next = False
    first = note.blocks[0]
    script = "super" if note.label[0].isalnum() else ""
    if first.kind != "image":
        first.spans[:0] = [Span(note.label, script=script, href=back), Span("\u2009")]


def _sweep(book: Book, moved: Dict[int, Note]) -> None:
    """Remove moved blocks, and headings and rules that only served them."""
    chapters = []
    for ch in book.chapters:
        rest: List[Optional[Block]] = [None if id(b) in moved else b for b in ch.blocks]
        if None not in rest:
            chapters.append(ch)
            continue
        gone = set().union(*(_anchors(b) for b in ch.blocks if id(b) in moved))
        keep = []
        for i, b in enumerate(rest):
            if b is None or _served_notes(rest, i):
                continue
            keep.append(b)
        dead = [b for b in rest if b is not None and not any(b is k for k in keep)]
        if not any(b.kind not in ("rule", "gap") for b in keep):
            dead, keep = [b for b in rest if b is not None], []
        for b in dead:
            book.dropped |= _anchors(b)
        ch.blocks = keep
        if keep:
            chapters.append(ch)
        else:
            # a chapter of endnotes: its entry in the contents goes, too
            paths = {a.split("#")[0] for a in gone} | {ch.src}
            paths -= {c.src for c in book.chapters if c is not ch and c.blocks}
            book.toc = [e for e in book.toc if e.target.split("#")[0] not in paths]
            book.dropped |= paths
    book.toc = [e for e in book.toc if e.target not in book.dropped]
    book.chapters = chapters


def _served_notes(rest: List[Optional[Block]], i: int) -> bool:
    """Is rest[i] a title or rule that has lost everything it introduced?"""
    b = rest[i]
    if b.kind == "heading" or _NOTES_TITLE.match(b.text()):
        level = b.level if b.kind == "heading" else 9
        lost = False
        for n in rest[i + 1:]:
            if n is None:
                lost = True
            elif n.kind == "heading" and n.level <= level:
                break
            elif n.kind not in ("rule", "gap", "heading"):
                return False
        return lost
    if b.kind in ("rule", "gap") and i + 1 < len(rest) and rest[i + 1] is None:
        after = next((n for n in rest[i + 1:] if n is not None), None)
        return after is None or after.kind in ("rule", "gap", "heading")
    return False


def place_notes(book: Book, at_foot: bool = True) -> int:
    """Attach the notes, then decide about documents outside the reading order
    (linear="no"): whatever the text still links to is printed at the end."""
    count = attach_notes(book) if at_foot else 0
    linked = {s.href for ch in book.chapters if ch.linear for b in ch.blocks for s in _spans(b)
              if s.href}
    linked |= {h.split("#")[0] for h in linked}
    book.chapters = [ch for ch in book.chapters if ch.linear
                     or any(a in linked for b in ch.blocks for a in _anchors(b))]
    return count
