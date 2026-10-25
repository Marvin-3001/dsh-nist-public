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

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from nist_bridge import ops  # noqa: E402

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
            self._prepare(msLevel=1)

        self.assertEqual(caught.exception.code, "MS_LEVEL_NOT_MS2")
        self.assertIn("MS1", caught.exception.message)
        self.assertIn("msLevel=2", caught.exception.message)
        self.assertIn("mzml", caught.exception.message)

    def test_an_msms_search_accepts_an_ms2_spectrum(self):
        prepared = self._prepare(msLevel=2)
        self.assertEqual(prepared["snapshot"]["msLevel"], 2)
        self.assertEqual(prepared["snapshot"]["msLevels"], [2])

    def test_an_ei_search_may_use_an_ms1_spectrum(self):
        # EI is a nominal-mass MS1 technique: refusing MS1 there would break the main
        # use of the plugin, so the guard must be scoped to msms.
        prepared = self._prepare(spectrumType="ei", msLevel=1, precursorMz=None)
        self.assertEqual(prepared["snapshot"]["msLevel"], 1)

    def test_a_peak_csv_warns_about_the_unknown_level_instead_of_failing(self):
        if REAL_CSV is None or not REAL_CSV.exists():
            self.skipTest(f"peak CSV missing: {REAL_CSV}")

        prepared = self._prepare(source=str(REAL_CSV), retentionTimeMin=None)

        self.assertIsNone(prepared["snapshot"]["msLevel"])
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
                "msLevel": 2,
                "precursorMz": 144.9825,
                "topN": 2,
                "scratchDir": scratch,
            }
            args.update(overrides)
            return ops.op_prepare_query(args)

    def test_every_selection_and_filter_parameter_is_recorded(self):
        # `nearest` keeps the case independent of whether a window happens to hold an MS2
        # scan: what is under test is that the parameters are *recorded*, not the mode.
        prepared = self._prepare(
            mode="nearest", windowMin=0.03, merge="mean", mergeTolerance=0.02,
            mzMin=60.0, mzMax=200.0, minIntensity=100.0, minRelativePercent=2.5,
            peakBudgetBytes=20000, name="explicit-name",
        )
        snapshot = prepared["snapshot"]
        expected = {
            "mode": "nearest", "windowMin": 0.03, "merge": "mean", "mergeTolerance": 0.02,
            "mzMin": 60.0, "mzMax": 200.0, "minIntensity": 100.0, "minRelativePercent": 2.5,
            "peakBudgetBytes": 20000, "name": "explicit-name", "msLevel": 2,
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
