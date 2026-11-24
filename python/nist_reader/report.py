"""The two deliverables of a search: a complete hit table and a readable report.

Splitting them is deliberate: the full table goes to
disk and only a bounded summary is rendered into the conversation. The report also
carries a **parameter snapshot**, without which a result cannot be explained or
reproduced: the same spectrum searched against a different profile, library set or
tolerance returns different hits, and nothing in NIST's own output records which
settings were in force.
"""

from __future__ import annotations

import csv
import pathlib
from typing import IO, Any, Iterable, Mapping, Sequence

from .parse_result import SearchResult

#: Columns of the hit table, in order.
HIT_COLUMNS = [
    "rank", "match", "reverse_match", "probability", "name", "cas", "formula",
    "mw", "library", "library_id", "retention_index",
]

#: How many peaks of the submitted spectrum the report quotes.
QUOTED_PEAKS = 10


class ArtifactExists(Exception):
    """An artifact of this run already exists, so nothing was written.

    Carries the path rather than a message: the worker names the conflict, and the Node
    layer only sees the stable code.
    """

    def __init__(self, path: pathlib.Path) -> None:
        super().__init__(str(path))
        self.path = path


def open_new(path: pathlib.Path, encoding: str) -> IO[str]:
    """Open one of a run's artifacts for exclusive creation.

    ``"x"`` fails instead of truncating when the name is taken, which is the point: every
    artifact is named after the run id, and the run id is what an error message and the
    report cite — replacing the file would silently swap the thing being cited. A failure
    to create the parent directory is left as the ``OSError`` it is, so "this directory is
    not usable" is never reported as "this run id is taken".
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return path.open("x", encoding=encoding, newline="")
    except FileExistsError as error:
        raise ArtifactExists(path) from error


def write_hits_csv(result: SearchResult, path: pathlib.Path) -> pathlib.Path:
    """Write the complete hit table. Written even when there are no hits, so the
    file's existence never has to be interpreted."""

    with open_new(path, "utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=HIT_COLUMNS)
        writer.writeheader()
        for hit in result.hits:
            writer.writerow(hit.as_row())
    return path


def _format_value(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, (list, tuple, dict)) and not value:
        # An empty collection means "nothing recorded", which reads better as "—" than "[]".
        return "—"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _snapshot_rows(key: str, value: Any) -> list[tuple[str, Any]]:
    """One row per leaf of the snapshot.

    A nested mapping (the profile is one) is expanded into ``profile.Mode`` style rows
    instead of being rendered as a dict literal: the whole point of the snapshot section
    is that a reader can check each value, and ``{'Mode': '1', …}`` on one line cannot be
    checked. Only one level is expanded; a deeper mapping falls back to its repr, and a
    non-default shape is therefore visible rather than silently flattened.
    """

    if isinstance(value, dict) and value:
        return [(f"{key}.{sub}", leaf) for sub, leaf in value.items()]
    return [(key, value)]


#: Rendered under the parameter table when the profile carries the two library facts, so
#: neither can be read as the other: what the profile lists is not what was verified, and
#: what was verified is not the scope of the search.
LIBRARY_FACTS_NOTE = (
    "> `LibrariesListedInProfile` 是 `IniPath` 的 `[Libraries]` 里 `Library_n` 列出的库名；"
    "`LibraryDirsVerifiedByPreflight` 是预检确认存在 `LIBSIGN.MSD` 的目录。"
    "前者不证明这些库可用，后者不代表检索范围，两者不必相同。"
)


def _acquisition_rows(acquisition: Mapping[str, Any]) -> list[tuple[str, Any]]:
    """The acquisition facts as report rows.

    ``sourceFiles`` is summarised as a count plus the first three names: an Agilent
    ``.d`` converted to mzML lists every file under ``AcqData/`` (8 and 22 in the two
    local cases), and printing them all would bury the rest of section 1. The full list
    stays in the snapshot.
    """

    if acquisition.get("notApplicable"):
        reason = acquisition.get("error") or "no acquisition metadata"
        return [("acquisition", f"not applicable — {reason}")]
    if acquisition.get("error"):
        return [("acquisition", f"unreadable — {acquisition['error']}")]

    rows: list[tuple[str, Any]] = []
    models = acquisition.get("instrumentModels") or []
    rows.append(("acquisition.instrumentModel", ", ".join(models) if models else None))
    ionization = acquisition.get("ionization") or []
    rows.append(("acquisition.ionization", ", ".join(ionization) if ionization else None))
    analyzers = acquisition.get("analyzers") or []
    rows.append(("acquisition.analyzers", ", ".join(analyzers) if analyzers else None))

    names = [
        str(item.get("name"))
        for item in acquisition.get("sourceFiles") or []
        if isinstance(item, Mapping) and item.get("name")
    ]
    if names:
        shown = ", ".join(names[:3])
        suffix = "" if len(names) <= 3 else " …"
        rows.append(("acquisition.sourceFiles", f"{len(names)} 个：{shown}{suffix}"))
    default_source = acquisition.get("defaultSourceFile")
    if default_source:
        rows.append(("acquisition.defaultSourceFile", default_source))
    note = acquisition.get("modelNote")
    if note:
        rows.append(("acquisition.modelNote", note))
    return rows


def _method_rows(method_snapshot: Mapping[str, Any]) -> list[tuple[str, Any]]:
    """Rows for the method snapshot the caller passed as ``methodJson``.

    The method files are the only evidence of "which method this spectrum came from", so
    the path and the digest of the snapshot are printed; the per-file hashes stay in the
    snapshot (the list is capped here like ``sourceFiles``).
    """

    rows: list[tuple[str, Any]] = []
    if method_snapshot.get("path"):
        rows.append(("method.json", method_snapshot["path"]))
    if method_snapshot.get("sha256"):
        rows.append(("method.json sha256", method_snapshot["sha256"]))
    for key, label in (
        ("methodStatus", "method.status"),
        ("msStatus", "method.msStatus"),
        ("gcStatus", "method.gcStatus"),
    ):
        if method_snapshot.get(key) is not None:
            rows.append((label, method_snapshot[key]))
    if method_snapshot.get("identityName"):
        rows.append(("method.identity.name", method_snapshot["identityName"]))
    files = method_snapshot.get("files")
    if isinstance(files, Mapping) and files:
        names = [str(name) for name in files]
        shown = ", ".join(names[:3])
        suffix = "" if len(names) <= 3 else " …"
        rows.append(("method.files", f"{len(names)} 个：{shown}{suffix}"))
    return rows


def render_report(
    *,
    run_id: str,
    result: SearchResult,
    query: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    paths: Mapping[str, str],
    top_n: int = 10,
    warnings: Sequence[str] = (),
    peak_list: Iterable[tuple[float, float]] = (),
) -> str:
    """Render the markdown report.

    ``query`` describes the submitted spectrum (source, retention time, precursor,
    peak count, base peak); ``snapshot`` records the settings the search ran under;
    ``paths`` names the artifacts so a reader can go to the raw material.
    """

    lines: list[str] = []
    lines.append(f"# NIST 检索报告 `{run_id}`")
    lines.append("")

    if not result.recognized:
        lines.append("> **本次没有得到可识别的结果文件。** 自动化没有写出 NIST 能识别的命中表，")
        lines.append("> 因此下面没有命中内容。请核对报告末尾的「产物与诊断」一节。")
        lines.append("")

    # ---- 1. the submitted spectrum ----------------------------------------
    lines.append("## 1. 提交的查询谱")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    for key in ("source", "spectrumType", "requestedRetentionTimeMin", "retentionTimeMin",
                "scanMode", "readMsLevel", "msLevels", "precursorMz", "peakCount",
                "basePeakMz", "basePeakIntensity"):
        if key in query:
            lines.append(f"| {key} | {_format_value(query[key])} |")
    acquisition = query.get("acquisition")
    if isinstance(acquisition, Mapping) and acquisition:
        for label, value in _acquisition_rows(acquisition):
            lines.append(f"| {label} | {_format_value(value)} |")
    method_snapshot = query.get("methodSnapshot")
    if isinstance(method_snapshot, Mapping) and method_snapshot:
        for label, value in _method_rows(method_snapshot):
            lines.append(f"| {label} | {_format_value(value)} |")
    lines.append("")

    peaks = list(peak_list)[:QUOTED_PEAKS]
    if peaks:
        lines.append(f"前 {len(peaks)} 强峰：")
        lines.append("")
        lines.append("```")
        lines.append("  ".join(f"{mz:g}:{intensity:g}" for mz, intensity in peaks))
        lines.append("```")
        lines.append("")

    # ---- 2. hits ----------------------------------------------------------
    lines.append(f"## 2. 命中（最多 {top_n} 条）")
    lines.append("")
    if result.hits:
        lines.append("| 排名 | Match | R.Match | Prob% | 名称 | 分子式 | CAS | MW | 库 |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for hit in result.hits[:top_n]:
            lines.append(
                "| {rank} | {mf} | {rmf} | {prob} | {name} | {formula} | {cas} | {mw} | {lib} |".format(
                    rank=hit.rank,
                    mf=_format_value(hit.match_factor),
                    rmf=_format_value(hit.reverse_match_factor),
                    prob=_format_value(hit.probability),
                    name=hit.name or "—",
                    formula=hit.formula or "—",
                    cas=hit.cas or "—",
                    mw=_format_value(hit.mw),
                    lib=hit.library or "—",
                )
            )
    else:
        if result.hits_may_be_lost:
            # Do not claim "no hits": the search may well have found some, in a shape
            # this parser does not understand. Saying "无命中" here would turn a parsing
            # gap into a scientific conclusion.
            lines.append(f"**结果文件里有 {len(result.unparsed)} 行未被理解，命中可能丢失。**")
            lines.append("")
            lines.append(
                "检索确实运行了，但命中的写法不是本工具认识的格式，因此**不能**据此判断"
                "「库中没有该化合物」。请打开第 4 节里的 `resultCopy`（NIST 原始输出）人工核对；"
                "若确认是格式变化，请把该文件留作回归样本。"
            )
        else:
            lines.append("**无命中。**")
            if result.recognized:
                lines.append("")
                lines.append(
                    "NIST 检索本身完成了，但库中没有达到阈值的候选。常见原因："
                    "查询谱与目标库谱型不符（例如用 EI 谱检索 Tandem 库）、"
                    "母离子或极性设置不匹配、或该化合物确实不在所选库中。"
                )
    lines.append("")
    if result.library_factor is not None:
        lines.append(f"Compound in Library Factor = {_format_value(result.library_factor)}")
        lines.append("")

    # ---- 3. the parameter snapshot ---------------------------------------
    lines.append("## 3. 参数快照")
    lines.append("")
    lines.append("> 没有这一节，同样的结果无法解释也无法复现。")
    lines.append("")
    lines.append("| 参数 | 值 |")
    lines.append("|---|---|")
    for key, value in snapshot.items():
        for label, leaf in _snapshot_rows(key, value):
            lines.append(f"| {label} | {_format_value(leaf)} |")
    lines.append("")
    profile = snapshot.get("profile")
    if isinstance(profile, dict) and any(
        name in profile for name in ("LibrariesListedInProfile", "LibraryDirsVerifiedByPreflight")
    ):
        lines.append(LIBRARY_FACTS_NOTE)
        lines.append("")

    # ---- 4. artifacts and diagnostics ------------------------------------
    lines.append("## 4. 产物与诊断")
    lines.append("")
    lines.append("| 产物 | 路径 |")
    lines.append("|---|---|")
    for name, target in paths.items():
        lines.append(f"| {name} | `{target}` |")
    lines.append("")

    if warnings:
        lines.append("### 警告")
        lines.append("")
        for warning in warnings:
            lines.append(f"- {warning}")
        lines.append("")

    if result.unparsed:
        lines.append("### 未能解析的结果行")
        lines.append("")
        lines.append("这些行保留下来而不是丢弃；若数量很多，说明 NIST 的输出格式变了。")
        lines.append("")
        lines.append("```")
        lines.extend(result.unparsed[:20])
        lines.append("```")
        lines.append("")

    return "\n".join(lines) + "\n"


def write_text_file(text: str, path: pathlib.Path) -> pathlib.Path:
    """Write a text artifact (the raw NIST output, kept verbatim for audit)."""

    with open_new(path, "latin-1") as handle:
        handle.write(text)
    return path


def write_report(text: str, path: pathlib.Path) -> pathlib.Path:
    with open_new(path, "utf-8") as handle:
        handle.write(text)
    return path


def summarize(result: SearchResult, top_n: int) -> dict[str, Any]:
    """The bounded payload the tool layer renders, rather than the whole table."""

    return {
        "hitCount": result.hit_count,
        "noHits": result.no_hits,
        "recognized": result.recognized,
        # A parsing failure must reach the caller, not just the report on disk: without
        # these the tool layer can only see hitCount == 0 and would call it "no hits".
        "unparsedLines": len(result.unparsed),
        "hitsMayBeLost": result.hits_may_be_lost,
        "libraryFactor": result.library_factor,
        "queryName": result.query_name,
        "topHits": [
            {
                "rank": hit.rank,
                "name": hit.name,
                "formula": hit.formula,
                "match": hit.match_factor,
                "reverseMatch": hit.reverse_match_factor,
                "probability": hit.probability,
                "cas": hit.cas,
                "mw": hit.mw,
                "library": hit.library,
            }
            for hit in result.hits[:top_n]
        ],
    }
