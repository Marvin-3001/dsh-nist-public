"""Decide which NIST search profile a selected spectrum belongs to.

The decision is a pure function of facts read from the file — ionization type,
analyzer, the selected scan's ms level and precursor, and the file's MS1/MS2
counts. It never reads the filename, never calls a model, and never returns a
"confidence score": the outputs are discrete verdicts plus the evidence they were
derived from.

The rules are versioned observations about NIST MS Search 3.0 and the two search
types this plugin supports (EI Identity, Tandem Identity MS/MS). They are not a
claim about what NIST can do in general.
"""

from __future__ import annotations

from dataclasses import dataclass

from .acquisition import Acquisition

#: Labels that identify the ionization family of a recorded source term.
_ACCURATE_ANALYZERS = {"time-of-flight", "orbitrap", "FT-ICR"}
_LOW_RES_ANALYZERS = {"quadrupole", "ion trap"}

_REFUSAL_CODES = {
    "unsupported": "INFERENCE_UNSUPPORTED",
    "ambiguous": "INFERENCE_AMBIGUOUS",
    "conflict": "INFERENCE_CONFLICT",
    "wrong-level": "INFERENCE_WRONG_LEVEL",
    "no-metadata": "INFERENCE_NO_METADATA",
}


@dataclass(frozen=True)
class ScanFacts:
    """The selected scan facts the decision needs.

    Only what a rule actually reads lives here: the level, the precursor and the retention
    time (which is quoted in the evidence). The file's MS1/MS2 counts travel separately,
    because they describe the file rather than the selected scan.
    """

    ms_level: int | None
    precursor_mz: float | None = None
    retention_time_min: float | None = None


@dataclass(frozen=True)
class Inference:
    """One deterministic decision, with the evidence that produced it."""

    verdict: str
    confidence: str | None
    spectrum_type: str | None
    library_family: str | None
    reason: str
    evidence: tuple[str, ...] = ()
    suggestions: tuple[str, ...] = ()
    code: str | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "verdict": self.verdict,
            "confidence": self.confidence,
            "spectrumType": self.spectrum_type,
            "libraryFamily": self.library_family,
            "reason": self.reason,
            "evidence": list(self.evidence),
            "suggestions": list(self.suggestions),
        }
        if self.code is not None:
            payload["code"] = self.code
        return payload


def _family_of_ionization(labels: tuple[str, ...]) -> set[str]:
    """Classify the recorded source terms into ionization families."""

    families: set[str] = set()
    for label in labels:
        text = label.lower()
        if "inlet" in text:
            # An inlet descriptor is not an ionization family, even when it contains
            # "electrospray"; the acquisition reader already drops these, and the rule is
            # repeated here so a hand-built Acquisition cannot skew the decision.
            continue
        if "electron ionization" in text:
            families.add("ei")
        elif "electrospray" in text or "nanospray" in text:
            families.add("esi")
        elif "atmospheric pressure chemical ionization" in text:
            families.add("apci")
        elif "chemical ionization" in text:
            families.add("ci")
        else:
            families.add("other")
    return families


def _family_of_analyzers(analyzers: tuple[str, ...]) -> str | None:
    """hr for accurate-mass analyzers, lr for low-resolution ones, None if unknown.

    A QTOF records both ``quadrupole`` and ``time-of-flight``; the presence of an
    accurate analyzer wins, because that is the resolution the spectra are recorded at.
    """

    if any(analyzer in _ACCURATE_ANALYZERS for analyzer in analyzers):
        return "hr"
    if analyzers and all(analyzer in _LOW_RES_ANALYZERS for analyzer in analyzers):
        return "lr"
    return None


def _evidence(acquisition: Acquisition, scan: ScanFacts, file_ms1: int, file_ms2: int) -> tuple[str, ...]:
    lines: list[str] = []
    if acquisition.error is not None:
        label = "not recorded by this input type" if acquisition.not_applicable else "unreadable"
        lines.append(f"metadata: {label} ({acquisition.error})")
    else:
        lines.append(
            "ionization: " + (", ".join(acquisition.ionization) if acquisition.ionization else "not recorded")
        )
        lines.append(
            "analyzer: " + (", ".join(acquisition.analyzers) if acquisition.analyzers else "not recorded")
        )
        # The model never decides a rule, but it is the fact a reader uses to sanity-check
        # the ionization line ("an Orbitrap with electron ionization?"). It was read and
        # then withheld from the evidence before; now it is quoted, with the reason when
        # it could not be determined.
        if acquisition.instrument_models:
            lines.append("model: " + ", ".join(acquisition.instrument_models))
        elif acquisition.model_note:
            lines.append("model: " + acquisition.model_note)
        else:
            lines.append("model: not recorded")
    level = f"MS{scan.ms_level}" if scan.ms_level is not None else "MS?"
    selected = f"selected: {level}"
    if scan.retention_time_min is not None:
        selected += f" at RT {scan.retention_time_min:.4f}"
    if scan.precursor_mz is not None:
        selected += f", precursor {scan.precursor_mz:.4f}"
    lines.append(selected)
    lines.append(f"file: {file_ms1} MS1 / {file_ms2} MS2")
    return tuple(lines)


def _refusal(
    verdict: str,
    reason: str,
    evidence: tuple[str, ...],
    suggestions: tuple[str, ...] = (),
) -> Inference:
    return Inference(
        verdict=verdict,
        confidence=None,
        spectrum_type=None,
        library_family=None,
        reason=reason,
        evidence=evidence,
        suggestions=suggestions,
        code=_REFUSAL_CODES[verdict],
    )


def _accept(
    spectrum_type: str,
    library_family: str | None,
    confidence: str,
    reason: str,
    evidence: tuple[str, ...],
) -> Inference:
    return Inference(
        verdict=spectrum_type,
        confidence=confidence,
        spectrum_type=spectrum_type,
        library_family=library_family,
        reason=reason,
        evidence=evidence,
    )


def infer(
    acquisition: Acquisition,
    scan: ScanFacts,
    *,
    file_ms1: int = 0,
    file_ms2: int = 0,
) -> Inference:
    """Run the ordered rules and return one decision.

    The caller must have selected a spectrum already; the file-level MS1/MS2 counts
    are what distinguish "wrong scan level" from "this search type is unsupported".
    """

    evidence = _evidence(acquisition, scan, file_ms1, file_ms2)

    if acquisition.error is not None:
        return _refusal(
            "no-metadata",
            "this input type records no acquisition metadata"
            if acquisition.not_applicable
            else "the acquisition metadata could not be read",
            evidence,
            ("pass profile=<name> explicitly",),
        )
    if scan.ms_level is None:
        return _refusal(
            "no-metadata",
            "a single-spectrum peak CSV records no ms level, ionization, or precursor",
            evidence,
            (
                "pass profile=<name> explicitly",
                "if it is an MS2 export, the Tandem profile also needs precursorMz",
            ),
        )

    families = _family_of_ionization(acquisition.ionization)
    if len(families) > 1:
        return _refusal(
            "conflict",
            "the file records more than one ionization family: " + ", ".join(sorted(families)),
            evidence,
            ("pass profile=<name> explicitly",),
        )

    if families == {"ei"}:
        if scan.ms_level == 1:
            return _accept(
                "ei",
                "mainlib",
                "decisive",
                "electron ionization + selected MS1",
                evidence,
            )
        return _refusal(
            "unsupported",
            "EI ionization with an MS2 scan: the EI library holds MS1 spectra, and the "
            "Tandem profiles are for product-ion spectra from ESI/APCI",
            evidence,
            (
                "select an MS1 scan (pass readMsLevel=1 or the MS1 retention time)",
                "pass profile=<name> explicitly only if your Tandem library contains EI product ions",
            ),
        )

    if families & {"esi", "apci"}:
        if scan.ms_level >= 2:
            if scan.precursor_mz is None:
                return _refusal(
                    "unsupported",
                    "an MS2 scan with no precursor m/z cannot be submitted to a Tandem search",
                    evidence,
                    ("pass precursorMz=<m/z>",),
                )
            family = "apci" if "apci" in families else _family_of_analyzers(acquisition.analyzers)
            confidence = "decisive" if "apci" in families else "supported"
            return _accept(
                "msms",
                family,
                confidence,
                "ESI/APCI ionization + selected MS2 + precursor",
                evidence,
            )
        if file_ms2 > 0:
            return _refusal(
                "wrong-level",
                f"the selected scan is MS1, but the file contains {file_ms2} MS2 scan(s)",
                evidence,
                (
                    f"pass readMsLevel=2 (the file has {file_ms2} MS2 scans), and confirm the "
                    "precursor matches the compound you want",
                    "or pass the retention time of an MS2 scan",
                ),
            )
        return _refusal(
            "unsupported",
            "ESI/APCI with only MS1 scans: Tandem needs MS2 + precursor, and the EI library "
            "holds EI spectra",
            evidence,
            (
                "select an MS2 scan",
                "LC-MS1 with in-source CID needs a Tandem HiRes/NoPrecursor search, which this "
                "plugin does not support yet",
                "pass profile=<name> explicitly if you know the data matches a deployed library",
            ),
        )

    if families:
        return _refusal(
            "unsupported",
            "the recorded ionization is not EI, ESI, or APCI: " + ", ".join(acquisition.ionization),
            evidence,
            ("pass profile=<name> explicitly",),
        )

    # No ionization recorded. MS2 + precursor is strong enough to be the only supported
    # MS2 path, but it cannot rule out EI-MS/MS; say so rather than claiming proof.
    if scan.ms_level >= 2 and scan.precursor_mz is not None:
        return _accept(
            "msms",
            _family_of_analyzers(acquisition.analyzers),
            "supported",
            "no ionization recorded; MS2 + precursor is the only supported MS2 path "
            "(EI-MS/MS cannot be excluded)",
            evidence,
        )

    return _refusal(
        "ambiguous",
        "no ionization recorded and the selected scan is MS1; EI and LC-MS1 cannot be told apart",
        evidence,
        ("pass profile=<name> explicitly",),
    )


def refusal_message(inference: Inference) -> str:
    """Render a refusal for an operator/model: reason, evidence, then options."""

    lines = [f"{inference.code}: {inference.reason}"]
    if inference.evidence:
        lines.append("Evidence:")
        lines.extend(f"- {item}" for item in inference.evidence)
    if inference.suggestions:
        lines.append("Options:")
        lines.extend(f"- {item}" for item in inference.suggestions)
    return "\n".join(lines)
