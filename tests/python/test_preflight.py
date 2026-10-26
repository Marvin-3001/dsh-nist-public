"""Preflight tests.

The profiles are taken from NIST's own shipped INI files so the Mode/Type
signatures and the ini parser are asserted against real content, not invented
values. Everything runs in a temporary directory: no test writes into the NIST
installation.
"""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_reader import preflight  # noqa: E402

#: NIST's shipped profiles; used as the ground truth for Mode/Type signatures.
NIST_DIR = pathlib.Path(r"D:\NIST")
MSMS_INI = NIST_DIR / "settings_MSMS.INI"
EI_INI = NIST_DIR / "settings_EI.INI"


class IniParserTests(unittest.TestCase):
    def test_repeated_sections_and_duplicate_keys_keep_the_first_value(self):
        text = (
            "[Search Options]\n"
            "Automatic=0\n"
            "Hits to Print=2\n"
            "\n"
            "[Other]\n"
            "X=1\n"
            "\n"
            "[Search Options]\n"
            "Automatic=1\n"
        )
        sections = preflight.parse_ini_sections(text)
        # The first [Search Options] wins, exactly as the program reads it.
        self.assertEqual(sections["Search Options"]["Automatic"], "0")
        self.assertEqual(sections["Search Options"]["Hits to Print"], "2")
        self.assertEqual(sections["Other"]["X"], "1")

    def test_comments_and_blank_lines_are_ignored(self):
        sections = preflight.parse_ini_sections("; note\n\n[A]\n; inner\nk=v\n")
        self.assertEqual(sections["A"], {"k": "v"})

    def test_values_containing_equals_survive(self):
        sections = preflight.parse_ini_sections("[A]\nPath=C:\\x=y\\z\n")
        self.assertEqual(sections["A"]["Path"], "C:\\x=y\\z")

    @unittest.skipUnless(MSMS_INI.exists(), "NIST profiles not installed")
    def test_real_profiles_report_the_expected_mode_and_type(self):
        msms = preflight.parse_ini_sections(MSMS_INI.read_text(encoding="latin-1"))
        self.assertEqual(msms["MAIN"]["Mode"], "2")
        self.assertEqual(msms["Search Options"]["Type"], "6")

        ei = preflight.parse_ini_sections(EI_INI.read_text(encoding="latin-1"))
        self.assertEqual(ei["MAIN"]["Mode"], "1")
        self.assertEqual(ei["Search Options"]["Type"], "1")


class Harness:
    """A throwaway runtime copy: program files, an INI, and a library directory."""

    def __init__(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._dir.name)
        self.program = self.root / "runtime"
        self.program.mkdir()
        for name in preflight.REQUIRED_FILES:
            (self.program / name).write_text("", encoding="utf-8")
        self.ini = self.program / "nistms.ini"
        self.library = self.root / "lib"
        self.library.mkdir()
        (self.library / preflight.LIBRARY_MARKER).write_text("sig", encoding="ascii")
        self.write_profile(ei=True, automatic=1, hits=10)

    def write_profile(self, *, ei: bool, automatic: int, hits: int, mode: str | None = None,
                      search_type: str | None = None, libraries: list[str] | None = None,
                      omit_libraries: bool = False) -> None:
        default_mode = "1" if ei else "2"
        default_type = "1" if ei else "6"
        text = (
            "[MAIN]\n"
            f"Mode={mode if mode is not None else default_mode}\n"
            "\n"
            "[Search Options]\n"
            f"Automatic={automatic}\n"
            f"Hits to Print={hits}\n"
            f"Type={search_type if search_type is not None else default_type}\n"
        )
        if not omit_libraries:
            names = ["mainlib", "replib"] if libraries is None else libraries
            text += "[Libraries]\n" + "".join(
                f"Library_{index}={name}\n" for index, name in enumerate(names)
            )
        self.ini.write_text(text, encoding="latin-1")

    def run(self, **overrides: object) -> preflight.PreflightReport:
        kwargs: dict[str, object] = {
            "program_path": self.program / "nistms.exe",
            "work_dir": self.program,
            "ini_path": self.ini,
            "library_dirs": [self.library],
            "spectrum_type": "ei",
            "requested_hits": 10,
        }
        kwargs.update(overrides)
        return preflight.check_environment(**kwargs)  # type: ignore[arg-type]

    def cleanup(self) -> None:
        self._dir.cleanup()


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.cleanup()

    def test_a_healthy_environment_passes_every_check(self):
        # Guard against a stray NIST instance on a developer machine.
        if preflight.running_nist_processes()[0]:
            self.skipTest("a NIST instance is running on this machine")
        report = self.h.run()
        self.assertTrue(report.ok, report.summary())
        self.assertEqual(report.warnings, [], report.summary())

    def test_a_workdir_that_is_not_the_program_directory_is_a_hard_failure(self):
        # The automation reads its locator from the program directory, so a workDir
        # anywhere else cannot work — and it fails silently, as a timeout.
        elsewhere = self.h.root / "somewhere-else"
        elsewhere.mkdir()
        report = self.h.run(work_dir=elsewhere)
        self.assertFalse(report.ok)
        failed = {check.name: check for check in report.failures}
        self.assertIn("workdir-location", failed)
        check = failed["workdir-location"]
        self.assertIn(str(elsewhere), check.detail)
        self.assertIn(str(self.h.program), check.detail)
        # The fix has to name the right target, including the WorkDir32 mistake the
        # NIST manual invites.
        self.assertIn(str(self.h.program), check.fix)
        self.assertIn("WorkDir32", check.fix)

    def test_an_ini_outside_the_runtime_copy_is_a_hard_failure(self):
        # Validating a file NIST never opens reports a profile the search will not run
        # under — the failure mode this whole check exists to prevent.
        stray = self.h.root / "settings_EI.INI"
        stray.write_text(self.h.ini.read_text(encoding="latin-1"), encoding="latin-1")
        report = self.h.run(ini_path=stray)
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "profile-source")
        self.assertIn(str(stray), check.detail)
        self.assertIn(str(self.h.ini), check.detail)

    def test_a_different_ini_in_the_same_directory_is_a_hard_failure(self):
        # A runtime copy also carries NIST's own saved profiles (settings_EI.INI /
        # settings_MSMS.INI / settings_PEP.INI). An INI *next to* nistms.ini is not the file
        # the automation opens, so accepting it reports a profile the search never uses.
        decoy = self.h.program / "settings_EI.INI"
        decoy.write_text(self.h.ini.read_text(encoding="latin-1"), encoding="latin-1")
        report = self.h.run(ini_path=decoy)
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "profile-source")
        self.assertIn(str(decoy), check.detail)
        self.assertIn(str(self.h.ini), check.detail)
        self.assertNotIn("runtime copy's own", check.detail)

    def test_the_runtime_ini_is_recognised_under_the_filesystem_case(self):
        if sys.platform != "win32":
            self.skipTest("case-insensitive path comparison is a Windows property")
        report = self.h.run(ini_path=self.h.program / "NISTMS.INI")
        check = next(c for c in report.checks if c.name == "profile-source")
        self.assertEqual(check.status, preflight.CheckStatus.OK, report.summary())

    def test_our_own_running_search_is_not_reported_as_a_foreign_instance(self):
        # `nist_check` does not take the search slot, so it can run during a search; the
        # instance the process probe then sees is this plugin's own, and telling the caller
        # to "close NIST MS Search" would send them after the wrong thing.
        original = preflight.running_nist_processes
        preflight.running_nist_processes = lambda: (["nistms.exe"], None)
        try:
            report = self.h.run(self_search_in_progress=True)
        finally:
            preflight.running_nist_processes = original
        check = next(c for c in report.checks if c.name == "concurrency")
        self.assertEqual(check.status, preflight.CheckStatus.WARN)
        self.assertIn("in flight", check.detail)
        self.assertNotIn("close NIST MS Search", check.fix)

    def test_a_foreign_instance_is_still_a_failure(self):
        # The warning above must not weaken the real case: an instance this plugin did not
        # start absorbs the launch and the search silently never runs.
        original = preflight.running_nist_processes
        preflight.running_nist_processes = lambda: (["nistms.exe"], None)
        try:
            report = self.h.run()
        finally:
            preflight.running_nist_processes = original
        check = next(c for c in report.checks if c.name == "concurrency")
        self.assertEqual(check.status, preflight.CheckStatus.FAIL)

    def test_a_correct_layout_passes_the_location_checks(self):
        report = self.h.run()
        passed = {check.name: check for check in report.checks if check.status == "ok"}
        self.assertIn("workdir-location", passed)
        self.assertIn("profile-source", passed)
        # The profile verdict must name the file it came from, so a reader can see both.
        self.assertIn(str(self.h.ini), passed["profile"].detail)

    def test_an_unanswerable_process_probe_warns_instead_of_passing(self):
        # "Could not verify" must not be presented as "verified". A live instance is
        # exactly what this probe exists to catch, and the symptom of missing it is a
        # search that silently never starts.
        original = preflight.subprocess.run

        def denied(*_args, **_kwargs):
            raise OSError("Access is denied")

        preflight.subprocess.run = denied
        try:
            report = self.h.run()
        finally:
            preflight.subprocess.run = original

        concurrency = next(c for c in report.checks if c.name == "concurrency")
        self.assertEqual(concurrency.status, preflight.CheckStatus.WARN)
        self.assertIn("Access is denied", concurrency.detail)
        self.assertTrue(report.ok, "a warning must not refuse the search on its own")

    def test_profile_mismatch_is_a_hard_failure_naming_both_sides(self):
        self.h.write_profile(ei=False, automatic=1, hits=10)  # Tandem profile
        report = self.h.run(spectrum_type="ei")
        self.assertFalse(report.ok)
        failed = {check.name for check in report.failures}
        self.assertIn("profile", failed)
        detail = next(c.detail for c in report.failures if c.name == "profile")
        self.assertIn("Mode=2", detail)
        self.assertIn("Mode=1", detail)
        # The fix must mention the real-world symptom, because that is how the POC
        # failure presented: no hits at all, no error.
        fix = next(c.fix for c in report.failures if c.name == "profile")
        self.assertIn("No Hits found", fix)

    def test_msms_request_against_an_ei_profile_fails_the_same_way(self):
        report = self.h.run(spectrum_type="msms")
        self.assertFalse(report.ok)
        self.assertIn("profile", {c.name for c in report.failures})

    def test_automatic_search_off_is_a_failure_with_a_pointer_to_the_dialog(self):
        self.h.write_profile(ei=True, automatic=0, hits=10)
        report = self.h.run()
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "auto-search")
        self.assertIn("Library Search Options", check.fix)
        self.assertIn("never searched", check.fix)

    def test_hit_ceiling_is_a_warning_not_a_failure(self):
        self.h.write_profile(ei=True, automatic=1, hits=2)
        report = self.h.run(requested_hits=10)
        self.assertTrue(report.ok, report.summary())
        ceiling = next(c for c in report.checks if c.name == "hit-ceiling")
        self.assertEqual(ceiling.status, preflight.CheckStatus.WARN)
        self.assertIn("at most 2", ceiling.detail)

    def test_unreadable_hit_ceiling_warns_and_assumes_two(self):
        self.h.ini.write_text("[MAIN]\nMode=1\n[Search Options]\nAutomatic=1\nType=1\n", encoding="latin-1")
        report = self.h.run(requested_hits=5)
        ceiling = next(c for c in report.checks if c.name == "hit-ceiling")
        self.assertEqual(ceiling.status, preflight.CheckStatus.WARN)
        self.assertIn("assuming the default of 2", ceiling.detail)
        self.assertIn("Hits to Print", ceiling.fix)

    def test_missing_program_is_reported_with_the_runtime_copy_hint(self):
        report = self.h.run(program_path=self.h.root / "nope" / "nistms.exe")
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "program")
        self.assertIn("runtime copy", check.fix)

    def test_launcher_executable_is_rejected_by_name(self):
        launcher = self.h.program / "nistms$.exe"
        launcher.write_text("", encoding="utf-8")
        report = self.h.run(program_path=launcher)
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "program")
        self.assertIn("launcher", check.detail)

    def test_incomplete_program_directory_lists_what_is_missing(self):
        (self.h.program / "nistcmn.dll").unlink()
        report = self.h.run()
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "program")
        self.assertIn("nistcmn.dll", check.detail)

    def test_unreadable_profile_is_reported_as_truncated(self):
        self.h.ini.write_text("[MAIN]\nLibrary Directory=D:\\NIST\\\n", encoding="latin-1")
        report = self.h.run()
        self.assertFalse(report.ok)
        self.assertIn("profile", {c.name for c in report.failures})

    def test_missing_ini_names_the_profile_to_copy(self):
        (self.h.program / "nistms.ini").unlink()
        report = self.h.run()
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "profile")
        self.assertIn("settings_EI.INI", check.fix)

    def test_library_without_the_marker_is_rejected(self):
        (self.h.library / preflight.LIBRARY_MARKER).unlink()
        report = self.h.run()
        self.assertFalse(report.ok)
        self.assertIn("libraries", {c.name for c in report.failures})

    def test_missing_library_directory_is_rejected(self):
        report = self.h.run(library_dirs=[self.h.root / "absent"])
        self.assertFalse(report.ok)
        self.assertIn("libraries", {c.name for c in report.failures})

    def test_unknown_spectrum_type_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            self.h.run(spectrum_type="nmr")

    def test_work_dir_must_exist(self):
        report = self.h.run(work_dir=self.h.root / "absent")
        self.assertFalse(report.ok)
        self.assertIn("workdir", {c.name for c in report.failures})

    def test_a_confined_interpreter_probe_warns_instead_of_failing(self):
        """A Python child that cannot write is not evidence the plugin cannot write.

        The Node layer owns this write (it is the process that can hold the wider
        access), so the interpreter's own denial must not block the deployment.
        """
        from unittest import mock

        with mock.patch.object(pathlib.Path, "write_text", side_effect=PermissionError(13, "denied")):
            report = self.h.run()
        check = next(c for c in report.checks if c.name == "workdir")
        self.assertEqual(check.status, preflight.CheckStatus.WARN)
        self.assertIn("Node layer", check.fix)

    def test_the_callers_probe_result_is_authoritative_when_denied(self):
        report = self.h.run(work_dir_writable=False, work_dir_probe_error="EACCES: permission denied")
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "workdir")
        self.assertIn("EACCES", check.detail)

    def test_the_callers_probe_result_is_authoritative_when_allowed(self):
        report = self.h.run(work_dir_writable=True)
        check = next(c for c in report.checks if c.name == "workdir")
        self.assertEqual(check.status, preflight.CheckStatus.OK)
        self.assertIn("verified by the caller", check.detail)

    def test_workdir32_is_reported_as_context_only(self):
        win_ini = self.h.root / "WIN.INI"
        win_ini.write_text("[NISTMS]\nPath32=D:\\NIST\\\nWorkDir32=D:\\NIST-work\\\n", encoding="latin-1")
        report = self.h.run(win_ini=win_ini)
        context = next(c for c in report.checks if c.name == "workdir-context")
        self.assertEqual(context.status, preflight.CheckStatus.OK)
        self.assertEqual(report.profile["WorkDir32"], "D:\\NIST-work\\")
        # A mismatch with workDir must not fail the run: the POC proved the
        # automation does not use WorkDir32 for the locator or result files.
        self.assertTrue(report.ok, report.summary())

    def test_report_serializes_for_the_tool_layer(self):
        payload = self.h.run().as_dict()
        self.assertIn("ok", payload)
        self.assertIn("checks", payload)
        self.assertIsInstance(payload["checks"], list)
        first = payload["checks"][0]  # type: ignore[index]
        self.assertEqual(set(first), {"name", "status", "detail", "fix"})

    def test_read_work_dir_handles_a_missing_file(self):
        self.assertIsNone(preflight.read_work_dir(self.h.root / "absent.ini"))


class LibraryFactTests(unittest.TestCase):
    """The two library facts, and the check that makes an empty selection visible.

    They are recorded because NIST's own result file never says which libraries were in
    play: without them, "the library had nothing" and "the search looked at the wrong
    libraries" leave identical evidence.
    """

    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.cleanup()

    def test_the_profile_records_the_libraries_the_ini_lists(self):
        # `Order_n` lives in the same section and its values are not library names; the
        # two series are not one-to-one, so the key pattern has to do the selecting.
        self.h.write_profile(ei=True, automatic=1, hits=10, libraries=["alpha", "beta", "gamma"])
        with self.h.ini.open("a", encoding="latin-1") as handle:
            handle.write("Order_0=1 1\nOrder_1=2 1 2\n")
        report = self.h.run()
        self.assertEqual(
            report.profile["LibrariesListedInProfile"], ["alpha", "beta", "gamma"],
        )
        check = next(c for c in report.checks if c.name == "libraries-selection")
        self.assertEqual(check.status, preflight.CheckStatus.OK)
        self.assertIn("3 libraries", check.detail)

    def test_the_libraries_are_ordered_by_index_not_by_file_order(self):
        self.h.write_profile(ei=True, automatic=1, hits=10, libraries=["first", "second", "third"])
        text = self.h.ini.read_text(encoding="latin-1")
        # Reverse the physical order: Library_2 before Library_0.
        lines = text.splitlines()
        head = [line for line in lines if not line.startswith("Library_")]
        tail = ["Library_2=third", "Library_0=first", "Library_1=second"]
        self.h.ini.write_text("\n".join(head + tail) + "\n", encoding="latin-1")
        report = self.h.run()
        self.assertEqual(report.profile["LibrariesListedInProfile"], ["first", "second", "third"])

    def test_an_empty_library_selection_warns_and_records_an_empty_list(self):
        # Present but empty is a fact ("lists none"), not "could not read it": it is
        # recorded as [] so the two states stay distinguishable.
        self.h.write_profile(ei=True, automatic=1, hits=10, libraries=[])
        report = self.h.run()
        self.assertEqual(report.profile["LibrariesListedInProfile"], [])
        check = next(c for c in report.checks if c.name == "libraries-selection")
        self.assertEqual(check.status, preflight.CheckStatus.WARN)
        self.assertIn("lists no libraries", check.detail)
        # A warning about an unmeasured consequence must not refuse the search.
        self.assertTrue(report.ok, report.summary())

    def test_a_profile_without_a_libraries_section_warns_and_records_nothing(self):
        self.h.write_profile(ei=True, automatic=1, hits=10, omit_libraries=True)
        report = self.h.run()
        self.assertNotIn("LibrariesListedInProfile", report.profile)
        check = next(c for c in report.checks if c.name == "libraries-selection")
        self.assertEqual(check.status, preflight.CheckStatus.WARN)
        self.assertIn("no [Libraries] section", check.detail)

    def test_only_directories_with_the_library_marker_are_recorded(self):
        good = self.h.root / "goodlib"
        good.mkdir()
        (good / preflight.LIBRARY_MARKER).write_text("sig", encoding="ascii")
        empty = self.h.root / "not-a-library"
        empty.mkdir()
        report = self.h.run(library_dirs=[good, empty])
        self.assertEqual(
            report.profile["LibraryDirsVerifiedByPreflight"], [str(good)],
            "a directory that failed verification must not be presented as verified",
        )
        self.assertFalse(report.ok, "a missing marker is still a hard failure")

    def test_verified_directories_keep_the_configured_order(self):
        second = self.h.root / "lib2"
        second.mkdir()
        (second / preflight.LIBRARY_MARKER).write_text("sig", encoding="ascii")
        report = self.h.run(library_dirs=[self.h.library, second])
        self.assertEqual(
            report.profile["LibraryDirsVerifiedByPreflight"], [str(self.h.library), str(second)],
        )

    def test_both_library_facts_are_recorded_even_when_the_profile_mismatches(self):
        # Under a profile mismatch the archive is exactly where a reader needs to know
        # which libraries were in play, so neither fact may be conditional on agreement.
        self.h.write_profile(ei=False, automatic=1, hits=10, libraries=["tandemlib"])
        report = self.h.run()
        self.assertFalse(report.ok)
        self.assertEqual(report.profile["LibrariesListedInProfile"], ["tandemlib"])
        self.assertEqual(report.profile["LibraryDirsVerifiedByPreflight"], [str(self.h.library)])

    # ---- the family check: the listed library must belong to the profile's own side ----

    def test_an_ei_profile_listing_a_tandem_library_is_a_hard_failure(self):
        # The 10-22 accident: an EI profile whose [Libraries] points at a Tandem library
        # returns "No Hits found" for every spectrum, including reference compounds.
        self.h.write_profile(ei=True, automatic=1, hits=10, libraries=["hr_msms_nist.001"])
        report = self.h.run()
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "libraries-family")
        self.assertIn("hr_msms_nist.001", check.detail)
        self.assertIn("EI", check.detail)

    def test_a_tandem_profile_listing_ei_libraries_is_a_hard_failure(self):
        # This half needs no libraryFamily: the profile type alone contradicts the library.
        self.h.write_profile(ei=False, automatic=1, hits=10, libraries=["mainlib"])
        report = self.h.run(spectrum_type="msms")
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "libraries-family")
        self.assertIn("mainlib", check.detail)
        self.assertIn("Tandem", check.detail)

    def test_a_declared_family_must_match_the_library_the_profile_lists(self):
        # `auto` picks a profile by this field, so a mismatch sends every file to the
        # wrong library while every other check passes.
        self.h.write_profile(ei=False, automatic=1, hits=10, libraries=["lr_msms_nist.001"])
        report = self.h.run(spectrum_type="msms", library_family="hr")
        self.assertFalse(report.ok)
        check = next(c for c in report.failures if c.name == "libraries-family")
        self.assertIn("lr_msms_nist.001", check.detail)
        self.assertIn("lr", check.detail)

    def test_a_matching_declared_family_passes_and_is_recorded(self):
        self.h.write_profile(ei=False, automatic=1, hits=10, libraries=["hr_msms_nist.001"])
        report = self.h.run(spectrum_type="msms", library_family="hr")
        self.assertEqual(report.profile["LibraryFamily"], "hr")
        check = next(c for c in report.checks if c.name == "libraries-family")
        self.assertEqual(check.status, preflight.CheckStatus.OK, report.summary())

    def test_a_user_library_leaves_the_declared_family_unverified(self):
        # A user library name cannot be classified; guessing a family would be worse than
        # saying that this build cannot verify it.
        self.h.write_profile(ei=False, automatic=1, hits=10, libraries=["my_tandem_lib"])
        report = self.h.run(spectrum_type="msms", library_family="hr")
        check = next(c for c in report.checks if c.name == "libraries-family")
        self.assertEqual(check.status, preflight.CheckStatus.WARN, report.summary())
        self.assertIn("cannot be classified", check.detail)

    def test_an_ei_profile_declaring_a_tandem_family_is_a_hard_failure(self):
        # The declaration is what `auto` matches on, so an EI profile claiming `hr` would
        # never be selected — and if it were reached by name, its label would be a lie.
        self.h.write_profile(ei=True, automatic=1, hits=10, libraries=["mainlib"])
        report = self.h.run(library_family="hr")
        check = next(c for c in report.checks if c.name == "libraries-family")
        self.assertEqual(check.status, preflight.CheckStatus.FAIL, report.summary())
        self.assertIn("Tandem family", check.detail)

    def test_a_tandem_profile_declaring_mainlib_is_a_hard_failure(self):
        self.h.write_profile(ei=False, automatic=1, hits=10, libraries=["hr_msms_nist.001"])
        report = self.h.run(spectrum_type="msms", library_family="mainlib")
        check = next(c for c in report.checks if c.name == "libraries-family")
        self.assertEqual(check.status, preflight.CheckStatus.FAIL, report.summary())
        self.assertIn("EI family", check.detail)

    def test_a_declared_family_auto_never_emits_warns(self):
        # A deployment-specific value stays reachable by name, but auto can never select it;
        # saying so beats silently accepting a declaration nothing uses.
        self.h.write_profile(ei=False, automatic=1, hits=10, libraries=["hr_msms_nist.001"])
        report = self.h.run(spectrum_type="msms", library_family="replib2")
        check = next(c for c in report.checks if c.name == "libraries-family")
        self.assertEqual(check.status, preflight.CheckStatus.WARN, report.summary())
        self.assertIn("never emits", check.detail)

    def test_a_library_family_is_classified_only_from_names_this_build_knows(self):
        cases = {
            "mainlib": "ei",
            "replib": "ei",
            "nist_ri": "ei",
            "hr_msms_nist.001": "hr",
            "lr_msms_nist.001": "lr",
            "apci_msms_nist.001": "apci",
            "hr_msms_nist#2": "hr",
            "acme_msms.001": "tandem",
            "my_library": None,
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(preflight.library_family_of(name), expected)


class ProfileFactTests(unittest.TestCase):
    """The facts the archive needs to say *which* profile produced a result."""

    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.cleanup()

    def test_profile_name_and_runtime_are_recorded(self):
        report = self.h.run(profile_name="ei-mainlib", runtime_dir=str(self.h.program))
        self.assertEqual(report.profile["ProfileName"], "ei-mainlib")
        self.assertEqual(report.profile["RuntimeDir"], str(self.h.program))

    def test_absent_names_do_not_add_keys(self):
        report = self.h.run()
        self.assertNotIn("ProfileName", report.profile)
        self.assertNotIn("RuntimeDir", report.profile)

    def test_library_root_and_installed_directories_are_recorded(self):
        root = self.h.root / "NIST"
        root.mkdir()
        (root / "mainlib").mkdir()
        (root / "mainlib" / preflight.LIBRARY_MARKER).write_text("sig", encoding="ascii")
        (root / "replib").mkdir()
        (root / "replib" / preflight.LIBRARY_MARKER).write_text("sig", encoding="ascii")
        (root / "empty").mkdir()

        text = self.h.ini.read_text(encoding="latin-1").replace(
            "[MAIN]\n", f"[MAIN]\nLibrary Directory={root}\\\n", 1,
        )
        self.h.ini.write_text(text, encoding="latin-1")

        report = self.h.run()
        self.assertEqual(report.profile["LibraryRoot"], f"{root}\\")
        self.assertEqual(report.profile["InstalledLibraryDirs"], ["mainlib", "replib"])

    def test_a_missing_library_root_is_not_invented(self):
        missing = self.h.root / "nope"
        text = self.h.ini.read_text(encoding="latin-1").replace(
            "[MAIN]\n", f"[MAIN]\nLibrary Directory={missing}\n", 1,
        )
        self.h.ini.write_text(text, encoding="latin-1")
        report = self.h.run()
        self.assertEqual(report.profile["LibraryRoot"], str(missing))
        self.assertNotIn("InstalledLibraryDirs", report.profile)


if __name__ == "__main__":
    unittest.main()
