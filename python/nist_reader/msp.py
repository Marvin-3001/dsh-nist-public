"""MSP (NIST text format) writer and parser.

The writer is the plugin's product contract: whatever it emits is what NIST MS
Search will read, so the format rules below are taken from the NIST 23 manual
("NIST Text Format of Individual Spectra", Ver30Man.pdf p.77) rather than
invented:

* Lines end with CRLF.
* ``Name:`` and ``Num Peaks:`` are the only required fields. Both must carry
  something; an empty ``Name:`` makes NIST skip the record silently.
* MS/MS records carry ``PRECURSORMZ:``; an EI record must not.
* The peak list starts on the line after ``Num Peaks:`` and holds exactly that
  many m/z / intensity pairs. Delimiters are free except ``|``; this writer uses
  the same shape NIST's own exporter produces so a diff against a reference
  export is readable.

The peak-total bound is a real limit, not a precaution: Lib2NIST.TXT states that
peaks and their annotations must fit in about 140,000 bytes, and NIST removes the
smallest peaks when a spectrum exceeds it. So the writer refuses to exceed the
budget rather than letting NIST silently drop the tail of a high-resolution
spectrum.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Sequence

#: NIST trims an oversized spectrum by dropping its smallest peaks; staying under
#: this budget keeps the decision on our side, where the report can state it.
DEFAULT_PEAK_BUDGET_BYTES = 140_000

#: A peak closer to zero than this is not a peak.
_MIN_MZ = 0.0

#: Bytes between two peak lines inside a record. Counted from the separator string
#: itself so the budget measurement and the rendered record cannot drift apart.
_SEPARATOR_BYTES = len("\r\n")

_NUM_PEAKS_RE = re.compile(r"^\s*Num\s*Peaks\s*:\s*(\d+)\s*$", re.IGNORECASE)
_FIELD_RE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9 /#_.\-]*?)\s*:\s*(.*)$")
_PEAK_PAIR_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*[:,;|]?\s*([0-9]+(?:\.[0-9]+)?)")


class MspError(ValueError):
    """A spectrum cannot be represented as a valid MSP record."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _line_width(mz_decimals: int) -> int:
    """Field width reserved for the m/z column at a given precision."""

    return max(4 + mz_decimals, 8)


def _peak_line(mz: float, intensity: float, *, width: int, mz_decimals: int) -> str:
    """Render exactly one peak, without its separator.

    The budget calculation and the writer both go through this function, so a
    change to the format cannot make the measured size disagree with the written
    size.
    """

    return f"{mz:>{width}.{mz_decimals}f} {int(round(intensity)):>7d}; "


def _format_peak_line(peaks: Sequence[tuple[float, float]], mz_decimals: int) -> str:
    """Render peaks the way NIST's own exporter does.

    One space-separated ``m/z intensity;`` pair per line, joined with CRLF because
    this string is embedded verbatim in a CRLF record — joining with a bare ``\\n``
    would leave lone LF bytes that NIST's reader is not promised to accept.
    """

    width = _line_width(mz_decimals)
    return "\r\n".join(
        _peak_line(mz, intensity, width=width, mz_decimals=mz_decimals)
        for mz, intensity in peaks
    )


def _normalize_peaks(
    peaks: Iterable[Sequence[float]],
    *,
    budget_bytes: int,
) -> tuple[list[tuple[float, float]], int]:
    """Validate, sort, and (only if forced) trim a peak list.

    Returns the peaks and the number dropped. Trimming removes the *weakest*
    peaks, matching what NIST itself does with an oversized spectrum, so the
    surviving spectrum is the one the search would have used anyway — the
    difference is that we can report it.

    The trim is decided in one pass instead of by dropping one peak per trial
    render. Dropping a peak can only *lower* the precision the list needs, never
    raise it, so the size measured with the full list's precision is an upper
    bound on the size of any subset of it; cutting down to that bound and then
    confirming with the real renderer is sufficient. Measured on a large
    spectrum at the default budget: ~1 s here, against >900 s for the per-peak
    loop this replaced (which made the worker hit its request deadline).
    """

    cleaned: list[tuple[float, float]] = []
    for peak in peaks:
        if len(peak) < 2:
            raise MspError("BAD_PEAK", f"a peak needs an m/z and an intensity, got {peak!r}")
        mz = float(peak[0])
        intensity = float(peak[1])
        if mz <= _MIN_MZ:
            continue
        if intensity <= 0:
            continue
        cleaned.append((mz, intensity))

    if not cleaned:
        raise MspError("NO_PEAKS", "the spectrum has no usable peaks (m/z and intensity must both be positive)")

    cleaned.sort(key=lambda pair: pair[0])

    mz_decimals = _decimals_for(cleaned)
    width = _line_width(mz_decimals)
    line_bytes = [
        len(_peak_line(mz, intensity, width=width, mz_decimals=mz_decimals))
        for mz, intensity in cleaned
    ]
    total = sum(line_bytes) + _SEPARATOR_BYTES * (len(cleaned) - 1)
    if total <= budget_bytes:
        return cleaned, 0
    if len(cleaned) == 1:
        raise MspError(
            "PEAK_BUDGET",
            f"a single peak already exceeds the {budget_bytes}-byte budget",
        )

    # Weakest first; on an intensity tie the **higher** m/z goes first, because the
    # key is minimised and `-mz` therefore selects the larger m/z. The key is kept
    # byte-for-byte as it was: it decides which peaks NIST sees, so it must not
    # drift between versions.
    order = sorted(range(len(cleaned)), key=lambda i: (cleaned[i][1], -cleaned[i][0]))
    dropped_indices: set[int] = set()
    projected = total
    for index in order[:-1]:
        projected -= line_bytes[index] + _SEPARATOR_BYTES
        dropped_indices.add(index)
        if projected <= budget_bytes:
            break

    kept = [pair for index, pair in enumerate(cleaned) if index not in dropped_indices]

    # `projected` is an upper bound, so this normally does nothing; it is the guard
    # that keeps the promise "never emit a query NIST would silently trim" true even
    # if the renderer and the measurement above ever drift apart.
    while len(kept) > 1 and len(_rendered_peak_bytes(kept)) > budget_bytes:
        weakest = min(range(len(kept)), key=lambda i: (kept[i][1], -kept[i][0]))
        kept.pop(weakest)

    if len(kept) == 1 and len(_rendered_peak_bytes(kept)) > budget_bytes:
        raise MspError(
            "PEAK_BUDGET",
            f"a single peak already exceeds the {budget_bytes}-byte budget",
        )

    return kept, len(cleaned) - len(kept)


def _rendered_peak_bytes(peaks: Sequence[tuple[float, float]]) -> bytes:
    """The peak block as the writer would emit it, at this list's own precision."""

    return _format_peak_line(peaks, _decimals_for(peaks)).encode("ascii", "replace")



def _decimals_for(peaks: Sequence[tuple[float, float]]) -> int:
    """How many decimals the m/z values actually need, capped at 5."""

    needed = 0
    for mz, _ in peaks:
        text = repr(float(mz))
        if "e" in text or "E" in text:
            needed = max(needed, 5)
            continue
        if "." in text:
            needed = max(needed, len(text.split(".", 1)[1].rstrip("0")))
    return min(needed, 5)


def _clean_field(value: Any, *, limit: int) -> str:
    """Collapse a field value to one safe MSP line."""

    text = "" if value is None else str(value)
    text = text.replace("\r", " ").replace("\n", " ").strip()
    if len(text) > limit:
        text = text[:limit]
    return text


def build_record(
    *,
    name: str,
    peaks: Iterable[Sequence[float]],
    precursor_mz: float | None = None,
    comment: str | None = None,
    formula: str | None = None,
    mw: float | None = None,
    cas: str | None = None,
    synonyms: Sequence[str] | None = None,
    extra_fields: Mapping[str, str] | None = None,
    peak_budget_bytes: int = DEFAULT_PEAK_BUDGET_BYTES,
) -> tuple[str, dict[str, Any]]:
    """Build one MSP record.

    Returns the record text (CRLF-terminated, including the trailing blank line
    that separates records) and a dict of facts the caller must report — how many
    peaks were dropped, what the final peak count is, and whether a precursor was
    written.

    ``precursor_mz`` is required by the caller, not here: this function writes
    whatever it is given, and the tool layer decides whether a Tandem search may
    proceed without one.
    """

    safe_name = _clean_field(name, limit=511)
    if not safe_name:
        raise MspError("NO_NAME", "MSP requires a non-empty Name; use a file/scan identifier")

    clean_peaks, dropped = _normalize_peaks(peaks, budget_bytes=peak_budget_bytes)
    decimals = _decimals_for(clean_peaks)

    lines: list[str] = [f"Name: {safe_name}"]

    comment_text = _clean_field(comment, limit=1023)
    if comment_text:
        lines.append(f"Comment: {comment_text}")
    formula_text = _clean_field(formula, limit=23)
    if formula_text:
        lines.append(f"Formula: {formula_text}")
    if mw is not None:
        lines.append(f"MW: {int(round(float(mw)))}")
    if precursor_mz is not None:
        lines.append(f"PRECURSORMZ: {float(precursor_mz):.4f}")
    cas_text = _clean_field(cas, limit=32)
    if cas_text:
        lines.append(f"CAS#: {cas_text}")
    for synonym in synonyms or ():
        synonym_text = _clean_field(synonym, limit=200)
        if synonym_text:
            lines.append(f"Synon: {synonym_text}")
    for key, value in (extra_fields or {}).items():
        key_text = _clean_field(key, limit=40)
        value_text = _clean_field(value, limit=200)
        if key_text and value_text and key_text.lower() not in {"name", "num peaks"}:
            lines.append(f"{key_text}: {value_text}")

    lines.append(f"Num Peaks: {len(clean_peaks)}")
    lines.append(_format_peak_line(clean_peaks, decimals))
    lines.append("")  # blank separator between records

    record = "\r\n".join(lines)
    facts = {
        "name": safe_name,
        "peakCount": len(clean_peaks),
        "peaksDroppedForBudget": dropped,
        "mzDecimals": decimals,
        "precursorMz": None if precursor_mz is None else float(precursor_mz),
        "recordBytes": len(record.encode("utf-8")),
    }
    return record, facts


def build_file(records: Iterable[tuple[str, dict[str, Any]]]) -> tuple[str, list[dict[str, Any]]]:
    """Join records into one MSP file body. Returns the text and the per-record facts."""

    body_parts: list[str] = []
    facts: list[dict[str, Any]] = []
    for record, record_facts in records:
        body_parts.append(record)
        facts.append(record_facts)
    if not body_parts:
        raise MspError("NO_RECORDS", "no spectra to write")
    return "\r\n".join(body_parts), facts


# --------------------------------------------------------------------------- #
# Reader — used by tests against NIST's own exports and by nist_hits fixtures.
# --------------------------------------------------------------------------- #


def parse_records(text: str) -> list[dict[str, Any]]:
    """Parse MSP text into records.

    Deliberately tolerant: unknown field lines are kept in ``fields`` and
    unparsable peak lines in ``unparsed`` rather than discarded, so a NIST format
    change shows up as data in a test instead of silently shrinking the spectrum.
    """

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    remaining: int | None = None

    for raw_line in normalized.split("\n"):
        line = raw_line.rstrip()
        if remaining is not None:
            if remaining == 0:
                remaining = None
                if current is not None:
                    records.append(current)
                    current = None
                # fall through: this line may start the next record
            else:
                pairs = _PEAK_PAIR_RE.findall(line)
                if pairs:
                    assert current is not None
                    for mz, intensity in pairs:
                        current["peaks"].append((float(mz), float(intensity)))
                        remaining -= 1
                    if remaining == 0:
                        records.append(current)
                        current = None
                        remaining = None
                    continue
                if not line.strip():
                    continue
                if current is not None:
                    current["unparsed"].append(line)

        if not line.strip():
            continue

        num_match = _NUM_PEAKS_RE.match(line)
        if num_match:
            if current is None:
                current = {"fields": {}, "peaks": [], "unparsed": []}
            current["numPeaks"] = int(num_match.group(1))
            remaining = current["numPeaks"]
            continue

        field_match = _FIELD_RE.match(line)
        if field_match:
            key = field_match.group(1).strip()
            value = field_match.group(2).strip()
            if key.lower() == "name" and current is not None and current.get("fields", {}).get("Name"):
                records.append(current)
                current = None
            if current is None:
                current = {"fields": {}, "peaks": [], "unparsed": []}
            current["fields"][key] = value
            continue

        if current is not None:
            current["unparsed"].append(line)

    if current is not None:
        if current.get("fields") or current.get("peaks"):
            records.append(current)
    return records
