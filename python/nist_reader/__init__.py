"""Pure logic for NIST MS Search library matching.

Nothing in this package imports a third-party module at import time: the MSP
writer, the result parser, the preflight checks, and the report renderer all run on
the standard library, so the plugin works in an offline deployment with no
wheelhouse at all. Only the mzML reader in :mod:`nist_reader.spectrum` needs
pymzML, and it imports it lazily so peak-CSV input keeps working without it.

:mod:`nist_reader.spectrum` is intentionally **not** re-exported here: importing it
would pull in that lazy dependency's module machinery for callers that only need
the writer or the parser.
"""

from __future__ import annotations

__all__ = ["msp", "parse_result", "preflight", "report", "spectrum"]
