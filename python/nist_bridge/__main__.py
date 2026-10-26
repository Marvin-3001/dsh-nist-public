"""Line-delimited JSON worker for the NIST tools.

Protocol: one request per line, one response per line, both JSON:

    request   {"id": <number>, "op": "<name>", "args": {...}}
    response  {"id": <number>, "ok": true,  "value": {...}}
    or        {"id": <number>, "ok": false, "error": {"code": ..., "message": ...}}

A malformed or failing line only affects that line: the worker never exits because
of one bad request. Requests are answered strictly in order, and the Node bridge
serializes them anyway, because the NIST working directory is a single shared
resource.

The worker deliberately holds **no** outside-the-workspace responsibility: the Node
layer stages the locator files and owns the search process (see ``ops``).
"""

from __future__ import annotations

import json
import sys
from typing import Any

from .ops import OPERATIONS


def _json_default(value: Any) -> Any:
    """Fallback encoder for values json does not handle natively."""

    item = getattr(value, "item", None)
    if callable(item):
        return item()
    if hasattr(value, "tolist"):
        return value.tolist()
    return str(value)


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=_json_default) + "\n")
    sys.stdout.flush()


def _dispatch(request: Any) -> dict[str, Any]:
    if not isinstance(request, dict):
        return {
            "id": None,
            "ok": False,
            "error": {"code": "BAD_FRAME", "message": "a request must be a JSON object"},
        }

    request_id = request.get("id")
    operation = request.get("op")
    args = request.get("args")
    if not isinstance(args, dict):
        args = {}

    handler = OPERATIONS.get(operation) if isinstance(operation, str) else None
    if handler is None:
        return {
            "id": request_id,
            "ok": False,
            "error": {
                "code": "UNKNOWN_OP",
                "message": f"unknown operation {operation!r}; available: {sorted(OPERATIONS)}",
            },
        }

    try:
        return {"id": request_id, "ok": True, "value": handler(args)}
    except Exception as error:  # noqa: BLE001 - one bad request must not kill the worker
        code = getattr(error, "code", None) or "INTERNAL"
        message = getattr(error, "message", None) or f"{type(error).__name__}: {error}"
        return {"id": request_id, "ok": False, "error": {"code": code, "message": message}}


def _run_preflight_cli(static_only: bool = False) -> int:
    """Environment check as a one-shot command, driven by the environment.

    Exists so a setup script can verify a runtime copy without embedding Python in
    the script itself. Reads:

      DSH_NIST_DEST      runtime copy directory (holds nistms.exe and nistms.INI)
      DSH_NIST_PROFILE   'ei' or 'msms'
      DSH_NIST_HITS      requested hit count
      DSH_NIST_LIBS      library directories, separated by os.pathsep
      DSH_NIST_NAME      optional profile name, recorded in the report
      DSH_NIST_FAMILY    optional declared library family (mainlib/hr/lr/apci)

    ``static_only`` answers "is this copy well built?", not "can a search start right
    now". The two differ in exactly one check: ``concurrency`` (a live ``nistms.exe``)
    depends on what else is running on the machine, so a build must not be thrown away —
    or reported as "verification failed" — because the operator happens to have NIST MS
    Search open. The check is still printed, marked as not blocking.
    """

    import os
    import pathlib

    from .ops import op_preflight

    dest = os.environ.get("DSH_NIST_DEST", "").strip()
    if not dest:
        print("DSH_NIST_DEST is not set", file=sys.stderr)
        return 2
    program_dir = pathlib.Path(dest)

    try:
        report = op_preflight({
            "programPath": str(program_dir / "nistms.exe"),
            "workDir": str(program_dir),
            "iniPath": str(program_dir / "nistms.INI"),
            "libraryDirs": [p for p in os.environ.get("DSH_NIST_LIBS", "").split(os.pathsep) if p],
            "spectrumType": os.environ.get("DSH_NIST_PROFILE", "ei"),
            "topN": int(os.environ.get("DSH_NIST_HITS", "10")),
            "profileName": os.environ.get("DSH_NIST_NAME") or None,
            "runtimeDir": str(program_dir),
            "libraryFamily": os.environ.get("DSH_NIST_FAMILY") or None,
        })
    except Exception as error:  # noqa: BLE001 - the CLI reports, it does not crash
        print(f"preflight could not run: {type(error).__name__}: {error}", file=sys.stderr)
        return 3

    # Checks that describe the machine's current state rather than the copy being built.
    runtime_checks = {"concurrency"}
    blocking = []
    for check in report["checks"]:
        line = f"[{check['status'].upper():4}] {check['name']}: {check['detail']}"
        if static_only and check["status"] == "fail" and check["name"] in runtime_checks:
            line += "  (not blocking: a runtime check, not a property of this copy)"
        elif check["status"] == "fail":
            blocking.append(check)
        print(line)
        if check["fix"]:
            print(f"         -> {check['fix']}")
    return 0 if not blocking else 3


def main() -> int:
    """Serve until stdin closes, or run the one-shot preflight."""

    arguments = sys.argv[1:]
    if "--preflight" in arguments:
        return _run_preflight_cli(static_only="--static" in arguments)

    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            request = json.loads(stripped)
        except json.JSONDecodeError as error:
            _emit({"id": None, "ok": False, "error": {"code": "BAD_JSON", "message": str(error)}})
            continue
        _emit(_dispatch(request))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
