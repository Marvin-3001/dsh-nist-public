"""prepareQuery policy tests.

``nist_bridge/ops.py`` owns the search policy — which spectra may be submitted, which
precursors are accepted — and had no test file at all before this one. The cases below
pin the two decisions that were measured going wrong:

* an ``msms`` search submitted an MS1 spectrum and came back with a confident hit
  (``Match 0 / Prob 50%``) because an explicit ``precursorMz`` satisfied the only guard;
* a peak CSV's ms level was reported as ``1`` although a CSV records no level anywhere.

A level that cannot be verified warns; a level that is known to be wrong is refused.
"""

from __future__ import annotations

import datetime as _datetime
import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from nist_bridge import ops  # noqa: E402
from nist_reader.acquisition import Acquisition  # noqa: E402

#: The real-data pair is discovered by ``test_spectrum``, so the fixture search lives in
#: exactly one place. A missing fixture is a skip that says so, never a pass.
from test_spectrum import REAL_CSV, REAL_MZML, REAL_RT  # noqa: E402


def _pymzml_available() -> bool:
    try:
        import pymzml  # noqa: F401
    except ImportError:
        return False
    return True


class PrepareQueryPolicyTests(unittest.TestCase):
    def setUp(self):
        if REAL_MZML is None or not REAL_MZML.exists() or not _pymzml_available():
            self.skipTest("no real mzML fixture available (set DSH_NIST_REAL_DATA)")

    def _prepare(self, **overrides):
        """Run prepareQuery in a throwaway scratch directory."""

        with tempfile.TemporaryDirectory() as scratch:
            args = {
                "source": str(REAL_MZML),
                "spectrumType": "msms",
                "retentionTimeMin": REAL_RT,
                "precursorMz": 144.9825,
                "topN": 2,
                "scratchDir": scratch,
            }
            args.update(overrides)
            return ops.op_prepare_query(args)

    def test_an_msms_search_refuses_an_ms1_spectrum(self):
        # The exact shape that used to slip through: a Tandem search with an explicit
        # precursor, selecting an MS1 scan. The precursor must not be able to excuse it.
        with self.assertRaises(ops.OpError) as caught:
            self._prepare(readMsLevel=1)

        self.assertEqual(caught.exception.code, "MS_LEVEL_NOT_MS2")
        self.assertIn("MS1", caught.exception.message)
        self.assertIn("readMsLevel=2", caught.exception.message)
        self.assertIn("mzml", caught.exception.message)

    def test_an_msms_search_accepts_an_ms2_spectrum(self):
        prepared = self._prepare(readMsLevel=2)
        self.assertEqual(prepared["snapshot"]["readMsLevel"], 2)
        self.assertEqual(prepared["snapshot"]["msLevels"], [2])

    def test_an_ei_search_may_use_an_ms1_spectrum(self):
        # EI is a nominal-mass MS1 technique: refusing MS1 there would break the main
        # use of the plugin, so the guard must be scoped to msms.
        prepared = self._prepare(spectrumType="ei", readMsLevel=1, precursorMz=None)
        self.assertEqual(prepared["snapshot"]["readMsLevel"], 1)

    def test_a_peak_csv_warns_about_the_unknown_level_instead_of_failing(self):
        if REAL_CSV is None or not REAL_CSV.exists():
            self.skipTest(f"peak CSV missing: {REAL_CSV}")

        prepared = self._prepare(source=str(REAL_CSV), retentionTimeMin=None)

        self.assertIsNone(prepared["snapshot"]["readMsLevel"])
        self.assertEqual(prepared["snapshot"]["msLevels"], [])
        self.assertEqual(prepared["snapshot"]["sourceKind"], "peaks-csv")
        self.assertTrue(
            any("no ms level" in warning for warning in prepared["warnings"]),
            f"the unknown level must be warned about, got {prepared['warnings']}",
        )


class SnapshotReproducibilityTests(unittest.TestCase):
    """The snapshot is what makes a report explainable, so it must record the settings."""

    def setUp(self):
        if REAL_MZML is None or not REAL_MZML.exists() or not _pymzml_available():
            self.skipTest("no real mzML fixture available (set DSH_NIST_REAL_DATA)")

    def _prepare(self, **overrides):
        with tempfile.TemporaryDirectory() as scratch:
            args = {
                "source": str(REAL_MZML),
                "spectrumType": "msms",
                "retentionTimeMin": REAL_RT,
                "readMsLevel": 2,
                "precursorMz": 144.9825,
                "topN": 2,
                "scratchDir": scratch,
            }
            args.update(overrides)
            return ops.op_prepare_query(args)

    def test_every_selection_and_filter_parameter_is_recorded(self):
        # `nearest` keeps the case independent of whether a window happens to hold an MS2
        # scan: what is under test is that the parameters are *recorded*, not the mode.
        # These filters leave 4 peaks, so the sparse guard is escaped explicitly — and that
        # choice is itself a parameter that has to be recorded.
        prepared = self._prepare(
            scanMode="nearest", windowMin=0.03, merge="mean", mergeTolerance=0.02,
            mzMin=60.0, mzMax=200.0, minIntensity=100.0, minRelativePercent=2.5,
            peakBudgetBytes=20000, name="explicit-name", allowSparse=True,
        )
        snapshot = prepared["snapshot"]
        expected = {
            "scanMode": "nearest", "windowMin": 0.03, "merge": "mean", "mergeTolerance": 0.02,
            "mzMin": 60.0, "mzMax": 200.0, "minIntensity": 100.0, "minRelativePercent": 2.5,
            "peakBudgetBytes": 20000, "name": "explicit-name", "readMsLevel": 2,
            "allowSparse": True,
        }
        for key, value in expected.items():
            with self.subTest(key=key):
                self.assertEqual(snapshot.get(key), value, f"{key} must be recorded")

    def test_defaults_are_recorded_as_the_values_that_were_applied(self):
        snapshot = self._prepare()["snapshot"]
        self.assertEqual(snapshot["windowMin"], 0.05)
        self.assertEqual(snapshot["merge"], "sum")
        self.assertEqual(snapshot["mergeTolerance"], 0.01)
        self.assertIsNone(snapshot["mzMin"])
        self.assertIsNone(snapshot["minRelativePercent"])
        self.assertEqual(snapshot["peakBudgetBytes"], 140_000)

    def test_runs_differing_only_in_a_parameter_get_different_snapshots(self):
        # The regression this guards: a window/merge parameter that does not change the
        # outcome for one input must still be visible, or the report cannot be reproduced.
        base = self._prepare()
        other = self._prepare(windowMin=0.99, merge="mean", mergeTolerance=0.50)
        self.assertNotEqual(
            base["snapshot"], other["snapshot"],
            "two runs with different parameters must not share a snapshot",
        )

    def test_the_requested_retention_time_is_kept_apart_from_the_used_one(self):
        prepared = self._prepare(mode="apex", retentionTimeMin=REAL_RT)
        snapshot = prepared["snapshot"]
        self.assertEqual(snapshot["requestedRetentionTimeMin"], REAL_RT)
        self.assertIsNotNone(snapshot["retentionTimeMin"])
        self.assertEqual(prepared["query"]["requestedRetentionTimeMin"], REAL_RT)

    def test_the_used_time_is_the_scan_inside_the_requested_window(self):
        # In apex mode the used scan need not be the requested one, which is why both
        # values have to be recorded; this pins the relationship between them.
        requested = REAL_RT - 0.02
        prepared = self._prepare(mode="apex", retentionTimeMin=requested, windowMin=0.05)
        snapshot = prepared["snapshot"]
        self.assertAlmostEqual(snapshot["requestedRetentionTimeMin"], requested, places=6)
        self.assertLessEqual(abs(snapshot["retentionTimeMin"] - requested), 0.05)


class FinalizeEvidenceTests(unittest.TestCase):
    """A failed finalize must not cost the evidence.

    Measured before the fix: with the archive written last, a failing hit table left no
    archive at all — and the tool layer then deleted the runtime copy, so a search NIST
    had completed left nothing behind. The archive therefore goes first.
    """

    def test_the_raw_result_is_archived_even_when_the_hit_table_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            raw = root / "SRCRESLT.TXT"
            raw.write_text("Unknown: q  *No Hits found*\n", encoding="latin-1")
            archive = root / "archived.SRCRESLT.txt"
            # A file where the hit table's parent directory should be: that write must fail.
            blocked = root / "blocked"
            blocked.write_text("this is a file, not a directory", encoding="utf-8")

            with self.assertRaises(OSError):
                ops.op_finalize({
                    "resultPath": str(raw),
                    "runId": "p1-7",
                    "topN": 5,
                    "query": {"source": str(raw)},
                    "snapshot": {},
                    "topPeaks": [],
                    "warnings": [],
                    "paths": {
                        "result": str(raw),
                        "hits": str(blocked / "x.hits.csv"),
                        "report": str(root / "r.report.md"),
                        "resultCopy": str(archive),
                    },
                })

            self.assertTrue(
                archive.exists(),
                "NIST's own output is the evidence behind the report and must be archived "
                "before any other write can fail",
            )
            self.assertIn("No Hits found", archive.read_text(encoding="latin-1"))
            self.assertTrue(raw.exists(), "the runtime copy is the Node layer's to remove, not ours")

    def test_the_result_carries_the_query_so_the_headline_can_name_the_source(self):
        # Measured on a real acceptance run: finalize returned no query, so the tool
        # headline rendered "NIST top hit for ''" even though the source was known.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            raw = root / "SRCRESLT.TXT"
            raw.write_text("Unknown: q  *No Hits found*\n", encoding="latin-1")
            result = ops.op_finalize({
                "resultPath": str(raw),
                "runId": "q-1",
                "topN": 5,
                "query": {"source": "sample.mzML"},
                "snapshot": {},
                "topPeaks": [],
                "warnings": [],
                "paths": {"result": str(raw)},
            })
            self.assertEqual(result["query"], {"source": "sample.mzML"})


class AcquisitionRecordingTests(unittest.TestCase):
    """The header facts are recorded for **every** spectrum type, not only for auto."""

    @staticmethod
    def _selected() -> types.SimpleNamespace:
        return types.SimpleNamespace(
            mz=[94.0, 108.0, 120.0, 130.0, 150.0],
            intensity=[10.0, 90.0, 20.0, 15.0, 12.0],
            ms_level=2,
            ms_levels=[2],
            precursor_mz=136.0,
            retention_time_min=1.0,
            file_ms1_count=0,
            file_ms2_count=3,
            polarity="positive",
            base_peak_mz=108.0,
            base_peak_intensity=90.0,
            warnings=[],
            top_peaks=lambda count: [(108.0, 90.0)][:count],
        )

    def _prepare(self, *, source_kind: str = "mzml", **overrides):
        acquisition = Acquisition(
            ionization=("electrospray ionization",),
            analyzers=("quadrupole", "orbitrap"),
            instrument_models=("Model X",),
            source_files=({"id": "SF1", "name": "sample.raw"},),
            default_source_file="sample.raw",
        )
        with tempfile.TemporaryDirectory() as scratch:
            name = "sample.mzML" if source_kind == "mzml" else "sample.csv"
            source = pathlib.Path(scratch) / name
            source.write_text("x", encoding="utf-8")
            args = {
                "source": str(source),
                "spectrumType": "msms",
                "retentionTimeMin": 1.0,
                "precursorMz": 136.0,
                "topN": 2,
                "scratchDir": scratch,
            }
            args.update(overrides)
            with mock.patch.object(
                ops.spectrum_module, "detect_kind", return_value=source_kind
            ), mock.patch.object(
                ops.spectrum_module, "select_spectrum", return_value=self._selected()
            ), mock.patch.object(
                ops.acquisition_module, "read_acquisition", return_value=acquisition
            ) as read_acquisition, mock.patch.object(
                ops.msp_module,
                "build_record",
                return_value=(
                    "Name: x\n",
                    {
                        "peakCount": 5,
                        "peaksDroppedForBudget": 0,
                        "mzDecimals": 5,
                        "recordBytes": 40,
                    },
                ),
            ):
                prepared = ops.op_prepare_query(args)
        return prepared, read_acquisition

    def test_an_explicit_type_still_records_the_acquisition(self):
        prepared, read_acquisition = self._prepare()

        # The header was read even though no inference was needed.
        read_acquisition.assert_called_once()
        self.assertIsNone(prepared["inference"])

    def test_a_method_snapshot_is_recorded_with_its_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = pathlib.Path(tmp) / "sample.method.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "source": "<redacted:sample.d>",
                        "method": {
                            "status": "parsed",
                            "identity": {"name": "m.m"},
                            "provenance": {"BinPump_1.xml": {"sha256": "a" * 64}},
                        },
                    }
                ),
                encoding="utf-8",
            )
            prepared, _ = self._prepare(methodJson=str(snapshot))

        # 快照同时进 query（报告读它）与 snapshot（档案留它），并带自己的摘要。
        self.assertEqual(prepared["query"]["methodSnapshot"]["methodStatus"], "parsed")
        self.assertEqual(prepared["snapshot"]["methodSnapshot"]["identityName"], "m.m")
        self.assertEqual(len(prepared["snapshot"]["methodSnapshot"]["sha256"]), 64)

    def test_without_method_json_there_is_no_snapshot_block(self):
        prepared, _ = self._prepare()

        # 没有传就**不出现**这个键：空块会被读成"方法为空"。
        self.assertNotIn("methodSnapshot", prepared["query"])
        self.assertNotIn("methodSnapshot", prepared["snapshot"])
        self.assertEqual(
            prepared["query"]["acquisition"]["instrumentModels"], ["Model X"]
        )
        self.assertEqual(
            prepared["query"]["acquisition"]["defaultSourceFile"], "sample.raw"
        )
        # Same facts in the snapshot: the report and the snapshot must not disagree.
        self.assertEqual(
            prepared["snapshot"]["acquisition"], prepared["query"]["acquisition"]
        )

    def test_a_peak_csv_records_that_the_input_cannot_carry_metadata(self):
        prepared, read_acquisition = self._prepare(
            source_kind="peaks-csv", precursorMz=136.0
        )

        read_acquisition.assert_not_called()
        acquisition = prepared["query"]["acquisition"]
        self.assertTrue(acquisition["notApplicable"])
        self.assertIn("peak CSV", acquisition["error"])

    def test_auto_still_uses_the_same_facts_for_its_decision(self):
        prepared, _ = self._prepare(spectrumType="auto", readMsLevel=2)

        self.assertEqual(prepared["inference"]["verdict"], "msms")
        # The evidence now quotes the model it read.
        self.assertTrue(
            any(line.startswith("model: Model X") for line in prepared["inference"]["evidence"])
        )


class RunLayoutTests(unittest.TestCase):
    """The artifact root is the call's output directory itself.

    The tool layer resolves a call's directory to ``<session workspace>/output/dsh-nist`` and
    passes it as ``scratchDir``. Adding a plugin-named level here would write that name twice
    (``output/dsh-nist/nist/...``) and put the files somewhere no reader was told to look.
    """

    def test_no_plugin_named_level_is_added_below_the_output_directory(self):
        layout = ops._run_layout(pathlib.Path("/out/dsh-nist"), "r20260101-000000")

        self.assertEqual(layout["root"], pathlib.Path("/out/dsh-nist"))
        self.assertEqual(
            layout["queries"], pathlib.Path("/out/dsh-nist/queries/r20260101-000000.msp")
        )
        self.assertEqual(
            layout["hits"], pathlib.Path("/out/dsh-nist/hits/r20260101-000000.hits.csv")
        )
        self.assertEqual(
            layout["reports"], pathlib.Path("/out/dsh-nist/reports/r20260101-000000.report.md")
        )
        self.assertEqual(
            layout["snapshots"],
            pathlib.Path("/out/dsh-nist/logs/r20260101-000000.snapshot.json"),
        )
        self.assertEqual(
            layout["results"], pathlib.Path("/out/dsh-nist/logs/r20260101-000000.SRCRESLT.txt")
        )


class RunArtifactUniquenessTests(unittest.TestCase):
    """A run id must be unique, and an id must never replace an existing artifact.

    Measured before the fix: two prepares inside one second returned the same ``runId``
    and the same ``queryPath``, and the first run's MSP was silently replaced — the file
    the tool's own error message cites as the evidence of what was submitted. The clock
    is pinned in the prepare test so that only the per-process sequence can keep the two
    ids apart; letting the clock advance could cross a second boundary and pass without
    exercising the fix at all.
    """

    FIXED = _datetime.datetime(2026, 10, 26, 19, 5, 6, 123456)

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = pathlib.Path(self._dir.name)
        self.csv = self.root / "peaks.csv"
        self.csv.write_text("mz,intensity\n50,10\n51,20\n52,5\n", encoding="ascii")
        self.scratch = self.root / "out"

    def _prepare(self, **overrides):
        # The fixture is a 3-peak spectrum, which the sparse guard refuses on its own (one peak
        # carries no fragmentation pattern; 2-4 are below what a match factor can use). What is
        # under test here is artifact naming, not searchability, so the escape is passed.
        args = {
            "source": str(self.csv),
            "spectrumType": "ei",
            "scratchDir": str(self.scratch),
            "allowSparse": True,
        }
        args.update(overrides)
        return ops.op_prepare_query(args)

    def test_ids_are_unique_within_one_wall_clock_second(self):
        ids = [ops.new_run_id(self.FIXED) for _ in range(3)]

        self.assertEqual(len(set(ids)), 3, f"ids must differ, got {ids}")
        for run_id in ids:
            self.assertRegex(run_id, r"^r\d{8}-\d{6}-\d{3}-\d{2,}$")

    def test_two_prepares_in_one_second_both_keep_their_query(self):
        real = ops.new_run_id
        with mock.patch.object(ops, "new_run_id", lambda: real(self.FIXED)):
            first = self._prepare(name="first")
            second = self._prepare(name="second")

        self.assertNotEqual(first["runId"], second["runId"])
        self.assertNotEqual(first["queryPath"], second["queryPath"])
        for prepared, name in ((first, "first"), (second, "second")):
            path = pathlib.Path(prepared["queryPath"])
            self.assertTrue(path.exists(), f"the {name} run's query must still exist")
            self.assertEqual(path.read_text(encoding="ascii").splitlines()[0], f"Name: {name}")

    def test_an_existing_query_is_refused_and_left_untouched(self):
        target = self.scratch / "queries" / "taken.msp"
        target.parent.mkdir(parents=True)
        original = "Name: previous run\nNum Peaks: 1\n"
        target.write_text(original, encoding="ascii")

        with self.assertRaises(ops.OpError) as caught:
            self._prepare(runId="taken")

        self.assertEqual(caught.exception.code, "RUN_ID_CONFLICT")
        self.assertIn("Nothing was overwritten", caught.exception.message)
        self.assertEqual(target.read_text(encoding="ascii"), original)

    def test_a_run_id_that_escapes_the_output_directory_is_refused(self):
        with self.assertRaises(ops.OpError) as caught:
            self._prepare(runId="../escape")

        self.assertEqual(caught.exception.code, "BAD_RUN_ID")

    def test_finalize_refuses_to_replace_another_runs_hit_table(self):
        raw = self.root / "SRCRESLT.TXT"
        raw.write_text("Unknown: q  *No Hits found*\n", encoding="latin-1")
        hits = self.scratch / "hits" / "r-taken.hits.csv"
        hits.parent.mkdir(parents=True)
        hits.write_text("original\n", encoding="utf-8")

        with self.assertRaises(ops.OpError) as caught:
            ops.op_finalize({
                "resultPath": str(raw),
                "runId": "r-taken",
                "topN": 5,
                "query": {"source": str(raw)},
                "snapshot": {},
                "topPeaks": [],
                "warnings": [],
                "paths": {
                    "result": str(raw),
                    "hits": str(hits),
                    "report": str(self.scratch / "reports" / "r-taken.report.md"),
                    "resultCopy": str(self.scratch / "logs" / "r-taken.SRCRESLT.txt"),
                },
            })

        self.assertEqual(caught.exception.code, "RUN_ID_CONFLICT")
        self.assertEqual(hits.read_text(encoding="utf-8"), "original\n")


class MethodSnapshotTests(unittest.TestCase):
    """``methodJson`` 的读取与校验（S9）。

    方法快照是"这条谱来自哪个方法"的唯一证据：读不到就按名字拒，**绝不**当成空块挂上。
    """

    def _write(self, root: pathlib.Path, payload: object) -> pathlib.Path:
        path = root / "sample.method.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_a_missing_file_is_refused_by_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "nope.method.json"
            with self.assertRaises(ops.OpError) as caught:
                ops._load_method_snapshot(str(path))
        self.assertEqual(caught.exception.code, "METHOD_SNAPSHOT_MISSING")

    def test_unreadable_json_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "bad.method.json"
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ops.OpError) as caught:
                ops._load_method_snapshot(str(path))
        self.assertEqual(caught.exception.code, "METHOD_SNAPSHOT_UNREADABLE")

    def test_a_payload_without_a_method_object_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(pathlib.Path(tmp), {"source": "x.d"})
            with self.assertRaises(ops.OpError) as caught:
                ops._load_method_snapshot(str(path))
        self.assertEqual(caught.exception.code, "METHOD_SNAPSHOT_UNREADABLE")

    def test_a_valid_snapshot_carries_the_digest_and_the_file_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(
                pathlib.Path(tmp),
                {
                    "source": "<redacted:sample.d>",
                    "method": {
                        "status": "parsed",
                        "msStatus": "parsed",
                        "gcStatus": "missing",
                        "directory": "method.m",
                        "identity": {"name": "method.m"},
                        "provenance": {
                            "BinPump_1.xml": {"sha256": "a" * 64},
                            "AcqMethod.xml": {"sha256": "b" * 64},
                        },
                    },
                },
            )
            loaded = ops._load_method_snapshot(str(path))

        self.assertEqual(loaded["methodStatus"], "parsed")
        self.assertEqual(loaded["msStatus"], "parsed")
        self.assertEqual(loaded["identityName"], "method.m")
        self.assertEqual(
            loaded["files"],
            {"BinPump_1.xml": "a" * 64, "AcqMethod.xml": "b" * 64},
        )
        self.assertEqual(len(loaded["sha256"]), 64)
