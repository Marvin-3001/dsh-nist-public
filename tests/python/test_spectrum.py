"""Spectrum selection tests.

The CSV paths are pure standard library and always run, so the filter, selection and
merge rules are covered on any machine. The mzML paths additionally need pymzML and a
real converted file; point ``DSH_NIST_REAL_DATA`` at a directory holding the pair

    <name>.mzML
    <name>/spectrum_rt<retention>min.csv

to exercise them. Without it those cases skip themselves, which keeps the suite green
in a bare checkout while still testing the real reader where it can be tested.
"""

from __future__ import annotations

import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_reader import spectrum as spec  # noqa: E402


def _real_data_paths() -> tuple[pathlib.Path, pathlib.Path, float] | None:
    """The optional real-data pair named by ``DSH_NIST_REAL_DATA``.

    The variable points at the mzML file; the peak CSV is expected beside it in a
    directory named after the run, as ``dsh-ms`` writes it.
    """

    configured = os.environ.get("DSH_NIST_REAL_DATA", "").strip()
    if not configured:
        return None
    mzml = pathlib.Path(configured)
    if not mzml.exists():
        return None
    retention = float(os.environ.get("DSH_NIST_REAL_RT", "0"))
    csv_path = mzml.with_suffix("") / f"spectrum_rt{retention:g}min.csv"
    return mzml, csv_path, retention


_REAL = _real_data_paths()
REAL_MZML = _REAL[0] if _REAL else None
REAL_CSV = _REAL[1] if _REAL else None
REAL_RT = _REAL[2] if _REAL else 0.0


def _pymzml_available() -> bool:
    try:
        import pymzml  # noqa: F401
    except ImportError:
        return False
    return True


def _real_mzml_ready() -> bool:
    return _pymzml_available() and REAL_MZML is not None and REAL_MZML.exists()


class SmallCsvTests(unittest.TestCase):
    """Build tiny CSVs so the filter and cut rules are asserted exactly."""

    def setUp(self):
        import tempfile

        self._dir = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._dir.name)

    def tearDown(self):
        self._dir.cleanup()

    def write(self, name: str, rows: list[tuple[float, float]]) -> pathlib.Path:
        path = self.root / name
        body = "mz,intensity\n" + "".join(f"{mz},{intensity}\n" for mz, intensity in rows)
        path.write_text(body, encoding="utf-8")
        return path

    def test_reads_peaks_and_recovers_retention_time_from_the_name(self):
        path = self.write("spectrum_rt12.5min.csv", [(50.0, 10.0), (51.0, 20.0)])
        result = spec.select_spectrum(path)
        self.assertEqual(result.mz, [50.0, 51.0])
        self.assertEqual(result.intensity, [10.0, 20.0])
        self.assertEqual(result.retention_time_min, 12.5)
        self.assertEqual(result.base_peak_mz, 51.0)

    def test_relative_cut_keeps_peaks_at_or_above_the_threshold(self):
        path = self.write("a.csv", [(10.0, 100.0), (20.0, 1.0), (30.0, 5.0)])
        result = spec.select_spectrum(path, min_relative_percent=5.0)
        self.assertEqual(result.mz, [10.0, 30.0])
        self.assertTrue(any("dropped" in warning for warning in result.warnings))

    def test_mz_window_and_absolute_floor_apply(self):
        path = self.write("b.csv", [(10.0, 100.0), (50.0, 4.0), (90.0, 60.0)])

        # The window alone: 10 is below the floor, 50 and 90 stay.
        windowed = spec.select_spectrum(path, mz_min=20.0, min_intensity=1.0)
        self.assertEqual(windowed.mz, [50.0, 90.0])

        # An upper bound above 80 would have nothing to remove here; use one that
        # genuinely excludes the 90 peak to prove the bound is applied.
        bounded = spec.select_spectrum(path, mz_min=20.0, mz_max=80.0, min_intensity=1.0)
        self.assertEqual(bounded.mz, [50.0])

        # The absolute floor removes the weak 50 peak.
        floored = spec.select_spectrum(path, mz_min=20.0, min_intensity=50.0)
        self.assertEqual(floored.mz, [90.0])

    def test_filtering_everything_out_is_an_error_not_an_empty_spectrum(self):
        path = self.write("c.csv", [(10.0, 1.0)])
        with self.assertRaises(spec.SpectrumError) as caught:
            spec.select_spectrum(path, mz_min=100.0)
        self.assertEqual(caught.exception.code, "EMPTY_AFTER_FILTER")

    def test_apex_and_window_modes_are_rejected_for_a_single_peak_csv(self):
        path = self.write("d.csv", [(10.0, 1.0)])
        for mode in ("apex", "window"):
            with self.subTest(mode=mode):
                with self.assertRaises(spec.SpectrumError) as caught:
                    spec.select_spectrum(path, mode=mode)
                self.assertEqual(caught.exception.code, "MODE_UNSUPPORTED")

    def test_detection_rejects_an_unrelated_file_with_a_useful_message(self):
        path = self.root / "notes.txt"
        path.write_text("hello world\n", encoding="utf-8")
        with self.assertRaises(spec.SpectrumError) as caught:
            spec.detect_kind(path)
        self.assertEqual(caught.exception.code, "UNSUPPORTED_INPUT")
        self.assertIn("hello world", str(caught.exception))

    def test_empty_csv_is_reported_by_code(self):
        path = self.root / "empty.csv"
        path.write_text("", encoding="utf-8")
        with self.assertRaises(spec.SpectrumError) as caught:
            spec.read_peak_csv(path)
        self.assertEqual(caught.exception.code, "EMPTY_CSV")


class MergeTests(unittest.TestCase):
    def test_sum_and_mean_across_two_peak_lists(self):
        first = ([100.0, 200.0], [10.0, 30.0])
        second = ([100.004, 300.0], [5.0, 7.0])

        mz, intensity = spec.merge_peaks([first, second], tolerance_da=0.01, how="sum")
        self.assertEqual(len(mz), 3)
        self.assertAlmostEqual(intensity[0], 15.0)   # 10 + 5 combined
        self.assertAlmostEqual(intensity[1], 30.0)
        self.assertAlmostEqual(intensity[2], 7.0)
        # The merged centroid sits between the two members, not on the first.
        self.assertTrue(100.0 < mz[0] < 100.004)

        _, mean_intensity = spec.merge_peaks([first, second], tolerance_da=0.01, how="mean")
        self.assertAlmostEqual(mean_intensity[0], 7.5)

    def test_peaks_outside_the_tolerance_stay_separate(self):
        first = ([100.0], [10.0])
        second = ([100.02], [10.0])
        mz, _ = spec.merge_peaks([first, second], tolerance_da=0.01)
        self.assertEqual(len(mz), 2)

    def test_bad_merge_arguments_are_rejected(self):
        with self.assertRaises(spec.SpectrumError):
            spec.merge_peaks([([1.0], [1.0])], tolerance_da=0.01, how="median")
        with self.assertRaises(spec.SpectrumError):
            spec.merge_peaks([([1.0], [1.0])], tolerance_da=0.0)


class IndexTests(unittest.TestCase):
    def test_nearest_and_apex_pick_the_expected_scan(self):
        times = [1.0, 2.0, 3.0, 4.0]
        totals = [5.0, 50.0, 9.0, 7.0]
        self.assertEqual(spec.nearest_index(times, 2.1), 1)
        self.assertEqual(spec.apex_index(times, totals, 2.0, 1.0), 1)
        # Within a window that excludes the intense scan, the apex falls back to
        # the strongest remaining candidate.
        self.assertEqual(spec.apex_index(times, totals, 4.0, 0.5), 3)

    def test_empty_scans_raise(self):
        with self.assertRaises(spec.SpectrumError):
            spec.nearest_index([], 1.0)
        with self.assertRaises(spec.SpectrumError) as caught:
            spec.apex_index([1.0], [1.0], 5.0, 0.1)
        self.assertEqual(caught.exception.code, "EMPTY_WINDOW")

    def test_top_peaks_are_ordered_by_intensity(self):
        selected = spec.Spectrum(mz=[10.0, 20.0, 30.0], intensity=[1.0, 9.0, 4.0])
        self.assertEqual(selected.top_peaks(2), [(20.0, 9.0), (30.0, 4.0)])


@unittest.skipUnless(_real_mzml_ready(), "needs pymzML and DSH_NIST_REAL_DATA pointing at an mzML file")
class RealMzmlTests(unittest.TestCase):
    """The mzML backend, against a real converted run.

    The assertions below are about the reader's *behaviour* (which scan it picks, what
    it warns about, how filtering changes the peak count), not about one particular
    data set, so any converted mzML with more than one scan and at least one MS1 level
    can drive them.
    """

    def test_detects_mzml_by_content(self):
        self.assertEqual(spec.detect_kind(REAL_MZML), "mzml")

    def test_nearest_scan_lands_on_the_requested_retention_time(self):
        selected = spec.select_spectrum(
            REAL_MZML, mode="nearest", retention_time_min=REAL_RT, ms_level=1,
        )
        self.assertEqual(selected.ms_level, 1)
        self.assertIsNotNone(selected.retention_time_min)
        # The nearest scan must be within one scan cycle of what was asked for.
        self.assertLess(abs((selected.retention_time_min or 0.0) - REAL_RT), 0.2)
        self.assertGreater(selected.peak_count, 0)
        self.assertIsNotNone(selected.base_peak_mz)
        self.assertEqual(selected.warnings, [])

    def test_relative_cut_reduces_the_peak_count_and_says_so(self):
        full = spec.select_spectrum(REAL_MZML, retention_time_min=REAL_RT, ms_level=1)
        cut = spec.select_spectrum(
            REAL_MZML, retention_time_min=REAL_RT, ms_level=1, min_relative_percent=20.0,
        )
        self.assertLess(cut.peak_count, full.peak_count)
        self.assertTrue(any("dropped" in warning for warning in cut.warnings))
        # A zero cut is a no-op on any spectrum.
        gentle = spec.select_spectrum(
            REAL_MZML, retention_time_min=REAL_RT, ms_level=1, min_relative_percent=0.0,
        )
        self.assertEqual(gentle.peak_count, full.peak_count)

    def test_apex_and_window_modes_run(self):
        apex = spec.select_spectrum(
            REAL_MZML, mode="apex", retention_time_min=REAL_RT, window_min=0.05, ms_level=1,
        )
        self.assertGreater(apex.peak_count, 0)
        window = spec.select_spectrum(
            REAL_MZML, mode="window", retention_time_min=REAL_RT, window_min=0.05, ms_level=1,
        )
        self.assertGreater(window.peak_count, 0)
        self.assertTrue(any("merged" in warning for warning in window.warnings))

    def test_a_retention_time_beyond_the_run_warns_instead_of_silence(self):
        # The in-run case must not warn: a false "closest scan is far away" warning on
        # every normal call would train the reader to ignore the warning entirely.
        inside = spec.select_spectrum(
            REAL_MZML, retention_time_min=REAL_RT, ms_level=1, max_rt_distance_min=0.2,
        )
        self.assertFalse(
            [w for w in inside.warnings if "closest scan is" in w],
            "a retention time inside the run must not be reported as far away",
        )

        outside = spec.select_spectrum(
            REAL_MZML, retention_time_min=REAL_RT + 1000.0, ms_level=1, max_rt_distance_min=0.01,
        )
        self.assertTrue(any("closest scan is" in warning for warning in outside.warnings))

    def test_a_missing_ms_level_is_reported_with_the_levels_present(self):
        # This run is MS1-only; asking for MS2 must name the levels that do exist
        # rather than returning an arbitrary scan.
        with self.assertRaises(spec.SpectrumError) as caught:
            spec.select_spectrum(REAL_MZML, retention_time_min=REAL_RT, ms_level=2)
        self.assertEqual(caught.exception.code, "NO_MS_LEVEL")
        self.assertIn("available levels", caught.exception.message)

    def test_csv_and_mzml_agree_on_the_same_spectrum(self):
        if REAL_CSV is None or not REAL_CSV.exists():
            self.skipTest(f"peak CSV missing: {REAL_CSV}")
        from_csv = spec.select_spectrum(REAL_CSV)
        from_mzml = spec.select_spectrum(REAL_MZML, retention_time_min=REAL_RT, ms_level=1)
        # The two plugins must not disagree about what a spectrum contains.
        self.assertEqual(from_csv.peak_count, from_mzml.peak_count)
        self.assertAlmostEqual(from_csv.base_peak_mz or 0.0, from_mzml.base_peak_mz or 0.0, places=1)


if __name__ == "__main__":
    unittest.main()
