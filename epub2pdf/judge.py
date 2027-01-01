"""Optional local-LLM layout judge (Ollama).

The heuristic scorer settles most chapters on its own. When two candidate
layouts score within a near-tie band, this judge — a small model running
locally via Ollama — gets the deciding vote. Two modes:

* vision: candidate pages are rendered to small PNGs and a vision model
  (qwen2.5vl, llava, gemma3, ...) is asked which set of pages looks better.
  Requires the `pymupdf` extra to rasterize.
* text: a compact structured description of each candidate (page fill,
  widows/orphans, image placement) is sent to any text model. Cheaper, but
  it only sees the same features the heuristic already scored, so treat it
  as a preference model, not new information.

Everything degrades gracefully: any error (Ollama not running, model
missing, timeout) falls back to the heuristic ranking with a warning.
"""

from __future__ import annotations

import base64
import json
import re
import sys
import urllib.request
from typing import Callable, List, Optional, Sequence

from .model import CandidateLayout, Page

DEFAULT_MODEL = "qwen2.5vl:7b"
DEFAULT_URL = "http://localhost:11434"

VISION_HINTS = ("vl", "llava", "vision", "moondream", "gemma3", "minicpm-v")

SYSTEM_PROMPT = (
    "You are a meticulous book typesetter. You compare candidate page layouts "
    "for the SAME chapter content and pick the one a reader would find most "
    "pleasant: pages evenly filled, no single lines stranded at page tops or "
    "bottoms, headings attached to their text, images well placed near their "
    "context and not overly shrunk. Answer with the candidate's letter only."
)


class OllamaJudge:
    def __init__(self, model: str = "", url: str = DEFAULT_URL,
                 renderer: Optional[Callable[[Sequence[Page]], List[bytes]]] = None,
                 max_calls: int = 24, timeout: float = 120.0, verbose: bool = False):
        self.model = model or DEFAULT_MODEL
        self.url = (url or DEFAULT_URL).rstrip("/")
        self.renderer = renderer            # renders pages -> PNGs
        self.max_calls = max_calls
        self.timeout = timeout
        self.verbose = verbose
        self.calls = 0
        self.failed = False
        self.decisions: List[str] = []
        self.vision = any(h in self.model.lower() for h in VISION_HINTS)

    # -- transport -----------------------------------------------------------

    def _chat(self, messages: List[dict]) -> Optional[str]:
        payload = json.dumps({
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": 0.0, "num_predict": 64},
        }).encode()
        req = urllib.request.Request(
            f"{self.url}/api/chat", data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        # Ollama is local: bypass any configured HTTP(S) proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode())
            return (data.get("message") or {}).get("content", "")
        except Exception as e:
            if not self.failed:
                print(f"[judge] Ollama unavailable ({e}); falling back to "
                      f"heuristic ranking", file=sys.stderr)
            self.failed = True
            return None

    # -- feature description (text mode) --------------------------------------

    @staticmethod
    def describe(c: CandidateLayout) -> str:
        pages = []
        for i, p in enumerate(c.pages):
            pages.append(f"page {i + 1}: {len(p.atoms)} elements, {p.used:.0f}mm used")
        issues = "; ".join(c.issues) if c.issues else "no detected issues"
        return f"{len(c.pages)} pages. Issues: {issues}. " + " | ".join(pages[:12])

    # -- decision --------------------------------------------------------------

    def pick(self, contenders: List[CandidateLayout]) -> Optional[str]:
        """-> strategy name of the preferred candidate, or None."""
        if self.failed or self.calls >= self.max_calls:
            return None
        self.calls += 1

        # Strategy names ("optimal", "greedy") would bias the model, and one is
        # a prefix of another; candidates are anonymous letters instead.
        letters = [chr(65 + i) for i in range(len(contenders))]
        images: List[str] = []
        if self.vision and self.renderer is not None:
            start = first_difference(contenders)
            counts = []
            for c in contenders:
                shots = self.renderer(c.pages[start:start + 3])
                counts.append(len(shots))
                images += [base64.b64encode(png).decode() for png in shots]
        if images:
            where = ", ".join(f"candidate {l}: the next {n} image(s)"
                              for l, n in zip(letters, counts))
            msg = {"role": "user", "images": images, "content":
                   "The images show the same passage of a chapter, laid out "
                   f"differently. In order: {where}. Which candidate looks "
                   "best typeset? Answer with its letter only."}
        else:
            desc = "\n".join(f"Candidate {l}: {self.describe(c)}"
                             for l, c in zip(letters, contenders))
            msg = {"role": "user", "content":
                   f"{desc}\n\nWhich candidate is the best layout? Answer "
                   f"with its letter only."}

        answer = self._chat([{"role": "system", "content": SYSTEM_PROMPT}, msg])
        index = parse_choice(answer or "", len(contenders))
        if index is None:
            return None
        pick = contenders[index].strategy
        self.decisions.append(pick)
        if self.verbose:
            print(f"[judge] picked '{pick}' among "
                  f"{[c.strategy for c in contenders]}", file=sys.stderr)
        return pick


def first_difference(contenders: List[CandidateLayout]) -> int:
    """Index of the first page on which the candidates are not all alike."""
    for i, pages in enumerate(zip(*(c.pages for c in contenders))):
        if len({(len(p.atoms), round(p.used, 1)) for p in pages}) > 1:
            return i
    return max(0, min(len(c.pages) for c in contenders) - 1)


def parse_choice(answer: str, n: int) -> Optional[int]:
    """Read a letter out of a model's reply ("B", "Candidate B.", "**B**")."""
    valid = "".join(chr(65 + i) for i in range(n))
    text = answer.strip()
    for pattern in (rf"^\W*([{valid}])\b", rf"[Cc]andidate\W*([{valid}])\b"):
        m = re.search(pattern, text)
        if m:
            return ord(m.group(1)) - 65
    found = set(re.findall(rf"\b([{valid}])\b", text))
    return ord(found.pop()) - 65 if len(found) == 1 else None
