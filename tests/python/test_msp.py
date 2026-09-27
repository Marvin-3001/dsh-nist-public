"""MSP writer/reader tests.

The reader cases run against the MSP files NIST itself ships, so they assert the
plugin understands the real on-disk format rather than a format we invented. The
writer cases assert the byte-level shape NIST requires: CRLF, the two mandatory
fields, and the peak budget that decides whether NIST trims a spectrum.
"""

from __future__ import annotations

import pathlib
import sys
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_reader import msp  # noqa: E402

#: NIST's own sample exports, used as the format ground truth when present.
#: ``D:\NIST`` is NIST's conventional installation directory; these cases skip
#: themselves when the files are absent, so the suite stays green on a machine that
#: installs elsewhere, or has no NIST installation at all.
NIST_SAMPLES = [
    pathlib.Path(r"D:\NIST\msms_spectrum.MSP"),
    pathlib.Path(r"D:\NIST\USERDEMO.MSP"),
    pathlib.Path(r"D:\NIST\SAMPLIB.MSP"),
]


class WriterShapeTests(unittest.TestCase):
    def test_minimal_record_has_required_fields_and_crlf(self):
        record, facts = msp.build_record(
            name="sample scan 12",
            peaks=[(78.0, 9806.0), (51.0, 2052.0), (26.0, 430.0)],
        )
        self.assertIn("Name: sample scan 12\r\n", record)
        self.assertIn("Num Peaks: 3\r\n", record)
        self.assertTrue(record.endswith("\r\n"))
        # Every newline must be CRLF. A lone LF inside the peak block is a real
        # defect: the peak lines are joined separately from the field lines.
        self.assertEqual(
            [i for i, ch in enumerate(record) if ch == "\n" and record[i - 1] != "\r"],
            [],
            "record contains a bare LF",
        )
        self.assertEqual(facts["peakCount"], 3)

    def test_peaks_are_sorted_ascending_and_one_per_line(self):
        record, _ = msp.build_record(name="x", peaks=[(78.0, 1.0), (26.0, 1.0), (51.0, 1.0)])
        body = record.split("Num Peaks: 3")[1]
        lines = [line for line in body.strip().split("\r\n") if line.strip()]
        # Integer m/z needs no decimals, so each line is "<mz> <intensity>;".
        self.assertEqual([line.split()[0] for line in lines], ["26", "51", "78"])
        self.assertEqual(len(lines), 3)


    def test_peak_line_shape_matches_nist_export(self):
        # NIST's own writer emits "<mz> <intensity>; " with the intensity right
        # aligned; assert our shape so a reference diff stays readable.
        record, _ = msp.build_record(name="x", peaks=[(78.0, 9806.0)])
        peak_line = record.split("Num Peaks: 1\r\n")[1]
        self.assertRegex(peak_line, r"^ *78 +9806;\s*$")

    def test_precursor_is_written_only_when_given(self):
        msms, facts = msp.build_record(name="x", peaks=[(100.0, 5.0)], precursor_mz=267.19)
        self.assertIn("PRECURSORMZ: 267.1900", msms)
        self.assertEqual(facts["precursorMz"], 267.19)

        ei, facts = msp.build_record(name="x", peaks=[(100.0, 5.0)])
        self.assertNotIn("PRECURSORMZ", ei)
        self.assertIsNone(facts["precursorMz"])

    def test_high_resolution_decimals_survive(self):
        record, facts = msp.build_record(
            name="hr",
            peaks=[(236.1902, 999.0), (196.1123, 52.0)],
            precursor_mz=267.1855,
        )
        self.assertIn("236.1902", record)
        self.assertIn("196.1123", record)
        self.assertEqual(facts["mzDecimals"], 4)

    def test_integer_mz_needs_no_decimals(self):
        record, facts = msp.build_record(name="lr", peaks=[(78.0, 999.0)])
        self.assertEqual(facts["mzDecimals"], 0)

    def test_record_is_parseable_by_our_own_reader(self):
        record, _ = msp.build_record(
            name="roundtrip",
            peaks=[(26.0, 430.0), (78.0, 9806.0)],
            precursor_mz=100.5,
            formula="C6H6",
            mw=78.0,
            cas="71-43-2",
        )
        parsed = msp.parse_records(record)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["fields"]["Name"], "roundtrip")
        self.assertEqual(parsed[0]["fields"]["PRECURSORMZ"], "100.5000")
        self.assertEqual(parsed[0]["peaks"], [(26.0, 430.0), (78.0, 9806.0)])
        self.assertEqual(parsed[0]["unparsed"], [])

    def test_blank_name_is_rejected(self):
        with self.assertRaises(msp.MspError) as caught:
            msp.build_record(name="   ", peaks=[(50.0, 1.0)])
        self.assertEqual(caught.exception.code, "NO_NAME")

    def test_spectrum_without_usable_peaks_is_rejected(self):
        with self.assertRaises(msp.MspError) as caught:
            msp.build_record(name="x", peaks=[(0.0, 10.0), (50.0, 0.0)])
        self.assertEqual(caught.exception.code, "NO_PEAKS")

    def test_oversized_peak_list_drops_weakest_and_reports_it(self):
        # 5000 peaks at 4 decimals blow well past a deliberately small budget.
        peaks = [(100.0 + i * 0.0001, float(i + 1)) for i in range(5000)]
        record, facts = msp.build_record(name="big", peaks=peaks, peak_budget_bytes=20_000)
        self.assertGreater(facts["peaksDroppedForBudget"], 0)
        self.assertLess(facts["peakCount"], 5000)
        # The survivors are the strongest ones, so the last (highest-intensity) peak survives.
        parsed = msp.parse_records(record)
        kept = [intensity for _, intensity in parsed[0]["peaks"]]
        self.assertIn(5000.0, kept)
        self.assertNotIn(1.0, kept)

    def test_a_large_peak_list_is_trimmed_promptly_and_fits_the_budget(self):
        # Regression guard for the O(n*K) trimmer, which dropped one peak per full
        # re-render: this case needs ~19,000 drops, took minutes, and pushed the
        # worker past its request deadline on a realistic high-resolution spectrum.
        peaks = [(100.0 + i * 0.0001, float(i + 1)) for i in range(20_000)]
        started = time.perf_counter()
        kept, dropped = msp._normalize_peaks(peaks, budget_bytes=20_000)
        elapsed = time.perf_counter() - started
        self.assertGreater(dropped, 0)
        self.assertEqual(dropped, 20_000 - len(kept))
        self.assertLessEqual(len(msp._rendered_peak_bytes(kept)), 20_000)
        self.assertLess(elapsed, 15.0, f"trimming 20,000 peaks took {elapsed:.1f}s")

    def test_trimming_is_deterministic(self):
        peaks = [(100.0 + i * 0.0001, float((i * 7919) % 5000 + 1)) for i in range(4000)]
        first, first_dropped = msp._normalize_peaks(peaks, budget_bytes=50_000)
        second, second_dropped = msp._normalize_peaks(peaks, budget_bytes=50_000)
        self.assertEqual(first, second)
        self.assertEqual(first_dropped, second_dropped)

    def test_a_single_peak_over_budget_is_rejected(self):
        with self.assertRaises(msp.MspError) as caught:
            msp.build_record(name="x", peaks=[(50.0, 1000.0)], peak_budget_bytes=5)
        self.assertEqual(caught.exception.code, "PEAK_BUDGET")

    def test_intensity_ties_drop_the_higher_mz_first(self):
        # On an intensity tie the higher m/z goes first: the drop key is minimised
        # and `-mz` therefore selects the larger m/z. This is measured behaviour,
        # and it is what the comment above the drop loop used to state backwards.
        survivors = [(100.0, 5.0), (300.0, 9.0)]
        budget = len(msp._format_peak_line(survivors, 0).encode("ascii"))
        kept, dropped = msp._normalize_peaks(
            [(100.0, 5.0), (200.0, 5.0), (300.0, 9.0)], budget_bytes=budget
        )
        self.assertEqual(dropped, 1)
        self.assertEqual(kept, survivors, "the tied peak at the higher m/z is the one dropped")

    def test_multi_record_file_parses_back_to_the_same_count(self):
        records = [
            msp.build_record(name=f"spec {i}", peaks=[(50.0 + i, 100.0 + i)])
            for i in range(3)
        ]
        body, facts = msp.build_file(records)
        self.assertEqual(len(facts), 3)
        parsed = msp.parse_records(body)
        self.assertEqual([record["fields"]["Name"] for record in parsed], ["spec 0", "spec 1", "spec 2"])


class WriterAgainstNistSamplesTests(unittest.TestCase):
    """Our writer output must be readable by the same rules NIST's output follows."""

    def test_our_reader_parses_nist_exports(self):
        checked = 0
        for sample in NIST_SAMPLES:
            if not sample.exists():
                continue
            with self.subTest(sample=sample.name):
                records = msp.parse_records(sample.read_text(encoding="latin-1"))
                self.assertGreater(len(records), 0)
                for record in records:
                    self.assertEqual(record["unparsed"], [], f"unparsed lines in {sample.name}")
                    self.assertEqual(len(record["peaks"]), record["numPeaks"])
            checked += 1
        if checked == 0:
            self.skipTest("no NIST sample MSP files available on this machine")

    def test_our_writer_passes_the_same_reader_checks(self):
        record, _ = msp.build_record(
            name="Desipramine",
            formula="C18H22N2",
            mw=266.0,
            precursor_mz=267.19,
            cas="50-47-5",
            comment="NIST Mass Spectrometry Data Center",
            peaks=[
                (196.19, 52.0),
                (208.11, 74.0),
                (208.87, 2.0),
                (210.29, 5.0),
                (222.20, 13.0),
                (236.19, 999.0),
            ],
        )
        parsed = msp.parse_records(record)
        self.assertEqual(parsed[0]["unparsed"], [])
        self.assertEqual(parsed[0]["numPeaks"], 6)
        self.assertEqual(len(parsed[0]["peaks"]), 6)


if __name__ == "__main__":
    unittest.main()
