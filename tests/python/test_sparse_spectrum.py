"""The sparse-spectrum guard: a library query needs several fragment ions.

Measured motivation: a single-peak spectrum (the shape of an MRM/SRM or SIM scan, where every
scan holds one product ion) was submitted to ``msms-hr`` and came back ``no hits`` with
``warnings=[]`` — "the library has nothing" and "this spectrum was never searchable" looked
identical. The guard refuses it before a query is written.

The thresholds are deliberately two-tier: one peak carries no fragmentation pattern at all,
while 2-4 peaks are merely weak and can be submitted with an explicit ``allowSparse=true``.
A hard "<5 is refused" would reject legitimately sparse EI spectra.
"""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_bridge import ops  # noqa: E402


def write_peak_csv(directory: pathlib.Path, peaks: list[tuple[float, float]]) -> pathlib.Path:
    """A ``mz,intensity`` CSV holding exactly these peaks."""

    path = directory / "spectrum.csv"
    lines = ["mz,intensity", *(f"{mz},{intensity}" for mz, intensity in peaks)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def peaks(count: int, *, intensity: float = 1000.0) -> list[tuple[float, float]]:
    return [(100.0 + index, intensity - index) for index in range(count)]


class SparseVerdictTests(unittest.TestCase):
    """The rule itself, at the boundaries."""

    def test_one_peak_is_single_and_four_is_sparse(self) -> None:
        self.assertEqual(ops.sparse_spectrum_reason(1), "single")
        self.assertEqual(ops.sparse_spectrum_reason(2), "sparse")
        self.assertEqual(ops.sparse_spectrum_reason(4), "sparse")

    def test_five_peaks_are_enough(self) -> None:
        self.assertIsNone(ops.sparse_spectrum_reason(5))
        self.assertIsNone(ops.sparse_spectrum_reason(500))

    def test_zero_cannot_happen_but_is_treated_as_single(self) -> None:
        # `EMPTY_AFTER_FILTER` refuses an empty peak list upstream; if it ever got here, calling
        # it "single" is the conservative reading, not a pass.
        self.assertEqual(ops.sparse_spectrum_reason(0), "single")


class SparseGuardTests(unittest.TestCase):
    """The guard as the worker applies it."""

    def _prepare(self, directory: pathlib.Path, **overrides):
        args = {
            "source": str(directory / "spectrum.csv"),
            "spectrumType": "ei",
            "topN": 2,
            "scratchDir": str(directory / "out"),
        }
        args.update(overrides)
        return ops.op_prepare_query(args)

    def test_a_single_peak_is_refused_and_leaves_no_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            write_peak_csv(directory, peaks(1))

            with self.assertRaises(ops.OpError) as caught:
                self._prepare(directory)

            self.assertEqual(caught.exception.code, "SPECTRUM_TOO_SPARSE")
            self.assertIn("single peak", caught.exception.message)
            # Refused before writing: no query, no snapshot, nothing that looks like a run.
            self.assertFalse((directory / "out" / "queries").exists())
            self.assertFalse((directory / "out" / "logs").exists())

    def test_a_two_to_four_peak_spectrum_is_refused_as_too_sparse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            write_peak_csv(directory, peaks(4))

            with self.assertRaises(ops.OpError) as caught:
                self._prepare(directory)

            self.assertEqual(caught.exception.code, "SPECTRUM_TOO_SPARSE")
            self.assertIn("4 peaks", caught.exception.message)
            self.assertIn("allowSparse=true", caught.exception.message)

    def test_five_peaks_are_submitted_without_any_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            write_peak_csv(directory, peaks(5))

            prepared = self._prepare(directory)

            self.assertEqual(prepared["snapshot"]["peakCount"], 5)
            self.assertFalse(prepared["snapshot"]["allowSparse"])
            self.assertNotIn("sparseSpectrum", prepared["snapshot"])
            self.assertFalse(
                any("allowSparse" in warning for warning in prepared["warnings"]),
                f"no escape was used, so none may be mentioned: {prepared['warnings']}",
            )

    def test_allowSparse_submits_and_says_why(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            write_peak_csv(directory, peaks(1))

            prepared = self._prepare(directory, allowSparse=True)

            self.assertEqual(prepared["snapshot"]["peakCount"], 1)
            self.assertTrue(prepared["snapshot"]["allowSparse"])
            self.assertEqual(
                prepared["snapshot"]["sparseSpectrum"],
                {"reason": "single", "peakCount": 1, "submitted": True},
            )
            self.assertTrue(
                any("allowSparse=true" in warning for warning in prepared["warnings"]),
                f"the escape must be visible in the warnings: {prepared['warnings']}",
            )

    def test_a_preview_warns_instead_of_refusing(self) -> None:
        # A dry run exists to show what auto would pick. Refusing there would throw away exactly
        # the payload the caller came for, so it warns — and says nothing was submitted.
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            write_peak_csv(directory, peaks(1))

            prepared = self._prepare(directory, preview=True)

            self.assertTrue(prepared["snapshot"]["preview"])
            self.assertEqual(
                prepared["snapshot"]["sparseSpectrum"],
                {"reason": "single", "peakCount": 1, "submitted": False},
            )
            text = " ".join(prepared["warnings"])
            self.assertIn("would be refused", text)
            self.assertIn("nothing was submitted", text)

    def test_the_threshold_uses_the_submitted_peak_count_not_the_raw_one(self) -> None:
        # Ten peaks on disk, but `minRelativePercent=10` drops the nine weak ones: the query NIST
        # would see holds one peak, so that is what the guard must judge. Judging the raw list
        # would wave this through.
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp)
            write_peak_csv(directory, [(100.0, 1000.0), *[(200.0 + i, 1.0) for i in range(9)]])

            with self.assertRaises(ops.OpError) as caught:
                self._prepare(directory, minRelativePercent=10)

            self.assertEqual(caught.exception.code, "SPECTRUM_TOO_SPARSE")
            self.assertIn("single peak", caught.exception.message)


if __name__ == "__main__":
    unittest.main()
