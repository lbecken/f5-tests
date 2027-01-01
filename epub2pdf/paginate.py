"""Page breaking: the "bag of algorithms" and the badness scorer.

Every strategy turns one chapter's Atom stream into a list of fixed Pages.
A single badness function (score_layout) evaluates any candidate, so the
strategies compete on equal terms and `auto` mode simply keeps the winner.

Strategies
----------
greedy          first-fit: place atoms until the page overflows. Fast baseline.
fixup           greedy with retraction: when closing a page, push widows,
                orphans and stranded headings onto the next page (what most
                word processors do).
optimal         dynamic programming over all feasible break points, minimizing
                total badness (the page-level analogue of Knuth-Plass line
                breaking / Plass' pagination thesis).
optimal-shrink  same DP, but image atoms carry shrink capacity, so the
                optimizer may trade up to 40% of an image's size against a
                better break ("glue-like" images).
float           greedy, but an image that does not fit the remaining space is
                floated to the top of the next page while following text is
                pulled back to fill the gap (magazine-style floats).
float-optimal   the float strategy decides the order, then the DP re-breaks
                that order (with shrinkable images), so floating no longer
                costs widows, orphans or split listings.

Footnotes are insertions, as in TeX: a page holds its lines *and* the notes
they call. A note may continue on the next page if it does not fit, so the
state of the DP is (break position, note lines set so far).
"""

from __future__ import annotations

from bisect import insort
from itertools import accumulate
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .model import A_IMAGE, A_LINE, A_SPACE, Atom, CandidateLayout, Page

INF = float("inf")

# Badness weights. The scale is arbitrary; only ratios matter.
W_UNDERFULL = 400.0     # x emptiness^2, non-final pages
W_WIDOW = 80.0          # last line of a paragraph alone at a page top
W_ORPHAN = 60.0         # first line of a paragraph alone at a page bottom
W_KEEP = 200.0          # break right after keep_with_next (stranded heading)
W_SHRINK = 60.0         # x fraction of available image shrink actually used
W_FLOAT = 25.0          # per image moved out of reading order
W_HYPHEN = 12.0         # page ends in the middle of a word
W_RUNT = 30.0           # chapter's last page holds next to nothing
RUNT_FILL = 0.12        # ... i.e. less than this fraction of the page
W_NOTE_SPLIT = 45.0     # a footnote continues on the next page ...
W_NOTE_LINE = 1.5       # ... per line that had to wait
W_NOTE_PAGE = 150.0     # a page with nothing but the rest of a footnote
W_FORCED = 50.0         # a single element taller than the page

NOTE_GAP = 4.0          # mm between the text and the footnotes (holds the rule)

TEXT_KINDS = ("para", "quote", "item")

STRATEGIES = ("greedy", "fixup", "optimal", "optimal-shrink", "float",
              "float-optimal")


# ------------------------------------------------------------------ shared --

def _trim(atoms: Sequence[Atom]) -> List[Atom]:
    """Strip page-edge glue."""
    i, j = 0, len(atoms)
    while i < j and atoms[i].kind == A_SPACE:
        i += 1
    while j > i and atoms[j - 1].kind == A_SPACE:
        j -= 1
    return list(atoms[i:j])


def _fit_notes(stream: Sequence[Atom], tops: Sequence[float], start: int, end: int,
               room: float) -> int:
    """How far stream[start:end] gets in *room* mm, splitting notes only where
    at least two lines stay together on either side. tops[i] is the height of
    stream[:i]."""
    stop = start
    while stop < end and tops[stop + 1] - tops[start] <= room + 1e-6:
        stop += 1
    if stop < end:
        while stop > start:
            a = stream[stop - 1]
            if a.note_left == 0 or (a.note_left >= 2 and not a.keep_with_next
                                    and (a.note_pos >= 1 or stop - 1 == start)):
                break
            stop -= 1
    return stop


def _tops(stream: Sequence[Atom]) -> List[float]:
    return [0.0] + list(accumulate(a.height for a in stream))


def _materialize(seg: Sequence[Atom], height_limit: float,
                 carry: Sequence[Atom] = ()) -> Page:
    """Build a Page from trimmed atoms: repeat the table header if the page
    starts inside a table, add the footnotes (*carry* is what the previous page
    left over) and distribute shrink if overfull."""
    page = Page()
    if seg and seg[0].repeat:
        seg = seg[0].repeat + list(seg)
    natural = sum(a.height for a in seg)
    notes = list(carry) + [n for a in seg for n in a.notes]
    if notes:
        room = height_limit - natural + sum(a.shrink for a in seg) - (NOTE_GAP if seg else 0.0)
        stop = _fit_notes(notes, _tops(notes), 0, len(notes), room)
        if not seg:
            stop = max(stop, 1)               # a page of notes must make progress
        page.notes, page.deferred = notes[:stop], notes[stop:]
        if page.notes:
            page.used = sum(a.height for a in page.notes) + (NOTE_GAP if seg else 0.0)
    over = natural + page.used - height_limit
    caps = [a.shrink for a in seg]
    total_cap = sum(caps)
    for a, cap in zip(seg, caps):
        h = a.height
        if over > 1e-9 and total_cap > 1e-9:
            h -= min(over, total_cap) * (cap / total_cap)
        page.add(a, h)
    return page


def _is_widow(atom: Atom) -> bool:
    return (atom.kind == A_LINE and atom.line_count > 1
            and atom.line_idx == atom.line_count - 1
            and atom.laid is not None and atom.laid.block.kind in TEXT_KINDS)


def _is_orphan(atom: Atom) -> bool:
    return (atom.kind == A_LINE and atom.line_count > 1 and atom.line_idx == 0
            and atom.laid is not None and atom.laid.block.kind in TEXT_KINDS)


def note_area(page: Page) -> float:
    """Height of the page's footnotes, including the gap above them."""
    if not page.notes:
        return 0.0
    return sum(a.height for a in page.notes) + (NOTE_GAP if page.atoms else 0.0)


def _overhead(carry: Sequence[Atom], cur: Sequence[Atom]) -> float:
    """Space a page holding *cur* must set aside besides the atoms themselves:
    a repeated table header and the least its footnotes can get by with."""
    first = next((a for a in cur if a.kind != A_SPACE), None)
    extra = sum(a.height for a in first.repeat) if first is not None else 0.0
    need = min(2, len(carry))
    if not need and not any(a.notes for a in cur):
        return extra
    stream = list(carry)
    for a in cur:
        if a.notes:
            need = len(stream) + a.notes_need
            stream += a.notes
    return extra + NOTE_GAP + sum(a.height for a in stream[:need])


def _note_pages(pages: List[Page], height: float,
                nxt: Optional[Atom] = None) -> List[Page]:
    """Give unfinished footnotes pages of their own until *nxt*, with the
    notes it calls, finds room again (at the end: until they are finished)."""
    while pages and pages[-1].deferred and (
            nxt is None
            or nxt.height + _overhead(pages[-1].deferred, [nxt]) > height + 1e-9):
        pages.append(_materialize([], height, pages[-1].deferred))
    return pages


def score_layout(pages: List[Page], height: float,
                 floats: int = 0) -> Tuple[float, List[str]]:
    """Badness of a full candidate layout + human-readable issue list."""
    cost = 0.0
    issues: List[str] = []
    final = max((i for i, p in enumerate(pages) if p.atoms), default=0)
    for pi, page in enumerate(pages):
        last = pi == final
        if page.deferred:
            cost += _split_cost(len(page.deferred))
            issues.append(f"p{pi + 1}: footnote continues on the next page")
        seg = _trim(page.atoms)
        if not seg:
            cost += W_NOTE_PAGE if page.notes else 0.0
            continue
        body = sum(a.height for a in seg)
        natural = body + note_area(page)
        # underfull
        emptiness = max(0.0, (height - min(natural, height)) / height)
        if not last and emptiness > 0.02:
            cost += W_UNDERFULL * emptiness ** 2
            if emptiness > 0.25:
                issues.append(f"p{pi + 1}: {emptiness:.0%} empty")
        # widow at top
        if _is_widow(seg[0]):
            cost += W_WIDOW
            issues.append(f"p{pi + 1}: widow line at top")
        # orphan / stranded heading at bottom
        tail = seg[-1]
        if not last:
            if tail.keep_with_next:
                cost += W_KEEP
                issues.append(f"p{pi + 1}: break separates a heading, caption or listing from "
                              "what follows")
            elif _is_orphan(tail):
                cost += W_ORPHAN
                issues.append(f"p{pi + 1}: orphan line at bottom")
            if tail.hyphenated:
                cost += W_HYPHEN
        elif pi > 0 and natural < RUNT_FILL * height:
            cost += W_RUNT
            issues.append(f"p{pi + 1}: nearly empty last page")
        # shrink actually applied
        shrunk = body - sum(page.heights)
        cap = sum(a.shrink for a in seg)
        if shrunk > 0.05 and cap > 0:
            cost += W_SHRINK * (shrunk / cap)
            issues.append(f"p{pi + 1}: images shrunk {shrunk:.0f}mm")
    if floats:
        cost += W_FLOAT * floats
        issues.append(f"{floats} image(s) floated out of reading order")
    return cost, issues


# ------------------------------------------------------------------ greedy --

def paginate_greedy(atoms: List[Atom], height: float, use_shrink: bool = False,
                    retract: bool = False) -> List[Page]:
    pages: List[Page] = []
    cur: List[Atom] = []
    cur_h = 0.0
    cur_shrink = 0.0
    queue = list(atoms)
    plain = not any(a.notes or a.repeat for a in atoms)
    i = 0

    def close() -> None:
        nonlocal cur, cur_h, cur_shrink
        seg = _trim(cur)
        if seg:
            pages.append(_materialize(seg, height, pages[-1].deferred if pages else ()))
        cur, cur_h, cur_shrink = [], 0.0, 0.0

    while i < len(queue):
        a = queue[i]
        if not cur and a.kind == A_SPACE:
            i += 1
            continue
        if not cur and a.notes:
            _note_pages(pages, height, a)
        limit = height + (cur_shrink + a.shrink if use_shrink else 0.0)
        if cur and a.kind != A_SPACE and not plain:
            limit -= _overhead(pages[-1].deferred if pages else (), cur + [a])
        if cur and cur_h + a.height > limit + 1e-9:
            if retract:
                kept = _retract(cur, queue, i)
                if kept is not None:
                    queue[i:i] = kept
            close()
            continue
        cur.append(a)
        cur_h += a.height
        cur_shrink += a.shrink
        i += 1
    close()
    return _note_pages(pages, height)


def _retract(cur: List[Atom], queue: List[Atom], nxt: int) -> Optional[List[Atom]]:
    """Pop atoms off the end of the current page to avoid stranded headings,
    orphans and widows. Returns atoms to prepend to the remaining stream."""
    moved: List[Atom] = []

    def pop_tail_spaces() -> None:
        while cur and cur[-1].kind == A_SPACE:
            moved.insert(0, cur.pop())

    changed = True
    while changed and len([a for a in cur if a.kind != A_SPACE]) > 2:
        changed = False
        pop_tail_spaces()
        if not cur:
            break
        tail = cur[-1]
        if tail.keep_with_next or _is_orphan(tail):
            moved.insert(0, cur.pop())
            changed = True
            continue
        # widow: the paragraph continues on the next page with exactly 1 line
        j = nxt
        while j < len(queue) and queue[j].kind == A_SPACE:
            j += 1
        if (j < len(queue) and moved == [] and tail.kind == A_LINE
                and queue[j].kind == A_LINE and queue[j].para_id == tail.para_id
                and _is_widow(queue[j]) and tail.line_count > 2):
            moved.insert(0, cur.pop())
            changed = True
    return moved or None


# ------------------------------------------------------------------- float --

FLOAT_GAP = 3.0         # mm between text and an image floated below it


def paginate_float(atoms: List[Atom], height: float,
                   order: Optional[List[Atom]] = None) -> Tuple[List[Page], int]:
    """Greedy, but images that do not fit float to the next page top, together
    with their caption. *order*, if given, receives the atoms in their new
    reading order, page-edge glue included."""
    pages: List[Page] = []
    cur: List[Atom] = []
    cur_h = 0.0
    deferred: List[Atom] = []   # floated images (+ trailing caption lines)
    lead: Optional[Atom] = None # the glue that preceded the floated image
    floats = 0
    queue = list(atoms)
    plain = not any(a.notes or a.repeat for a in atoms)
    i = 0

    def close() -> None:
        nonlocal cur, cur_h
        seg = _trim(cur)
        if seg:
            pages.append(_materialize(seg, height, pages[-1].deferred if pages else ()))
        if order is not None:
            order.extend(cur)
            if deferred and order and order[-1].kind != A_SPACE:
                order.append(lead or Atom(A_SPACE, FLOAT_GAP))
        # floated content leads the next page
        cur = list(deferred)
        cur_h = sum(d.height for d in cur)
        del deferred[:]

    while i < len(queue):
        a = queue[i]
        if not cur and a.kind == A_SPACE:
            i += 1
            continue
        if not cur and a.notes:
            _note_pages(pages, height, a)
        limit = height
        if cur and a.kind != A_SPACE and not plain:
            limit -= _overhead(pages[-1].deferred if pages else (), cur + [a])
        if cur and cur_h + a.height > limit + 1e-9:
            if (a.kind == A_IMAGE and a.floatable and not deferred
                    and a.height <= height - 1e-9):
                # float: image (+ caption) jumps to next page, text flows on
                # Its glue leaves with it, or a hole would mark the spot.
                lead = None
                if cur[-1].kind == A_SPACE:
                    lead = cur.pop()
                    cur_h -= lead.height
                deferred.append(a)
                floats += 1
                i += 1
                # the caption (behind its glue) and the gap after it go along
                j = i
                while j < len(queue) and a.keep_with_next:
                    q = queue[j]
                    if q.kind != A_SPACE and not (
                            q.kind == A_LINE and q.laid is not None
                            and q.laid.block.kind == "caption"):
                        break
                    j += 1
                if j == i and i < len(queue) and queue[i].kind == A_SPACE:
                    j = i + 1
                deferred += queue[i:j]
                i = j
                continue
            close()
            continue
        cur.append(a)
        cur_h += a.height
        i += 1
    close()
    if cur:      # deferred images re-queued by the final close()
        if order is not None:
            order.extend(cur)
        seg = _trim(cur)
        if seg:
            pages.append(_materialize(seg, height, pages[-1].deferred if pages else ()))
    return _note_pages(pages, height), floats


# ----------------------------------------------------------------- optimal --

def paginate_optimal(atoms: List[Atom], height: float) -> List[Page]:
    """Total-fit page breaking: DP minimizing the same badness score_layout
    charges, so the result is globally optimal for this atom stream.

    A state is (i, c): the page break falls before atom i, and c lines of the
    footnote stream have been set. Without footnotes c is always 0. Notes are
    filled in as far as they fit (_fit_notes), which makes the next c a
    function of the page's start and end."""
    n = len(atoms)
    if n == 0:
        return []
    stream = [x for a in atoms for x in a.notes]
    tops = _tops(stream)
    due = [0] + list(accumulate(len(a.notes) for a in atoms))   # lines called before atom i

    # best[i][c] = (cost, previous i, previous c)
    best: List[Dict[int, Tuple[float, int, int]]] = [{} for _ in range(n + 1)]
    best[0][0] = (0.0, -1, 0)

    def relax(j: int, c: int, cost: float, i: int, was: int) -> None:
        if c not in best[j] or cost < best[j][c][0]:
            best[j][c] = (cost, i, was)

    for i in range(n + 1):
        # first non-space atom of the page
        s = i
        while s < n and atoms[s].kind == A_SPACE:
            s += 1
        states = sorted(best[i])
        while states:
            c = states.pop(0)
            base = best[i][c][0]
            if c < due[i]:                   # a page for the unfinished note alone
                stop = max(_fit_notes(stream, tops, c, due[i], height), c + 1)
                if stop not in best[i]:
                    insort(states, stop)
                relax(i, stop, base + W_NOTE_PAGE + _split_cost(due[i] - stop), i, c)
            if s < n:
                _extend(atoms, stream, tops, due, height, i, s, c, base, relax)
            elif i < n:
                relax(n, c, base, i, c)

    # walk breaks back
    cuts = []
    j, c = n, len(stream)
    while j > 0:
        _, i, was = best[j][c]
        cuts.append((i, j))
        j, c = i, was
    pages: List[Page] = []
    for a, b in reversed(cuts):
        seg = _trim(atoms[a:b])
        if seg or a == b:
            pages.append(_materialize(seg, height, pages[-1].deferred if pages else ()))
    return pages


def _split_cost(waiting: int) -> float:
    """Price of leaving *waiting* footnote lines for the next page."""
    return W_NOTE_SPLIT + W_NOTE_LINE * waiting if waiting else 0.0


def _extend(atoms: List[Atom], stream: List[Atom], tops: List[float], due: List[int],
            height: float, i: int, s: int, c: int, base: float,
            relax: Callable[[int, int, float, int, int], None]) -> None:
    """Try every page that starts at state (i, c); s is its first real atom."""
    n = len(atoms)
    if _is_widow(atoms[s]):
        base += W_WIDOW
    run_h = sum(a.height for a in atoms[s].repeat)
    run_shrink = 0.0
    need = c + min(2, due[i] - c)            # go on with an unfinished note
    for k in range(s, n):
        a = atoms[k]
        run_h += a.height
        run_shrink += a.shrink
        if a.kind == A_SPACE:
            continue
        if a.notes:
            need = due[k] + a.notes_need
        end, notes_h = due[k + 1], 0.0
        stop = c
        if end > c:
            stop = _fit_notes(stream, tops, c, end, height - (run_h - run_shrink) - NOTE_GAP)
            if stop > c:
                notes_h = NOTE_GAP + tops[stop] - tops[c]
        used = run_h + notes_h
        cost = base
        if used - run_shrink > height + 1e-9 or stop < need:
            if k > s:
                break
            cost += W_FORCED                 # nothing smaller exists: force it through
        over = max(0.0, used - height)
        if over > 1e-9 and run_shrink > 0:
            cost += W_SHRINK * min(1.0, over / run_shrink)
        cost += _split_cost(end - stop)
        if k < n - 1:
            emptiness = max(0.0, (height - min(used, height)) / height)
            if emptiness > 0.02:
                cost += W_UNDERFULL * emptiness ** 2
            if a.keep_with_next:
                cost += W_KEEP
            elif _is_orphan(a):
                cost += W_ORPHAN
            if a.hyphenated:
                cost += W_HYPHEN
        elif i > 0 and used < RUNT_FILL * height:
            cost += W_RUNT
        relax(k + 1, stop, cost, i, c)


# ----------------------------------------------------------- flush bottoms --

MAX_STRETCH = 1.0       # a gap may at most double


def flush_bottoms(pages: List[Page], height: float) -> None:
    """Let the white space between blocks absorb small leftovers so the last
    lines of facing pages align. Pages that would need visibly large gaps stay
    short, as they would in a printed book. (Footnotes always stand at the
    bottom, so on their pages this only evens out the gap above them.)"""
    for page in pages[:-1]:
        slack = height - sum(page.heights) - note_area(page)
        gaps = [i for i, a in enumerate(page.atoms) if a.kind == A_SPACE]
        room = sum(page.heights[i] for i in gaps)
        if gaps and 0.01 < slack <= MAX_STRETCH * room:
            for i in gaps:
                page.heights[i] *= 1.0 + slack / room
            page.used = height


# --------------------------------------------------------------- selection --

def run_strategy(name: str, atoms_plain: List[Atom], atoms_shrink: List[Atom],
                 height: float) -> CandidateLayout:
    floats = 0
    if name == "greedy":
        pages = paginate_greedy(atoms_plain, height)
    elif name == "fixup":
        pages = paginate_greedy(atoms_plain, height, retract=True)
    elif name == "optimal":
        pages = paginate_optimal(atoms_plain, height)
    elif name == "optimal-shrink":
        pages = paginate_optimal(atoms_shrink, height)
    elif name == "float":
        pages, floats = paginate_float(atoms_plain, height)
    elif name == "float-optimal":
        order: List[Atom] = []
        _, floats = paginate_float(atoms_shrink, height, order)
        pages = paginate_optimal(_trim(order), height)
    else:
        raise ValueError(f"unknown strategy {name!r}")
    score, issues = score_layout(pages, height, floats)
    return CandidateLayout(strategy=name, pages=pages, score=score, issues=issues)


def paginate_chapter(
    atoms_plain: List[Atom],
    atoms_shrink: List[Atom],
    height: float,
    strategy: str = "auto",
    judge: Optional[Callable[[List[CandidateLayout]], Optional[str]]] = None,
) -> Tuple[CandidateLayout, List[CandidateLayout]]:
    """Paginate one chapter. In auto mode every strategy in the bag runs and
    the lowest-badness candidate wins; a judge callback may overrule near-ties.

    Returns (winner, all_candidates).
    """
    if strategy != "auto":
        c = run_strategy(strategy, atoms_plain, atoms_shrink, height)
        return c, [c]

    # cheap first: if greedy is already flawless there is nothing to optimize
    candidates = [run_strategy("greedy", atoms_plain, atoms_shrink, height)]
    if candidates[0].score > 1e-9:
        has_images = any(a.kind == A_IMAGE for a in atoms_plain)
        bag = ["fixup", "optimal"]
        if has_images:
            bag += ["optimal-shrink", "float", "float-optimal"]
        for name in bag:
            candidates.append(run_strategy(name, atoms_plain, atoms_shrink, height))

    ranked = sorted(candidates, key=lambda c: c.score)
    winner = ranked[0]

    # near-tie: let the (optional) local model pick
    if judge is not None and len(ranked) > 1:
        contenders = [c for c in ranked
                      if c.score <= ranked[0].score * 1.35 + 20.0][:3]
        if len(contenders) > 1 and _layouts_differ(contenders):
            pick = judge(contenders)
            if pick:
                for c in contenders:
                    if c.strategy == pick:
                        winner = c
                        break
    return winner, candidates


def _layouts_differ(cands: List[CandidateLayout]) -> bool:
    sig = {(len(c.pages), tuple(len(p.atoms) for p in c.pages)) for c in cands}
    return len(sig) > 1
