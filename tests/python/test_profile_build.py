"""Profile-INI build tests: only the owned lines change, and the invariants hold."""

from __future__ import annotations

import contextlib
import io
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_reader import profile_build  # noqa: E402


def template(*, eol: str = "\r\n", slots: int = 7, libraries: list[str] | None = None) -> str:
    names = libraries if libraries is not None else ["mainlib", "replib", "hr_msms_nist#2"] + [""] * (slots - 3)
    names = (names + [""] * slots)[:slots]
    lines = [
        "[MAIN]",
        "Version=2.0",
        "Mode=2",
        "Library Directory=D:\\NIST\\",
        "",
        "[Search Options]",
        "Automatic=0",
        "Hits to Print=2",
        "Type=6",
        "",
        "[Libraries]",
        *[f"Library_{index}={name}" for index, name in enumerate(names)],
        "Order_0=1 1",
        "Order_1=1 3",
        "",
        "[Search Options]",
        "Automatic=9",
        "Type=9",
        "",
    ]
    return eol.join(lines)


class PlanTests(unittest.TestCase):
    def test_ei_sets_mode_type_automatic_hits_and_every_non_empty_slot(self):
        source = template()
        result = profile_build.plan(source, profile="ei", library="mainlib", hits=10)
        values = profile_build.parse_values(result.text)
        self.assertEqual(values["Mode"], "1")
        self.assertEqual(values["Type"], "1")
        self.assertEqual(values["Automatic"], "1")
        self.assertEqual(values["Hits to Print"], "10")
        self.assertEqual(values["Libraries"], ["mainlib"] * 3)
        self.assertEqual(result.slot_count, 3)

    def test_msms_sets_mode_two_type_six(self):
        result = profile_build.plan(template(), profile="msms", library="hr_msms_nist.001", hits=10)
        values = profile_build.parse_values(result.text)
        self.assertEqual((values["Mode"], values["Type"]), ("2", "6"))

    def test_order_lines_and_non_target_lines_are_byte_identical(self):
        source = template()
        result = profile_build.plan(source, profile="ei", library="mainlib", hits=10)
        source_lines = source.splitlines(keepends=True)
        built_lines = result.text.splitlines(keepends=True)
        changed = {int(item["line"]) - 1 for item in result.changed}
        for index, (before, after) in enumerate(zip(source_lines, built_lines)):
            if index not in changed:
                self.assertEqual(before, after, f"line {index + 1} must not change")
        self.assertIn("Order_0=1 1\r\n", result.text)
        self.assertIn("Order_1=1 3\r\n", result.text)

    def test_line_count_and_crlf_count_do_not_change(self):
        source = template()
        result = profile_build.plan(source, profile="ei", library="mainlib", hits=10)
        self.assertEqual(source.count("\r\n"), result.text.count("\r\n"))
        self.assertEqual(len(source.splitlines()), len(result.text.splitlines()))

    def test_lf_template_keeps_lf(self):
        source = template(eol="\n")
        result = profile_build.plan(source, profile="ei", library="mainlib", hits=10)
        self.assertNotIn("\r\n", result.text)
        self.assertEqual(source.count("\n"), result.text.count("\n"))

    def test_verify_accepts_a_correct_build(self):
        source = template()
        result = profile_build.plan(source, profile="ei", library="mainlib", hits=10)
        self.assertEqual(profile_build.verify(source, result.text, result), [])

    def test_verify_rejects_a_changed_non_target_line(self):
        source = template()
        result = profile_build.plan(source, profile="ei", library="mainlib", hits=10)
        tampered = result.text.replace("Version=2.0", "Version=9.9", 1)
        violations = profile_build.verify(source, tampered, result)
        self.assertTrue(any("line 2 changed" in item for item in violations), violations)

    def test_fewer_than_three_slots_is_refused(self):
        with self.assertRaises(profile_build.BuildError) as caught:
            profile_build.plan(template(slots=2), profile="ei", library="mainlib", hits=10)
        self.assertEqual(caught.exception.code, "BUILD_TOO_FEW_LIBRARY_SLOTS")

    def test_no_libraries_section_is_refused(self):
        source = "[MAIN]\nMode=2\n\n[Search Options]\nAutomatic=0\nHits to Print=2\nType=6\n"
        with self.assertRaises(profile_build.BuildError) as caught:
            profile_build.plan(source, profile="ei", library="mainlib", hits=10)
        self.assertEqual(caught.exception.code, "BUILD_NO_LIBRARIES")

    def test_missing_mode_is_refused(self):
        source = template().replace("Mode=2\r\n", "")
        with self.assertRaises(profile_build.BuildError) as caught:
            profile_build.plan(source, profile="ei", library="mainlib", hits=10)
        self.assertEqual(caught.exception.code, "BUILD_KEY_MISSING")

    def test_a_library_path_is_refused(self):
        # `Library_n` holds a library NAME under [MAIN] Library Directory. A path cannot
        # resolve there, and the profile then searches nothing while every check passes.
        for path in (r"D:\NIST\mainlib", "D:/NIST/mainlib", r"..\mainlib"):
            with self.subTest(path=path):
                with self.assertRaises(profile_build.BuildError) as caught:
                    profile_build.plan(template(), profile="ei", library=path, hits=10)
                self.assertEqual(caught.exception.code, "BUILD_BAD_LIBRARY")

    def test_a_library_name_containing_a_hash_is_accepted(self):
        # NIST writes `hr_msms_nist#2`; only path separators and drives are refused.
        result = profile_build.plan(
            template(), profile="msms", library="hr_msms_nist#2", hits=10,
        )
        self.assertEqual(result.values["Library"], "hr_msms_nist#2")
        self.assertIn("Library_0=hr_msms_nist#2", result.text)

    def test_duplicate_search_options_only_the_first_is_changed(self):
        result = profile_build.plan(template(), profile="ei", library="mainlib", hits=10)
        self.assertIn("Automatic=1", result.text)
        self.assertIn("Automatic=9", result.text)
        self.assertEqual(result.text.count("Automatic="), 2)
        self.assertIn("Type=9", result.text)


class CliTests(unittest.TestCase):
    def test_dry_run_writes_nothing_and_reports_the_diff(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            source = root / "settings_EI.INI"
            source.write_text(template(), encoding="latin-1", newline="")
            destination = root / "nistms.ini"
            with contextlib.redirect_stdout(io.StringIO()):
                code = profile_build.main([
                    "--template", str(source),
                    "--out", str(destination),
                    "--profile", "ei",
                    "--library", "mainlib",
                    "--hits", "10",
                    "--dry-run",
                ])
            self.assertEqual(code, 0)
            self.assertFalse(destination.exists())

    def test_apply_writes_the_built_ini(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            source = root / "settings_EI.INI"
            source.write_text(template(), encoding="latin-1", newline="")
            destination = root / "nistms.ini"
            with contextlib.redirect_stdout(io.StringIO()):
                code = profile_build.main([
                    "--template", str(source),
                    "--out", str(destination),
                    "--profile", "ei",
                    "--library", "mainlib",
                    "--hits", "10",
                ])
            self.assertEqual(code, 0)
            self.assertTrue(destination.exists())
            self.assertEqual(profile_build.parse_values(destination.read_text(encoding="latin-1"))["Mode"], "1")
            self.assertIn(b"\r\n", destination.read_bytes())


if __name__ == "__main__":
    unittest.main()
