"""prepareQuery policy tests.

``nist_bridge/ops.py`` owns the search policy — which spectra may be submitted, which
precursors are accepted — and had no test file at all before this one. The cases below
pin the two decisions that were measured going wrong:

* an ``msms`` search submitted an MS1 spectrum and came back with a confident hit
  (``Match 0 / Prob 50%``) because an explicit ``precursorMz`` satisfied the only guard;
* a peak CSV's ms level was reported as ``1`` although a CSV records no level anywhere.

A level that cannot be verified warns; a level that is known to be wrong is refused
(AGENTS.md §2: 无法验证报 WARN，违反不变量才报 FAIL).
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
