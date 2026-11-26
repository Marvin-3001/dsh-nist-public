"""Parser for the file NIST MS Search writes when it finishes an automated search.

The format is not documented; it was recovered from real runs. A hit line looks like::

    Hit 1  : <<Example compound>>;<<C5H2Cl3N>>; MF: 800; RMF: 850; \
Prob: 55.50; CAS:888-88-0; Mw: 181; Lib: <<mainlib>>; Id: 12345; RI: 123456.

and a run with no match is a single line::

    Unknown: <name>        *No Hits found*

Design rules, both learned the hard way:

* **Tolerant, never lossy.** Field order, spacing and the presence of optional
  fields may differ between NIST versions. Anything not understood is kept (in
  ``unparsed`` / ``raw``) instead of being dropped, so a format change shows up as
  data in a test rather than as a quietly emptier hit list.
* **No hit count is assumed.** The file holds exactly as many hits as
  "Number of Hits to Print" allowed, which the caller must record in the report.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

#: ``Hit 3  : <<name>>;<<formula>>; MF: 504; ...``
_HIT_RE = re.compile(r"^\s*Hit\s+(\d+)\s*:\s*(.*)$", re.IGNORECASE)

#: The verdict phrase for a run that matched nothing.
_NO_HITS_RE = re.compile(r"\*\s*No\s+Hits\s+found\s*\*", re.IGNORECASE)

#: ``Unknown: <query name>`` followed by optional trailing annotations.
_UNKNOWN_RE = re.compile(r"^\s*Unknown\s*:\s*(.*)$", re.IGNORECASE)

#: ``Compound in Library Factor = -714`` or ``= N/A``
_FACTOR_RE = re.compile(r"Compound\s+in\s+Library\s+Factor\s*=\s*(\S+)", re.IGNORECASE)

#: One ``Key: value`` pair inside a hit line. Keys are matched case-insensitively
#: and may contain spaces (``Mw`` is written without one, but do not rely on it).
_FIELD_RE = re.compile(r"([A-Za-z][A-Za-z0-9_/# ]*?)\s*:\s*([^;]*?)\s*(?:;|$)")

#: ``<<value>>`` — NIST wraps compound names and library names this way.
_ANGLE_RE = re.compile(r"<<\s*(.*?)\s*>>")

#: NIST writes some Greek letters in a legacy two-byte font code (for example
#: ``0xA8 0xA2`` for alpha, ``0xA8 0xA4`` for beta). The result file is read as
#: latin-1, so those bytes arrive as U+00A8 U+00A2/U+00A4; map only the pairs we
#: have seen, and leave any unknown pair untouched rather than guessing.
_NIST_GLYPHS = {
    "\xa8\xa2": "α",
    "\xa8\xa4": "β",
}


def _decode_nist_glyphs(name: str) -> str:
    """Map the known NIST font glyphs in a hit name; leave everything else alone."""

    for raw, glyph in _NIST_GLYPHS.items():
        name = name.replace(raw, glyph)
    return name


#: Which parsed key carries which meaning. Everything not listed still lands in
#: ``fields`` so an unknown key is visible rather than lost.
_NUMERIC_KEYS = {"mf", "rmf", "prob", "mw", "id", "ri"}


def _to_number(text: str) -> float | int | str:
    """Return a number when the text is numeric, else the text itself."""

    stripped = text.strip()
    if stripped == "":
        return ""
    try:
        value = float(stripped)
    except ValueError:
        return stripped
    return int(value) if value.is_integer() else value


@dataclass
class Hit:
    """One library hit."""

    rank: int
    name: str = ""
    formula: str = ""
    match_factor: float | None = None
    reverse_match_factor: float | None = None
    probability: float | None = None
    cas: str = ""
    mw: float | None = None
    library: str = ""
    library_id: str = ""
    retention_index: float | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    raw: str = ""

    def as_row(self) -> dict[str, Any]:
        """A flat mapping for CSV writing, with stable column order."""

        return {
            "rank": self.rank,
            "match": self.match_factor,
            "reverse_match": self.reverse_match_factor,
            "probability": self.probability,
            "name": self.name,
            "cas": self.cas,
            "formula": self.formula,
            "mw": self.mw,
            "library": self.library,
            "library_id": self.library_id,
            "retention_index": self.retention_index,
        }


@dataclass
class SearchResult:
    """Everything one result file says."""

    query_name: str = ""
    library_factor: float | None = None
    no_hits: bool = False
    hits: list[Hit] = field(default_factory=list)
    unparsed: list[str] = field(default_factory=list)
    raw: str = ""
    #: True when the text looked like a result file at all. A caller that gets a
    #: recognized-but-hitless payload must not confuse it with a stray file.
    recognized: bool = False

    @property
    def hit_count(self) -> int:
        return len(self.hits)

    @property
    def hits_may_be_lost(self) -> bool:
        """The file held lines we did not understand and no hit we did.

        This is the third outcome, distinct from "searched and found nothing" and from
        "not a result file at all": the search ran, the hit lines were written in a
        shape this parser does not know, and reporting that as *no hits* would invent a
        negative finding out of a parsing failure. A caller that sees this must say so
        rather than pass the emptiness on as a result.
        """

        return bool(self.unparsed) and not self.hits and not self.no_hits


def _parse_hit(rank: int, body: str) -> Hit:
    """Parse one hit line body (everything after ``Hit n :``)."""

    hit = Hit(rank=rank, raw=body)

    # The two `<<...>>` groups at the front are the compound name and the formula.
    angles = _ANGLE_RE.findall(body)
    # The trailing `Lib: <<mainlib>>` is also angle-wrapped, so take the library
    # value out of the field map rather than from position alone.
    fields: dict[str, Any] = {}
    for key, value in _FIELD_RE.findall(body):
        clean_key = key.strip().lower()
        if not clean_key:
            continue
        text = value.strip()
        if _ANGLE_RE.fullmatch(text):
            text = _ANGLE_RE.fullmatch(text).group(1).strip()  # type: ignore[union-attr]
        fields[clean_key] = _to_number(text) if clean_key in _NUMERIC_KEYS else text

    if angles:
        hit.name = _decode_nist_glyphs(angles[0])
    if len(angles) >= 2:
        hit.formula = angles[1]

    def number(key: str) -> float | None:
        value = fields.get(key)
        return float(value) if isinstance(value, (int, float)) else None

    hit.match_factor = number("mf")
    hit.reverse_match_factor = number("rmf")
    hit.probability = number("prob")
    hit.mw = number("mw")
    hit.retention_index = number("ri")
    hit.cas = str(fields.get("cas", "")).strip()
    hit.library = str(fields.get("lib", "")).strip()
    hit.library_id = str(fields.get("id", "")).strip()
    hit.fields = fields
    return hit


def parse_result(text: str) -> SearchResult:
    """Parse an ``SRCRESLT.TXT`` payload.

    Never raises on unrecognized content: an empty or unrelated file comes back
    with ``recognized=False`` so the caller can report 'the search produced no
    result file we understand' instead of inventing an empty hit list.
    """

    result = SearchResult(raw=text)
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.strip()
        if not stripped:
            continue

        unknown_match = _UNKNOWN_RE.match(stripped)
        if unknown_match:
            remainder = unknown_match.group(1)
            # The verdict phrase is a suffix on the Unknown line, not part of the
            # query name, so strip it before the name is taken.
            if _NO_HITS_RE.search(remainder):
                result.no_hits = True
                remainder = _NO_HITS_RE.sub("", remainder)
            factor_match = _FACTOR_RE.search(remainder)
            if factor_match:
                raw_factor = factor_match.group(1)
                try:
                    result.library_factor = float(raw_factor)
                except ValueError:
                    # NIST writes "N/A" when it cannot compute the factor; the suffix
                    # still belongs to the annotation, not to the query name.
                    pass
                remainder = remainder[: factor_match.start()]
            result.query_name = remainder.strip()
            result.recognized = True
            continue

        hit_match = _HIT_RE.match(stripped)
        if hit_match:
            result.hits.append(_parse_hit(int(hit_match.group(1)), hit_match.group(2)))
            result.recognized = True
            continue

        result.unparsed.append(stripped)

    # A file that only contained hits (no Unknown line) is still a result file,
    # and one that only said "No Hits found" is too.
    if result.hits or _NO_HITS_RE.search(text):
        result.recognized = True
    if result.hits:
        result.no_hits = False
    return result
