"""Worker operations.

The split between this module and the Node layer is deliberate and load-bearing:

* **Python computes and writes inside the session workspace** — it selects the
  spectrum, writes the MSP query, parses NIST's result file, and writes the hit
  table and report.
* **Node owns everything outside the workspace** — staging the two-level locator
  in the NIST runtime directory, launching ``nistms.exe``, waiting for
  ``SRCREADY.TXT``, and killing the tree on timeout.

The reason is measured, not stylistic: a Python child process does not inherit an
elevated token, so it can be denied a write that the plugin as a whole is allowed
to make. Keeping the outside-the-workspace writes in Node means an operation never
half-fails on permissions.

Every operation takes and returns plain JSON-able data. Errors are raised as
``OpError`` so the protocol layer can report a stable code.
"""

from __future__ import annotations

import datetime as _datetime
import hashlib
import json
import pathlib
from typing import Any

from nist_reader import msp as msp_module
from nist_reader import acquisition as acquisition_module
from nist_reader import inference as inference_module
from nist_reader import parse_result, preflight, spectrum as spectrum_module
from nist_reader import report as report_module

from . import __version__


class OpError(Exception):
    """A failure with a machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _require(args: dict[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    value = args.get(key)
    if value is None:
        raise OpError("MISSING_ARG", f"'{key}' is required")
    if not isinstance(value, kind):
        raise OpError("BAD_ARG", f"'{key}' must be {getattr(kind, '__name__', kind)}, got {type(value).__name__}")
    return value


def _optional(args: dict[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, kind):
        raise OpError("BAD_ARG", f"'{key}' must be {getattr(kind, '__name__', kind)}, got {type(value).__name__}")
    return value


def _path(args: dict[str, Any], key: str) -> pathlib.Path:
    return pathlib.Path(_require(args, key, str))


#: Per-process sequence, reset when the wall-clock second changes. The clock alone is not
#: enough: the run id prefixes every artifact of a run, and all of them are created
#: exclusively, so two runs inside one second would otherwise fight over one file name.
_run_sequence = 0
_run_sequence_second: str | None = None


def new_run_id(now: _datetime.datetime | None = None) -> str:
    """A short, sortable, per-process unique identifier for one search run."""

    global _run_sequence, _run_sequence_second
    moment = now or _datetime.datetime.now()
    second = moment.strftime("%Y%m%d-%H%M%S")
    if second != _run_sequence_second:
        _run_sequence, _run_sequence_second = 0, second
    _run_sequence += 1
    return f"r{second}-{moment.microsecond // 1000:03d}-{_run_sequence:03d}"


def _conflict(path: pathlib.Path) -> OpError:
    """The error for an artifact whose name is already taken.

    A run id is generated unique, so an existing artifact means the id was reused — a
    caller-supplied value, or a second process sharing the output directory. Nothing was
    written, and saying so matters: the earlier run's evidence is still intact, and an
    error that merely named the path would read as though it had been replaced.
    """

    return OpError(
        "RUN_ID_CONFLICT",
        f"'{path}' already exists, so this run would replace another run's artifact. "
        "Nothing was overwritten: run ids are generated unique, so this means a "
        "caller-supplied runId was reused, or two processes share one output directory. "
        "Re-run to get a new id.",
    )


def _check_run_id(run_id: str) -> None:
    """Refuse a run id that is not a plain file name.

    The id becomes the artifact file names, so a path separator in it would write outside
    the run's own directory.
    """

    if run_id in {"", ".", ".."} or pathlib.PurePath(run_id).name != run_id:
        raise OpError("BAD_RUN_ID", f"runId must be a plain file name, got {run_id!r}")


#: How many of the strongest peaks are quoted in the report and the tool result. The full
#: peak list is never quoted — it is the input file, and its path is in the snapshot.
QUOTED_PEAKS = 10


def _run_layout(scratch_dir: pathlib.Path, run_id: str) -> dict[str, pathlib.Path]:
    """Where one run's files go, relative to the call's output directory.

    ``scratch_dir`` **is** this plugin's own directory: the tool layer resolves it to
    ``<session workspace>/output/dsh-nist`` and passes it as ``scratchDir``. So it is used as the
    artifact root directly, and a plugin-named level is deliberately absent — adding one would
    produce ``output/dsh-nist/nist/...`` and write this plugin's name twice.
    """
    return {
        "root": scratch_dir,
        "queries": scratch_dir / "queries" / f"{run_id}.msp",
        "hits": scratch_dir / "hits" / f"{run_id}.hits.csv",
        "reports": scratch_dir / "reports" / f"{run_id}.report.md",
        "snapshots": scratch_dir / "logs" / f"{run_id}.snapshot.json",
        "results": scratch_dir / "logs" / f"{run_id}.SRCRESLT.txt",
    }


# --------------------------------------------------------------------------- #
# ping
# --------------------------------------------------------------------------- #


def op_ping(args: dict[str, Any]) -> dict[str, Any]:
    """Handshake: prove the worker is alive and report its abilities."""

    abilities = {"pymzml": False, "version": __version__}
    try:
        import pymzml  # noqa: PLC0415

        abilities["pymzml"] = True
        abilities["pymzmlVersion"] = getattr(pymzml, "__version__", "unknown")
    except ImportError:
        abilities["pymzmlNote"] = "mzML input will fail; peak CSV input still works"
    return abilities


# --------------------------------------------------------------------------- #
# preflight
# --------------------------------------------------------------------------- #


def op_preflight(args: dict[str, Any]) -> dict[str, Any]:
    """Environment report. Never repairs anything."""

    library_dirs = _require(args, "libraryDirs", list)
    win_ini = args.get("winIni")
    result = preflight.check_environment(
        program_path=_path(args, "programPath"),
        work_dir=_path(args, "workDir"),
        ini_path=_path(args, "iniPath"),
        library_dirs=[pathlib.Path(str(item)) for item in library_dirs],
        spectrum_type=_require(args, "spectrumType", str),
        requested_hits=int(_require(args, "topN", int)),
        win_ini=pathlib.Path(str(win_ini)) if isinstance(win_ini, str) else None,
        work_dir_writable=args.get("workDirWritable"),
        work_dir_probe_error=args.get("workDirProbeError"),
        profile_name=args.get("profileName") if isinstance(args.get("profileName"), str) else None,
        runtime_dir=args.get("runtimeDir") if isinstance(args.get("runtimeDir"), str) else None,
        library_family=args.get("libraryFamily") if isinstance(args.get("libraryFamily"), str) else None,
        self_search_in_progress=args.get("selfSearchInProgress") is True,
    )
    return result.as_dict()


# --------------------------------------------------------------------------- #
# prepareQuery
# --------------------------------------------------------------------------- #


#: One peak carries no fragmentation pattern at all. A selected-reaction-monitoring (or SIM)
#: acquisition records exactly one product ion per scan, so a library search on such a scan can
#: only return a confident-looking "no hits" — the guard below turns that into a refusal.
SINGLE_PEAK_LIMIT = 1

#: 2-4 peaks are weak, not meaningless: a legitimately sparse EI spectrum exists, so this band
#: asks for an explicit ``allowSparse=true`` rather than being refused outright. The boundary is
#: "does a match factor have anything to work with", not a tuning knob.
SPARSE_PEAK_LIMIT = 4


def _load_method_snapshot(value: str) -> dict[str, Any]:
    """Read the ``method.json`` an upstream converter wrote and fingerprint it.

    mzML carries no LC method: the gradient / column / autosampler record lives in the
    vendor ``.d`` and, next to a converted file, in ``<stem>.method.json`` (written by the
    upstream converter). A NIST report that cites the method therefore has to point at
    **that file** and at its digest — otherwise "which method did this spectrum come from"
    is unanswerable from the archive.

    The snapshot is read, not trusted: a missing file, an unreadable one, or one without a
    ``method`` object is refused by name rather than silently attached as ``{}``.
    """

    path = pathlib.Path(value).expanduser()
    if not path.is_file():
        raise OpError("METHOD_SNAPSHOT_MISSING", f"methodJson '{path}' does not exist")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise OpError(
            "METHOD_SNAPSHOT_UNREADABLE",
            f"methodJson '{path}' could not be read: {type(error).__name__}: {error}",
        ) from error
    method = payload.get("method") if isinstance(payload, dict) else None
    if not isinstance(method, dict):
        raise OpError(
            "METHOD_SNAPSHOT_UNREADABLE",
            f"methodJson '{path}' has no 'method' object; it is not a method snapshot written by a converter",
        )

    provenance = method.get("provenance")
    files: dict[str, str] = {}
    if isinstance(provenance, dict):
        for name, entry in provenance.items():
            if isinstance(entry, dict) and entry.get("sha256"):
                files[str(name)] = str(entry["sha256"])
    identity = method.get("identity")
    identity = identity if isinstance(identity, dict) else {}

    return {
        "path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "methodStatus": method.get("status"),
        "msStatus": method.get("msStatus"),
        "gcStatus": method.get("gcStatus"),
        "directory": method.get("directory"),
        "identityName": identity.get("name"),
        "files": files,
    }


def sparse_spectrum_reason(peak_count: int) -> str | None:
    """``'single'`` / ``'sparse'`` when the query is too thin for a library match, else None.

    ``peak_count`` is the count of the spectrum that would **actually be submitted** — after
    ``minRelativePercent`` and after the peak budget dropped the weakest peaks — because a
    threshold applied to the raw peak list would complain about peaks NIST never sees.
    """

    if peak_count <= SINGLE_PEAK_LIMIT:
        return "single"
    if peak_count <= SPARSE_PEAK_LIMIT:
        return "sparse"
    return None


def _sparse_message(reason: str, peak_count: int) -> str:
    """The refusal an operator can act on: what is wrong, why it cannot be searched, how out."""

    if reason == "single":
        return (
            "the selected spectrum holds a single peak, so there is no fragmentation pattern to "
            "match against a library: a library search needs several fragment ions. Measuring one "
            "product ion is what selected-reaction monitoring does, and that is quantified by its "
            "transition rather than looked up in a library. Pass allowSparse=true to submit it "
            "anyway, or select a scan that holds a full product-ion spectrum."
        )
    counted = f"{peak_count} peaks"
    return (
        f"the selected spectrum holds only {counted} after filtering and the peak budget, which is "
        "too sparse for a library match to mean anything. Pass allowSparse=true to submit it anyway."
    )


def op_prepare_query(args: dict[str, Any]) -> dict[str, Any]:
    """Select the spectrum, write the MSP query, and describe the run."""

    source = _path(args, "source")
    if not source.exists():
        raise OpError("SOURCE_MISSING", f"'{source}' does not exist")

    # Fail fast on a bad method snapshot: it is an extra archive reference, not part of the
    # spectrum selection, and a run refused for it must not leave a query behind.
    method_json = _optional(args, "methodJson", str)
    method_snapshot = _load_method_snapshot(method_json) if method_json else None

    # Read once: `detect_kind` inspects the file head, and the snapshot needs the same
    # answer the level guard below reasons about.
    source_kind = spectrum_module.detect_kind(source)

    scratch_dir = _path(args, "scratchDir")
    requested_type = _require(args, "spectrumType", str)
    if requested_type not in {"ei", "msms", "auto"}:
        raise OpError(
            "BAD_SPECTRUM_TYPE",
            f"spectrumType must be 'ei', 'msms' or 'auto', got {requested_type!r}",
        )
    spectrum_type = requested_type

    precursor_from_args = _optional(args, "precursorMz", (int, float))
    supplied_run_id = _optional(args, "runId", str) or None
    if supplied_run_id is not None:
        _check_run_id(supplied_run_id)
    run_id = supplied_run_id or new_run_id()
    layout = _run_layout(scratch_dir, run_id)

    # Resolve every selection and filtering parameter ONCE, into the values that will
    # actually be used. They are then both applied and recorded, so the snapshot cannot
    # drift from the run it describes — which is the whole point of the snapshot
    # (README: "没有这一节，同样的结果无法解释也无法复现"). Defaults live here only.
    mode = args.get("scanMode", "nearest")
    requested_retention_time = _optional(args, "retentionTimeMin", (int, float))
    window_min = float(args.get("windowMin", 0.05))
    ms_level = _optional(args, "readMsLevel", int)
    mz_min = _optional(args, "mzMin", (int, float))
    mz_max = _optional(args, "mzMax", (int, float))
    min_intensity = _optional(args, "minIntensity", (int, float))
    min_relative_percent = _optional(args, "minRelativePercent", (int, float))
    merge = args.get("merge", "sum")
    merge_tolerance = float(args.get("mergeTolerance", 0.01))
    peak_budget_bytes = int(args.get("peakBudgetBytes", msp_module.DEFAULT_PEAK_BUDGET_BYTES))

    # Two explicit escapes, both defaulting to "no":
    # * `allowSparse` is the caller saying "submit this thin spectrum anyway";
    # * `preview` is a dry run asking to see the decision it would refuse on. It must not
    #   pretend the spectrum is searchable — the warning that comes with it says it would be
    #   refused, and nothing is submitted either way.
    allow_sparse = args.get("allowSparse") is True
    preview = args.get("preview") is True

    try:
        selected = spectrum_module.select_spectrum(
            source,
            mode=mode,
            retention_time_min=requested_retention_time,
            window_min=window_min,
            ms_level=ms_level,
            mz_min=mz_min,
            mz_max=mz_max,
            min_intensity=min_intensity,
            min_relative_percent=min_relative_percent,
            merge=merge,
            merge_tolerance=merge_tolerance,
        )
    except spectrum_module.SpectrumError as error:
        raise OpError(error.code, error.message) from error

    warnings = list(selected.warnings)

    # The acquisition metadata is read for **every** search, not only for `auto`: it costs
    # one header parse, and a report that omits the instrument makes the run harder to
    # interpret afterwards. The decision below still only happens for `auto`.
    acquisition = (
        acquisition_module.read_acquisition(source)
        if source_kind == "mzml"
        else acquisition_module.Acquisition(
            error="a single-spectrum peak CSV records no acquisition metadata",
            not_applicable=True,
        )
    )

    # Auto selection: decide the spectrum type from the file's own acquisition metadata.
    # The decision is made here because the selected scan is what it needs; a refusal
    # happens before the query is written. `precursorMz` may fill a missing MS2
    # precursor, but it never turns an MS1 scan into an MS2 one.
    inference = None
    if requested_type == "auto":
        supplied_precursor = float(precursor_from_args) if precursor_from_args is not None else None
        scan_facts = inference_module.ScanFacts(
            ms_level=selected.ms_level,
            precursor_mz=selected.precursor_mz if selected.precursor_mz is not None else supplied_precursor,
            retention_time_min=selected.retention_time_min,
        )
        inference = inference_module.infer(
            acquisition,
            scan_facts,
            file_ms1=selected.file_ms1_count,
            file_ms2=selected.file_ms2_count,
        )
        if inference.spectrum_type is None:
            raise OpError(
                inference.code or "INFERENCE_REFUSED",
                inference_module.refusal_message(inference),
            )
        spectrum_type = inference.spectrum_type

    # A Tandem match is a match against product-ion spectra, so an MS1 selection cannot be
    # the query: it carries no fragmentation, and a search on it returns confident nonsense
    # (measured: an MS1 scan submitted with an explicit precursorMz came back as
    # `Match 0 / Prob 50%`, with no warning). Refuse, and say how to fix it. A peak CSV
    # records no level at all — that cannot be verified, so it warns instead of failing
    # (an unverifiable level warns; a known-wrong one is refused).
    if spectrum_type == "msms":
        if selected.ms_level is None:
            warnings.append(
                "this input is a peak CSV, which records no ms level; a Tandem search assumes "
                "the spectrum came from an MS2 scan and cannot verify it"
            )
        elif selected.ms_level < 2:
            raise OpError(
                "MS_LEVEL_NOT_MS2",
                f"an MS/MS search needs an MS2 (or higher) scan, but the selection is "
                f"MS{selected.ms_level} (sourceKind={source_kind}, "
                f"scanMode={mode}, "
                f"retentionTimeMin={selected.retention_time_min}). Pass readMsLevel=2, or select the "
                "retention time of a product-ion scan.",
            )

    # A Tandem search needs a precursor. Reading it from the file is preferred; an
    # explicit argument overrides; a guess is never made. Which of the two supplied
    # the value is recorded, because a precursor of unknown origin makes the result
    # unexplainable after the fact.
    if precursor_from_args is not None:
        precursor = float(precursor_from_args)
        precursor_source = "argument"
    else:
        precursor = selected.precursor_mz
        precursor_source = "file" if precursor is not None else None
    if spectrum_type == "msms" and precursor is None:
        raise OpError(
            "NO_PRECURSOR",
            "an MS/MS search needs the precursor m/z, and neither the input file nor the "
            "call supplied one. Pass precursorMz, or use a peak CSV produced from an MS2 scan.",
        )
    if spectrum_type == "ei" and precursor is not None:
        warnings.append(
            f"the input records a precursor ({precursor}); it is omitted from the query because "
            "an EI search must not carry one"
        )
        precursor = None

    name = args.get("name") or _default_name(source, selected)
    try:
        record, facts = msp_module.build_record(
            name=name,
            peaks=list(zip(selected.mz, selected.intensity)),
            precursor_mz=precursor,
            peak_budget_bytes=peak_budget_bytes,
        )
    except msp_module.MspError as error:
        raise OpError(error.code, error.message) from error

    if facts["peaksDroppedForBudget"]:
        warnings.append(
            f"{facts['peaksDroppedForBudget']} of the weakest peaks were dropped to fit NIST's "
            f"{peak_budget_bytes}-byte spectrum budget"
        )

    # A spectrum this thin cannot be matched against a library. Refuse **before** the query is
    # written: a refused run then leaves no MSP or snapshot that could be mistaken for one that
    # ran, and no NIST instance is ever started for it.
    peak_count = int(facts["peakCount"])
    sparse = sparse_spectrum_reason(peak_count)
    if sparse is not None:
        counted = f"{peak_count} peak" if peak_count == 1 else f"{peak_count} peaks"
        if allow_sparse:
            warnings.append(
                f"this spectrum holds only {counted}; it is submitted because allowSparse=true "
                "was passed"
            )
        elif preview:
            warnings.append(
                f"this spectrum holds only {counted}, so a real search would be refused with "
                "SPECTRUM_TOO_SPARSE; pass allowSparse=true to submit it (dry run: nothing was "
                "submitted)"
            )
        else:
            raise OpError("SPECTRUM_TOO_SPARSE", _sparse_message(sparse, peak_count))

    try:
        with report_module.open_new(layout["queries"], "ascii") as handle:
            handle.write(record)
    except report_module.ArtifactExists as error:
        raise _conflict(error.path) from error

    snapshot = {
        "runId": run_id,
        "createdAt": _datetime.datetime.now().isoformat(timespec="milliseconds"),
        "spectrumType": spectrum_type,
        "requestedSpectrumType": requested_type,
        "source": str(source),
        "sourceKind": source_kind,
        # Selection: what was asked for, and what was actually used. `retentionTimeMin`
        # keeps its name (the used scan's time) and `requestedRetentionTimeMin` is added so
        # an apex/window run can be reproduced from the report alone.
        "scanMode": mode,
        "requestedRetentionTimeMin": requested_retention_time,
        "retentionTimeMin": selected.retention_time_min,
        "readMsLevel": selected.ms_level,
        "msLevels": selected.ms_levels,
        "windowMin": window_min,
        "merge": merge,
        "mergeTolerance": merge_tolerance,
        # Filters, recorded as the values that were applied rather than only the ones the
        # caller happened to pass: two runs differing in one of these must not produce the
        # same snapshot.
        "mzMin": mz_min,
        "mzMax": mz_max,
        "minIntensity": min_intensity,
        "minRelativePercent": min_relative_percent,
        "precursorMz": precursor,
        "precursorSource": precursor_source,
        "polarity": selected.polarity,
        "name": name,
        "peakBudgetBytes": peak_budget_bytes,
        "peakCount": facts["peakCount"],
        # The escape is recorded even when it made no difference: "why was this thin spectrum
        # submitted" must be answerable from the snapshot alone.
        "allowSparse": allow_sparse,
        "peaksDroppedForBudget": facts["peaksDroppedForBudget"],
        "mzDecimals": facts["mzDecimals"],
        "recordBytes": facts["recordBytes"],
        "requestedTopN": args.get("topN"),
        # The profile is added by the tool layer (it is the preflight's report, and the
        # preflight runs after this operation), so no placeholder is written here: a
        # `{}` that is only sometimes overwritten is a silent-empty snapshot waiting to
        # happen, not a default.
    }
    if sparse is not None:
        snapshot["sparseSpectrum"] = {
            "reason": sparse,
            "peakCount": peak_count,
            "submitted": allow_sparse,
        }
    if preview:
        # A dry run writes a query, so the snapshot must say it was only a preview.
        snapshot["preview"] = True
    # The acquisition facts travel with both the query and the snapshot: the report reads
    # them from the query, and a snapshot that omitted them could not explain why the
    # evidence said what it said.
    snapshot["acquisition"] = acquisition.as_dict()
    if method_snapshot is not None:
        # The method record travels with the archive for the same reason the acquisition
        # facts do: a report that cites a method must let a reader find it.
        snapshot["methodSnapshot"] = method_snapshot
    if inference is not None:
        snapshot["inference"] = inference.as_dict()

    return {
        "runId": run_id,
        "queryPath": str(layout["queries"]),
        "hitsPath": str(layout["hits"]),
        "reportPath": str(layout["reports"]),
        "snapshotPath": str(layout["snapshots"]),
        "resultCopyPath": str(layout["results"]),
        "snapshot": snapshot,
        "inference": inference.as_dict() if inference is not None else None,
        "query": {
            "source": str(source),
            "spectrumType": spectrum_type,
            "requestedRetentionTimeMin": requested_retention_time,
            "retentionTimeMin": selected.retention_time_min,
            "scanMode": mode,
            "readMsLevel": selected.ms_level,
            "msLevels": selected.ms_levels,
            "precursorMz": precursor,
            "precursorSource": precursor_source,
            "polarity": selected.polarity,
            "peakCount": facts["peakCount"],
            "basePeakMz": selected.base_peak_mz,
            "basePeakIntensity": selected.base_peak_intensity,
            "acquisition": acquisition.as_dict(),
            **(
                {"methodSnapshot": method_snapshot}
                if method_snapshot is not None
                else {}
            ),
        },
        "topPeaks": [[mz, intensity] for mz, intensity in selected.top_peaks(QUOTED_PEAKS)],
        "warnings": warnings,
    }


def _default_name(source: pathlib.Path, selected: spectrum_module.Spectrum) -> str:
    """A traceable query name: file, retention time, scan-level.

    The level is ``?`` when the input cannot say (a peak CSV), rather than a number that
    would look measured.
    """

    parts = [source.stem or source.name]
    if selected.retention_time_min is not None and selected.retention_time_min == selected.retention_time_min:
        parts.append(f"RT{selected.retention_time_min:.4f}")
    parts.append(f"MS{selected.ms_level}" if selected.ms_level is not None else "MS?")
    return " ".join(parts)


# --------------------------------------------------------------------------- #
# finalize
# --------------------------------------------------------------------------- #


def op_finalize(args: dict[str, Any]) -> dict[str, Any]:
    """Parse the result file, then write the hit table and the report."""

    result_path = _path(args, "resultPath")
    if not result_path.exists():
        raise OpError("NO_RESULT_FILE", f"'{result_path}' does not exist")

    try:
        text = result_path.read_text(encoding="latin-1")
    except OSError as error:
        raise OpError("RESULT_UNREADABLE", f"cannot read '{result_path}': {error}") from error

    parsed = parse_result.parse_result(text)
    query = args.get("query") or {}
    snapshot = args.get("snapshot") or {}
    paths = args.get("paths") or {}
    warnings = list(args.get("warnings") or [])
    top_n = int(args.get("topN", 10))

    if not parsed.recognized:
        warnings.append(
            "the result file did not look like a NIST hit table; the automation may have failed "
            "before searching (check 'Automatic Search On' and the runtime profile)"
        )
    if parsed.unparsed:
        warnings.append(f"{len(parsed.unparsed)} line(s) of the result file were not understood")

    hits_path = pathlib.Path(paths["hits"]) if paths.get("hits") else None
    report_path = pathlib.Path(paths["report"]) if paths.get("report") else None
    raw_path = pathlib.Path(paths["resultCopy"]) if paths.get("resultCopy") else None

    # Archive NIST's own output FIRST. It is the evidence behind the report, and the
    # runtime directory copy is cleaned once the run is done — so if a later write fails,
    # this has to be the thing that survived, not the thing that was skipped. (Measured:
    # with the archive written last, a failing hit table left no archive at all, and the
    # tool layer then deleted the only remaining copy.)
    if raw_path is not None:
        try:
            report_module.write_text_file(text, raw_path)
        except report_module.ArtifactExists as error:
            raise _conflict(error.path) from error

    if hits_path is not None:
        try:
            report_module.write_hits_csv(parsed, hits_path)
        except report_module.ArtifactExists as error:
            raise _conflict(error.path) from error

    rendered = report_module.render_report(
        run_id=str(args.get("runId", "")),
        result=parsed,
        query=query,
        snapshot=snapshot,
        paths=paths,
        top_n=top_n,
        warnings=warnings,
        peak_list=[tuple(pair) for pair in args.get("topPeaks") or []],
    )
    if report_path is not None:
        try:
            report_module.write_report(rendered, report_path)
        except report_module.ArtifactExists as error:
            raise _conflict(error.path) from error

    if snapshot and args.get("snapshotPath"):
        snapshot_path = pathlib.Path(str(args["snapshotPath"]))
        try:
            with report_module.open_new(snapshot_path, "utf-8") as handle:
                handle.write(json.dumps(snapshot, ensure_ascii=False, indent=2))
        except report_module.ArtifactExists as error:
            raise _conflict(error.path) from error

    return {
        "runId": args.get("runId"),
        "summary": report_module.summarize(parsed, top_n),
        "paths": paths,
        "query": query,
        "warnings": warnings,
        "reportMarkdown": rendered if report_path is None else None,
    }


OPERATIONS = {
    "ping": op_ping,
    "preflight": op_preflight,
    "prepareQuery": op_prepare_query,
    "finalize": op_finalize,
}
