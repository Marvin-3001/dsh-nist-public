"""Result-parser tests.

The fixtures in ``tests/fixtures`` are written in the exact format NIST MS Search
produces, with invented compound names: this repository must not carry
library-derived data, and a fixture that reproduces the format's edge cases tests
the parser just as well as a capture would (see ``tests/fixtures/generate.mjs``).

Everything here reads from the repository, so the suite is identical on any machine.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_reader import parse_result  # noqa: E402

FIXTURES = pathlib.Path(__file__).resolve().parents[1] / "fixtures"

TEN_HITS = FIXTURES / "srcrest-ten-hits.txt"
TWO_HITS = FIXTURES / "srcrest-two-hits.txt"
NO_HITS = FIXTURES / "srcrest-no-hits.txt"
NO_HITS_WITH_FACTOR = FIXTURES / "srcrest-no-hits-with-factor.txt"


def load(path: pathlib.Path) -> parse_result.SearchResult:
    return parse_result.parse_result(path.read_text(encoding="latin-1"))


class TenHitFixtureTests(unittest.TestCase):
    """The full field surface: two libraries, an absent CAS, tricky names."""

    def test_every_line_is_understood(self):
        result = load(TEN_HITS)
        self.assertTrue(result.recognized)
        self.assertFalse(result.no_hits)
        self.assertEqual(result.unparsed, [], "every line of a well-formed file must be parsed")
        self.assertEqual(result.hit_count, 10)
        self.assertEqual(result.library_factor, -714)
        self.assertEqual(result.query_name, "sample-01 RT12.3456 GC-EI")

    def test_the_first_hit_is_fully_decoded(self):
        top = load(TEN_HITS).hits[0]
        self.assertEqual(top.rank, 1)
        self.assertEqual(top.name, "Alpha-example")
        self.assertEqual(top.formula, "C5H2Cl3N")
        self.assertEqual(top.match_factor, 800)
        self.assertEqual(top.reverse_match_factor, 850)
        self.assertAlmostEqual(top.probability, 55.50)
        self.assertEqual(top.cas, "100-00-1")
        self.assertEqual(top.mw, 181)
        self.assertEqual(top.library, "mainlib")
        self.assertEqual(top.library_id, "12345")
        self.assertEqual(top.retention_index, 123456)

    def test_ranks_are_one_to_n_in_file_order(self):
        self.assertEqual([hit.rank for hit in load(TEN_HITS).hits], list(range(1, 11)))

    def test_a_name_with_commas_and_a_trailing_dash_survives(self):
        third = load(TEN_HITS).hits[2]
        self.assertEqual(third.name, "Gamma-example, 3,4,5-trisubstituted-")
        self.assertEqual(third.formula, "C6H2Cl3NO2")

    def test_an_entry_without_a_cas_number_is_kept_as_written(self):
        # NIST writes CAS:0 for a library entry with no registry number. Dropping the
        # hit because the field is not a real CAS number would be silent data loss.
        self.assertEqual(load(TEN_HITS).hits[2].cas, "0")

    def test_both_libraries_are_attributed_correctly(self):
        libraries = [hit.library for hit in load(TEN_HITS).hits]
        self.assertEqual(libraries.count("mainlib"), 8)
        self.assertEqual(libraries.count("replib"), 2)
        self.assertEqual(load(TEN_HITS).hits[-1].library, "replib")

    def test_the_row_shape_is_stable_for_csv(self):
        row = load(TEN_HITS).hits[0].as_row()
        self.assertEqual(
            list(row),
            ["rank", "match", "reverse_match", "probability", "name", "cas",
             "formula", "mw", "library", "library_id", "retention_index"],
        )


class TruncatedAndEmptyResultTests(unittest.TestCase):
    def test_a_two_hit_result_is_not_assumed_to_be_a_full_list(self):
        result = load(TWO_HITS)
        self.assertEqual(result.hit_count, 2)
        self.assertEqual(result.library_factor, -100)
        self.assertEqual(result.hits[0].library, "replib")
        self.assertEqual(result.unparsed, [])

    def test_a_completed_search_with_no_match(self):
        result = load(NO_HITS)
        self.assertTrue(result.recognized)
        self.assertTrue(result.no_hits)
        self.assertEqual(result.hit_count, 0)
        self.assertEqual(result.unparsed, [])
        # The verdict phrase must not leak into the query name.
        self.assertEqual(result.query_name, "sample-03")

    def test_no_match_and_library_factor_on_one_line(self):
        # Both annotations share the Unknown line; stripping only one of them would
        # leave the other glued to the query name.
        result = load(NO_HITS_WITH_FACTOR)
        self.assertTrue(result.recognized)
        self.assertTrue(result.no_hits)
        self.assertEqual(result.library_factor, -1)
        self.assertEqual(result.query_name, "sample-04 RT2.0000 MS2")
        self.assertEqual(result.hit_count, 0)


class SyntheticEdgeCaseTests(unittest.TestCase):
    """Cases the fixtures do not cover, built inline."""

    def test_crlf_line_endings_are_handled(self):
        text = (
            "Unknown: x      Compound in Library Factor = -1\r\n"
            "Hit 1  : <<A>>;<<C>>; MF: 1; RMF: 2; Prob: 3.0; CAS:1-1-1; Mw: 4; Lib: <<mainlib>>; Id: 5; RI: 6.\r\n"
        )
        result = parse_result.parse_result(text)
        self.assertEqual(result.hit_count, 1)
        self.assertEqual(result.hits[0].name, "A")
        self.assertEqual(result.unparsed, [])

    def test_a_hit_with_only_a_name_still_parses(self):
        result = parse_result.parse_result("Hit 1  : <<Only Name>>\n")
        self.assertTrue(result.recognized)
        self.assertEqual(result.hits[0].name, "Only Name")
        self.assertIsNone(result.hits[0].match_factor)
        self.assertEqual(result.hits[0].formula, "")
        self.assertEqual(result.hits[0].library, "")

    def test_unrecognized_lines_are_preserved_not_dropped(self):
        # A format addition must show up as data in a test, never as a quietly
        # shorter hit list.
        result = parse_result.parse_result(
            "Unknown: x      Compound in Library Factor = -1\n"
            "Hit 1  : <<A>>;<<C>>; MF: 1;\n"
            "Some future NIST line we do not understand\n"
        )
        self.assertEqual(result.unparsed, ["Some future NIST line we do not understand"])
        self.assertEqual(result.hit_count, 1, "an unknown line must not cost us the hit")

    def test_an_unrelated_file_is_not_reported_as_a_hitless_result(self):
        result = parse_result.parse_result("this is not a result file at all\n")
        self.assertFalse(result.recognized)
        self.assertFalse(result.no_hits)
        self.assertEqual(result.unparsed, ["this is not a result file at all"])

    def test_an_na_library_factor_is_stripped_from_the_query_name(self):
        # Measured on a real LC search: NIST appended
        # "Compound in Library Factor = N/A" to the Unknown line, and the old
        # numeric-only pattern left the whole suffix in the query name.
        result = parse_result.parse_result(
            "Unknown: sample-05 RT3.0319 MS2                        Compound in Library Factor = N/A\n"
            "Hit 1  : <<A>>;<<C>>; MF: 1;\n"
        )
        self.assertEqual(result.query_name, "sample-05 RT3.0319 MS2")
        self.assertIsNone(result.library_factor)
        self.assertEqual(result.hit_count, 1)

    def test_a_format_change_is_not_reported_as_no_hits(self):
        # The verdict line survives a format change; the hit lines do not. Calling that
        # "no hits" would invent a negative finding out of a parsing gap, which is the
        # third outcome `hits_may_be_lost` exists to separate.
        result = parse_result.parse_result(
            "Unknown: sample-01\n"
            "1: <<Alpha-example>> <<C4H3ClN2O2>> MF 800 RMF 850 Prob 55.50\n"
            "2: <<Beta-example>> <<C5H4N2O2>> MF 800 RMF 700 Prob 40.00\n"
        )
        self.assertTrue(result.recognized)
        self.assertFalse(result.no_hits)
        self.assertEqual(result.hit_count, 0)
        self.assertEqual(len(result.unparsed), 2)
        self.assertTrue(result.hits_may_be_lost)

    def test_a_real_search_with_no_hits_is_not_flagged_as_lost(self):
        for path in (NO_HITS, NO_HITS_WITH_FACTOR):
            with self.subTest(fixture=path.name):
                result = load(path)
                self.assertTrue(result.no_hits)
                self.assertFalse(
                    result.hits_may_be_lost,
                    "a genuine 'No Hits found' is a result, not a parsing failure",
                )

    def test_parsed_hits_are_never_flagged_as_lost(self):
        result = load(TEN_HITS)
        self.assertFalse(result.hits_may_be_lost)

    def test_an_empty_file_is_not_recognized(self):
        result = parse_result.parse_result("")
        self.assertFalse(result.recognized)
        self.assertEqual(result.hit_count, 0)

    def test_a_name_containing_angle_brackets_is_not_truncated(self):
        result = parse_result.parse_result(
            "Hit 1  : <<Benzene, 1,3-dichloro->>;<<C6H4Cl2>>; MF: 448; RMF: 524; "
            "Prob: 0.65; CAS:541-73-1; Mw: 146; Lib: <<replib>>; Id: 31369; RI: 1360890.\n"
        )
        hit = result.hits[0]
        self.assertEqual(hit.name, "Benzene, 1,3-dichloro-")
        self.assertEqual(hit.formula, "C6H4Cl2")
        self.assertEqual(hit.library, "replib")

    def test_nist_font_glyphs_in_hit_names_are_mapped(self):
        # Real SRCRESLT bytes: a8a2/a8a4 are alpha/beta in NIST's legacy font.
        # Latin-1 turns them into "¨¢"/"¨¤"; the parser maps the glyphs, not the
        # chemistry, and keeps the raw body as the audit trail.
        result = parse_result.parse_result(
            "Hit 1  : <<Ergosta-5,22-dien-3-ol, acetate, (3\xa8\xa2,22E)>>;"
            "<<C30H48O2>>; MF: 508; RMF: 603; Prob: 4.55; CAS:2458-53-9; "
            "Mw: 508; Lib: <<mainlib>>; Id: 1; RI: 1.\n"
            "Hit 2  : <<Androsta-1,4-dien-3-one, (6\xa8\xa2,17\xa8\xa4)-...>>;"
            "<<C19H24O2>>; MF: 1; RMF: 2; Prob: 3.0; CAS:1-1-1; Mw: 4; "
            "Lib: <<mainlib>>; Id: 2; RI: 2.\n"
        )
        self.assertEqual(result.hit_count, 2)
        self.assertIn("(3α,22E)", result.hits[0].name)
        self.assertNotIn("\xa8", result.hits[0].name)
        self.assertIn("(6α,17β)", result.hits[1].name)
        self.assertNotIn("\xa8", result.hits[1].name)
        self.assertIn("3\xa8\xa2", result.hits[0].raw)


if __name__ == "__main__":
    unittest.main()
