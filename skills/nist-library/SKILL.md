---
name: nist-library
description: Search a spectrum against the local NIST library with this plugin's tools under an explicit execution tier — T1 preflight once then one search per spectrum, T2 scripts in this plugin's own Python venv, T3 a missing package installed only after the user approves. Load before nist_check / nist_search / nist_hits, or when reading a hit table, judging a match, or handling GC-EI background ions.
---

<!-- tier-preamble:begin -->
## 执行层级（三个插件共用同一份，逐字相同）

- **T1 保守**：只用插件工具，不写代码。派生数值（RSD、比值、聚类、峰面积）一律不做。
- **T2 就地**：用本插件自带 venv 写脚本；脚本与派生产物放工作区里新建的目录
  （如 `work/<批次>/`），不要放进 `output/`（那是插件产物的根）。
  不安装任何东西、不联网、不新建 venv。
- **T3 提权**：缺库时先说明包名/用途/落点，等用户批准；装到工作区的隔离目录，**绝不改进插件 venv**。

定层：用户点名就用；没说从 T1 开始。第一次遇到 T1 做不到的事，停下来问一句"按 T2 继续吗"。
只升不降。报告第一段写：层级、数据清单、调用序列（工具名 + 关键参数）。

升级到 T3 之前必须停：说明缺什么、为什么需要、装到哪；批准前不要重试 `pip`，也不要换包试探。
<!-- tier-preamble:end -->

## 本插件：谱库检索

本 skill 只约束本插件的三个工具；用户或项目另有约定时，以它们的为准。

**T1 能做**：批量检索前 `nist_check` 一次 → 每条谱 `nist_search` → 读 `hits/<run>.hits.csv` 与 `reports/<run>.report.md`。
输入是 mzML（必须给 `retentionTimeMin`）或两列 `mz,intensity` CSV；若 mzML 旁有 `<stem>.method.json`，传 `methodJson`，让报告带上方法快照。
GC-EI：用 `mzMin` 切掉载气/空气本底；峰顶被 m/z 44 / 43 / 32 主导时，分数再高也只能作低置信。

**批量**：NIST 工作目录单例、插件把搜索串行；>10 条可按 `part` 拆给子代理。
`nist_check` 只由主代理做一次，子代理复用、不要重复；预检必须在任何搜索开始前完成，搜索进行中的预检不算干净结果。
每个子代理只回命中：在 `hits` 列前加 `cluster/rt_rep/rep_sample`，只取 top-3，不做最终分级；主代理合并后与 `hits/*.hits.csv` 对账（行数、runId、无重复、抽查 top-1），并按统一口径分级。
分片只隔离上下文，不会加速 NIST。

**输出分级**：摘要/结论只引用"高、中"；"低"只写方向（"可能是……"）；"不可采纳"不得作为结论/摘要的成分，只能写"未鉴定"；解释性提及必须同句标注"不可采纳"。
**判定口径**：本插件不判定；由你按批次定口径，但必须原样写进报告并在同批内一致；跨批比较前先对齐口径。口径至少覆盖"高/中/低/不可采纳"的 match/prob 阈值。

**T2 环境**：解释器 = 本插件自带 venv（`<插件目录>/.venv/Scripts/python.exe`）。
找插件目录：`cordis_inspect_query(host, Config, listConfigs, {"name": "dsh-nist"})` → 取 `entries[].id` → **仍用 `listConfigs`**，传 `{"entry": "<id>"}` → `packageDir`。
第一次只返回 `id/status`，不带 `packageDir`；`status: absent` 也要查第二次；**Config provider 没有 `getConfig`**。拿不到就停下来问用户，别用 checkout 路径代替。
可用库：numpy、pymzml——**没有 matplotlib**。

**产物**：`queries/<run>.msp`、`hits/<run>.hits.csv`（列序固定：rank, match, reverse_match, probability, name, cas, formula, mw, library, library_id, retention_index）、`reports/<run>.report.md`、`logs/<run>.snapshot.json`、`logs/<run>.SRCRESLT.txt`。

**交付最小集**：`hits/<run>.hits.csv`、`reports/<run>.report.md`、`logs/<run>.snapshot.json`、`logs/<run>.SRCRESLT.txt`。`hits` 只够复述分数；profile、method、base peak、warnings 在 report/snapshot 里，原始结果在 SRCRESLT 里。交付时按项目约定把这四类一并保留；只交 `hits` 时，报告只能声明"命中名/分数已保留"，不得声明"清 output 不丢结论"。

**不做**：替你做判定；不做保留时间校正；不产生候选结构。
