"""Font discovery: find a serif family (regular/bold/italic/bold-italic) on
the host system so the PDF embeds real Unicode fonts.

Well-known book faces are matched by file name. A family missing one of its
four styles is only used when no complete one exists: otherwise italics would
silently print upright. Any other installed family can be requested by name,
and characters the chosen face lacks are taken from fallback fonts.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Dict, FrozenSet, List, Optional, Tuple

STYLES = ("", "B", "I", "BI")


def _static(name: str, stem: str) -> dict:
    """Family whose files follow the Stem-Regular/-Bold/... convention."""
    return {"name": name, "files": {
        "": [f"{stem}-Regular{e}" for e in (".ttf", ".otf")],
        "B": [f"{stem}-Bold{e}" for e in (".ttf", ".otf")],
        "I": [f"{stem}-{i}{e}" for i in ("Italic", "RegularItalic", "It") for e in (".ttf", ".otf")],
        "BI": [f"{stem}-{i}{e}" for i in ("BoldItalic", "BoldIt") for e in (".ttf", ".otf")],
    }}


# candidate families: name -> {style: [filename candidates]}
FAMILIES: List[dict] = [
    {
        "name": "Georgia",
        "files": {
            "": ["Georgia.ttf", "georgia.ttf"],
            "B": ["Georgia Bold.ttf", "Georgia-Bold.ttf", "georgiab.ttf"],
            "I": ["Georgia Italic.ttf", "Georgia-Italic.ttf", "georgiai.ttf"],
            "BI": ["Georgia Bold Italic.ttf", "Georgia-BoldItalic.ttf", "georgiaz.ttf"],
        },
    },
    {
        "name": "Times New Roman",
        "files": {
            "": ["Times New Roman.ttf", "times.ttf"],
            "B": ["Times New Roman Bold.ttf", "timesbd.ttf"],
            "I": ["Times New Roman Italic.ttf", "timesi.ttf"],
            "BI": ["Times New Roman Bold Italic.ttf", "timesbi.ttf"],
        },
    },
    _static("EB Garamond", "EBGaramond"),
    _static("Libertinus Serif", "LibertinusSerif"),
    _static("Source Serif 4", "SourceSerif4"),
    _static("Crimson Text", "CrimsonText"),
    _static("Gelasio", "Gelasio"),
    _static("Liberation Serif", "LiberationSerif"),
    _static("Noto Serif", "NotoSerif"),
    {
        "name": "DejaVu Serif",
        "files": {
            "": ["DejaVuSerif.ttf"],
            "B": ["DejaVuSerif-Bold.ttf"],
            "I": ["DejaVuSerif-Italic.ttf"],
            "BI": ["DejaVuSerif-BoldItalic.ttf"],
        },
    },
]

MONO_FAMILIES: List[dict] = [
    {"name": "DejaVu Sans Mono", "files": {
        "": ["DejaVuSansMono.ttf"], "B": ["DejaVuSansMono-Bold.ttf"],
        "I": ["DejaVuSansMono-Oblique.ttf"], "BI": ["DejaVuSansMono-BoldOblique.ttf"]}},
    _static("JetBrains Mono", "JetBrainsMono"),
    _static("Liberation Mono", "LiberationMono"),
    {"name": "Menlo", "files": {"": ["Menlo-Regular.ttf", "Menlo.ttc"]}},
    {"name": "Consolas", "files": {
        "": ["consola.ttf"], "B": ["consolab.ttf"], "I": ["consolai.ttf"],
        "BI": ["consolaz.ttf"]}},
    _static("Noto Sans Mono", "NotoSansMono"),
]

# Consulted in order for characters the text face lacks: serif first, then
# broad symbol coverage, then CJK.
FALLBACK_FILES = [
    "FreeSerif.ttf", "DejaVuSerif.ttf", "DejaVuSans.ttf", "Arial Unicode.ttf",
    "seguisym.ttf", "Apple Symbols.ttf", "NotoSansSymbols2-Regular.ttf",
    "NotoSansSymbols-Regular.ttf", "NotoSansMath-Regular.ttf",
    "NotoSerifCJK-Regular.ttc", "NotoSansCJK-Regular.ttc", "Songti.ttc",
    "Hiragino Sans GB.ttc", "msyh.ttc", "msgothic.ttc", "wqy-zenhei.ttc",
    "wqy-microhei.ttc",
]

SEARCH_DIRS = [
    # macOS
    "/System/Library/Fonts",
    "/Library/Fonts",
    os.path.expanduser("~/Library/Fonts"),
    # Linux
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    os.path.expanduser("~/.fonts"),
    os.path.expanduser("~/.local/share/fonts"),
    # Windows
    os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts"),
]


@dataclass
class FontSet:
    """Paths to the four text styles plus the mono faces. Empty paths mean
    'fall back to a PDF core font' (Latin-1 only)."""
    name: str
    paths: Dict[str, str]           # style key "": regular, "B", "I", "BI"
    mono_name: str = ""
    mono_paths: Dict[str, str] = field(default_factory=dict)
    substituted: Tuple[str, ...] = ()    # styles drawn with another style's file

    @property
    def embedded(self) -> bool:
        return bool(self.paths.get(""))


@lru_cache(maxsize=None)
def _index(dirs: Tuple[str, ...]) -> Dict[str, str]:
    """file name -> path for every font below *dirs*; earlier dirs win."""
    out: Dict[str, str] = {}
    for d in dirs:
        for root, _subdirs, files in os.walk(d):
            for f in files:
                if f.lower().endswith((".ttf", ".otf", ".ttc")):
                    out.setdefault(f, os.path.join(root, f))
    return out


def _find_family(family: dict, index: Dict[str, str]) -> Tuple[Dict[str, str], Tuple[str, ...]]:
    """-> (style -> path, styles that had to be substituted)."""
    found = {}
    for style, names in family["files"].items():
        path = next((index[n] for n in names if n in index), None)
        if path:
            found[style] = path
    return _complete(found)


def _complete(found: Dict[str, str]) -> Tuple[Dict[str, str], Tuple[str, ...]]:
    if "" not in found:
        return {}, ()
    missing = tuple(s for s in STYLES if s not in found)
    # a wrong weight or slant beats a crash, and the report says so
    for style, other in (("B", ""), ("I", ""), ("BI", "B")):
        found.setdefault(style, found[other])
    return found, missing


def _scan_by_name(wanted: str, index: Dict[str, str]) -> Tuple[str, Dict[str, str]]:
    """Look inside the font files for a family called *wanted*."""
    from fontTools.ttLib import TTFont
    squeezed = wanted.lower().replace(" ", "")
    best: Dict[str, Dict[str, str]] = {}
    for path in index.values():
        if path.lower().endswith(".ttc"):
            continue
        try:
            with TTFont(path, lazy=True) as font:
                if "fvar" in font:
                    continue
                name = font["name"].getBestFamilyName() or ""
                sub = (font["name"].getBestSubFamilyName() or "Regular").lower()
        except Exception:
            continue
        if squeezed not in name.lower().replace(" ", ""):
            continue
        style = {"regular": "", "book": "", "roman": "", "bold": "B", "italic": "I",
                 "oblique": "I", "bold italic": "BI", "bold oblique": "BI"}.get(sub)
        if style is not None:
            best.setdefault(name, {}).setdefault(style, path)
    usable = {n: f for n, f in best.items() if "" in f}
    if not usable:
        return "", {}
    name = min(usable, key=lambda n: (-len(usable[n]), len(n)))
    return name, usable[name]


def discover_fonts(family: str = "", extra_dirs: Optional[List[str]] = None) -> FontSet:
    index = _index(tuple(extra_dirs or []) + tuple(SEARCH_DIRS))
    candidates = FAMILIES
    if family:
        candidates = [f for f in FAMILIES if family.lower() in f["name"].lower()]
    options = [(fam["name"],) + _find_family(fam, index) for fam in candidates]
    options = [o for o in options if o[1]]
    if family and not options:
        name, files = _scan_by_name(family, index)
        if not files:
            raise ValueError(
                f"font family {family!r} not found; add its folder with --font-dir "
                "or try one of: " + ", ".join(f["name"] for f in FAMILIES))
        options = [(name,) + _complete(files)]
    if not options:
        # Nothing found: PDF core fonts (Times/Courier, Latin-1 only)
        return FontSet(name="", paths={})
    name, paths, missing = min(options, key=lambda o: len(o[2]) > 0)
    fs = FontSet(name=name, paths=paths, substituted=missing)
    for mono in MONO_FAMILIES:
        mono_paths, _ = _find_family(mono, index)
        if mono_paths:
            fs.mono_name, fs.mono_paths = mono["name"], mono_paths
            break
    return fs


@lru_cache(maxsize=None)
def coverage(path: str) -> FrozenSet[int]:
    """Code points a font file can draw."""
    if not path:
        return frozenset()
    from fontTools.ttLib import TTFont
    try:
        with TTFont(path, lazy=True, fontNumber=0) as font:
            return frozenset(font.getBestCmap() or ())
    except Exception:
        return frozenset()


@lru_cache(maxsize=None)
def fallback_paths() -> Tuple[str, ...]:
    index = _index(tuple(SEARCH_DIRS))
    return tuple(index[f] for f in FALLBACK_FILES if f in index)
