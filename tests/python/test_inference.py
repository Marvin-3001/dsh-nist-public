"""Decision-rule tests.

The rules are pure functions of the acquisition facts and the selected scan, so every
branch can be exercised without NIST, without pymzML, and without a real file.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_reader.acquisition import Acquisition  # noqa: E402
from nist_reader.inference import (  # noqa: E402
    Inference,
    ScanFacts,
    infer,
    refusal_message,
)


def ei_acq() -> Acquisition:
    return Acquisition(ionization=("electron ionization",), analyzers=("quadrupole",))


def esi_acq(*analyzers: str) -> Acquisition:
    return Acquisition(ionization=("electrospray ionization",), analyzers=tuple(analyzers))


class EvidenceTests(unittest.TestCase):
    """What the evidence quotes: the facts a reader needs to check the decision."""

    def test_the_model_is_quoted_when_the_file_records_it(self):
        acquisition = Acquisition(
            ionization=("electron ionization",),
            analyzers=("quadrupole",),
            instrument_models=("SingleQuadrupole",),
        )
        result = infer(acquisition, ScanFacts(ms_level=1), file_ms1=100)

        self.assertIn("model: SingleQuadrupole", result.evidence)

    def test_a_missing_model_says_not_recorded(self):
        result = infer(ei_acq(), ScanFacts(ms_level=1), file_ms1=100)

        self.assertIn("model: not recorded", result.evidence)

    def test_an_unavailable_ontology_is_distinguished_from_not_recorded(self):
        acquisition = Acquisition(
            ionization=("electrospray ionization",),
            analyzers=("orbitrap",),
            model_note="not determined: no usable psi-ms ontology in the local cache",
        )
        result = infer(acquisition, ScanFacts(ms_level=2, precursor_mz=300.0), file_ms2=1)

        self.assertTrue(
            any(line.startswith("model: not determined") for line in result.evidence)
        )
        self.assertNotIn("model: not recorded", result.evidence)


class DecideTests(unittest.TestCase):
    def test_ei_ms1_is_ei_mainlib(self):
        result = infer(ei_acq(), ScanFacts(ms_level=1, retention_time_min=15.9459), file_ms1=5767)
        self.assertEqual(result.verdict, "ei")
        self.assertEqual(result.confidence, "decisive")
        self.assertEqual(result.spectrum_type, "ei")
        self.assertEqual(result.library_family, "mainlib")
        self.assertIsNone(result.code)

    def test_esi_ms2_with_precursor_and_tof_is_hr(self):
        result = infer(
            esi_acq("quadrupole", "time-of-flight"),
            ScanFacts(ms_level=2, precursor_mz=144.9825, retention_time_min=0.5048),
            file_ms1=11, file_ms2=45,
        )
        self.assertEqual((result.verdict, result.spectrum_type), ("msms", "msms"))
        # The spectrum type is decisive; the family is inferred from the analyzer, so the
        # combined confidence is one step lower.
        self.assertEqual(result.confidence, "supported")
        self.assertEqual(result.library_family, "hr")

    def test_esi_ms2_on_a_low_resolution_analyzer_is_lr(self):
        result = infer(esi_acq("quadrupole"), ScanFacts(ms_level=2, precursor_mz=300.1), file_ms2=1)
        self.assertEqual(result.library_family, "lr")
        self.assertEqual(result.confidence, "supported")

    def test_apci_ms2_is_the_apci_library(self):
        result = infer(
            Acquisition(ionization=("atmospheric pressure chemical ionization",), analyzers=("time-of-flight",)),
            ScanFacts(ms_level=2, precursor_mz=250.0),
        )
        self.assertEqual(result.verdict, "msms")
        self.assertEqual(result.library_family, "apci")
        self.assertEqual(result.confidence, "decisive")

    def test_esi_ms1_with_ms2_in_the_file_is_wrong_level(self):
        result = infer(esi_acq("orbitrap"), ScanFacts(ms_level=1, retention_time_min=1.0), file_ms1=42, file_ms2=45)
        self.assertEqual(result.code, "INFERENCE_WRONG_LEVEL")
        self.assertIn("readMsLevel=2", " ".join(result.suggestions))
        self.assertIsNone(result.spectrum_type)

    def test_esi_ms1_without_ms2_is_unsupported(self):
        result = infer(esi_acq("orbitrap"), ScanFacts(ms_level=1), file_ms1=42)
        self.assertEqual(result.code, "INFERENCE_UNSUPPORTED")
        self.assertIn("only MS1", result.reason)

    def test_ei_ms2_is_unsupported(self):
        result = infer(ei_acq(), ScanFacts(ms_level=2, precursor_mz=200.0))
        self.assertEqual(result.code, "INFERENCE_UNSUPPORTED")
        self.assertIn("EI ionization", result.reason)

    def test_ms2_without_a_precursor_is_unsupported(self):
        result = infer(esi_acq("orbitrap"), ScanFacts(ms_level=2, precursor_mz=None))
        self.assertEqual(result.code, "INFERENCE_UNSUPPORTED")
        self.assertIn("precursorMz", " ".join(result.suggestions))

    def test_no_ionization_with_ms2_and_precursor_is_the_supported_ms2_path(self):
        result = infer(
            Acquisition(analyzers=("time-of-flight",)),
            ScanFacts(ms_level=2, precursor_mz=144.98),
            file_ms2=3,
        )
        self.assertEqual(result.verdict, "msms")
        self.assertEqual(result.confidence, "supported")
        self.assertIn("cannot be excluded", result.reason)

    def test_no_ionization_and_ms1_is_ambiguous(self):
        result = infer(Acquisition(), ScanFacts(ms_level=1))
        self.assertEqual(result.code, "INFERENCE_AMBIGUOUS")
        self.assertIsNone(result.spectrum_type)

    def test_multiple_ionization_families_are_a_conflict(self):
        result = infer(
            Acquisition(ionization=("electron ionization", "electrospray ionization")),
            ScanFacts(ms_level=1),
        )
        self.assertEqual(result.code, "INFERENCE_CONFLICT")
        self.assertIn("more than one ionization", result.reason)

    def test_an_inlet_is_not_an_ionization_family(self):
        # "electrospray inlet" belongs to the source component but describes the inlet;
        # treating it as ESI made the first four-file run report a false conflict.
        result = infer(
            Acquisition(ionization=("electrospray inlet",)),
            ScanFacts(ms_level=1),
        )
        self.assertEqual(result.code, "INFERENCE_AMBIGUOUS")

    def test_a_peak_csv_has_no_metadata(self):
        result = infer(Acquisition(error="not an XML/mzML document"), ScanFacts(ms_level=None))
        self.assertEqual(result.code, "INFERENCE_NO_METADATA")
        self.assertIn("pass profile", " ".join(result.suggestions))

    def test_an_unreadable_header_is_not_the_same_as_no_ionization(self):
        result = infer(Acquisition(error="ParseError: truncated"), ScanFacts(ms_level=1))
        self.assertEqual(result.code, "INFERENCE_NO_METADATA")
        self.assertIn("truncated", " ".join(result.evidence))

    def test_chemical_ionization_is_not_ei(self):
        result = infer(
            Acquisition(ionization=("chemical ionization",), analyzers=("quadrupole",)),
            ScanFacts(ms_level=1),
        )
        self.assertEqual(result.code, "INFERENCE_UNSUPPORTED")

    def test_an_unknown_ionization_term_is_unsupported(self):
        result = infer(
            Acquisition(ionization=("matrix-assisted laser desorption ionization",)),
            ScanFacts(ms_level=1),
        )
        self.assertEqual(result.code, "INFERENCE_UNSUPPORTED")

    def test_refusal_message_carries_code_evidence_and_options(self):
        result = infer(esi_acq("orbitrap"), ScanFacts(ms_level=1), file_ms1=42)
        message = refusal_message(result)
        self.assertIn("INFERENCE_UNSUPPORTED", message)
        self.assertIn("Evidence:", message)
        self.assertIn("electrospray ionization", message)
        self.assertIn("Options:", message)

    def test_the_evidence_quotes_what_the_file_said(self):
        result = infer(
            Acquisition(ionization=("microelectrospray",), analyzers=("quadrupole", "time-of-flight")),
            ScanFacts(ms_level=2, precursor_mz=144.9825, retention_time_min=0.5048),
            file_ms1=11, file_ms2=45,
        )
        joined = " ".join(result.evidence)
        self.assertIn("microelectrospray", joined)
        self.assertIn("time-of-flight", joined)
        self.assertIn("11 MS1 / 45 MS2", joined)
        self.assertIn("144.9825", joined)

    def test_as_dict_is_json_shaped_and_keeps_the_refusal_code(self):
        result: Inference = infer(esi_acq("orbitrap"), ScanFacts(ms_level=1))
        payload = result.as_dict()
        self.assertEqual(payload["verdict"], "unsupported")
        self.assertEqual(payload["code"], "INFERENCE_UNSUPPORTED")
        self.assertIsInstance(payload["evidence"], list)
        self.assertIsNone(payload["spectrumType"])

    def test_a_peak_csv_says_its_input_type_carries_no_metadata(self):
        # "This kind of input has no metadata" and "the metadata could not be read" lead to
        # different advice (pass profile= vs look at the file), so they must not share a
        # sentence. The old wording told a CSV user the file had failed to be read.
        result = infer(
            Acquisition(
                error="a single-spectrum peak CSV records no acquisition metadata",
                not_applicable=True,
            ),
            ScanFacts(ms_level=None),
        )
        self.assertEqual(result.verdict, "no-metadata")
        self.assertIn("records no acquisition metadata", result.reason)
        self.assertNotIn("could not be read", result.reason)
        self.assertTrue(
            any("not recorded by this input type" in line for line in result.evidence),
            result.evidence,
        )

    def test_an_unreadable_header_still_says_it_could_not_be_read(self):
        result = infer(
            Acquisition(error="ParseError: not well-formed (invalid token)"),
            ScanFacts(ms_level=1),
        )
        self.assertEqual(result.verdict, "no-metadata")
        self.assertIn("could not be read", result.reason)
        self.assertTrue(any("unreadable" in line for line in result.evidence), result.evidence)

    def test_successful_as_dict_has_no_code(self):
        payload = infer(ei_acq(), ScanFacts(ms_level=1)).as_dict()
        self.assertNotIn("code", payload)
        self.assertEqual(payload["spectrumType"], "ei")


if __name__ == "__main__":
    unittest.main()
