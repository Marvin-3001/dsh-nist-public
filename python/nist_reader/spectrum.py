"""Turning an input file into the one spectrum that goes to NIST.

Two input shapes are accepted:

* an **mzML** file (vendor raw data converted to indexed mzML), read here directly because
  a Tandem search needs the precursor m/z, which a peak export does not carry;
* a **peak CSV** with ``mz,intensity`` columns, holding the one spectrum to search.

Everything except the mzML backend is pure standard library, so the selection and
merging rules are unit-testable without pymzML installed.
"""

from __future__ import annotations

import csv
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

#: Selecting the closest scan is only meaningful within a sane distance; beyond
#: this the caller almost certainly asked for the wrong run.
DEFAULT_MAX_RT_DISTANCE_MIN = 1.0


class SpectrumError(ValueError):
    """The input cannot yield a spectrum."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Spectrum:
    """One selected spectrum, ready to be written as an MSP query."""

    mz: list[float]
    intensity: list[float]
    #: The scan's ms level, or ``None`` when the input cannot say. A peak CSV holds one
    #: spectrum with no level recorded anywhere, so claiming "1" would assert a number
    #: that was never measured; the report renders ``None`` as "—" instead.
    ms_level: int | None = None
    #: Every ms level that contributed peaks, ascending. For a merged window this is
    #: what tells the reader which scans were averaged; empty when the level is unknown.
    ms_levels: list[int] = field(default_factory=list)
    retention_time_min: float | None = None
    precursor_mz: float | None = None
    #: Where `precursor_mz` came from: "file" when the mzML recorded it, "argument"
    #: when the caller passed it. A result that cannot say which of the two it used
    #: is not explainable after the fact, which is the whole point of the snapshot.
    precursor_source: str | None = None
    #: Acquisition polarity ("positive" / "negative") as the file records it. The
    #: adduct is a property of the acquisition, so it is read from the data rather
    #: than inferred from a library entry's name.
    polarity: str | None = None
    #: How many MS1 / MS2+ scans the whole file holds. The selected scan's own level
    #: says what was submitted; these counts say whether a better scan exists, which is
    #: what separates "wrong scan level" from "this search type is unsupported".
    file_ms1_count: int = 0
    file_ms2_count: int = 0
    source: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def peak_count(self) -> int:
        return len(self.mz)

    @property
    def base_peak_mz(self) -> float | None:
        if not self.intensity:
            return None
        index = max(range(len(self.intensity)), key=lambda i: self.intensity[i])
        return self.mz[index]

    @property
    def base_peak_intensity(self) -> float | None:
        return max(self.intensity) if self.intensity else None

    def top_peaks(self, count: int) -> list[tuple[float, float]]:
        """The `count` strongest peaks, in descending intensity."""

        order = sorted(range(len(self.intensity)), key=lambda i: self.intensity[i], reverse=True)
        return [(self.mz[i], self.intensity[i]) for i in order[:count]]


@dataclass
class ScanIndex:
    """Retention time, ms level and precursor for every spectrum, in file order.

    `spectrum_ids` is the translation between the two coordinate systems that
    pymzML keeps apart: the **position** of a scan in the file (the subscript of
    every other list here) and its **native id**, which is what pymzML's integer
    subscript wants. ProteoWizard writes the vendor scan number as the native id,
    so the id sequence is not ``1..n`` and the two must never be conflated.
    """

    emission_times: list[float]
    ms_levels: list[int]
    precursor_mz: list[float | None]
    #: Position -> native id, or None where the id is not a plain integer.
    spectrum_ids: list[int | None] = field(default_factory=list)
    #: Position -> "positive" / "negative", or None where the file does not say.
    polarities: list[str | None] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Format detection
# --------------------------------------------------------------------------- #

_CSV_HEADER_RE = re.compile(r"^\s*mz\s*,\s*(intensity|abundance|i)\s*$", re.IGNORECASE)


def detect_kind(path: pathlib.Path) -> str:
    """Return 'mzml' or 'peaks-csv' based on the file content, not the extension."""

    with path.open("rb") as handle:
        head = handle.read(1024)
    if head.startswith(b"\x1f\x8b"):
        raise SpectrumError(
            "GZIPPED_INPUT",
            f"'{path.name}' is gzip-compressed. Extract it first; this plugin reads mzML in the clear.",
        )
    text = head.decode("utf-8", errors="replace").lstrip()
    if text.startswith("<") and ("mzML" in text[:512] or "indexedmzML" in text[:512]):
        return "mzml"
    if text.startswith("<?xml") and "mzML" in text[:1024]:
        return "mzml"
    first_line = text.splitlines()[0] if text.splitlines() else ""
    if _CSV_HEADER_RE.match(first_line):
        return "peaks-csv"
    raise SpectrumError(
        "UNSUPPORTED_INPUT",
        f"'{path.name}' is neither mzML nor a peak CSV with 'mz,intensity' columns "
        f"(first line: {first_line[:80]!r}).",
    )


# --------------------------------------------------------------------------- #
# Peak CSV (two columns: mz, intensity)
# --------------------------------------------------------------------------- #


def read_peak_csv(path: pathlib.Path) -> Spectrum:
    """Read a two-column peak CSV."""

    mz: list[float] = []
    intensity: list[float] = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if header is None:
            raise SpectrumError("EMPTY_CSV", f"'{path.name}' is empty")
        normalized = [cell.strip().lower() for cell in header]
        try:
            mz_index = next(i for i, name in enumerate(normalized) if name in {"mz", "m/z", "mass"})
            int_index = next(
                i for i, name in enumerate(normalized)
                if name in {"intensity", "abundance", "i"}
            )
        except StopIteration as error:
            raise SpectrumError(
                "CSV_COLUMNS",
                f"'{path.name}' needs m/z and intensity columns; header was {header!r}",
            ) from error

        for row in reader:
            if not row or len(row) <= max(mz_index, int_index):
                continue
            try:
                mz.append(float(row[mz_index]))
                intensity.append(float(row[int_index]))
            except ValueError:
                continue

    if not mz:
        raise SpectrumError("NO_PEAKS", f"'{path.name}' contains no usable peaks")
    return Spectrum(mz=mz, intensity=intensity, source=str(path), retention_time_min=_rt_from_name(path))


def _rt_from_name(path: pathlib.Path) -> float | None:
    """Recover the retention time encoded in a spectrum CSV filename."""

    match = re.search(r"rt([0-9]+(?:\.[0-9]+)?)min", path.name, re.IGNORECASE)
    return float(match.group(1)) if match else None


# --------------------------------------------------------------------------- #
# mzML
# --------------------------------------------------------------------------- #


def _import_pymzml() -> Any:
    try:
        import pymzml  # noqa: PLC0415 - optional dependency, probed at call time
    except ImportError as error:  # pragma: no cover - depends on the deployment
        raise SpectrumError(
            "PYMZML_MISSING",
            "reading mzML needs pymzML in the worker's interpreter; "
            "install it into the plugin's .venv (see README).",
        ) from error
    return pymzml


#: cvParam accessions the precursor and polarity readers rely on.
_SELECTED_ION_MZ = "MS:1000744"
_ISOLATION_WINDOW_TARGET_MZ = "MS:1000827"
_POSITIVE_SCAN = "MS:1000130"
_NEGATIVE_SCAN = "MS:1000129"


def _precursor_of(spectrum: Any) -> float | None:
    """Best-effort precursor m/z from a pymzml spectrum object.

    The order of the attempts matters. ``spectrum.precursors`` is tried **last**,
    because it requires every ``<precursor>`` element to carry a ``spectrumRef``
    attribute and raises ``TypeError`` when one does not: msconvert records only
    ``isolationWindow`` and ``selectedIonList`` for a data-dependent MS/MS scan, so
    on Agilent output that path raises rather than returning nothing, and a
    ``precursors``-first implementation can never reach its own fallback.
    ``selected_precursors`` needs no ``spectrumRef`` and is asked first.

    A missing value stays ``None`` rather than becoming a guess.
    """

    # 1. selected_precursors: no spectrumRef required, so msconvert output works.
    try:
        selected = spectrum.selected_precursors
    except Exception:  # noqa: BLE001 - pymzml raises assorted types on odd files
        selected = None
    for item in selected or []:
        value = item.get("mz") if isinstance(item, dict) else None
        if isinstance(value, (int, float)) and value > 0:
            return float(value)

    # 2. The cvParams themselves: selected ion m/z, degrading to the isolation
    #    window target, which is the best remaining statement of intent.
    try:
        element = spectrum.element
    except Exception:  # noqa: BLE001
        element = None
    if element is not None:
        window_target: float | None = None
        for cv in element.iter():
            try:
                number = float(cv.get("value"))
            except (TypeError, ValueError):
                continue
            accession = cv.get("accession")
            if accession == _SELECTED_ION_MZ:
                return number
            if accession == _ISOLATION_WINDOW_TARGET_MZ and window_target is None:
                window_target = number
        if window_target is not None:
            return window_target

    # 3. The original path, kept as a last resort: it works on files whose
    #    precursors carry spectrumRef, and raises (caught here) on those that do not.
    try:
        precursor_list = spectrum.precursors
    except Exception:  # noqa: BLE001 - pymzml raises assorted types on odd files
        precursor_list = None
    if precursor_list:
        first = precursor_list[0]
        for attribute in ("selected_ion_mz", "selected_ion_m_z", "mz", "target_mz"):
            value = getattr(first, attribute, None)
            if callable(value):
                try:
                    value = value()
                except Exception:  # noqa: BLE001
                    value = None
            if isinstance(value, (int, float)) and value > 0:
                return float(value)
        for attribute in ("selected_ion_mz", "mz", "target_mz"):
            value = getattr(first, attribute, None)
            if isinstance(value, (int, float)) and value > 0:
                return float(value)
    # Some files only carry the isolation window target.
    try:
        for item in spectrum.get("precursorList", {}).get("precursor", []):
            ions = item.get("selectedIonList", {}).get("selectedIon", [])
            for ion in ions:
                value = ion.get("selected ion m/z")
                if value is not None:
                    return float(value)
    except Exception:  # noqa: BLE001
        pass
    return None


def _polarity_of(spectrum: Any) -> str | None:
    """Acquisition polarity as the file states it, or None when it does not.

    This is read rather than assumed: the adduct an analysis uses is a property of
    the acquisition, and inferring it from a library entry's name has already
    produced one wrong interpretation of a real run.
    """

    try:
        element = spectrum.element
    except Exception:  # noqa: BLE001
        element = None
    if element is None:
        return None
    for cv in element.iter():
        accession = cv.get("accession")
        if accession == _POSITIVE_SCAN:
            return "positive"
        if accession == _NEGATIVE_SCAN:
            return "negative"
    return None


def _integer_id_of(spectrum: Any) -> int | None:
    """The native id as the integer pymzML accepts as a subscript, or None.

    The id is a string in an indexed mzML, so it is converted here once, at index
    time, where a failure is still attributable to one spectrum rather than to
    whatever the caller asked for.
    """

    try:
        return int(getattr(spectrum, "ID"))
    except (TypeError, ValueError):
        return None


def build_scan_index(path: pathlib.Path) -> tuple[ScanIndex, Any]:
    """One pass over an mzML file: retention times, ms levels, precursors.

    Returns the index and the live reader handle; the caller closes it.
    """

    pymzml = _import_pymzml()
    reader = pymzml.run.Reader(str(path), build_index_from_scratch=False)
    times: list[float] = []
    levels: list[int] = []
    precursors: list[float | None] = []
    ids: list[int | None] = []
    polarities: list[str | None] = []
    for spectrum in reader:
        level = getattr(spectrum, "ms_level", None)
        level = int(level) if isinstance(level, (int, float)) and level >= 1 else 1
        times.append(_retention_time_of(spectrum))
        levels.append(level)
        precursors.append(_precursor_of(spectrum) if level >= 2 else None)
        ids.append(_integer_id_of(spectrum))
        polarities.append(_polarity_of(spectrum))
    return ScanIndex(times, levels, precursors, ids, polarities), reader


def _read_peaks(spectrum: Any) -> tuple[list[float], list[float]]:
    """Peaks of one pymzml spectrum as plain lists.

    Uses the ``mz`` / ``i`` array accessors. Going through ``spectrum.peaks(...)`` instead
    returned a different peak list for the same scan (179 vs 152 peaks on a reference
    file), and two readers that disagree about a spectrum's peaks is a defect waiting to
    be blamed on the search.
    """

    mz_values = getattr(spectrum, "mz", None)
    intensity_values = getattr(spectrum, "i", None)
    if mz_values is None or intensity_values is None:
        raise SpectrumError("NO_PEAKS", "the spectrum exposes no mz/i arrays")
    if len(mz_values) != len(intensity_values):
        raise SpectrumError(
            "MALFORMED_SPECTRUM",
            f"spectrum {getattr(spectrum, 'ID', '?')} has {len(mz_values)} m/z values "
            f"but {len(intensity_values)} intensities",
        )
    return [float(v) for v in mz_values], [float(v) for v in intensity_values]


def _retention_time_of(spectrum: Any) -> float:
    """Retention time in minutes, or NaN when the file does not record one.

    pymzml exposes ``scan_time`` as a ``(value, unit)`` tuple and
    ``scan_time_in_minutes()`` as a convenience; both are tried because a missing
    time must degrade to NaN (which selection handles) rather than crash the read.
    """

    minutes = getattr(spectrum, "scan_time_in_minutes", None)
    if callable(minutes):
        try:
            value = minutes()
            if isinstance(value, (int, float)):
                return float(value)
        except Exception:  # noqa: BLE001 - pymzml raises assorted types on odd files
            pass

    scan_time = getattr(spectrum, "scan_time", None)
    if callable(scan_time):
        try:
            scan_time = scan_time()
        except Exception:  # noqa: BLE001
            scan_time = None
    if isinstance(scan_time, tuple) and scan_time:
        value, unit = scan_time[0], (scan_time[1] if len(scan_time) > 1 else "minute")
        if isinstance(value, (int, float)):
            factor = _MINUTES_PER_UNIT.get(str(unit).lower(), 1.0)
            return float(value) * factor
    if isinstance(scan_time, (int, float)):
        return float(scan_time)

    try:
        value = spectrum["scan start time"]
        if isinstance(value, (int, float)):
            return float(value)
    except Exception:  # noqa: BLE001
        pass
    return float("nan")


#: Unit conversions for the retention-time accessors above.
_MINUTES_PER_UNIT = {
    "minute": 1.0,
    "minutes": 1.0,
    "min": 1.0,
    "second": 1.0 / 60.0,
    "seconds": 1.0 / 60.0,
    "sec": 1.0 / 60.0,
}


# --------------------------------------------------------------------------- #
# Selection
# --------------------------------------------------------------------------- #


def _filter_peaks(
    mz: Sequence[float],
    intensity: Sequence[float],
    *,
    mz_min: float | None,
    mz_max: float | None,
    min_intensity: float | None,
) -> tuple[list[float], list[float]]:
    kept_mz: list[float] = []
    kept_intensity: list[float] = []
    for value, weight in zip(mz, intensity):
        if mz_min is not None and value < mz_min:
            continue
        if mz_max is not None and value > mz_max:
            continue
        if min_intensity is not None and weight < min_intensity:
            continue
        kept_mz.append(value)
        kept_intensity.append(weight)
    return kept_mz, kept_intensity


def _relative_cut(
    mz: Sequence[float],
    intensity: Sequence[float],
    min_relative_percent: float | None,
) -> tuple[list[float], list[float], int]:
    """Drop peaks below a percentage of the base peak. Returns kept peaks and count dropped."""

    if min_relative_percent is None or min_relative_percent <= 0 or not intensity:
        return list(mz), list(intensity), 0
    base = max(intensity)
    if base <= 0:
        return list(mz), list(intensity), 0
    threshold = base * min_relative_percent / 100.0
    kept = [(v, w) for v, w in zip(mz, intensity) if w >= threshold]
    dropped = len(mz) - len(kept)
    return [v for v, _ in kept], [w for _, w in kept], dropped


def merge_peaks(
    spectra: Iterable[tuple[Sequence[float], Sequence[float]]],
    tolerance_da: float,
    how: str = "sum",
) -> tuple[list[float], list[float]]:
    """Merge several peak lists into one, combining peaks within `tolerance_da`."""

    if how not in {"sum", "mean"}:
        raise SpectrumError("BAD_MERGE", f"merge must be 'sum' or 'mean', got {how!r}")
    if tolerance_da <= 0:
        raise SpectrumError("BAD_TOLERANCE", "merge tolerance must be positive")

    buckets: list[list[tuple[float, float]]] = []
    for mz_values, intensities in spectra:
        for value, weight in zip(mz_values, intensities):
            placed = False
            for bucket in buckets:
                if abs(bucket[0][0] - value) <= tolerance_da:
                    bucket.append((value, weight))
                    placed = True
                    break
            if not placed:
                buckets.append([(value, weight)])

    merged: list[tuple[float, float]] = []
    for bucket in buckets:
        if how == "sum":
            weight = sum(w for _, w in bucket)
        else:
            weight = sum(w for _, w in bucket) / len(bucket)
        # Represent the peak by its intensity-weighted mean m/z, which keeps the
        # value inside the merged cluster instead of snapping to the first member.
        total = sum(w for _, w in bucket)
        centre = (
            sum(v * w for v, w in bucket) / total if total > 0
            else sum(v for v, _ in bucket) / len(bucket)
        )
        merged.append((centre, weight))
    merged.sort(key=lambda pair: pair[0])
    return [v for v, _ in merged], [w for _, w in merged]


def nearest_index(times: Sequence[float], target: float) -> int:
    """Index of the retention time closest to `target`.

    Non-finite entries (a file whose scans carry no retention time) are skipped
    rather than compared: ``abs(nan - t) < d`` is always False, so a NaN would
    otherwise pin the result to index 0 and report a bogus distance.
    """

    if not times:
        raise SpectrumError("NO_SCANS", "the file contains no spectra")
    best = -1
    best_distance = float("inf")
    for index, time in enumerate(times):
        if time != time:  # NaN
            continue
        distance = abs(time - target)
        if distance < best_distance:
            best, best_distance = index, distance
    if best < 0:
        raise SpectrumError(
            "NO_RETENTION_TIMES",
            "none of the scans in this file carries a retention time, so a retention "
            "time cannot be matched; pass a peak CSV instead",
        )
    return best


def apex_index(
    times: Sequence[float],
    total_intensity: Sequence[float],
    target: float,
    half_window: float,
) -> int:
    """Index of the most intense scan within `half_window` minutes of `target`."""

    candidates = [
        index for index, time in enumerate(times)
        if abs(time - target) <= half_window and time == time  # NaN-safe
    ]
    if not candidates:
        raise SpectrumError(
            "EMPTY_WINDOW",
            f"no scan within {half_window} min of {target} min",
        )
    return max(candidates, key=lambda index: total_intensity[index])


def select_spectrum(
    path: pathlib.Path,
    *,
    mode: str = "nearest",
    retention_time_min: float | None = None,
    window_min: float = 0.05,
    ms_level: int | None = None,
    mz_min: float | None = None,
    mz_max: float | None = None,
    min_intensity: float | None = None,
    min_relative_percent: float | None = None,
    merge: str = "sum",
    merge_tolerance: float = 0.01,
    max_rt_distance_min: float = DEFAULT_MAX_RT_DISTANCE_MIN,
) -> Spectrum:
    """Produce the single spectrum a search will submit.

    ``mode`` is one of:

    * ``nearest`` — the closest scan to ``retention_time_min``;
    * ``apex`` — the most intense scan within ``window_min`` of it (steadier than
      a hand-picked retention time);
    * ``window`` — every scan in the window merged into one spectrum.

    For a peak CSV only ``nearest`` applies: the file already holds one spectrum.
    """

    if mode not in {"nearest", "apex", "window"}:
        raise SpectrumError("BAD_MODE", f"scanMode must be nearest, apex or window; got {mode!r}")

    kind = detect_kind(path)
    if kind == "peaks-csv":
        if mode != "nearest":
            raise SpectrumError(
                "MODE_UNSUPPORTED",
                f"'{path.name}' is a single peak CSV, so only mode='nearest' applies",
            )
        spectrum = read_peak_csv(path)
        mz, intensity = _filter_peaks(
            spectrum.mz, spectrum.intensity,
            mz_min=mz_min, mz_max=mz_max, min_intensity=min_intensity,
        )
        mz, intensity, dropped = _relative_cut(mz, intensity, min_relative_percent)
        if dropped:
            spectrum.warnings.append(f"{dropped} peaks below {min_relative_percent}% of base peak were dropped")
        if not mz:
            raise SpectrumError("EMPTY_AFTER_FILTER", "every peak was removed by the filters")
        spectrum.mz, spectrum.intensity = mz, intensity
        return spectrum

    # ---- mzML -------------------------------------------------------------
    if retention_time_min is None:
        raise SpectrumError(
            "NO_RETENTION_TIME",
            f"reading '{path.name}' needs retentionTimeMin (mzML holds a whole run)",
        )

    index, reader = build_scan_index(path)
    try:
        times = index.emission_times
        if ms_level is not None:
            wanted = [i for i, level in enumerate(index.ms_levels) if level == ms_level]
            if not wanted:
                available = sorted(set(index.ms_levels))
                raise SpectrumError(
                    "NO_MS_LEVEL",
                    f"no MS{ms_level} scans in '{path.name}'; available levels: {available}",
                )
            restricted_times = [times[i] for i in wanted]
        else:
            wanted = list(range(len(times)))
            restricted_times = list(times)

        if mode == "nearest":
            local = nearest_index(restricted_times, retention_time_min)
            chosen = [wanted[local]]
        else:
            totals = []
            for global_index in wanted:
                spectrum = _spectrum_at(reader, global_index, index.spectrum_ids)
                peaks_mz, peaks_intensity = _read_peaks(spectrum)
                totals.append(sum(peaks_intensity))
            local = apex_index(restricted_times, totals, retention_time_min, window_min)
            if mode == "apex":
                chosen = [wanted[local]]
            else:
                chosen = [
                    wanted[i] for i, time in enumerate(restricted_times)
                    if abs(time - retention_time_min) <= window_min
                ]
                # Averaging a window is only meaningful over consecutive scans of the
                # same species. Merging different ms levels would build a spectrum that
                # was never acquired — a chimera of precursor and product ions — and a
                # library search on it can return a confident, meaningless hit. Refuse,
                # and name the levels so the caller can pass readMsLevel.
                window_levels = sorted({index.ms_levels[i] for i in chosen})
                if len(window_levels) > 1:
                    raise SpectrumError(
                        "MIXED_MS_LEVEL_WINDOW",
                        f"the {window_min} min window around {retention_time_min} min spans MS "
                        f"levels {window_levels}; merging them would build a spectrum that was "
                        "never acquired. Pass readMsLevel to pick one (e.g. readMsLevel=2 for "
                        "product-ion scans), or narrow windowMin.",
                    )

        distance = abs(restricted_times[local] - retention_time_min)
        warnings: list[str] = []
        if distance != distance:  # NaN: the chosen scan has no retention time
            warnings.append(
                "the selected scan records no retention time, so the match to the requested "
                f"{retention_time_min} min could not be verified"
            )
        elif distance > max_rt_distance_min:
            warnings.append(
                f"closest scan is {distance:.3f} min from the requested {retention_time_min} min; "
                "check that this is the right run and retention time"
            )

        if mode == "window":
            peak_lists = []
            precursor: float | None = None
            for global_index in chosen:
                spectrum = _spectrum_at(reader, global_index, index.spectrum_ids)
                peaks_mz, peaks_intensity = _read_peaks(spectrum)
                peak_lists.append((peaks_mz, peaks_intensity))
                if precursor is None and index.precursor_mz[global_index] is not None:
                    precursor = index.precursor_mz[global_index]
            mz, intensity = merge_peaks(peak_lists, merge_tolerance, merge)
            used_rt = restricted_times[local]
            scans_used = len(chosen)
            # The refusal above guarantees every chosen scan shares this level.
            used_levels = window_levels
            level = window_levels[0]
        else:
            global_index = chosen[0]
            spectrum = _spectrum_at(reader, global_index, index.spectrum_ids)
            mz, intensity = _read_peaks(spectrum)
            precursor = index.precursor_mz[global_index]
            level = index.ms_levels[global_index]
            used_levels = [level]
            used_rt = times[global_index]
            scans_used = 1

        mz, intensity = _filter_peaks(
            mz, intensity, mz_min=mz_min, mz_max=mz_max, min_intensity=min_intensity,
        )
        mz, intensity, dropped = _relative_cut(mz, intensity, min_relative_percent)
        if dropped:
            warnings.append(f"{dropped} peaks below {min_relative_percent}% of base peak were dropped")
        if not mz:
            raise SpectrumError("EMPTY_AFTER_FILTER", "every peak was removed by the filters")

        if level >= 2 and precursor is None:
            warnings.append(
                "this is an MS2 scan but the file records no precursor m/z; "
                "a Tandem search needs one, so pass precursorMz explicitly"
            )

        # Polarity is a property of the scan that was chosen; every scan in a run
        # normally shares it, and the first of the selection represents the query.
        polarity = index.polarities[chosen[0]] if chosen else None
        file_ms1 = sum(1 for level in index.ms_levels if level == 1)
        file_ms2 = sum(1 for level in index.ms_levels if level >= 2)

        return Spectrum(
            mz=mz,
            intensity=intensity,
            ms_level=level,
            ms_levels=used_levels,
            retention_time_min=used_rt,
            precursor_mz=precursor,
            precursor_source="file" if precursor is not None else None,
            polarity=polarity,
            file_ms1_count=file_ms1,
            file_ms2_count=file_ms2,
            source=str(path),
            warnings=warnings + ([f"merged {scans_used} scans"] if mode == "window" else []),
        )
    finally:
        close = getattr(reader, "close", None)
        if callable(close):
            close()


def _spectrum_at(reader: Any, index: int, spectrum_ids: Sequence[int | None]) -> Any:
    """Fetch the spectrum at **position** `index` from an open reader.

    pymzML's integer subscript is the spectrum's native id, not its position, and
    the two are different coordinate systems: the id sequence is not contiguous,
    because ProteoWizard writes the vendor scan number (``2736, 3744, 4753, ...``).
    Subscripting with a position therefore fails on a perfectly healthy file with
    ``Spectrum ID should be between A and B``, which reads like file corruption and
    sends the diagnosis in the wrong direction. The position is translated through
    the id recorded while indexing, and the translation's failure modes are named
    rather than left as pymzML's bare ``Exception``.
    """

    if index < 0 or index >= len(spectrum_ids):
        raise SpectrumError(
            "SCAN_INDEX_STALE",
            f"position {index} is outside the scan index, which holds "
            f"{len(spectrum_ids)} spectra",
        )
    identifier = spectrum_ids[index]
    if identifier is None:
        raise SpectrumError(
            "NON_NUMERIC_SPECTRUM_ID",
            f"the spectrum at position {index} has a native id this reader cannot use as "
            "an integer subscript; pass a peak CSV written by ms_spectrum instead",
        )
    try:
        return reader[identifier]
    except Exception as error:  # noqa: BLE001 - pymzml raises a bare Exception here
        raise SpectrumError(
            "SPECTRUM_READ_FAILED",
            f"could not read spectrum ID {identifier} (position {index}) from the mzML: "
            f"{error}",
        ) from error
