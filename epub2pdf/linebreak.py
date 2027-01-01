"""Total-fit line breaking (Knuth & Plass, 1981).

Greedy first-fit decides each line in isolation and pays for it with rivers
and gappy lines further down. Here every feasible set of breaks for the whole
paragraph competes and the one with the least total ugliness wins, which is
what TeX and InDesign's paragraph composer do.

A paragraph is a list of unbreakable pieces; `joints[i]` says what sits
between piece i and piece i+1.
"""

from __future__ import annotations

from typing import List, Sequence, Tuple

NONE = 0        # no break allowed (style change inside a word)
GLUE = 1        # inter-word space
ZERO = 2        # break allowed, nothing inserted (after a dash, slash, CJK)
HYPHEN = 3      # break allowed, prints a hyphen
EMERGENCY = 4   # break inside an over-long word: last resort

# How far one inter-word space may stretch / shrink, as a fraction of itself.
STRETCH = 0.5
SHRINK = 0.25

PENALTY = {GLUE: 0.0, NONE: 0.0, ZERO: 30.0, HYPHEN: 80.0, EMERGENCY: 1000.0}
DOUBLE_HYPHEN = 10000.0     # two hyphenated lines in a row
CLASH = 2500.0              # tight line next to a loose one
RUNT = 6000.0               # last line no longer than a paragraph indent
TOLERANCE = 1.3             # max stretch ratio accepted without hyphenation
OVERFULL = 1e9

Break = Tuple[int, int]     # pieces [start, end) form one line


def break_paragraph(widths: Sequence[float], joints: Sequence[int], space: float,
                    hyphen: float, first: float, rest: float,
                    mode: str = "justify") -> List[Break]:
    """Choose line breaks. *first*/*rest* are the measures of the first and the
    remaining lines; mode is "justify", "ragged" or "balance" (headings)."""
    if not widths:
        return []
    if mode != "justify":
        lines, _ = _fit(widths, joints, space, hyphen, first, rest, mode, False)
        return lines
    # Like TeX: try without hyphenation first, hyphenate only if that is ugly.
    lines, worst = _fit(widths, joints, space, hyphen, first, rest, mode, False)
    if worst > TOLERANCE and HYPHEN in joints:
        lines, _ = _fit(widths, joints, space, hyphen, first, rest, mode, True)
    return lines


def _fit(widths, joints, space, hyphen, first, rest, mode, hyphenate):
    n = len(widths)
    cost = [float("inf")] * (n + 1)     # best total demerits with a line starting at i
    prev = [0] * (n + 1)
    ratio = [0.0] * (n + 1)             # stretch ratio of the line ending at i
    flagged = [False] * (n + 1)
    cost[0] = 0.0
    # prefix sums: width and number of spaces before piece i
    acc = [0.0] * (n + 1)
    gaps = [0] * (n + 1)
    for i in range(n):
        acc[i + 1] = acc[i] + widths[i]
        gaps[i + 1] = gaps[i] + (1 if joints[i] == GLUE and i < n - 1 else 0)
    stretch, shrink = space * STRETCH, space * SHRINK
    justify = mode == "justify"
    active = [0]
    for j in range(1, n + 1):           # candidate line end: after piece j-1
        last = j == n
        joint = GLUE if last else joints[j - 1]
        if joint == NONE or (joint == HYPHEN and not hyphenate):
            continue
        extra = hyphen if joint == HYPHEN and not last else 0.0
        penalty = 0.0 if last else PENALTY[joint]
        best, best_i, best_r = float("inf"), -1, 0.0
        keep = []
        for i in active:
            measure = first if i == 0 else rest
            n_gaps = gaps[j - 1] - gaps[i]
            bare = acc[j] - acc[i] + n_gaps * space
            slack = measure - bare - extra
            if slack < -1e-6 and (not justify or -slack > n_gaps * shrink + 1e-6):
                # Too long even fully shrunk. Without the hyphen it may still
                # fit, in which case the start stays alive for longer lines.
                if -slack - extra <= (n_gaps * shrink if justify else 0.0) + 1e-6:
                    keep.append(i)
                continue
            keep.append(i)
            if slack < 0:
                r = slack / (n_gaps * shrink) if n_gaps else 0.0
            elif last and mode != "balance":
                r = 0.0
            elif justify:
                r = slack / (n_gaps * stretch) if n_gaps else slack / (0.1 * space)
            else:
                r = slack / measure
            if justify:
                d = (10.0 + 100.0 * abs(r) ** 3) ** 2 + penalty * penalty
                if abs(r - ratio[i]) > 1.0 and i > 0:
                    d += CLASH
                if flagged[i] and (joint == HYPHEN or last) and i > 0:
                    d += DOUBLE_HYPHEN
                if last and i > 0 and bare < 0.09 * rest:
                    d += RUNT
            else:
                d = 1e4 * r * r + penalty + 1.0
            total = cost[i] + d
            if total < best:
                best, best_i, best_r = total, i, r
        if best_i < 0 and not keep:
            # Nothing fits: accept one overfull line rather than lose text.
            best_i = active[-1]
            best, best_r = cost[best_i] + OVERFULL, 0.0
        active = keep
        if best_i >= 0:
            cost[j], prev[j], ratio[j] = best, best_i, best_r
            flagged[j] = joint == HYPHEN and not last
            active.append(j)
    out: List[Break] = []
    worst = 0.0
    j = n
    while j > 0:
        out.append((prev[j], j))
        worst = max(worst, ratio[j])
        j = prev[j]
    out.reverse()
    return out, worst
