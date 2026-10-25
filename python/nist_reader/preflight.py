"""Preflight: is this machine able to run the search we are about to request?

Every check here exists because of something that actually failed against a real
installation. The important ones:

* **Profile agreement.** A Tandem profile searching a nominal-mass EI spectrum
  returns ``*No Hits found*`` for every input, including benzene, with no error
  anywhere. The only defence is to refuse to start when the INI disagrees with the
  requested spectrum type.
* **Automatic Search On.** With it off, spectra are imported and never searched:
  the result file is simply never written, which presents as a timeout.
* **Result-file location.** The automation reads and writes in the *program*
  directory — the folder holding ``nistms.exe``. NIST's own interface note for
  third-party data systems requires the first locator file to sit in that folder.
  A wrong assumption here looks like a silent hang.
* **Hit ceiling.** The report cannot contain more hits than "Number of Hits to
  Print" allows, and the default is 2.

The checks are pure reads plus one write probe, and they never modify the NIST
configuration: an unusable environment is reported, not repaired.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
from dataclasses import dataclass, field
from typing import Iterable

#: Which ``[MAIN] Mode`` / ``[Search Options] Type`` pair each requested spectrum
#: type must have, recovered from NIST's own shipped profiles.
PROFILE_SIGNATURES: dict[str, dict[str, str]] = {
    "ei": {"Mode": "1", "Type": "1", "label": "EI"},
    "msms": {"Mode": "2", "Type": "6", "label": "Tandem"},
}

#: The INI the automation reads from the runtime copy. Named here rather than only in the
#: Node layer, because the profile check has to say which file it read and which one NIST
#: will actually open.
DEFAULT_INI_NAME = "nistms.ini"

#: Files the automation needs in the program directory. nistms.exe is the program: it
#: carries the automation implementation this plugin drives. nistms$.exe is a 40 KB
#: launcher for the single-instance hand-off, which this plugin does not use.
REQUIRED_FILES = ("nistms.exe", "nistms.ini", "nistms32.dll", "nistcmn.dll")

#: Library marker: every NIST library directory carries a signature file.
LIBRARY_MARKER = "LIBSIGN.MSD"

_WORKDIR_RE = re.compile(r"^\s*WorkDir32\s*=\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_SECTION_RE = re.compile(r"^\s*\[(?P<name>[^\]]+)\]\s*$")

#: Selection entries in ``[Libraries]``: ``Library_0``, ``Library_1``, … Matched by key
#: rather than by "every non-empty value in the section", because the same section also
#: holds ``Order_n`` entries whose values are not library names.
_LIBRARY_KEY_RE = re.compile(r"^Library_(\d+)$", re.IGNORECASE)


class CheckStatus:
    """Outcome of one check."""

    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass
class Check:
    name: str
    status: str
    detail: str
    #: What the user should do about a warn/fail. Empty when self-explanatory.
    fix: str = ""


@dataclass
class PreflightReport:
    checks: list[Check] = field(default_factory=list)
    #: Facts about the profile this run used, echoed into the search snapshot and the
    #: report's parameter section. A scalar stays a string so the table cell reads as
    #: written; a fact that is genuinely a list stays a list, so no separator can be
    #: confused with the values themselves (the two library facts are both lists).
    profile: dict[str, str | list[str]] = field(default_factory=dict)

    @property
    def failures(self) -> list[Check]:
        return [check for check in self.checks if check.status == CheckStatus.FAIL]

    @property
    def warnings(self) -> list[Check]:
        return [check for check in self.checks if check.status == CheckStatus.WARN]

    @property
    def ok(self) -> bool:
        return not self.failures

    def add(self, name: str, status: str, detail: str, fix: str = "") -> None:
        self.checks.append(Check(name, status, detail, fix))

    def summary(self) -> str:
        lines = []
        for check in self.checks:
            lines.append(f"[{check.status.upper():4}] {check.name}: {check.detail}")
            if check.fix:
                lines.append(f"         -> {check.fix}")
        return "\n".join(lines)

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "checks": [
                {"name": c.name, "status": c.status, "detail": c.detail, "fix": c.fix}
                for c in self.checks
            ],
            "profile": dict(self.profile),
        }


def parse_ini_sections(text: str) -> dict[str, dict[str, str]]:
    """Read an INI file into nested dicts, tolerating NIST's oddities.

    ``configparser`` cannot be used directly: NIST's INI files repeat section names
    (``[Search Options]`` appears twice) and contain duplicate keys, both of which
    configparser rejects or silently merges. This parser keeps the first value of
    the first occurrence of each section, which is what the program itself uses.
    """

    sections: dict[str, dict[str, str]] = {}
    current: str | None = None
    for line in text.replace("\r\n", "\n").split("\n"):
        section_match = _SECTION_RE.match(line)
        if section_match:
            current = section_match.group("name").strip()
            sections.setdefault(current, {})
            continue
        if current is None or "=" not in line or line.lstrip().startswith(";"):
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        # First occurrence wins: the program reads top-down and stops at the first
        # match, so a later duplicate is not the effective value.
        sections[current].setdefault(key, value.strip())
    return sections


def listed_libraries(section: dict[str, str]) -> list[str]:
    """The ``Library_n`` names of a ``[Libraries]`` section, in index order.

    Only what the profile *lists* is read here. Whether each library exists, and whether
    NIST opens all of them, are different questions and are not answered by this value.
    The same section also holds ``Order_n`` entries (values such as ``"1 1"``), which are
    not library names; they are excluded by the key pattern, not by position, because the
    two series are not one-to-one.
    """

    found: list[tuple[int, str]] = []
    for key, value in section.items():
        match = _LIBRARY_KEY_RE.match(key.strip())
        name = value.strip()
        if match and name:
            found.append((int(match.group(1)), name))
    return [name for _, name in sorted(found)]


def read_work_dir(win_ini: pathlib.Path) -> str | None:
    """The ``[NISTMS] WorkDir32`` value, if readable.

    Reported for information only: the POC showed the automation does not follow it.
    """

    try:
        text = win_ini.read_text(encoding="latin-1")
    except OSError:
        return None
    marker = text.find("[NISTMS]")
    if marker < 0:
        return None
    section = text[marker:]
    match = _WORKDIR_RE.search(section)
    return match.group(1) if match else None


def running_nist_processes() -> tuple[list[str] | None, str | None]:
    """Live NIST processes that would collide with a search, or ``None`` if unknown.

    A running instance silently absorbs a new launch and exits, so the caller's wait
    would time out against a search that never started.

    ``None`` means the probe could not answer — ``tasklist`` missing, blocked by policy,
    or too slow. That is deliberately distinct from ``[]`` ("asked, and nothing is
    running"): reporting an unanswerable probe as "no instance is running" would assert
    a check that never happened, and a live instance would then swallow the search and
    present it as a timeout.

    :returns: ``(processes, None)`` when the answer is known, ``(None, reason)`` when not.
    """

    try:
        completed = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq nistms.exe", "/NH"],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"{type(error).__name__}: {error}"
    output = completed.stdout or ""
    if "nistms.exe" not in output.lower():
        return [], None
    return ["nistms.exe"], None


def _same_directory(left: pathlib.Path, right: pathlib.Path) -> bool:
    """Whether two paths name the same directory, compared the way this OS does.

    ``normcase`` lower-cases on Windows and leaves case alone elsewhere, which is exactly
    the difference between the two platforms' path comparison. Symlinks are deliberately
    not resolved: the runtime copy is an ordinary directory.
    """

    return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))


def check_workdir_location(
    work_dir: pathlib.Path,
    program_path: pathlib.Path,
    report: PreflightReport,
) -> None:
    """The runtime directory must be the directory the program lives in.

    The automation reads ``AUTOIMP.MSD`` from the **program directory**: NIST's interface
    note for third-party data systems requires the first locator file to sit in the folder
    holding the program, and a real installation confirmed it. The process is started with
    ``cwd=work_dir``. A workDir anywhere else writes the locator where nothing reads it and
    the search waits out its whole timeout; pointed at the real installation it would also
    write into a directory this plugin must treat as read-only. Both failures are silent,
    which is why this is a hard check.
    """

    program_dir = program_path.parent
    if _same_directory(work_dir, program_dir):
        report.add(
            "workdir-location", CheckStatus.OK,
            f"workDir is the program directory ('{program_dir}')",
        )
        return

    report.add(
        "workdir-location", CheckStatus.FAIL,
        f"workDir is '{work_dir}', but the automation reads its locator from the program "
        f"directory '{program_dir}'",
        f"set workDir to '{program_dir}' (the runtime copy itself). This is NOT the directory "
        "the NIST manual names for WorkDir32: pointing workDir there makes the locator land "
        "where nothing reads it, and the search then times out with no error",
    )


def check_profile_source(
    ini_path: pathlib.Path,
    work_dir: pathlib.Path,
    report: PreflightReport,
) -> None:
    """The validated profile must be the one the automation reads.

    ``check_profile`` reads whichever file it is handed. If that file is not the runtime
    copy's own INI, the report says "the runtime profile is EI" about a file NIST never
    opens — and every search then returns "No Hits found" for every spectrum, including
    references, with no error.
    """

    if _same_directory(ini_path.parent, work_dir):
        report.add(
            "profile-source", CheckStatus.OK,
            f"the profile read is the runtime copy's own ('{ini_path}')",
        )
        return

    report.add(
        "profile-source", CheckStatus.FAIL,
        f"the profile checked is '{ini_path}', but the automation reads '{work_dir / DEFAULT_INI_NAME}'",
        f"point iniPath at '{work_dir / DEFAULT_INI_NAME}', or omit it: validating a file NIST "
        "never reads reports a profile the search will not actually run under",
    )


def check_program(program_path: pathlib.Path, report: PreflightReport) -> None:
    """The program copy: present, complete, and not the installation directory."""

    if not program_path.exists():
        report.add(
            "program", CheckStatus.FAIL,
            f"'{program_path}' does not exist",
            "point programPath at the NIST MS Search runtime copy (see README: build one "
            "with the program's files and no library subdirectories)",
        )
        return

    if program_path.name.lower() == "nistms$.exe":
        report.add(
            "program", CheckStatus.FAIL,
            "programPath points at nistms$.exe, a launcher for the single-instance hand-off",
            "use nistms.exe: the automation implementation this plugin drives lives there, "
            "and this plugin stages its own locator files instead of handing off",
        )
        return

    directory = program_path.parent
    missing = [name for name in REQUIRED_FILES if not (directory / name).exists()]
    if missing:
        report.add(
            "program", CheckStatus.FAIL,
            f"the program directory is incomplete, missing: {', '.join(missing)}",
            "rebuild the runtime copy from the NIST program directory, including every "
            "top-level file except the library subdirectories",
        )
        return

    report.add("program", CheckStatus.OK, f"{program_path.name} present in '{directory}'")


def check_workdir(
    work_dir: pathlib.Path,
    report: PreflightReport,
    *,
    probed_writable: bool | None = None,
    probe_error: str | None = None,
) -> None:
    """Writability of the directory the automation actually uses.

    The automation root is the program directory (measured, not documented), so that
    is what must be writable.

    Who decides: the **Node layer** owns this write, because a Python child process
    does not inherit an elevated token and can be denied even when the plugin as a
    whole is allowed to write there. So the caller may pass the outcome of its own
    probe via ``probed_writable``/``probe_error``. When it does not, this function
    probes for itself — and treats its own denial as *inconclusive* rather than a
    failure, because a confined interpreter is not evidence that the plugin cannot
    write. Reporting it as a failure would block a perfectly good deployment.
    """

    if not work_dir.exists():
        report.add(
            "workdir", CheckStatus.FAIL,
            f"'{work_dir}' does not exist",
            "create it, or correct workDir in the plugin config",
        )
        return

    if probed_writable is False:
        report.add(
            "workdir", CheckStatus.FAIL,
            f"'{work_dir}' is not writable: {probe_error or 'the plugin could not create a file there'}",
            "grant the plugin write access to the runtime copy directory; the automation "
            "writes its locator and result files there",
        )
        return
    if probed_writable is True:
        report.add("workdir", CheckStatus.OK, f"'{work_dir}' is writable (verified by the caller)")
        return

    probe = work_dir / ".dsh-nist-write-probe"
    try:
        probe.write_text("probe", encoding="ascii")
        probe.unlink()
    except OSError as error:
        report.add(
            "workdir", CheckStatus.WARN,
            f"could not verify that '{work_dir}' is writable from this interpreter "
            f"({type(error).__name__}: {error})",
            "this probe ran in a confined child process, which is expected; the plugin's "
            "Node layer performs the authoritative write probe before searching",
        )
        return

    report.add("workdir", CheckStatus.OK, f"'{work_dir}' is writable")


def check_profile(
    ini_path: pathlib.Path,
    spectrum_type: str,
    requested_hits: int,
    report: PreflightReport,
    *,
    profile_name: str | None = None,
    runtime_dir: str | None = None,
) -> None:
    """INI profile agreement, automatic search, the hit ceiling, and the library facts."""

    if not ini_path.exists():
        report.add(
            "profile", CheckStatus.FAIL,
            f"'{ini_path}' not found",
            "copy settings_EI.INI or settings_MSMS.INI from the NIST program directory "
            "into the runtime copy as nistms.ini",
        )
        return

    sections = parse_ini_sections(ini_path.read_text(encoding="latin-1"))
    main = sections.get("MAIN", {})
    options = sections.get("Search Options", {})

    mode = main.get("Mode", "")
    search_type = options.get("Type", "")
    report.profile["Mode"] = mode
    report.profile["Type"] = search_type
    # Name the file the verdict came from: check_profile_source decides whether it is the
    # file the automation reads, and a reader has to be able to see both.
    report.profile["IniPath"] = str(ini_path)
    if profile_name:
        report.profile["ProfileName"] = profile_name
    if runtime_dir:
        report.profile["RuntimeDir"] = runtime_dir

    # The library root is the third fact C8 deferred: it turns a library *name* into a
    # path a reader can check, and it is the directory the installed-library list scans.
    # Recorded only when the INI has one; a hand-trimmed profile may not.
    library_root = main.get("Library Directory", "").strip()
    if library_root:
        report.profile["LibraryRoot"] = library_root
        installed = installed_libraries(pathlib.Path(library_root))
        if installed is not None:
            report.profile["InstalledLibraryDirs"] = installed

    expected = PROFILE_SIGNATURES[spectrum_type]
    label = expected["label"]

    if not mode or not search_type:
        report.add(
            "profile", CheckStatus.FAIL,
            f"'{ini_path.name}' has no readable Mode/Type (found Mode={mode!r}, Type={search_type!r})",
            "the runtime copy's INI looks truncated; recopy it from the NIST program directory",
        )
    elif mode != expected["Mode"] or search_type != expected["Type"]:
        report.add(
            "profile", CheckStatus.FAIL,
            f"the runtime profile is Mode={mode}/Type={search_type}, but a "
            f"'{spectrum_type}' search needs Mode={expected['Mode']}/Type={expected['Type']} ({label})",
            f"copy the {label} profile over the runtime copy's nistms.ini, or request "
            f"spectrumType={_other_type(spectrum_type)!r} instead. Searching across "
            "profiles returns 'No Hits found' for every spectrum, including references",
        )
    else:
        report.add(
            "profile", CheckStatus.OK,
            f"runtime profile is {label} (Mode={mode}/Type={search_type}) per '{ini_path}'",
        )

    automatic = options.get("Automatic", "")
    report.profile["Automatic"] = automatic
    if automatic == "1":
        report.add("auto-search", CheckStatus.OK, "Automatic Search On is enabled")
    else:
        report.add(
            "auto-search", CheckStatus.FAIL,
            f"Automatic Search On is off ([Search Options] Automatic={automatic!r})",
            "in NIST MS Search open Options > Library Search Options > Automation and tick "
            "'Automatic Search On', or set Automatic=1 in the runtime copy's nistms.ini; "
            "without it the spectrum is imported and never searched, so no result file appears",
        )

    hits_text = options.get("Hits to Print", "")
    report.profile["Hits to Print"] = hits_text
    try:
        allowed = int(hits_text)
    except (TypeError, ValueError):
        report.add(
            "hit-ceiling", CheckStatus.WARN,
            f"'Hits to Print' is unreadable ({hits_text!r}); assuming the default of 2",
            "set Hits to Print=N in the Automation tab so the report size is predictable",
        )
        allowed = 2
    if allowed < requested_hits:
        report.add(
            "hit-ceiling", CheckStatus.WARN,
            f"the profile prints at most {allowed} hits but topN={requested_hits} was requested; "
            f"the report will contain at most {allowed}",
            f"raise 'Hits to Print' to at least {requested_hits} in the Automation tab "
            "(it defaults to 2)",
        )
    else:
        report.add("hit-ceiling", CheckStatus.OK, f"Hits to Print={allowed} covers topN={requested_hits}")

    # Which libraries the profile lists. Recorded because NIST's own result file never
    # says it: without this, "the library had nothing" and "the search never looked at
    # the right library" produce the same empty hit table. Only the *listing* is read —
    # whether these libraries exist, and whether NIST opens every one of them, are
    # separate questions and are not answered here.
    libraries = sections.get("Libraries")
    if libraries is None:
        report.add(
            "libraries-selection", CheckStatus.WARN,
            "the profile has no [Libraries] section, so the libraries it selects are unknown",
            "point iniPath at a profile NIST itself wrote (settings_EI.INI / settings_MSMS.INI); "
            "a hand-trimmed copy loses this section",
        )
    else:
        listed = listed_libraries(libraries)
        report.profile["LibrariesListedInProfile"] = listed
        if listed:
            report.add(
                "libraries-selection", CheckStatus.OK,
                f"the profile lists {len(listed)} libraries: {', '.join(listed)}",
            )
        else:
            report.add(
                "libraries-selection", CheckStatus.WARN,
                "the profile lists no libraries: every Library_n entry in [Libraries] is empty",
                f"select the libraries to search in NIST MS Search (Libraries dialog), or fill "
                f"Library_0=... in '{ini_path}'",
            )


def _other_type(spectrum_type: str) -> str:
    return "msms" if spectrum_type == "ei" else "ei"


def check_libraries(library_dirs: Iterable[pathlib.Path], report: PreflightReport) -> None:
    """Every target library must be a real NIST library directory.

    The directories that pass are recorded separately from the ones the profile lists:
    this value answers "which directories did the preflight open and find a library
    marker in", and is never presented as the search scope.
    """

    checked = 0
    verified: list[str] = []
    for directory in library_dirs:
        if not directory.is_dir():
            report.add(
                "libraries", CheckStatus.FAIL,
                f"'{directory}' is not a directory",
                "correct libraryDirs in the plugin config",
            )
            continue
        if not (directory / LIBRARY_MARKER).exists():
            report.add(
                "libraries", CheckStatus.FAIL,
                f"'{directory.name}' has no {LIBRARY_MARKER}, so it is not a NIST library",
                "point libraryDirs at the real library directories, and never write into them",
            )
            continue
        checked += 1
        verified.append(str(directory))
    if verified:
        report.profile["LibraryDirsVerifiedByPreflight"] = verified
    if checked:
        report.add("libraries", CheckStatus.OK, f"{checked} library director{'y' if checked == 1 else 'ies'} verified")


def installed_libraries(root: pathlib.Path) -> list[str] | None:
    """Directories under a library root that carry ``LIBSIGN.MSD``.

    ``None`` means the root could not be listed (missing, not a directory, or an
    OSError) — distinct from ``[]``, which means "listed, and it holds no library".
    """

    try:
        if not root.is_dir():
            return None
        return sorted(
            child.name
            for child in root.iterdir()
            if child.is_dir() and (child / LIBRARY_MARKER).exists()
        )
    except OSError:
        return None


def check_environment(
    *,
    program_path: pathlib.Path,
    work_dir: pathlib.Path,
    ini_path: pathlib.Path,
    library_dirs: Iterable[pathlib.Path],
    spectrum_type: str,
    requested_hits: int,
    win_ini: pathlib.Path | None = None,
    work_dir_writable: bool | None = None,
    work_dir_probe_error: str | None = None,
    profile_name: str | None = None,
    runtime_dir: str | None = None,
) -> PreflightReport:
    """Run every check and return the report.

    ``work_dir_writable``/``work_dir_probe_error`` carry the Node layer's own write
    probe, which is authoritative; without them the writability check degrades to a
    warning rather than a false failure.
    """

    if spectrum_type not in PROFILE_SIGNATURES:
        raise ValueError(f"spectrumType must be one of {sorted(PROFILE_SIGNATURES)}, got {spectrum_type!r}")

    report = PreflightReport()
    check_program(program_path, report)
    check_workdir(
        work_dir, report,
        probed_writable=work_dir_writable, probe_error=work_dir_probe_error,
    )
    check_workdir_location(work_dir, program_path, report)
    check_profile(
        ini_path, spectrum_type, requested_hits, report,
        profile_name=profile_name, runtime_dir=runtime_dir,
    )
    check_profile_source(ini_path, work_dir, report)
    check_libraries(library_dirs, report)

    processes, probe_error = running_nist_processes()
    if processes:
        report.add(
            "concurrency", CheckStatus.FAIL,
            f"{', '.join(processes)} is already running",
            "close NIST MS Search first: a running instance absorbs a new launch and "
            "exits, so the search silently never starts",
        )
    elif processes is None:
        # "Could not verify" is not "verified": a live instance is exactly what this
        # probe exists to catch, so the outcome is a warning the settings owner can see.
        report.add(
            "concurrency", CheckStatus.WARN,
            f"could not verify that no NIST instance is running ({probe_error})",
            "the process probe did not run; if a NIST instance is open, the search will be "
            "absorbed and present itself as a timeout. Close NIST MS Search to be sure",
        )
    else:
        report.add("concurrency", CheckStatus.OK, "no NIST instance is running")

    if win_ini is not None:
        work_dir_value = read_work_dir(win_ini)
        if work_dir_value is not None:
            report.profile["WorkDir32"] = work_dir_value
            # Informational: the POC proved the automation ignores this for the
            # locator and result files, so a mismatch is not a failure.
            report.add(
                "workdir-context", CheckStatus.OK,
                f"WIN.INI WorkDir32={work_dir_value} (context only; the automation uses the "
                "program directory)",
            )

    return report
