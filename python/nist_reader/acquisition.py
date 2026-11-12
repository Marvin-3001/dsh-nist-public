"""Read the acquisition metadata an mzML file records about its instrument.

Only the file **header** is read: ``instrumentConfigurationList`` and
``sourceFileList`` are complete before ``<run>`` starts, so a multi-gigabyte run
does not have to be parsed. The values are the raw PSI-MS cvParam names, kept as
labels so the inference evidence can quote what the file actually said.

Two things this reader deliberately does **not** do:

* **It never downloads anything.** The instrument model is recognised by
  PSI-MS ontology membership (Thermo writes it as ``cvParam name="Orbitrap
  Exploris 120"``, whose accession is a child of the model term), and pymzML's
  ``OboTranslator`` downloads the obo file when its cache misses. So the reader
  checks the local cache first and falls back to matching the literal
  ``instrument model`` name; it never constructs a translator it cannot back
  with a cached file.
* **It does not call the first ``sourceFile`` "the source".** An Agilent ``.d``
  converted to mzML lists every file under ``AcqData/`` as a source file, and the
  first one is ``Contents.xml``. The reader reports all of them plus the one
  ``<run defaultSourceFileRef>`` actually points at.

This module returns an ``error`` field instead of raising: the caller must be
able to tell "the file does not record an ionization type" from "the header
could not be read at all", and only the second one is a tool failure.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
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

#: Root of the "instrument model" subtree in the PSI-MS ontology. pymzML uses the
#: same accession for its own model detection (``run.py``).
_MODEL_ROOT = "MS:1000494"
#: pymzML's default ontology version: its ``Reader`` builds the translator before
#: the header is parsed, so this — not the version declared by the file — is the
#: one it actually uses.
_DEFAULT_OBO_VERSION = "4.1.79"
#: Literal name some exporters use for the model (no accession, so no ontology).
_MODEL_LABEL = "instrument model"


@dataclass(frozen=True)
class Acquisition:
    """What one mzML header says about the acquisition.

    ``error`` is set when the header could not be read or the input is not mzML.
    An empty ``ionization`` with no error means the file simply does not record it.

    ``not_applicable`` separates "this input type cannot carry the metadata at all" (a
    single-spectrum peak CSV) from "the header was there and could not be read": the first
    is answered by passing ``profile=``, the second by looking at the file.

    ``model_note`` records why no model was determined **when the reason is not "the file
    did not write one"** — e.g. the ontology cache has no usable version. It never holds a
    guessed model.
    """

    ionization: tuple[str, ...] = ()
    analyzers: tuple[str, ...] = ()
    instrument_models: tuple[str, ...] = ()
    source_files: tuple[dict[str, str], ...] = ()
    default_source_file: str | None = None
    model_note: str | None = None
    error: str | None = None
    not_applicable: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "ionization": list(self.ionization),
            "analyzers": list(self.analyzers),
            "instrumentModels": list(self.instrument_models),
            "sourceFiles": [dict(item) for item in self.source_files],
            "defaultSourceFile": self.default_source_file,
            "modelNote": self.model_note,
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


def _normalized_version(version: str) -> str:
    """Pad a version to three parts, the way pymzML names its obo cache files."""

    parts = version.split(".")
    if len(parts) < 3:
        parts = parts + ["0"] * (3 - len(parts))
    return ".".join(parts)


def _cached_obo(version: str | None) -> Path | None:
    """The cached psi-ms.obo for this version, or ``None``.

    **This never downloads anything** — it only checks whether the file exists.
    ``OboTranslator``'s constructor would fetch it, so whether to construct one is
    decided here.
    """

    if not version:
        return None
    try:
        import pymzml.obo as obo_module
    except Exception:  # noqa: BLE001 - missing pymzML means "no ontology", not a failure
        return None
    root = Path(obo_module.__file__).parent / "obo"
    normalized = _normalized_version(version)
    for name in (f"psi-ms-{normalized}.obo", f"psi-ms-{normalized}.obo.gz"):
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def _resolved_obo_version(version: str | None) -> str | None:
    """Pick a **cached** ontology version, preferring the one the file declares.

    pymzML itself ignores the declared version (it builds its translator before the
    header is parsed), so the default ``4.1.79`` is the effective fallback. Anything
    not cached returns ``None`` and the caller falls back to name matching.
    """

    candidates: list[str] = []
    if version:
        candidates.append(_normalized_version(version))
    candidates.append(_DEFAULT_OBO_VERSION)
    for candidate in candidates:
        if _cached_obo(candidate) is not None:
            return candidate
    return None


def _model_accessions(accessions: list[str], version: str | None) -> set[str]:
    """Which of these accessions belong to the "instrument model" subtree."""

    if not accessions:
        return set()
    resolved = _resolved_obo_version(version)
    if resolved is None:
        return set()
    try:
        from pymzml.obo import OboTranslator

        translator = OboTranslator.from_cache(version=resolved)
        found: set[str] = set()
        for accession in accessions:
            translator[accession]  # triggers the lazy parse; returns None if unknown
            entry = translator.id.get(accession) or {}
            is_a = entry.get("is_a") or ""
            if isinstance(is_a, (list, tuple)):
                is_a = " ".join(str(item) for item in is_a)
            if str(is_a).startswith(_MODEL_ROOT):
                found.add(accession)
        return found
    except Exception:  # noqa: BLE001 - a broken ontology must not fail the read
        return set()


def _dedupe(values: list[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.append(value)
    return tuple(seen)


def read_acquisition(path: Path) -> Acquisition:
    """Read the acquisition metadata from an mzML header.

    Stops at ``<run>``; never reads the spectra. A parse failure or a non-XML input
    comes back as ``Acquisition(error=…)``, not as an exception.
    """

    ionization: list[str] = []
    analyzers: list[str] = []
    models: list[str] = []
    model_note: str | None = None
    params: list[dict[str, str]] = []
    source_files: list[dict[str, str]] = []
    cv_versions: dict[str, str] = {}
    default_ref: str | None = None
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
                        default_ref = element.attrib.get("defaultSourceFileRef")
                        break
                    if name == "cv":
                        cv_id = (element.attrib.get("id") or "").strip()
                        if cv_id:
                            cv_versions[cv_id] = element.attrib.get("version", "")
                        continue
                    if name == "sourceFile":
                        entry = {
                            "id": (element.attrib.get("id") or "").strip(),
                            "name": (element.attrib.get("name") or "").strip(),
                        }
                        if entry["id"] or entry["name"]:
                            source_files.append(entry)
                        continue
                    if name not in {"cvParam", "userParam"}:
                        continue

                    accession = element.attrib.get("accession", "").strip()
                    label = element.attrib.get("name", "").strip()
                    value = element.attrib.get("value", "").strip()
                    params.append(
                        {"accession": accession, "name": label, "value": value}
                    )

                    if name == "cvParam" and {
                        "source",
                        "analyzer",
                        "detector",
                    } & set(stack):
                        # Only component params are ionization/analyzer terms. A model
                        # cvParam written directly under <instrumentConfiguration> (its
                        # name can contain "Orbitrap") must not be counted as an analyzer.
                        classified = _classify(accession, label)
                        if classified is not None:
                            kind, canonical = classified
                            bucket = ionization if kind == "ionization" else analyzers
                            if canonical not in bucket:
                                bucket.append(canonical)
                else:
                    if stack and stack[-1] == name:
                        stack.pop()
                    if name in {"cvParam", "userParam", "sourceFile"}:
                        element.clear()
    except (ET.ParseError, OSError) as error:
        return Acquisition(error=f"{type(error).__name__}: {error}")

    # -- instrument model -------------------------------------------------
    # Two rules, in order: PSI-MS ontology membership (Thermo), then the literal
    # "instrument model" name (Agilent/QTOF). The former needs a cached obo; when the
    # cache has no usable version, say so instead of silently reporting "not recorded".
    candidate_accessions = [
        param["accession"] for param in params if param["accession"].startswith("MS:")
    ]
    model_accessions = _model_accessions(
        candidate_accessions, cv_versions.get("MS")
    )
    has_cv_candidates = any(
        param["accession"].startswith("MS:")
        and param["name"].lower() != _MODEL_LABEL
        for param in params
    )
    for param in params:
        label: str | None = None
        if param["accession"] in model_accessions:
            label = param["name"]
        elif param["name"].lower() == _MODEL_LABEL:
            label = param["value"] or param["name"]
        if label and label not in models:
            models.append(label)
    if not models and has_cv_candidates and _resolved_obo_version(cv_versions.get("MS")) is None:
        model_note = "not determined: no usable psi-ms ontology in the local cache"

    default_source = next(
        (item["name"] for item in source_files if item["id"] and item["id"] == default_ref),
        None,
    )

    return Acquisition(
        ionization=_dedupe(ionization),
        analyzers=_dedupe(analyzers),
        instrument_models=tuple(models),
        source_files=tuple(source_files),
        default_source_file=default_source,
        model_note=model_note,
    )
