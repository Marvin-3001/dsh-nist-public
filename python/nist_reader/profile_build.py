"""Build one profile's ``nistms.ini`` from NIST's own ``settings_<TYPE>.INI``.

The build is deliberately a pure text transform so it can be tested without NIST:
it changes only the keys a profile owns (``Mode``, ``Type``, ``Automatic``,
``Hits to Print`` and the non-empty ``Library_n`` slots), leaves ``Order_n`` and every
other byte alone, and preserves each line's own line ending.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import pathlib
import re
import sys

#: ``Mode`` / ``Type`` for the two search types this plugin supports.
PROFILE_KEYS: dict[str, tuple[str, str]] = {
    "ei": ("1", "1"),
    "msms": ("2", "6"),
}

#: A NIST template with fewer non-empty slots than this is known to fail (measured:
#: two slots produced no result file). Refuse to build it rather than guess.
MIN_LIBRARY_SLOTS = 3

_SECTION_RE = re.compile(r"^\s*\[(?P<name>[^\]]+)\]\s*$")
_KEY_RE = re.compile(r"^(?P<prefix>[^=]*=)(?P<value>.*?)(?P<eol>\r?\n)?$")
_LIBRARY_RE = re.compile(r"^Library_(\d+)$", re.IGNORECASE)


class BuildError(Exception):
    """A template that cannot be turned into a safe profile."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class BuildPlan:
    text: str
    changed: list[dict[str, object]] = field(default_factory=list)
    values: dict[str, object] = field(default_factory=dict)
    slot_count: int = 0
    line_count: int = 0
    crlf_count: int = 0


def _split_lines(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def _body_and_ending(line: str) -> tuple[str, str]:
    body = line.rstrip("\r\n")
    return body, line[len(body):]


def _section_of(line: str) -> str | None:
    match = _SECTION_RE.match(line.rstrip("\r\n"))
    return match.group("name").strip() if match else None


def _key_and_value(line: str) -> tuple[str, str, str] | None:
    body, ending = _body_and_ending(line)
    if "=" not in body or body.lstrip().startswith(";"):
        return None
    key, _, value = body.partition("=")
    return key.strip(), value.strip(), ending


def plan(
    template: str,
    *,
    profile: str,
    library: str,
    hits: int,
    automatic: int = 1,
) -> BuildPlan:
    """Compute the new INI text and the exact lines that changed.

    Raises :class:`BuildError` when the template is not a usable NIST profile.
    """

    if profile not in PROFILE_KEYS:
        raise BuildError("BUILD_BAD_PROFILE", f"profile must be one of {sorted(PROFILE_KEYS)}")
    library = library.strip()
    if not library:
        raise BuildError("BUILD_BAD_LIBRARY", "library must be a non-empty name")
    # `[Libraries] Library_n` holds a library NAME resolved against `[MAIN] Library
    # Directory`; every measured NIST profile writes a name. A value containing a path
    # separator cannot resolve there, and the search then returns "No Hits found" for every
    # spectrum with no error — so a path is refused here rather than written out.
    if "\\" in library or "/" in library or ":" in library:
        raise BuildError(
            "BUILD_BAD_LIBRARY",
            f"library {library!r} looks like a path. Library_n holds the library name under "
            "[MAIN] Library Directory; pass the name (for example 'mainlib'), not its path.",
        )
    if hits <= 0:
        raise BuildError("BUILD_BAD_HITS", "hits must be positive")

    lines = _split_lines(template)
    if not lines:
        raise BuildError("BUILD_EMPTY", "the template is empty")

    mode, search_type = PROFILE_KEYS[profile]
    wanted = {
        ("MAIN", "mode"): mode,
        ("SEARCH", "type"): search_type,
        ("SEARCH", "automatic"): str(automatic),
        ("SEARCH", "hits to print"): str(hits),
    }

    new_lines = list(lines)
    changed: list[dict[str, object]] = []
    found: set[tuple[str, str]] = set()
    current: str | None = None
    first_options = False
    options_active = False
    slot_count = 0
    libraries_seen = False

    for index, line in enumerate(lines):
        section = _section_of(line)
        if section is not None:
            current = section
            if section == "Search Options":
                if not first_options:
                    first_options = True
                    options_active = True
                else:
                    options_active = False
            else:
                options_active = False
            if section == "Libraries":
                libraries_seen = True
            continue

        if current is None:
            continue
        pair = _key_and_value(line)
        if pair is None:
            continue
        key, value, ending = pair
        lowered = key.lower()

        target: str | None = None
        group: str | None = None
        if current == "MAIN" and lowered == "mode":
            target, group = mode, "MAIN"
        elif current == "Search Options" and options_active and lowered in {"type", "automatic", "hits to print"}:
            target, group = wanted[("SEARCH", lowered)], "SEARCH"
        elif current == "Libraries" and _LIBRARY_RE.match(key):
            libraries_seen = True
            if value != "":
                slot_count += 1
                target, group = library, "SEARCH"

        if target is None or group is None:
            continue
        found.add((group, lowered))
        body, _ = _body_and_ending(line)
        prefix = body[: body.index("=") + 1]
        replacement = f"{prefix}{target}{ending}"
        if replacement != line:
            new_lines[index] = replacement
            changed.append({"line": index + 1, "before": body, "after": replacement.rstrip("\r\n")})

    if ("MAIN", "mode") not in found:
        raise BuildError("BUILD_KEY_MISSING", "the template has no readable [MAIN] Mode")
    if ("SEARCH", "type") not in found:
        raise BuildError("BUILD_KEY_MISSING", "the template has no readable [Search Options] Type")
    if ("SEARCH", "automatic") not in found:
        raise BuildError("BUILD_KEY_MISSING", "the template has no [Search Options] Automatic")
    if ("SEARCH", "hits to print") not in found:
        raise BuildError("BUILD_KEY_MISSING", "the template has no [Search Options] 'Hits to Print'")
    if not libraries_seen:
        raise BuildError("BUILD_NO_LIBRARIES", "the template has no [Libraries] section")
    if slot_count == 0:
        raise BuildError("BUILD_NO_LIBRARY_SLOTS", "every Library_n in [Libraries] is empty")
    if slot_count < MIN_LIBRARY_SLOTS:
        raise BuildError(
            "BUILD_TOO_FEW_LIBRARY_SLOTS",
            f"the template has only {slot_count} non-empty Library_n slot(s); "
            f"fewer than {MIN_LIBRARY_SLOTS} is known to produce no result file",
        )

    text = "".join(new_lines)
    return BuildPlan(
        text=text,
        changed=changed,
        values={
            "Mode": mode,
            "Type": search_type,
            "Automatic": str(automatic),
            "Hits to Print": str(hits),
            "Library": library,
            "LibrarySlots": slot_count,
        },
        slot_count=slot_count,
        line_count=len(lines),
        crlf_count=template.count("\r\n"),
    )


def parse_values(text: str) -> dict[str, object]:
    """Read back the profile facts ``plan`` controls (first occurrence wins)."""

    values: dict[str, object] = {}
    libraries: list[str] = []
    current: str | None = None
    first_options = False
    options_active = False
    for line in _split_lines(text):
        section = _section_of(line)
        if section is not None:
            current = section
            if section == "Search Options":
                if not first_options:
                    first_options = True
                    options_active = True
                else:
                    options_active = False
            else:
                options_active = False
            continue
        pair = _key_and_value(line)
        if pair is None or current is None:
            continue
        key, value, _ = pair
        lowered = key.lower()
        if current == "MAIN" and lowered == "mode" and "Mode" not in values:
            values["Mode"] = value
        elif current == "Search Options" and options_active:
            if lowered == "type" and "Type" not in values:
                values["Type"] = value
            elif lowered == "automatic" and "Automatic" not in values:
                values["Automatic"] = value
            elif lowered == "hits to print" and "Hits to Print" not in values:
                values["Hits to Print"] = value
        elif current == "Libraries" and _LIBRARY_RE.match(key) and value != "":
            libraries.append(value)
    values["Libraries"] = libraries
    return values


def verify(template: str, built: str, plan_result: BuildPlan) -> list[str]:
    """Return every invariant the built text violates (empty means it passed)."""

    violations: list[str] = []
    template_lines = _split_lines(template)
    built_lines = _split_lines(built)

    if len(template_lines) != len(built_lines):
        violations.append(f"line count changed: {len(template_lines)} -> {len(built_lines)}")
    if template.count("\r\n") != built.count("\r\n"):
        violations.append(f"CRLF count changed: {template.count(chr(13) + chr(10))} -> {built.count(chr(13) + chr(10))}")

    changed_lines = {int(item["line"]) - 1 for item in plan_result.changed}
    for index in range(min(len(template_lines), len(built_lines))):
        if index in changed_lines:
            continue
        if template_lines[index] != built_lines[index]:
            violations.append(f"line {index + 1} changed but was not a target")

    values = parse_values(built)
    expected = plan_result.values
    for key in ("Mode", "Type", "Automatic", "Hits to Print"):
        if values.get(key) != expected[key]:
            violations.append(f"{key}: expected {expected[key]!r}, got {values.get(key)!r}")
    libraries = values.get("Libraries")
    if not isinstance(libraries, list):
        violations.append("Libraries could not be read back")
    else:
        if len(libraries) != plan_result.slot_count:
            violations.append(f"library slot count changed: {plan_result.slot_count} -> {len(libraries)}")
        if any(name != expected["Library"] for name in libraries):
            violations.append(f"not every non-empty Library_n is {expected['Library']!r}")

    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a NIST profile INI from a settings_<TYPE>.INI template.")
    parser.add_argument("--template", required=True, type=pathlib.Path)
    parser.add_argument("--out", type=pathlib.Path, help="where to write the built nistms.ini")
    parser.add_argument("--profile", required=True, choices=sorted(PROFILE_KEYS))
    parser.add_argument("--library", required=True)
    parser.add_argument("--hits", type=int, default=10)
    parser.add_argument("--automatic", type=int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    try:
        with args.template.open("r", encoding="latin-1", newline="") as handle:
            template = handle.read()
    except OSError as error:
        print(f"cannot read template: {error}", file=sys.stderr)
        return 2

    try:
        built = plan(
            template,
            profile=args.profile,
            library=args.library,
            hits=args.hits,
            automatic=args.automatic,
        )
    except BuildError as error:
        print(json.dumps({"ok": False, "code": error.code, "message": error.message}, ensure_ascii=False))
        return 2

    violations = verify(template, built.text, built)
    payload = {
        "ok": not violations,
        "profile": args.profile,
        "values": built.values,
        "slots": built.slot_count,
        "lines": built.line_count,
        "diff": built.changed,
        "violations": violations,
    }

    if not violations and not args.dry_run and args.out is not None:
        try:
            args.out.write_text(built.text, encoding="latin-1", newline="")
        except OSError as error:
            print(json.dumps({"ok": False, "code": "BUILD_WRITE_FAILED", "message": str(error)}))
            return 3

    print(json.dumps(payload, ensure_ascii=False))
    return 0 if not violations else 3


if __name__ == "__main__":
    raise SystemExit(main())
