"""The one-shot preflight CLI (``python -m nist_bridge --preflight``).

The build script uses it to verify a *copy*, not the machine's current state. The two
differ in exactly one check — ``concurrency`` — and getting it wrong is not cosmetic: a NIST
MS Search window open on the desktop used to fail the check and the freshly built copy was
deleted as "verification failed".
"""

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_bridge import __main__ as cli  # noqa: E402
from nist_reader import preflight  # noqa: E402

EI_PROFILE = (
    "[MAIN]\n"
    "Mode=1\n"
    "Library Directory=C:\\NIST\n"
    "[Search Options]\n"
    "Automatic=1\n"
    "Hits to Print=10\n"
    "Type=1\n"
    "[Libraries]\n"
    "Library_0=mainlib\n"
    "Library_1=mainlib\n"
    "Library_2=mainlib\n"
)

MSMS_PROFILE = EI_PROFILE.replace("Mode=1", "Mode=2").replace("Type=1", "Type=6")


class PreflightCliTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._dir.name)
        self.program = root / "runtime"
        self.program.mkdir()
        for name in preflight.REQUIRED_FILES:
            (self.program / name).write_text("", encoding="utf-8")
        self.library = root / "lib"
        self.library.mkdir()
        (self.library / preflight.LIBRARY_MARKER).write_text("sig", encoding="ascii")
        (self.program / "nistms.ini").write_text(EI_PROFILE, encoding="latin-1")
        self.environment = {
            "DSH_NIST_DEST": str(self.program),
            "DSH_NIST_PROFILE": "ei",
            "DSH_NIST_HITS": "10",
            "DSH_NIST_LIBS": str(self.library),
        }

    def tearDown(self):
        self._dir.cleanup()

    def _run(self, *, static_only: bool, processes: list[str] | None) -> tuple[int, str]:
        stream = io.StringIO()
        with mock.patch.dict(os.environ, self.environment), \
                mock.patch.object(preflight, "running_nist_processes", return_value=(processes, None)), \
                contextlib.redirect_stdout(stream):
            code = cli._run_preflight_cli(static_only=static_only)
        return code, stream.getvalue()

    def test_a_running_nist_instance_fails_a_real_check(self):
        # Searching while another instance is up silently never starts; the exit code has
        # to say so before anything is launched.
        code, text = self._run(static_only=False, processes=["nistms.exe"])
        self.assertEqual(code, 3)
        self.assertIn("concurrency", text)

    def test_a_running_nist_instance_does_not_fail_a_static_check(self):
        # Building a copy must not depend on what the operator has open.
        code, text = self._run(static_only=True, processes=["nistms.exe"])
        self.assertEqual(code, 0, text)
        self.assertIn("not blocking", text)

    def test_a_structural_failure_still_fails_a_static_check(self):
        # The downgrade applies to the runtime check only: a wrong profile is still wrong.
        (self.program / "nistms.ini").write_text(MSMS_PROFILE, encoding="latin-1")
        code, text = self._run(static_only=True, processes=[])
        self.assertEqual(code, 3)
        self.assertIn("profile", text)

    def test_the_declared_family_is_forwarded_and_checked(self):
        # A Tandem profile built around the EI library must be refused at build time.
        (self.program / "nistms.ini").write_text(MSMS_PROFILE, encoding="latin-1")
        self.environment.update({"DSH_NIST_PROFILE": "msms", "DSH_NIST_FAMILY": "hr"})
        code, text = self._run(static_only=True, processes=[])
        self.assertEqual(code, 3)
        self.assertIn("libraries-family", text)

    def test_a_matching_family_passes(self):
        (self.program / "nistms.ini").write_text(
            MSMS_PROFILE.replace("mainlib", "hr_msms_nist.001"), encoding="latin-1",
        )
        self.environment.update({"DSH_NIST_PROFILE": "msms", "DSH_NIST_FAMILY": "hr"})
        code, text = self._run(static_only=True, processes=[])
        self.assertEqual(code, 0, text)

    def test_a_missing_destination_is_a_usage_error(self):
        # The CLI reports "not told where" as a usage error, distinct from "the copy is bad".
        self.environment["DSH_NIST_DEST"] = ""
        code, _ = self._run(static_only=True, processes=[])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
