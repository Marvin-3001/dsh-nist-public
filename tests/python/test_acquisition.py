"""Header-reader tests: ionization, analyzer, model, source files, and the failure distinctions."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "python"))

from nist_reader.acquisition import Acquisition, read_acquisition  # noqa: E402

_PREFIX = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<mzML xmlns="http://psi.hupo.org/ms/mzml" version="1.1.0">\n'
)


def _document(
    instrument: str,
    source_name: str = "sample.raw",
    *,
    run_attrs: str = 'id="r1" defaultSourceFileRef="SF1"',
) -> str:
    return (
        _PREFIX
        + "<fileDescription><sourceFileList count=\"1\">"
        + f'<sourceFile id="SF1" name="{source_name}"/>'
        + "</sourceFileList></fileDescription>"
        + instrument
        + f"<run {run_attrs}/>"
        + "</mzML>\n"
    )


def _instrument(*components: str, model: str | None = None) -> str:
    params = ""
    if model:
        params = f'<referenceableParamGroup id="g"><userParam name="instrument model" value="{model}"/></referenceableParamGroup>'
    return (
        f'<instrumentConfigurationList count="1">{params}'
        '<instrumentConfiguration id="IC1"><componentList count="2">'
        + "".join(components)
        + "</componentList></instrumentConfiguration></instrumentConfigurationList>"
    )


def _source(*cv: tuple[str, str]) -> str:
    body = "".join(f'<cvParam accession="{acc}" name="{name}" value=""/>' for acc, name in cv)
    return f'<source order="1">{body}</source>'


def _analyzer(*cv: tuple[str, str]) -> str:
    body = "".join(f'<cvParam accession="{acc}" name="{name}" value=""/>' for acc, name in cv)
    return f'<analyzer order="2">{body}</analyzer>'


class ReaderTests(unittest.TestCase):
    def _read(self, text: str) -> Acquisition:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = pathlib.Path(directory.name) / "x.mzML"
        path.write_text(text, encoding="utf-8")
        return read_acquisition(path)

    def test_electron_ionization_and_quadrupole(self):
        result = self._read(_document(_instrument(
            _source(("MS:1000389", "electron ionization")),
            _analyzer(("MS:1000081", "quadrupole")),
            model="SingleQuadrupole",
        )))
        self.assertIsNone(result.error)
        self.assertEqual(result.ionization, ("electron ionization",))
        self.assertEqual(result.analyzers, ("quadrupole",))
        self.assertEqual(result.instrument_models, ("SingleQuadrupole",))
        self.assertEqual([item["name"] for item in result.source_files], ["sample.raw"])
        self.assertEqual(result.default_source_file, "sample.raw")

    def test_the_model_is_recognised_by_ontology_membership(self):
        # Thermo writes the model as a cvParam named after the instrument; its accession is a
        # child of the model term. The ontology lookup itself is mocked here: this test is
        # about which accession the reader treats as a model, not about pymzML's cache.
        text = _document(_instrument(
            _source(("MS:1000073", "electrospray ionization")),
            _analyzer(("MS:1000081", "quadrupole")),
        )).replace(
            "<componentList",
            '<cvParam accession="MS:1003095" name="Test Orbitrap" value=""/><componentList',
            1,
        )
        with patch(
            "nist_reader.acquisition._model_accessions", return_value={"MS:1003095"}
        ):
            result = self._read(text)

        self.assertEqual(result.instrument_models, ("Test Orbitrap",))
        self.assertIsNone(result.model_note)
        # The model's name contains "Orbitrap", but it is not an <analyzer> component:
        # it must not leak into the analyzer list.
        self.assertEqual(result.analyzers, ("quadrupole",))

    def test_without_a_cached_ontology_the_reader_says_so_instead_of_guessing(self):
        text = _document(_instrument(
            _source(("MS:1000073", "electrospray ionization")),
            _analyzer(("MS:1000081", "quadrupole")),
        ).replace(
            "<componentList",
            '<cvParam accession="MS:1003095" name="Test Orbitrap" value=""/>'
            "<componentList",
            1,
        ))
        with patch(
            "nist_reader.acquisition._model_accessions", return_value=set()
        ), patch(
            "nist_reader.acquisition._resolved_obo_version", return_value=None
        ):
            result = self._read(text)

        self.assertEqual(result.instrument_models, ())
        self.assertIsNotNone(result.model_note)
        self.assertIn("ontology", result.model_note)

    def test_every_source_file_is_reported_and_the_run_picks_the_default(self):
        # An Agilent .d converted to mzML lists every file under AcqData/; the first one is
        # Contents.xml. Reporting the first as "the source" was a real wrong answer.
        text = _PREFIX + (
            '<fileDescription><sourceFileList count="3">'
            '<sourceFile id="SF1" name="Contents.xml"/>'
            '<sourceFile id="SF2" name="MSScan.bin"/>'
            '<sourceFile id="SF3" name="MSTs.xml"/>'
            "</sourceFileList></fileDescription>"
            + _instrument(_source(("MS:1000389", "electron ionization")))
            + '<run id="r1" defaultSourceFileRef="SF2"/>'
            + "</mzML>\n"
        )
        result = self._read(text)

        self.assertEqual(
            [item["name"] for item in result.source_files],
            ["Contents.xml", "MSScan.bin", "MSTs.xml"],
        )
        self.assertEqual(result.default_source_file, "MSScan.bin")

    def test_the_serialised_shape_uses_source_files_not_a_single_file(self):
        result = self._read(_document(_instrument(
            _source(("MS:1000389", "electron ionization")),
        )))
        payload = result.as_dict()

        self.assertNotIn("sourceFile", payload)
        self.assertEqual(payload["sourceFiles"][0]["name"], "sample.raw")
        self.assertEqual(payload["defaultSourceFile"], "sample.raw")

    def test_an_electrospray_inlet_is_not_a_second_ionization_term(self):
        # Both terms live under <source>; only "electrospray ionization" is the source.
        result = self._read(_document(_instrument(
            _source(
                ("MS:1000073", "electrospray ionization"),
                ("MS:1000057", "electrospray inlet"),
            ),
            _analyzer(("MS:1000081", "quadrupole"), ("MS:1000484", "orbitrap")),
        )))
        self.assertEqual(result.ionization, ("electrospray ionization",))
        self.assertEqual(result.analyzers, ("quadrupole", "orbitrap"))

    def test_microelectrospray_is_kept_as_written(self):
        result = self._read(_document(_instrument(
            _source(("MS:1000397", "microelectrospray")),
            _analyzer(("MS:1000084", "time-of-flight")),
        )))
        self.assertEqual(result.ionization, ("microelectrospray",))
        self.assertEqual(result.analyzers, ("time-of-flight",))

    def test_apci_is_not_mistaken_for_generic_chemical_ionization(self):
        result = self._read(_document(_instrument(
            _source(("MS:1000070", "atmospheric pressure chemical ionization")),
            _analyzer(("MS:1000081", "quadrupole")),
        )))
        self.assertEqual(result.ionization, ("atmospheric pressure chemical ionization",))

    def test_no_ionization_is_an_empty_tuple_not_an_error(self):
        result = self._read(_document(_instrument(
            _analyzer(("MS:1000081", "quadrupole")),
        )))
        self.assertIsNone(result.error)
        self.assertEqual(result.ionization, ())

    def test_two_instrument_configurations_are_merged(self):
        text = _document(
            '<instrumentConfigurationList count="2">'
            '<instrumentConfiguration id="IC1"><componentList count="1">'
            + _source(("MS:1000389", "electron ionization"))
            + "</componentList></instrumentConfiguration>"
            '<instrumentConfiguration id="IC2"><componentList count="1">'
            + _source(("MS:1000073", "electrospray ionization"))
            + "</componentList></instrumentConfiguration></instrumentConfigurationList>"
        )
        result = self._read(text)
        self.assertEqual(
            set(result.ionization),
            {"electron ionization", "electrospray ionization"},
        )

    def test_a_non_xml_file_is_reported_as_unreadable(self):
        result = self._read("mz,intensity\n50,10\n")
        self.assertIsNotNone(result.error)
        self.assertIn("not an XML", result.error)

    def test_a_truncated_header_is_reported_as_unreadable(self):
        result = self._read(_PREFIX + '<instrumentConfigurationList count="1"><instrumentConfiguration')
        self.assertIsNotNone(result.error)
        self.assertIn("ParseError", result.error)

    def test_reading_stops_at_run_and_does_not_touch_spectra(self):
        # A malformed spectrum list after <run> must not matter: the header is complete.
        text = (
            _document(_instrument(
                _source(("MS:1000389", "electron ionization")),
                _analyzer(("MS:1000081", "quadrupole")),
            ))
            + "<run><spectrumList count=\"1\"><spectrum id=\"x\"></spectrumList></run>"
        )
        result = self._read(text)
        self.assertIsNone(result.error)
        self.assertEqual(result.ionization, ("electron ionization",))


if __name__ == "__main__":
    unittest.main()
