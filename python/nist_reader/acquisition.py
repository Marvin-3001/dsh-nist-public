"""Read the acquisition metadata an mzML file records about its instrument.

Only the file **header** is read: ``instrumentConfigurationList`` and
``sourceFileList`` are complete before ``<run>`` starts, so a multi-gigabyte run
does not have to be parsed. The values are the raw PSI-MS cvParam names, kept as
labels so the inference evidence can quote what the file actually said.

This module deliberately returns an ``error`` field instead of raising: the caller
must be able to tell "the file does not record an ionization type" from "the header
could not be read at all", and only the second one is a tool failure.
"""

from __future__ import annotations

from dataclasses import dataclass
import pathlib
import xml.etree.ElementTree as ET

#: PSI-MS accessions this deployment has actually seen in mzML headers. Names are
#: matched as a fallback because vendor exporters do not always write accessions.
_EI_ACCESSIONS = {"MS:1000389"}
_ESI_ACCESSIONS = {"MS:1000073", "MS:1000397", "MS:1000398"}
_APCI_ACCESSIONS = {"MS:1000070"}

_ANALYZER_ACCESSIONS = {
    "MS:1000081": "quadrupole",
    "MS:1000084": "time-of-flight",
    "MS:1000484": "orbitrap",
    "MS:1000079": "FT-ICR",
    "MS:1000264": "ion trap",
}


@dataclass(frozen=True)
class Acquisition:
    """What one mzML header says about the acquisition.

    ``error`` is set when the header could not be read or the input is not mzML.
    An empty ``ionization`` with no error means the file simply does not record it.

    ``not_applicable`` separates "this input type cannot carry the metadata at all" (a
    single-spectrum peak CSV) from "the header was there and could not be read": the first
    is answered by passing ``profile=``, the second by looking at the file.
    """

    ionization: tuple[str, ...] = ()
    analyzers: tuple[str, ...] = ()
    instrument_models: tuple[str, ...] = ()
    source_file: str | None = None
    error: str | None = None
    not_applicable: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "ionization": list(self.ionization),
            "analyzers": list(self.analyzers),
            "instrumentModels": list(self.instrument_models),
            "sourceFile": self.source_file,
            "error": self.error,
            "notApplicable": self.not_applicable,
        }


def _local_name(tag: str) -> str:
    """The tag without its XML namespace."""

    return tag.rsplit("}", 1)[-1]


def _classify(accession: str, name: str) -> tuple[str, str] | None:
    """Map one cvParam to ``("ionization"|"analyzer", canonical-label)``.

    Order matters twice: APCI's name contains "chemical ionization", and ESI's
    micro/nano variants contain "electrospray". Both are checked before the generic
    terms they would otherwise be mistaken for.
    """

    text = name.strip().lower()

    # An inlet descriptor is not an ionization term even when its name contains
    # "electrospray" (mzML writes both "electrospray ionization" and "electrospray inlet"
    # under the source component). Treating the inlet as a second ionization family was
    # a real false "conflict" in the first run of the four local files.
    if "inlet" in text:
        return None

    if accession in _EI_ACCESSIONS or "electron ionization" in text:
        return "ionization", name.strip() or "electron ionization"
    if accession in _ESI_ACCESSIONS or "electrospray" in text or "nanospray" in text:
        return "ionization", name.strip() or "electrospray ionization"
    if accession in _APCI_ACCESSIONS or "atmospheric pressure chemical ionization" in text:
        return "ionization", name.strip() or "atmospheric pressure chemical ionization"
    if "chemical ionization" in text:
        return "ionization", name.strip() or "chemical ionization"

    if accession in _ANALYZER_ACCESSIONS:
        return "analyzer", _ANALYZER_ACCESSIONS[accession]
    if "time-of-flight" in text or "time of flight" in text:
        return "analyzer", "time-of-flight"
    if "orbitrap" in text:
        return "analyzer", "orbitrap"
    if "quadrupole" in text:
        return "analyzer", "quadrupole"
    if "ion trap" in text:
        return "analyzer", "ion trap"
    if "ft-icr" in text or "ftms" in text:
        return "analyzer", "FT-ICR"

    # An ionization term this build does not know (MALDI, APPI, …) is still recorded:
    # "unsupported" is a better answer than silently pretending the file says nothing.
    if "ioniz" in text or "ionis" in text:
        return "ionization", name.strip()
    return None


def read_acquisition(path: pathlib.Path) -> Acquisition:
    """Read the acquisition metadata from an mzML header.

    Stops at ``<run>``; never reads the spectra. A parse failure or a non-XML input
    comes back as ``Acquisition(error=…)``, not as an exception.
    """

    ionization: list[str] = []
    analyzers: list[str] = []
    models: list[str] = []
    source_file: str | None = None
    stack: list[str] = []

    try:
        with path.open("rb") as handle:
            if not handle.read(4).lstrip().startswith(b"<"):
                return Acquisition(error="not an XML/mzML document")
            handle.seek(0)
            for event, element in ET.iterparse(handle, events=("start", "end")):
                name = _local_name(element.tag)
                if event == "start":
                    stack.append(name)
                    if name == "run":
                        break
                    if name == "sourceFile" and source_file is None:
                        source_file = element.attrib.get("name")
                        continue
                    if name not in {"cvParam", "userParam"}:
                        continue

                    accession = element.attrib.get("accession", "").strip()
                    label = element.attrib.get("name", "").strip()
                    value = element.attrib.get("value", "").strip()

                    if "instrumentConfiguration" in stack and name == "cvParam":
                        classified = _classify(accession, label)
                        if classified is not None:
                            kind, canonical = classified
                            bucket = ionization if kind == "ionization" else analyzers
                            if canonical not in bucket:
                                bucket.append(canonical)

                    if label.lower() == "instrument model" and value and value not in models:
                        models.append(value)
                else:
                    if stack and stack[-1] == name:
                        stack.pop()
                    if name in {"cvParam", "userParam", "sourceFile"}:
                        element.clear()
    except (ET.ParseError, OSError) as error:
        return Acquisition(error=f"{type(error).__name__}: {error}")

    return Acquisition(
        ionization=tuple(ionization),
        analyzers=tuple(analyzers),
        instrument_models=tuple(models),
        source_file=source_file,
    )
