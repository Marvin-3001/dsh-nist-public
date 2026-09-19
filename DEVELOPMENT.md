# dsh-nist 设计与实现说明

面向维护者：**为什么这样设计**、与 NIST 自动化打交道时的契约、以及改动时的注意事项。
安装与使用请看 [README.md](README.md)。

---

## 1. 与 NIST 打交道的事实基础

下面的每一条都决定了代码结构。它们的共同点是：**违反时表现为"静默挂住"或"全部无命中"，
而不是报错**，所以都已被固化成代码或测试。

### 1.1 自动化读取的目录是**程序目录**，不是手册说的那个

手册说第一级定位文件 `AUTOIMP.MSD` 必须放在"MS Search 工作目录"，而该目录由 `WIN.INI` 的
`[NISTMS] WorkDir32` 定义。**实测不成立**：把定位文件放在 `WorkDir32` 指向的目录并同时把进程
工作目录也设成它，检索毫无反应；放在程序目录里则立刻出结果。`WorkDir32` 影响的是别的东西
（库路径、历史文件）。

→ 结论：`workDir` 的语义在本插件里是"**程序目录**"，`lib/runner.js` 据此写定位文件；
`preflight` 把 `WorkDir32` 仅作为上下文信息回报，不参与判断。

### 1.2 定位文件是**两级**的

```
<程序目录>\AUTOIMP.MSD          内容 = 第二级定位文件的完整路径
<第二级定位文件>                内容 = <MSP 路径> OVERWRITE
```

- 把 MSP 路径**直接**写进 `AUTOIMP.MSD`：什么都不导入，且**不产生结果文件**。
- 第二级缺了动作词 `OVERWRITE`（或 `APPEND`）：同样静默无结果。

→ `lib/runner.js` 的 `stageLocator()` 是这两级唯一的写入口；`tests/plugin.test.mjs` 对写出的
**字节**做断言（CRLF、两级、动作词），因为这三点任一破坏都是静默失败。

### 1.3 主程序是 `nistms.exe`，`nistms$.exe` 只是启动器

`nistms$.exe` 约 40 KB，内部**没有** `AUTOIMP.MSD` / `SRCRESULT` / `SRCREADY` 这些字符串，
用它启动不会有任何自动化行为。`nistms.exe` 才含全部实现。

→ `preflight` 按**文件名**拒绝 `nistms$.exe`；装配期 `resolveConfig` 也拒绝。

### 1.4 进程退出码不是完成信号

`nistms.exe` 是 GUI 程序：检索完成后**仍驻留**；第二次启动会把参数交给已运行实例然后**立即退出**。
因此：

- 完成信号只有 `SRCREADY.TXT`；`runner.js` 只轮询它，从不看 `exitCode`。
- 启动前必须清理上一轮的 `SRCREADY.TXT`，否则新一轮一开始就被判定"已完成"。
- 有实例在跑时，新启动会静默失效 → `preflight` 检测已有 `nistms.exe` 并拒绝检索。

### 1.5 结果文件格式（未公开，实测还原）

```
Unknown: <查询名>                Compound in Library Factor = <值>
Hit n  : <<名称>>;<<分子式>>; MF: 值; RMF: 值; Prob: 值; CAS:号; Mw: 值; Lib: <<库>>; Id: 值; RI: 值.
```

无命中时是单行 `Unknown: <名>   *No Hits found*`。命中条数受 Automation 页的
`Number of Hits to Print` 限制（**默认 2**）。

→ `nist_reader/parse_result.py` 按此解析，且**宽容**：认不出的行保留在 `unparsed`、原文件整体
保留在 `raw`，无关文件返回 `recognized=False`（不会伪装成"无命中的结果"）。
样例结果固化为测试 fixture，见 `tests/python/test_result.py`。

### 1.6 库目录写不得

NIST 库目录里的自述文件明确警告"改动或删除这些文件可能导致 MS Search 无法工作"。

→ 插件只读库目录；`libraryDirs` 仅用于预检核对；所有产物写在插件自己的目录与运行副本里。

---

## 2. 为什么写入要分两层

**实测约束**：**Python 子进程不继承父级的提升令牌**。即使插件整体被允许写某个目录，由一个受限
解释器发起的写入仍可能被拒。

因此职责这样切：

| 层 | 负责 | 不负责 |
|---|---|---|
| Python (`nist_reader` / `nist_bridge`) | 读谱与选谱、写 MSP、解析结果、生成 CSV 与报告、环境判定 | **任何**工作区之外的写入 |
| Node (`lib/`) | 写运行副本里的定位文件、启动/终止 NIST、等待完成信号、超时清理、产物归档 | 谱图与结果的内容逻辑 |

推论（已在代码里体现）：

- `preflight.check_workdir()` 接受调用方传入的探针结果，并且**把自己的失败降级为警告**：
  受限解释器写不进去，不等于插件写不进去。**权威探针在 Node 层**（`runner.probeWritable`）。
- 错误**不得**被吞成"超时"。曾有过把 `PermissionError` 吞成超时的写法，结果白白多跑两轮；
  现在写失败一律按原样上报（带错误码）。

---

## 3. 模块地图

```
lib/
  index.js     装配：配置校验（fail-fast）、解释器解析、工具注册
  tools.js     三个工具的定义与渲染；预检门禁；参数快照组装
  bridge.js    常驻 Python worker 的生命周期 + **整条检索序列的独占锁**
  runner.js    两级定位链、启动与终止、等待完成信号、超时保留现场、清理
python/
  nist_reader/ 纯逻辑（标准库；仅 mzML 读取惰性依赖 pymzML）
    msp.py         MSP 写出器与宽容解析器
    spectrum.py    输入识别、选谱、过滤、窗口合并、母离子提取
    parse_result.py 结果文件解析
    preflight.py   环境预检（含自研 INI 解析器）
    report.py      hits.csv / report.md / 快照
  nist_bridge/ 逐行 JSON worker（协议与 dsh-ms 一致）
tools/prepare-runtime.ps1  生成运行副本并写好依赖设置
```

### 3.1 为什么自研 INI 解析器

NIST 的 INI 有**重复的段名**（`[Search Options]` 出现多次）与重复键。`configparser` 会拒绝或
静默合并这类输入，而程序本身是"自上而下取第一次出现"。`preflight.parse_ini_sections()` 复刻了
这个语义。

### 3.2 为什么 mzML 自己读，不复用 `dsh-ms`

`dsh-ms` 的 reader 不提取 **precursor m/z**，而 MS/MS 检索必须要它。两插件只通过**文件**
（mzML、峰表 CSV）交接，互不 import，可各自独立安装与升级。

读取用 `spectrum.mz` / `spectrum.i`（与 `dsh-ms` 一致），**不要**用 `spectrum.peaks(...)`：
后者对同一张谱会给出不同的峰表，两个插件对"同一张谱"看法不一致是隐患。

### 3.3 为什么用独占锁

除了 worker 协议本身要求串行（逐行 JSON），**NIST 的工作目录是单例且文件名固定**。并发的第二个
检索会覆盖第一个的定位文件、读到对方的结果。所以 `bridge.withSearchSlot()` 把整条
准备 → 检索 → 收尾序列串起来，而不只是加锁单次调用。

---

## 4. 关键设计决定

### 4.1 档位由配置声明，且**前置拦截**

MS/MS 检索引擎要求精确质量 + 母离子；拿标称质量的 EI 谱去查，候选集必然为空。表现是
**每一张谱都"无命中"，包括标准参考谱，且零报错**。

→ `spectrumType` 是配置项（`ei` / `msms`），`preflight` 把运行副本 INI 的 `Mode`/`Type` 与请求
比对，不一致直接拒绝检索，并在 `fix` 里给出原因与切档方法。测试见
`tests/python/test_preflight.py` 的档位错配用例。

### 4.2 母离子从不猜测

MS/MS 检索缺母离子时：优先读文件的 precursor 列表；读不到就**报错**要求显式传 `precursorMz`。
EI 检索则主动**省略**母离子并给警告。理由：猜一个母离子会换掉候选集，而报告里看不出发生过。

### 4.3 MSP 写出器遵守 NIST 的硬约束

- 行尾 **CRLF**（峰表行单独拼接时也必须 CRLF，否则会在记录里留下裸 LF）。
- 必需字段 `Name:` 与 `Num Peaks:`；MS/MS 才写 `PRECURSORMZ`。
- 峰按 m/z 升序；小数位按实际需要（0–5）而非固定格式化。
- 单谱总字节受 NIST 的峰表预算限制（约 140,000 字节，超出时 NIST 会静默丢弃最小的峰）。
  插件**自己**按强度裁剪并**在报告里写明裁了多少**，把决定留在可解释的一侧。

### 4.4 报告必须带参数快照

同一张谱在不同档位 / 库集合 / 公差下会得到不同命中，而 NIST 的输出**不记录**当时用的是哪套设置。
所以报告的"参数快照"一节是硬要求：runId、时间、档位、源文件、模式、母离子、峰数、裁剪数、
`Mode`/`Type`/`Automatic`/`Hits to Print`、检索耗时、定位行。

### 4.5 失败时保留现场

`SEARCH_TIMEOUT` 时**不清理**运行副本：定位文件与任何半成品结果是判断"还在跑"还是"卡在隐藏对话框"
的依据。清理只删插件自己的瞬态文件（`AUTOIMP.MSD` / `SRCREADY.TXT` / 二级定位文件 / 结果文件），
NIST 自己的状态文件（`.HLM`、`.WRN`、数据库表）不动。

---

## 5. 测试策略

| 层 | 文件 | 手法 |
|---|---|---|
| 纯逻辑 | `tests/python/test_{msp,spectrum,result,preflight}.py` | 标准库单测；真实数据存在时实跑（NIST 自带 MSP 样本、真实检索结果、真实 mzML 与其 CSV 交叉验证），否则 skip |
| 插件层 | `tests/plugin.test.mjs` | 注入的 `spawn` + 临时"运行副本"目录，**不启动 NIST**；对定位链做字节级断言；断言"进程退出码不是完成信号" |
| 端到端 | `tests/acceptance.mjs` | 运维用：对真实 NIST 走一遍完整检索，用环境变量配置，检查运行副本与安装目录的清洁度 |

**为什么用注入的 spawn**：1.2 / 1.4 那几条契约（两级定位、动作词、退出码不可信）用真实 NIST
很难稳定复现，而破坏它们的后果又是静默的。把 spawn 换成"写完成文件后仍驻留"的桩，就能精确断言。

---

## 6. 扩展指引

- **再加一种档位**（例如肽段库）：在 `preflight.PROFILE_SIGNATURES` 加一组 `Mode`/`Type`，
  并在 `spectrumType` 的枚举、工具 schema 的 enum、README 表格三处同步。
- **再多一个 NIST 版本**：检查 `1.5` 的结果格式与 `1.2` 的定位协议是否变化。解析器是宽容的，
  但如果出现新的行类型，它会被记进 `unparsed` 并进入报告的诊断区——先在真机上采一份样本，
  再照样本扩展 parser 与 fixture。
- **并行检索**：受限于单例工作目录，正确做法是**每个并发槽一份独立的运行副本**（配置层已支持
  多个插件实例，只要各自的 `workDir` 不同），而不是去掉锁。
- **不要**把 `nistms.INI` 改成"可自动调参"：那会修改用户的 NIST 全局配置，超出本插件边界。

---

## 7. 运维注意

- **运行副本会自己长大**：NIST 每次启动都会往程序目录写状态文件（`.HLM`、`.WRN`、`copy of
  *.sdb`、`clipboard.mol` 等）。它们无害，但会累积；确认无用后可整体重建副本。
- **重建副本是安全的**：`tools/prepare-runtime.ps1 -Force` 会整体替换。
- **库目录绝不可写**：包括不要把任何工具的输出目录指到库目录里。
- **`prepare-runtime.ps1` 只使用 ASCII**：Windows PowerShell 会把无 BOM 的 `.ps1` 按 ANSI 读取，
  脚本里出现非 ASCII 文本在某些宿主上会被错误解码。改动该脚本时请保持 ASCII。
