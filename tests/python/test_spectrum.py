"""Spectrum selection tests.

The CSV paths are pure standard library and always run, so the filter, selection and
merge rules are covered on any machine. The mzML paths additionally need pymzML and a
real converted file, as the pair

    <name>.mzML
    <name>_<digest>/spectrum_rt<retention>min_<mode>_<digest>.csv

``DSH_NIST_REAL_DATA`` points at the mzML and ``DSH_NIST_REAL_RT`` at the retention time
to select; the peak CSV is then looked up among that file's derived run directories.
When the variable is unset the workspace's own ``output/`` root is searched instead, so
the mzML cases run by default wherever a converted run exists. A machine with no
converted run at all skips them, and the skip says what was looked for rather than
staying silent: an mzML backend that is never exercised is how a position-vs-id defect
survived here unnoticed.
"""

from __future__ import annotations

import os
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_reader import spectrum as spec  # noqa: E402


def _run_dirs(mzml: pathlib.Path) -> list[pathlib.Path]:
    """The directories holding a converted file's derived CSVs.

    A run directory is named after the mzML's stem, with a path digest appended by
    later converter versions, so the match is by prefix: an exact name match quietly
    found nothing once the digests were added.
    """

    return [
        item
        for item in sorted(mzml.parent.iterdir())
        if item.is_dir() and item.name.startswith(mzml.stem)
    ]


def _usable_csvs(mzml: pathlib.Path) -> list[tuple[float, pathlib.Path]]:
    """The peak CSVs belonging to `mzml`, as (retention time, path).

    A CSV is named after the retention time it was exported at, followed by the
    selection mode and a query signature, so the retention time is read out of the name
    and the rest is matched loosely. Requiring the name to end in ``min.csv`` only ever
    matched files written before the signature existed, and a search that finds nothing
    cannot be told apart from a machine that never converted anything.
    """

    usable: list[tuple[float, pathlib.Path]] = []
    for run_dir in _run_dirs(mzml):
        for csv_path in sorted(run_dir.glob("spectrum_rt*min*.csv")):
            match = re.search(r"rt([0-9]+(?:\.[0-9]+)?)min", csv_path.name)
            if match:
                usable.append((float(match.group(1)), csv_path))
    return usable


def _csv_nearest(mzml: pathlib.Path, retention: float) -> pathlib.Path | None:
    """The CSV of `mzml` closest to `retention`, if one is within a scan cycle.

    Returns None rather than the closest file when nothing is close enough: pairing a
    spectrum with a CSV exported at a different retention time would make the
    CSV-versus-mzML comparison below assert on two different scans.
    """

    candidates = _usable_csvs(mzml)
    if not candidates:
        return None
    distance, csv_path = min(
        ((abs(candidate_rt - retention), path) for candidate_rt, path in candidates),
        key=lambda item: (item[0], str(item[1])),
    )
    return csv_path if distance <= 0.02 else None


def _repository_fallback() -> tuple[pathlib.Path, pathlib.Path, float] | None:
    """Find a converted run sitting beside the checkout.

    ``DSH_NIST_REAL_DATA`` is the documented way to point the suite at a run, but a gate
    that is *silent* when it is unset is how the mzML backend went untested for so long:
    every mzML case skipped and the suite stayed green. So when the variable is absent,
    the ``output/`` roots beside the checkout are searched for a converted file that has
    a derived peak CSV on disk. A machine with no converted run reports a skip that says
    so, never a pass.

    Candidates are ranked by the distinct ms levels they actually contain, then by the
    number of usable retention times, then by the smallest file (a fast test): the cases
    below assert on both MS1 and MS2 selections, and a run holding one level cannot
    drive all of them.
    """

    tests_dir = pathlib.Path(__file__).resolve().parent
    best: tuple[tuple[int, int, int], pathlib.Path, pathlib.Path, float] | None = None
    for root in (tests_dir, *tests_dir.parents[:4]):
        # `output/` is the root a workspace's artifacts live under, each producer in a
        # directory of its own; the suite only needs a converted mzML with its CSV.
        for output_dir in sorted(root.glob("output/*")):
            if not output_dir.is_dir():
                continue
            for mzml in sorted(output_dir.glob("*.mzML")):
                usable = _usable_csvs(mzml)
                if not usable:
                    continue
                retention, csv_path = min(
                    usable, key=lambda item: (item[0], str(item[1])),
                )
                rank = (-len(_distinct_ms_levels(mzml)), -len(usable), mzml.stat().st_size)
                if best is None or rank < best[0]:
                    best = (rank, mzml, csv_path, retention)

    if best is None:
        return None
    _, mzml, csv_path, retention = best
    return mzml, csv_path, retention


def _distinct_ms_levels(path: pathlib.Path) -> set[int]:
    """The ms levels present in a file, or an empty set if pymzML cannot say.

    Best-effort and deliberately quiet: this only ranks candidate fixtures, and a
    file that cannot be read here will fail loudly in the tests themselves.
    """

    try:
        import pymzml  # noqa: PLC0415 - optional, only needed to rank fixtures

        reader = pymzml.run.Reader(str(path))
    except Exception:  # noqa: BLE001
        return set()
    try:
        return {
            int(spectrum.ms_level)
            for spectrum in reader
            if getattr(spectrum, "ms_level", None)
        }
    except Exception:  # noqa: BLE001
        return set()
    finally:
        close = getattr(reader, "close", None)
        if callable(close):
            close()


def _real_data_paths() -> tuple[pathlib.Path, pathlib.Path, float] | None:
    """The real-data pair, from ``DSH_NIST_REAL_DATA`` or from the workspace.

    The variable points at the mzML file and ``DSH_NIST_REAL_RT`` at the retention time;
    the peak CSV is looked up among that file's run directories. A missing CSV does not
    disqualify the mzML: the cases that need the CSV report that themselves.
    """

    configured = os.environ.get("DSH_NIST_REAL_DATA", "").strip()
    if not configured:
        return _repository_fallback()
    mzml = pathlib.Path(configured)
    if not mzml.exists():
        return None
    retention = float(os.environ.get("DSH_NIST_REAL_RT", "0"))
    csv_path = _csv_nearest(mzml, retention)
    if csv_path is None:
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


@unittest.skipUnless(
    _real_mzml_ready(),
    "no real mzML run found (set DSH_NIST_REAL_DATA, plus DSH_NIST_REAL_RT for the "
    "retention time); looked for a converted mzML with a derived peak CSV beside it "
    "under each output/*/ directory next to the checkout",
)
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

    def _a_window_spanning_levels(self) -> tuple[float, list[int]] | None:
        """Find a retention time whose window holds more than one ms level.

        Discovered from the index rather than hard-coded: the point of the test is the
        refusal, and it must not depend on one particular data set happening to be
        data-dependent acquisition.
        """

        index, reader = spec.build_scan_index(REAL_MZML)
        try:
            times = list(index.emission_times)
            levels = list(index.ms_levels)
            for position, time in enumerate(times):
                if time != time:  # NaN
                    continue
                span = {
                    levels[other]
                    for other, other_time in enumerate(times)
                    if other_time == other_time and abs(other_time - time) <= 0.05
                }
                if len(span) > 1:
                    return time, sorted(span)
        finally:
            reader.close()
        return None

    def test_a_window_spanning_ms_levels_is_refused(self):
        found = self._a_window_spanning_levels()
        if found is None:
            self.skipTest("this fixture has no window spanning more than one ms level")
        retention, span = found

        with self.assertRaises(spec.SpectrumError) as caught:
            spec.select_spectrum(
                REAL_MZML, mode="window", retention_time_min=retention, window_min=0.05,
            )
        self.assertEqual(caught.exception.code, "MIXED_MS_LEVEL_WINDOW")
        # The message must name the levels that were found and say how to proceed, or the
        # caller is left with a refusal and no next step.
        self.assertIn(str(span), caught.exception.message)
        self.assertIn("readMsLevel", caught.exception.message)

    def test_pinning_one_level_makes_the_same_window_usable(self):
        found = self._a_window_spanning_levels()
        if found is None:
            self.skipTest("this fixture has no window spanning more than one ms level")
        retention, span = found
        pinned = max(span)

        selected = spec.select_spectrum(
            REAL_MZML, mode="window", retention_time_min=retention, window_min=0.05, ms_level=pinned,
        )
        self.assertEqual(selected.ms_level, pinned)
        self.assertEqual(selected.ms_levels, [pinned])
        self.assertGreater(selected.peak_count, 0)

    def test_a_window_reports_every_level_it_merged(self):
        selected = spec.select_spectrum(
            REAL_MZML, mode="window", retention_time_min=REAL_RT, window_min=0.05, ms_level=1,
        )
        self.assertEqual(selected.ms_level, 1)
        self.assertEqual(selected.ms_levels, [1])

    def test_a_peak_csv_reports_an_unknown_ms_level(self):
        if REAL_CSV is None or not REAL_CSV.exists():
            self.skipTest(f"peak CSV missing: {REAL_CSV}")
        selected = spec.select_spectrum(REAL_CSV)
        # A CSV holds no level anywhere, so reporting one would assert a number that was
        # never measured. "Unknown" is the honest answer, and the report renders it "—".
        self.assertIsNone(selected.ms_level)
        self.assertEqual(selected.ms_levels, [])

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
        # Asking for a level the run does not hold must name the levels that do exist
        # rather than returning an arbitrary scan. The absent level is computed, not
        # hardcoded as MS2: a converted MS/MS run legitimately has MS2, and a fixture
        # that happens to hold it would turn this test into a false alarm.
        index, reader = spec.build_scan_index(REAL_MZML)
        try:
            present = sorted(set(index.ms_levels))
        finally:
            reader.close()
        absent = max(present) + 1

        with self.assertRaises(spec.SpectrumError) as caught:
            spec.select_spectrum(REAL_MZML, retention_time_min=REAL_RT, ms_level=absent)
        self.assertEqual(caught.exception.code, "NO_MS_LEVEL")
        self.assertIn("available levels", caught.exception.message)

    def test_csv_and_mzml_agree_on_the_same_spectrum(self):
        if REAL_CSV is None or not REAL_CSV.exists():
            self.skipTest(f"peak CSV missing: {REAL_CSV}")
        # The pair is named after the MS2 scan it exported, so the comparison has to be
        # against that scan. Peak *counts* are deliberately not compared: the export is
        # the vendor peak list under its own budget, while `select_spectrum` reads the raw
        # arrays, so equal counts would be a coincidence and an unequal count says nothing
        # about either reader. The shared invariant is which peak is strongest and where.
        from_csv = spec.select_spectrum(REAL_CSV)
        from_mzml = spec.select_spectrum(
            REAL_MZML, retention_time_min=REAL_RT, ms_level=2, mode="nearest",
        )
        self.assertEqual(from_csv.retention_time_min, REAL_RT)
        self.assertAlmostEqual(from_mzml.retention_time_min or 0.0, REAL_RT, places=4)
        self.assertAlmostEqual(
            from_csv.base_peak_mz or 0.0, from_mzml.base_peak_mz or 0.0, places=2,
        )
        self.assertAlmostEqual(
            from_csv.base_peak_intensity or 0.0,
            from_mzml.base_peak_intensity or 0.0,
            delta=abs(from_mzml.base_peak_intensity or 1.0) * 0.001,
        )

    def test_a_non_contiguous_spectrum_id_does_not_break_selection(self):
        """A position is not an id, and the id sequence is not 1..n.

        pymzML's integer subscript is the native id, so a reader that passes a
        position fails with "Spectrum ID should be between A and B" on a healthy
        file. Assert the fixture genuinely has that shape first: without the guard
        this test would pass on a file whose ids happen to equal 1..n, which is
        exactly the coincidence that hid the defect.
        """

        index, reader = spec.build_scan_index(REAL_MZML)
        try:
            ids = [value for value in index.spectrum_ids if value is not None]
            self.assertGreater(len(ids), 1, "the fixture must have several spectra")
            self.assertNotEqual(
                ids, list(range(1, len(ids) + 1)),
                "this fixture's ids are contiguous, so it cannot detect a "
                "position-vs-id confusion; point DSH_NIST_REAL_DATA at a "
                "ProteoWizard-converted run",
            )

            # The plugin's own index must be able to fetch every scan it indexed.
            for position in range(len(index.spectrum_ids)):
                identifier = index.spectrum_ids[position]
                if identifier is None:
                    continue
                fetched = spec._spectrum_at(reader, position, index.spectrum_ids)
                self.assertEqual(int(fetched.ID), identifier)
        finally:
            reader.close()

    def test_every_mode_survives_a_non_contiguous_id(self):
        # nearest, apex and window all read a spectrum; a defect in the read path
        # takes all three down together, so all three are exercised.
        for mode in ("nearest", "apex", "window"):
            with self.subTest(mode=mode):
                selected = spec.select_spectrum(
                    REAL_MZML, mode=mode, retention_time_min=REAL_RT, window_min=0.05,
                    ms_level=1,
                )
                self.assertGreater(selected.peak_count, 0)

    def test_an_ms2_precursor_is_read_from_the_file(self):
        """msconvert records the selected ion without a spectrumRef.

        ``spectrum.precursors`` raises on that shape, so a precursors-first reader
        returns no precursor at all and a Tandem search is forced to guess or to
        demand the value from the caller. The value is in the file; it is read.
        """

        ms2_scans = None
        index, reader = spec.build_scan_index(REAL_MZML)
        try:
            ms2_scans = [
                position for position, level in enumerate(index.ms_levels) if level >= 2
            ]
            if not ms2_scans:
                self.skipTest("the fixture has no MS2 scans")
            recovered = [index.precursor_mz[position] for position in ms2_scans]
        finally:
            reader.close()

        self.assertTrue(
            all(value is not None for value in recovered),
            f"{sum(1 for value in recovered if value is None)} of {len(ms2_scans)} MS2 scans "
            "yielded no precursor, though the file records one for each",
        )

        # And it reaches the returned spectrum, with its provenance recorded.
        selected = spec.select_spectrum(
            REAL_MZML, mode="nearest", retention_time_min=REAL_RT, ms_level=2,
        )
        self.assertIsNotNone(selected.precursor_mz)
        self.assertEqual(selected.precursor_source, "file")
        self.assertIn(selected.polarity, {"positive", "negative", None})


if __name__ == "__main__":
    unittest.main()
