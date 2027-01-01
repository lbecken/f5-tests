"""EPUB 2/3 reader: container -> OPF -> spine documents, TOC, styles, images."""

from __future__ import annotations

import base64
import hashlib
import io
import posixpath
import re
import zipfile
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup
from fpdf.svg import SVGObject
from PIL import Image, ImageOps

from .content import parse_document
from .css import StyleSheet, length
from .model import Block, Book, Chapter, ImageRef, TocEntry

NS = {
    "cn": "urn:oasis:names:tc:opendocument:xmlns:container",
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
}

IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/svg+xml"}

# Encryption algorithms that only obfuscate fonts; anything else is DRM.
FONT_OBFUSCATION = {"http://www.idpf.org/2008/embedding",
                    "http://ns.adobe.com/pdf/enc#RC"}

# A spine document without a TOC entry or heading continues the previous
# chapter when that chapter is a real one (files split for size).
CHAPTER_MIN_CHARS = 3000     # median section length that deserves pages of its own
CONTINUATION_MIN_CHARS = 3000
FRONT_MATTER = ("cover", "titlepage", "halftitle", "copyright", "dedication",
                "epigraph", "frontispiece", "colophon", "imprint")


class EpubError(Exception):
    pass


def _norm(base_dir: str, href: str) -> str:
    """Resolve a (possibly URL-encoded, relative) href against a directory."""
    href = unquote(urlparse(href).path)
    return posixpath.normpath(posixpath.join(base_dir, href))


def _resolve_link(doc_path: str, href: str) -> str:
    """href -> external URL, or "path#id" inside the book."""
    href = href.strip()
    parts = urlparse(href)
    if parts.scheme in ("http", "https", "mailto"):
        return href
    if parts.scheme:
        return ""
    path = _norm(posixpath.dirname(doc_path), href) if parts.path else doc_path
    return f"{path}#{unquote(parts.fragment)}" if parts.fragment else path


class _ImageStore:
    """Loads images from the zip once, normalizing to formats fpdf2 accepts."""

    def __init__(self, zf: zipfile.ZipFile):
        self.zf = zf
        self.cache: Dict[str, Optional[ImageRef]] = {}
        self._names = {n.lower(): n for n in zf.namelist()}

    def load(self, base: str, src: str) -> Optional[ImageRef]:
        """*src* as written in a document that lives in directory *base*."""
        if src.startswith("inline-svg:"):
            key = "inline-" + hashlib.sha1(src.encode()).hexdigest()[:12]
            return self._cached(key, lambda: src[len("inline-svg:"):].encode())
        if src.startswith("data:"):
            head, _, payload = src.partition(",")
            key = "data-" + hashlib.sha1(src.encode()).hexdigest()[:12]
            return self._cached(key, lambda: base64.b64decode(payload)
                                if "base64" in head else unquote(payload).encode())
        return self.get(_norm(base, src))

    def get(self, path: str) -> Optional[ImageRef]:
        name = self._names.get(path.lower())
        if name is None:
            return None
        return self._cached(path, lambda: self.zf.read(name))

    def _cached(self, key: str, read: Callable[[], bytes]) -> Optional[ImageRef]:
        if key not in self.cache:
            try:
                self.cache[key] = _normalize_image(key, read())
            except Exception:
                self.cache[key] = None      # caller reports it
        return self.cache[key]


def _normalize_image(path: str, raw: bytes) -> ImageRef:
    name = re.sub(r"[^A-Za-z0-9._-]", "_", path)
    if b"<svg" in raw[:4096]:
        return _svg_ref(name, raw)
    im = Image.open(io.BytesIO(raw))
    im.load()
    fmt = (im.format or "").upper()
    rotated = im.getexif().get(0x0112, 1) != 1
    if fmt == "JPEG" and im.mode in ("RGB", "L") and not rotated:
        data = raw                          # embed the original, losslessly
    elif fmt == "JPEG":                     # CMYK, or needs EXIF rotation
        im = ImageOps.exif_transpose(im).convert("L" if im.mode == "L" else "RGB")
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=95, subsampling=0)
        data = buf.getvalue()
    else:
        # Everything else (GIF, WebP, palette/alpha/16-bit PNG...) becomes a
        # plain PNG fpdf2 can embed.
        if "transparency" in im.info or im.mode in ("LA", "PA", "RGBA"):
            im = im.convert("RGBA")
        elif im.mode.startswith("I;16") or im.mode in ("I", "F"):
            im = im.point(lambda v: v / 256.0).convert("L")
        elif im.mode not in ("RGB", "L", "1"):
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "PNG")
        data, fmt = buf.getvalue(), "PNG"
    return ImageRef(name=name, data=data, fmt=fmt, px_w=im.width, px_h=im.height)


def _svg_ref(name: str, raw: bytes) -> ImageRef:
    """Measure an SVG and check that fpdf2 can draw it as vectors."""
    raw = raw[raw.index(b"<svg"):]
    head = raw[:raw.index(b">")]
    if b"xmlns=" not in head:
        raw = raw.replace(b"<svg", b'<svg xmlns="http://www.w3.org/2000/svg"', 1)
    if b"xlink:" in raw and b"xmlns:xlink" not in raw:
        raw = raw.replace(b"<svg", b'<svg xmlns:xlink="http://www.w3.org/1999/xlink"', 1)
    for entity, char in ((b"&nbsp;", b"&#160;"),):
        raw = raw.replace(entity, char)
    # not drawable, and fpdf2 logs a complaint for each one
    raw = re.sub(rb"<(title|desc|metadata)\b[^>]*?(/>|>.*?</\1\s*>)", b"", raw, flags=re.S)
    root = ET.fromstring(raw)
    w, _ = length(root.get("width"))
    h, _ = length(root.get("height"))
    box = [float(v) for v in re.split(r"[\s,]+", (root.get("viewBox") or "").strip()) if v]
    if len(box) == 4 and box[2] > 0 and box[3] > 0:
        ratio = box[3] / box[2]
        if w is None and h is None:
            w = box[2] / 16.0
        w = w if w is not None else h / ratio
        h = h if h is not None else w * ratio
    elif w and h:
        raw = raw.replace(b"<svg", f'<svg viewBox="0 0 {w * 16:g} {h * 16:g}"'.encode(), 1)
    if not w or not h:
        raise ValueError("SVG without a usable size")
    shift = re.search(r"vertical-align\s*:\s*(-?[\d.]+(?:ex|em|px))", root.get("style") or "")
    # State the size in px: older fpdf2 versions reject em and ex.
    end = raw.index(b">")
    head = re.sub(rb"""\s(width|height)\s*=\s*("[^"]*"|'[^']*')""", b"", raw[:end])
    raw = head.replace(b"<svg", f'<svg width="{w * 16:g}" height="{h * 16:g}"'.encode(), 1) + raw[end:]
    SVGObject(raw)                          # raises on unsupported content
    return ImageRef(name=name, data=raw, fmt="SVG", px_w=w * 16.0, px_h=h * 16.0,
                    valign_em=length(shift.group(1))[0] or 0.0 if shift else 0.0)


def _find_opf(zf: zipfile.ZipFile) -> str:
    try:
        root = ET.fromstring(zf.read("META-INF/container.xml"))
    except KeyError:
        raise EpubError("not an EPUB: missing META-INF/container.xml")
    rf = root.find(".//cn:rootfile", NS)
    if rf is None or not rf.get("full-path"):
        raise EpubError("container.xml has no rootfile")
    return rf.get("full-path")


def _check_drm(zf: zipfile.ZipFile) -> None:
    try:
        root = ET.fromstring(zf.read("META-INF/encryption.xml"))
    except (KeyError, ET.ParseError):
        return
    for data in root.iter("{http://www.w3.org/2001/04/xmlenc#}EncryptedData"):
        method = data.find("{http://www.w3.org/2001/04/xmlenc#}EncryptionMethod")
        if method is not None and method.get("Algorithm") not in FONT_OBFUSCATION:
            raise EpubError("this EPUB is DRM-protected (encrypted content); "
                            "it cannot be converted")


def _clean(text: str) -> str:
    return " ".join(text.split())


def _parse_nav(raw: bytes, nav_path: str) -> List[TocEntry]:
    """EPUB3 navigation document -> nested TOC."""
    soup = BeautifulSoup(raw, "html.parser")
    navs = soup.find_all("nav")
    nav = next((n for n in navs if "toc" in (n.get("epub:type") or "").split()),
               navs[0] if navs else None)
    out: List[TocEntry] = []

    def visit(ol, level: int) -> None:
        for li in ol.find_all("li", recursive=False):
            sub = li.find("ol", recursive=False)
            a = li.find("a", href=True)
            if a is not None and (sub is None or a.find_parent("ol") is ol):
                title = _clean(a.get_text())
                if title:
                    out.append(TocEntry(title, _resolve_link(nav_path, a["href"]), level))
            if sub is not None:
                visit(sub, level + 1)

    if nav is not None and nav.find("ol"):
        visit(nav.find("ol"), 0)
    return out


def _parse_ncx(raw: bytes, ncx_path: str) -> List[TocEntry]:
    """EPUB2 NCX -> nested TOC."""
    soup = BeautifulSoup(raw, "html.parser")       # lowercases navPoint & co.
    out: List[TocEntry] = []

    def visit(node, level: int) -> None:
        for np in node.find_all("navpoint", recursive=False):
            label, content = np.find("navlabel"), np.find("content")
            title = _clean(label.get_text()) if label else ""
            if title and content is not None and content.get("src"):
                out.append(TocEntry(title, _resolve_link(ncx_path, content["src"]), level))
            visit(np, level + 1)

    nav_map = soup.find("navmap")
    if nav_map is not None:
        visit(nav_map, 0)
    return out


def _toc_from_headings(chapters: List[Chapter]) -> List[TocEntry]:
    out: List[TocEntry] = []
    for ch in chapters:
        for i, b in enumerate(ch.blocks):
            if b.kind == "heading" and b.level <= 2:
                target = f"{ch.src}#@heading{i}"
                b.anchors.append(target)
                out.append(TocEntry(_clean(b.text()), target, b.level - 1))
    top = min((e.level for e in out), default=0)
    for e in out:
        e.level -= top
    return out


class _StyleSheets:
    """Per-document stylesheet lookup; identical sets are parsed once."""

    def __init__(self, zf: zipfile.ZipFile):
        self.zf = zf
        self.cache: Dict[Tuple, StyleSheet] = {}

    def for_document(self, soup: BeautifulSoup, doc_path: str) -> StyleSheet:
        key = []
        for el in soup.find_all(["link", "style"]):
            if el.name == "style":
                key.append(("inline", el.get_text()))
            elif "stylesheet" in " ".join(el.get("rel") or []).lower() and el.get("href"):
                key.append(("file", _norm(posixpath.dirname(doc_path), el["href"])))
        sheet = self.cache.get(tuple(key))
        if sheet is None:
            sources = []
            for kind, value in key:
                if kind == "inline":
                    sources.append(value)
                    continue
                try:
                    sources.append(self.zf.read(value).decode("utf-8-sig", "replace"))
                except KeyError:
                    continue
            sheet = self.cache[tuple(key)] = StyleSheet(sources)
        return sheet


def load_epub(path: str) -> Book:
    with zipfile.ZipFile(path) as zf:
        return _load(zf, path)


def _load(zf: zipfile.ZipFile, path: str) -> Book:
    opf_path = _find_opf(zf)
    _check_drm(zf)
    opf_dir = posixpath.dirname(opf_path)
    opf = ET.fromstring(zf.read(opf_path))

    def dc(tag: str) -> str:
        el = opf.find(f".//dc:{tag}", NS)
        return (el.text or "").strip() if el is not None and el.text else ""

    title = dc("title") or posixpath.splitext(posixpath.basename(path))[0]
    author = dc("creator")
    language = dc("language") or "en"

    # manifest: id -> (path, media-type, properties)
    manifest: Dict[str, Tuple[str, str, str]] = {}
    for item in opf.findall(".//opf:manifest/opf:item", NS):
        iid, href = item.get("id"), item.get("href")
        if iid and href:
            manifest[iid] = (
                _norm(opf_dir, href),
                item.get("media-type", ""),
                item.get("properties", ""),
            )

    spine_el = opf.find(".//opf:spine", NS)
    if spine_el is None:
        raise EpubError("OPF has no spine")
    # Documents outside the reading order come last: notes.py decides which of
    # them are needed (many publishers keep their notes there).
    refs = [(ref.get("idref"), ref.get("linear", "yes") != "no")
            for ref in spine_el.findall("opf:itemref", NS) if ref.get("idref") in manifest]
    spine = sorted(refs, key=lambda ref: not ref[1])

    warnings: List[str] = []

    # Table of contents: prefer EPUB3 nav, fall back to NCX.
    toc: List[TocEntry] = []
    nav_path = ncx_path = ""
    for p, mt, props in manifest.values():
        if "nav" in props.split():
            nav_path = nav_path or p
        elif mt == "application/x-dtbncx+xml":
            ncx_path = ncx_path or p
    if spine_el.get("toc") in manifest:
        ncx_path = manifest[spine_el.get("toc")][0]
    for toc_path, parse in ((nav_path, _parse_nav), (ncx_path, _parse_ncx)):
        if toc_path and not toc:
            try:
                toc = parse(zf.read(toc_path), toc_path)
            except KeyError:
                warnings.append(f"table of contents {toc_path} is missing from the file")
    titles: Dict[str, str] = {}
    for e in toc:
        titles.setdefault(e.target.split("#")[0], e.title)

    # Cover image: EPUB3 properties, then EPUB2 <meta name="cover">.
    images = _ImageStore(zf)
    cover: Optional[ImageRef] = None
    for p, mt, props in manifest.values():
        if "cover-image" in props.split() and mt in IMAGE_TYPES:
            cover = images.get(p)
            break
    if cover is None:
        meta = opf.find(".//opf:metadata/opf:meta[@name='cover']", NS)
        if meta is not None and meta.get("content") in manifest:
            p, mt, _ = manifest[meta.get("content")]
            if mt in IMAGE_TYPES:
                cover = images.get(p)

    sheets = _StyleSheets(zf)
    chapters: List[Chapter] = []
    carry: List[str] = []               # link targets waiting for content
    for idx, (iid, linear) in enumerate(spine):
        doc_path, media_type, _props = manifest[iid]
        if "html" not in media_type and "xml" not in media_type:
            continue
        if doc_path == nav_path:        # we typeset our own table of contents
            continue
        try:
            raw = zf.read(doc_path)
        except KeyError:
            warnings.append(f"{doc_path} is listed in the book but missing from the file")
            continue
        base = posixpath.dirname(doc_path)
        blocks = parse_document(
            raw, lambda src, base=base: images.load(base, src), doc_path,
            resolve=lambda href, doc=doc_path: _resolve_link(doc, href),
            stylesheets=lambda soup, doc=doc_path: sheets.for_document(soup, doc),
            carry=carry, warn=warnings.append)
        if not blocks:
            continue
        # A wrapper page whose only content is the cover image.
        if len(blocks) == 1 and blocks[0].kind == "image" and not chapters and linear:
            ref = blocks[0].image.ref
            if cover is None or ref.name == cover.name or idx == 0:
                cover = cover or ref
                carry[:0] = blocks[0].anchors
                continue
        ch_title = titles.get(doc_path, "")
        if not ch_title and linear and chapters and _continues(chapters[-1], blocks, doc_path, raw):
            chapters[-1].blocks += blocks
            continue
        chapters.append(Chapter(title=ch_title, blocks=blocks, src=doc_path, linear=linear))

    if not any(ch.linear for ch in chapters):
        raise EpubError("EPUB contains no readable content documents")
    if not toc:
        toc = _toc_from_headings([ch for ch in chapters if ch.linear])
    chapters = _split_chapters(chapters, toc)
    return Book(title=title, author=author, language=language, chapters=chapters,
                cover=cover, toc=toc, warnings=list(dict.fromkeys(warnings)))


def _split_chapters(chapters: List[Chapter], toc: List[TocEntry]) -> List[Chapter]:
    """Start a page at every chapter, not only where the EPUB happens to start
    a file: many books keep several chapters in one file, cut by size.

    A chapter is what the top level of the contents lists (or the second level,
    if files open there, too), provided these sections are long enough."""
    where: Dict[str, Tuple[int, int]] = {}
    for c, ch in enumerate(chapters):
        for i, b in enumerate(ch.blocks):
            if b.kind == "heading":
                for a in b.anchors + [a for s in b.spans for a in s.anchors]:
                    where.setdefault(a, (c, i))
    levels = {0} | {e.level for e in toc
                    if e.level == 1 and where.get(e.target, (0, 1))[1] == 0
                    and where[e.target][0] > 0}
    cuts: Dict[int, Dict[int, str]] = {}
    for e in toc:
        if e.level in levels and e.target in where:
            c, i = where[e.target]
            cuts.setdefault(c, {}).setdefault(i, e.title)

    def chars(blocks: List[Block]) -> int:
        return sum(len(b.text()) + 2000 * (b.kind in ("image", "table"))
                   for b in blocks if b.kind != "heading")

    parts: Dict[int, List[Tuple[int, int]]] = {}
    for c, ch in enumerate(chapters):
        marks = sorted({0, *cuts.get(c, ()), len(ch.blocks)})
        parts[c] = list(zip(marks, marks[1:]))
    sizes = sorted(chars(chapters[c].blocks[a:b]) for c in cuts for a, b in parts[c])
    if not sizes or sizes[len(sizes) // 2] < CHAPTER_MIN_CHARS:
        return chapters
    out: List[Chapter] = []
    for c, ch in enumerate(chapters):
        first = True
        for a, b in parts[c]:
            piece = ch.blocks[a:b]
            if first or chars(piece) < 200 or not chars(out[-1].blocks):
                if first:
                    out.append(Chapter(ch.title, [], ch.src, ch.linear))
                first = False
                out[-1].blocks += piece
                continue
            # an ornament between the chapters has done its duty
            before = out[-1].blocks
            while before[-1].kind in ("rule", "gap"):
                piece[0].anchors = before.pop().anchors + piece[0].anchors
            out.append(Chapter(cuts[c][a], piece, ch.src, ch.linear))
    return out


def _continues(prev: Chapter, blocks: List[Block], doc_path: str, raw: bytes) -> bool:
    """Is this untitled document the rest of the previous chapter?"""
    if not prev.title or blocks[0].kind in ("heading", "image"):
        return False
    label = (posixpath.basename(doc_path).lower()
             + " ".join(re.findall(r'epub:type="([^"]*)"', raw[:3000].decode("utf-8", "replace"))))
    if any(word in label for word in FRONT_MATTER):
        return False
    return sum(len(b.text()) for b in prev.blocks) >= CONTINUATION_MIN_CHARS
