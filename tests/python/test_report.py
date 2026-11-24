"""Report-rendering tests.

``render_report`` had no test at all before this file, although it is where a run's
conclusions become readable prose — including the difference between "the library had
nothing" and "we could not read what the library said". A report that blurs those two
turns a parsing failure into a scientific finding, so both directions are pinned here.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_reader import parse_result, report  # noqa: E402

#: A result file whose hit lines are written in a shape this parser does not know.
UNREADABLE_HITS = (
    "Unknown: sample-01\n"
    "1: <<Alpha-example>> <<C4H3ClN2O2>> MF 800 RMF 850 Prob 55.50\n"
)

#: A genuine negative result.
NO_HITS = "Unknown: sample-01        *No Hits found*\n"


def render(text: str, **overrides) -> str:
    kwargs: dict = {
        "run_id": "r-test",
        "result": parse_result.parse_result(text),
        "query": {"source": "x.msp", "spectrumType": "ei"},
        "snapshot": {},
        "paths": {"resultCopy": "logs/r-test.SRCRESLT.txt"},
        "top_n": 5,
    }
    kwargs.update(overrides)
    return report.render_report(**kwargs)


class HitlessReportTests(unittest.TestCase):
    def test_a_real_no_hits_result_says_no_hits(self):
        text = render(NO_HITS)
        self.assertIn("**无命中。**", text)
        self.assertIn("库中没有达到阈值的候选", text)

    def test_unreadable_hit_lines_do_not_claim_no_hits(self):
        text = render(UNREADABLE_HITS)
        self.assertNotIn(
            "**无命中。**", text,
            "a parsing gap must not be presented as a negative finding",
        )
        self.assertNotIn("库中没有达到阈值的候选", text)
        self.assertIn("未被理解", text)
        self.assertIn("命中可能丢失", text)
        # The reader needs somewhere to go: the archived raw output.
        self.assertIn("resultCopy", text)


class AcquisitionSectionTests(unittest.TestCase):
    """The header facts read for every search must reach the report."""

    ACQUISITION = {
        "ionization": ["electron ionization"],
        "analyzers": ["quadrupole"],
        "instrumentModels": ["SingleQuadrupole"],
        "sourceFiles": [
            {"id": "SF1", "name": "Contents.xml"},
            {"id": "SF2", "name": "MSScan.bin"},
            {"id": "SF3", "name": "MSTs.xml"},
            {"id": "SF4", "name": "sample_info.xml"},
        ],
        "defaultSourceFile": "MSScan.bin",
        "modelNote": None,
        "error": None,
        "notApplicable": False,
    }

    def test_the_instrument_facts_are_rendered(self):
        text = render(
            NO_HITS,
            query={"source": "x.mzML", "acquisition": self.ACQUISITION},
        )

        self.assertIn("acquisition.instrumentModel", text)
        self.assertIn("SingleQuadrupole", text)
        self.assertIn("acquisition.ionization", text)
        self.assertIn("electron ionization", text)
        # Four source files: count plus the first three names, not all four and not the
        # first one posing as "the source".
        self.assertIn("4 个：Contents.xml, MSScan.bin, MSTs.xml …", text)
        self.assertIn("acquisition.defaultSourceFile", text)
        self.assertIn("MSScan.bin", text)

    def test_a_peak_csv_says_the_input_cannot_carry_metadata(self):
        text = render(
            NO_HITS,
            query={
                "source": "x.csv",
                "acquisition": {
                    "notApplicable": True,
                    "error": "a single-spectrum peak CSV records no acquisition metadata",
                },
            },
        )

        self.assertIn("not applicable", text)
        self.assertIn("peak CSV", text)

    def test_a_run_without_acquisition_renders_no_acquisition_rows(self):
        # nist_hits parses an existing result file: it never read a header, so inventing
        # rows for it would fabricate facts.
        text = render(NO_HITS, query={"source": "x.msp"})

        self.assertNotIn("acquisition.", text)


class SelectionFieldTests(unittest.TestCase):
    def test_both_the_requested_and_the_used_retention_time_are_shown(self):
        # In apex/window mode the used time is the apex scan's, so a report that showed
        # only one of the two could not be reproduced from the text alone.
        text = render(
            NO_HITS,
            query={
                "source": "x.mzML",
                "spectrumType": "msms",
                "requestedRetentionTimeMin": 0.1984,
                "retentionTimeMin": 0.2320,
                "readMsLevel": 2,
                "msLevels": [2],
            },
        )
        self.assertIn("| requestedRetentionTimeMin | 0.1984 |", text)
        self.assertIn("| retentionTimeMin | 0.232 |", text)
        self.assertIn("| msLevels | [2] |", text)

    def test_an_unknown_value_renders_as_a_dash(self):
        text = render(NO_HITS, query={"source": "x.csv", "readMsLevel": None, "msLevels": []})
        self.assertIn("| readMsLevel | — |", text)
        self.assertIn("| msLevels | — |", text)


class SummaryTests(unittest.TestCase):
    def test_the_summary_carries_the_parsing_state(self):
        summary = report.summarize(parse_result.parse_result(UNREADABLE_HITS), top_n=5)
        self.assertEqual(summary["unparsedLines"], 1)
        self.assertTrue(summary["hitsMayBeLost"])
        self.assertEqual(summary["hitCount"], 0)

    def test_a_clean_result_is_not_flagged(self):
        summary = report.summarize(parse_result.parse_result(NO_HITS), top_n=5)
        self.assertEqual(summary["unparsedLines"], 0)
        self.assertFalse(summary["hitsMayBeLost"])

    def test_every_snapshot_key_reaches_the_report(self):
        # Section 3 renders whatever the snapshot holds, which is what makes adding a
        # parameter to the snapshot sufficient for it to appear in the report.
        # Non-integral values keep this about the key path rather than about the
        # formatter's treatment of whole floats.
        snapshot = {"minRelativePercent": 1.5, "windowMin": 0.05, "merge": "sum"}
        text = render(NO_HITS, snapshot=snapshot)
        for key, value in snapshot.items():
            self.assertIn(f"| {key} | {value} |", text)


class SnapshotShapeTests(unittest.TestCase):
    """The parameter section has to be checkable, not merely present."""

    def test_a_nested_profile_is_rendered_as_one_row_per_key(self):
        # The profile goes into the snapshot as one value; printing it as a dict literal
        # puts every setting on one escaped line, which no reader can check. Each key
        # gets its own row instead.
        text = render(NO_HITS, snapshot={"profile": {"Mode": "1", "LibrariesListedInProfile": ["mainlib"]}})
        self.assertIn("| profile.Mode | 1 |", text)
        self.assertIn("| profile.LibrariesListedInProfile | ['mainlib'] |", text)
        self.assertNotIn("{'Mode'", text)

    def test_an_empty_profile_renders_as_a_dash(self):
        text = render(NO_HITS, snapshot={"profile": {}})
        self.assertIn("| profile | — |", text)

    def test_a_list_value_is_rendered_as_a_list_literal(self):
        # Arrays stay arrays: no separator can then be confused with the values.
        text = render(NO_HITS, snapshot={"profile": {"LibraryDirsVerifiedByPreflight": ["a", "b"]}})
        self.assertIn("| profile.LibraryDirsVerifiedByPreflight | ['a', 'b'] |", text)

    def test_the_two_library_facts_are_explained_where_they_are_shown(self):
        text = render(
            NO_HITS,
            snapshot={"profile": {
                "LibrariesListedInProfile": ["mainlib"],
                "LibraryDirsVerifiedByPreflight": ["a"],
            }},
        )
        self.assertIn("LibrariesListedInProfile", text)
        self.assertIn("不代表检索范围", text)

    def test_the_note_is_absent_when_the_facts_are_absent(self):
        text = render(NO_HITS, snapshot={"profile": {"Mode": "1"}})
        self.assertNotIn("不代表检索范围", text)


    def test_the_method_snapshot_is_rendered_in_section_1(self) -> None:
        # S9：报告要能指回那份方法快照（路径 + sha256 + 状态 + 文件名）。
        text = render(
            NO_HITS,
            query={
                "source": "x.msp",
                "spectrumType": "msms",
                "methodSnapshot": {
                    "path": "out/sample.method.json",
                    "sha256": "c" * 64,
                    "methodStatus": "parsed",
                    "msStatus": "parsed",
                    "gcStatus": "missing",
                    "identityName": "Example method.m",
                    "files": {"BinPump_1.xml": "a" * 64, "AcqMethod.xml": "b" * 64},
                },
            },
        )

        self.assertIn("| method.json | out/sample.method.json |", text)
        self.assertIn("| method.json sha256 |", text)
        self.assertIn("| method.status | parsed |", text)
        self.assertIn("| method.identity.name | Example method.m |", text)
        self.assertIn("| method.files | 2 个：BinPump_1.xml, AcqMethod.xml |", text)

    def test_no_method_snapshot_means_no_method_rows(self) -> None:
        text = render(NO_HITS, query={"source": "x.msp", "spectrumType": "ei"})

        self.assertNotIn("method.json", text)


if __name__ == "__main__":
    unittest.main()
