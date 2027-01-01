"""A deliberately small CSS cascade.

The converter re-typesets books, so publisher fonts, colours and margins are
ignored. But most EPUBs express *meaning* through classes (``.calibre5 {
font-style: italic }``), and dropping those loses emphasis, centred verse,
small caps and hidden text. This module resolves exactly the properties that
carry such meaning and nothing else.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional, Tuple

import soupsieve
import tinycss2
from bs4 import BeautifulSoup, Tag

PROPS = {
    "font-style", "font-weight", "font-variant", "font-variant-caps",
    "font-family", "text-align", "text-transform", "text-indent", "display",
    "visibility", "position", "vertical-align", "margin-left", "padding-left",
    "width", "height", "list-style-type", "white-space", "float",
}

_SIMPLE = re.compile(r"^([a-zA-Z][\w-]*|\*)?((?:\.[\w-]+)*)$")
_LAST_COMPOUND = re.compile(r"[\s>+~]+(?![^\[(]*[\])])")
_LENGTH = re.compile(r"^(-?\d*\.?\d+)(em|rem|ex|px|pt|%)?$")
_EM_PER_UNIT = {"em": 1.0, "rem": 1.0, "ex": 0.45, "px": 1 / 16.0,
                "pt": 1 / 12.0, None: 1 / 16.0}

Props = Dict[str, str]


def length(value: Optional[str]) -> Tuple[Optional[float], Optional[float]]:
    """CSS length -> (em, percent); at most one of them is set."""
    m = _LENGTH.match((value or "").strip().lower())
    if not m:
        return None, None
    n, unit = float(m.group(1)), m.group(2)
    if unit == "%":
        return None, n
    return n * _EM_PER_UNIT[unit], None


def _declarations(content) -> Tuple[Props, Props]:
    normal: Props = {}
    important: Props = {}
    for d in tinycss2.parse_declaration_list(content, skip_comments=True,
                                             skip_whitespace=True):
        if d.type != "declaration":
            continue
        out = important if d.important else normal
        value = tinycss2.serialize(d.value).strip().lower()
        if d.lower_name in PROPS:
            out[d.lower_name] = value
        elif d.lower_name in ("margin", "padding"):
            parts = value.split()
            if parts:
                out[d.lower_name + "-left"] = parts[{1: 0, 2: 1, 3: 1}.get(len(parts), -1)]
        elif d.lower_name == "list-style":
            if "none" in value.split():
                out["list-style-type"] = "none"
        elif d.lower_name == "font":
            if "italic" in value.split():
                out["font-style"] = "italic"
            if "bold" in value.split():
                out["font-weight"] = "bold"
    return normal, important


def computed(tag: Tag, sheet: Dict[int, Tuple[Props, Props]]) -> Props:
    """Merge StyleSheet.resolve() output with the tag's own style attribute."""
    normal, important = sheet.get(id(tag), ({}, {}))
    out = dict(normal)
    style = tag.get("style")
    own, own_important = _declarations(style) if style else ({}, {})
    for layer in (own, important, own_important):
        out.update(layer)
    return out


class _Rule:
    __slots__ = ("selector", "tag", "classes", "last_tag", "last_class",
                 "last_id", "matcher", "rank", "normal", "important")

    def __init__(self, selector: str, order: int, normal: Props, important: Props):
        self.selector = selector
        self.normal, self.important = normal, important
        self.matcher = None
        m = _SIMPLE.match(selector)
        if m:
            last = selector
        else:
            self.matcher = soupsieve.compile(selector)     # may raise
            last = _LAST_COMPOUND.split(selector)[-1]
        tag = re.match(r"[a-zA-Z][\w-]*", last)
        cls = re.search(r"\.([\w-]+)", last)
        ident = re.search(r"#([\w-]+)", last)
        self.last_tag = tag.group(0).lower() if tag else ""
        self.last_class = cls.group(1) if cls else ""
        self.last_id = ident.group(1) if ident else ""
        self.classes = tuple(c for c in (m.group(2).split(".") if m else ()) if c)
        bare = re.sub(r"\[[^\]]*\]", ".a", selector)
        self.rank = (len(re.findall(r"#[\w-]+", bare)),
                     len(re.findall(r"[.:][\w-]+", bare)),
                     len(re.findall(r"(?:^|[\s>+~])[a-zA-Z]", bare)), order)

    def matches(self, tag: Tag, classes: set) -> bool:
        if self.matcher is not None:
            return self.matcher.match(tag)
        if self.last_tag and tag.name != self.last_tag:
            return False
        return all(c in classes for c in self.classes)


class StyleSheet:
    """Rules of one document's linked + embedded stylesheets."""

    def __init__(self, sources: Iterable[str] = ()):
        self.rules: List[_Rule] = []
        for src in sources:
            self._add(tinycss2.parse_stylesheet(src, skip_comments=True,
                                                skip_whitespace=True))

    def _add(self, nodes) -> None:
        for node in nodes:
            if node.type == "at-rule" and node.lower_at_keyword == "media" and node.content:
                query = tinycss2.serialize(node.prelude).lower()
                if "amzn" not in query and "not" not in query:
                    self._add(tinycss2.parse_rule_list(
                        node.content, skip_comments=True, skip_whitespace=True))
            if node.type != "qualified-rule":
                continue
            normal, important = _declarations(node.content)
            if not normal and not important:
                continue
            for sel in tinycss2.serialize(node.prelude).split(","):
                sel = sel.strip()
                try:
                    if sel:
                        self.rules.append(_Rule(sel, len(self.rules), normal, important))
                except Exception:
                    continue      # selector we cannot evaluate (::before, ns|attr)

    def resolve(self, soup: BeautifulSoup) -> Dict[int, Tuple[Props, Props]]:
        """id(tag) -> winning (normal, !important) stylesheet declarations."""
        by_tag: Dict[str, List[_Rule]] = {}
        by_class: Dict[str, List[_Rule]] = {}
        by_id: Dict[str, List[_Rule]] = {}
        anywhere: List[_Rule] = []
        for r in self.rules:
            if r.last_id:
                by_id.setdefault(r.last_id, []).append(r)
            elif r.last_class:
                by_class.setdefault(r.last_class, []).append(r)
            elif r.last_tag:
                by_tag.setdefault(r.last_tag, []).append(r)
            else:
                anywhere.append(r)
        out: Dict[int, Tuple[Props, Props]] = {}
        if not self.rules:
            return out
        for tag in soup.find_all(True):
            cls = tag.get("class") or []
            classes = set(cls.split() if isinstance(cls, str) else cls)
            cands = list(anywhere)
            cands += by_tag.get(tag.name, ())
            for c in classes:
                cands += by_class.get(c, ())
            cands += by_id.get(tag.get("id") or "", ())
            hits = [r for r in cands if r.matches(tag, classes)]
            if hits:
                hits.sort(key=lambda r: r.rank)
                normal: Props = {}
                important: Props = {}
                for r in hits:
                    normal.update(r.normal)
                    important.update(r.important)
                out[id(tag)] = normal, important
        return out
