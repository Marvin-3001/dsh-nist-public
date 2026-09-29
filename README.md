# dsh-nist

把一张质谱图变成 NIST 库匹配结果，作为工具提供给 [DeepSeek Harness](https://github.com/deepseek-ai)。

输入是**可读的质谱文件**：mzML，或两列（`mz,intensity`）的峰表 CSV。插件自己写出 NIST 的 MSP
查询谱，用 **NIST MS Search 自带的自动化**检索本机已安装的库，产出**完整命中表 CSV** 与
**人 / agent 可读的报告 Markdown**；工具只把有界摘要渲染进对话。

三条设计底线：

- **不逆向库**：检索跑在 NIST 自己的 `nistms.exe` 里，插件不解析任何二进制库格式。
- **不污染安装**：检索在 NIST 程序目录的一份**运行副本**里进行；安装目录与库目录只被读取。
- **不改配置**：环境不合适时只报告，从不替用户改 NIST 设置。

## 提供的工具

| 工具 | 作用 |
|---|---|
| `nist_check` | 只做环境预检，不检索：运行副本是否完整、档位（EI / Tandem）与请求是否一致、自动检索是否开启、命中上限、库目录、是否已有 NIST 实例在跑 |
| `nist_search` | 主流程：选谱 → 写 MSP 查询谱 → 驱动 NIST 检索 → 落盘 `hits.csv` + `report.md` |
| `nist_hits` | 只重新解析一份已存在的 NIST 结果文件（不启动 NIST），用于补报告或复读历史结果 |

## 准备清单

安装前需要具备：

| # | 需要什么 | 谁提供 |
|---|---|---|
| 1 | **Windows**（本插件目前只在 Windows 上可用，没有其他平台的路径） | `nistms.exe` 是 Windows GUI 程序；并发探测调 `tasklist`，工作目录上下文读 `WIN.INI` |
| 2 | **NIST MS Search 程序与授权库**（含 `nistms.exe` 与 `mainlib` 等库目录） | 你自己购买安装。本插件**不分发**任何 NIST 内容 |
| 3 | **Python 3.11+**，读 mzML 时需要 `pymzML` | 见"安装 → 2. Python 环境"。只读峰表 CSV 时无需任何第三方包 |
| 4 | **DeepSeek Harness**（`dsh`）以及一个 profile | 你的环境 |
| 5 | 一个有**桌面交互会话**的运行环境 | `nistms.exe` 是 GUI 程序，无桌面上下文时检索会失败 |

## 安装

### 1. 装插件

```powershell
dsh plugin --profile <profile> add <本仓库目录>
```

`dsh plugin add` 会按 `peerDependencies` 正确建立依赖链接，**并把这行 bundle 追加进 profile
`package.json` 的 `dsh.profile.bundles`**（本包声明了 `dsh.bundle.patch`，所以安装后会被自动启用）——
一条命令即可，不需要再手工加一次。

**若手工做**（不经 `dsh plugin`），两件事都要做：`~/.dsh/profiles/<profile>/package.json` 里加依赖
`"dsh-nist": "link:<本仓库目录>"`，**并且**把 `dsh-nist` 追加进同文件的 `dsh.profile.bundles`。
**只往 `package.json` 里写依赖、而没有真正安装**（没有 profile 下的 `node_modules` 链接），
`dsh` 启动会报 `cannot resolve profile bundle "dsh-nist"`。

安装后可以不重启先核对组合结果（它只拼装 patch 层，不会真的启动插件）：

```powershell
dsh --profile <profile> --dump-config | Select-String -Pattern 'id: nist' -Context 0,12
```

**新增 bundle 需要重启 `dsh web` 才会生效。**

### 2. Python 环境

插件默认使用自身目录下的 `.venv`；没有 `.venv` 时退回 PATH 里的 `python`。依赖版本写在
本仓库的 `requirements.txt` 里，它是本插件 `.venv` 在 CPython 3.11.9 / Windows 上
`python -m pip freeze` 的**原样输出**：

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

**本插件只在 Windows 上运行**（见"准备清单"第 1 条），所以上面两条就是全部步骤，没有别的平台路径。

**一律写成 `<解释器> -m pip`，不要用 `.venv\Scripts\pip.exe`，也不要用 `activate`。**
解释器本体按自身所在目录向上找 `pyvenv.cfg`，环境被移动过也照常工作；而 `pip.exe` 与
`activate.bat` 把创建时的绝对路径写死在文件里，环境一旦移动就会失效，且 `pip.exe` 是
**静默失败**（`exit 1`、无任何输出）。

只读峰表 CSV（`dsh-ms` 的 `ms_spectrum` 产物）时，这个文件一个包都不需要装——`pymzML`
仅用于读 mzML。

### 3. 准备运行副本（一条命令）

NIST 的自动化会在**程序目录**里写定位文件与结果文件，所以不能把它指向安装目录。仓库自带脚本
完成这件事：复制程序目录顶层的文件（不复制库子目录）、选好档位、并把自动化依赖的几个设置写好。

```powershell
.\tools\prepare-runtime.ps1 -Source <NIST 程序目录> -Profile ei -Hits 10
```

它做的事：

1. 校验 `-Source` 里确实有 `nistms.exe`；
2. 把程序目录**顶层全部文件**复制到 `<Source>-runtime`（库子目录不复制）；
3. 把 `settings_EI.INI` 或 `settings_MSMS.INI` 拷成副本的 `nistms.ini`；
4. 写好 `Mode` / `Type`（按 `-Profile`）、`Automatic=1`、`Hits to Print`（按 `-Hits`）；
5. 用插件自己的预检逐个核对，任一硬项不合格即退出并说明原因；
6. 打印可直接粘贴的 profile 配置行。

其余参数：`-Dest`（副本位置，默认 `<Source>-runtime`）、`-Force`（覆盖已存在的副本）、
`-LibraryDirs`（**要核对**的库目录，默认取 `mainlib`、`replib`、`nist_ri`，三个都不在时退化为程序目录旁
全部带 `LIBSIGN.MSD` 的目录）。注意 `-LibraryDirs` **只决定脚本核对哪几个库，不写进 NIST 的档位**：
真正被检索的库由副本自己 `nistms.ini` 里的 `Library Directory` 决定，所以把没被检索的库列进来，
只会让 `nist_check` 多报几条"已核对"。

副本通过自己的 `nistms.ini` 里那条**绝对路径** `Library Directory` 读原库，所以**不需要复制库文件**。

**若手工做这件事**，必须同时满足：档位与样品一致（见下表）、`[Search Options] Automatic=1`、
`Hits to Print` ≥ 你要的命中数（**默认只有 2**，不改就会静默截断报告）。

| 样品 | `-Profile` | `nistms.ini` 关键项 |
|---|---|---|
| GC-EI / 标称质量 EI | `ei` | `Mode=1`、`Type=1` |
| LC-MS/MS / 高分辨 MS/MS | `msms` | `Mode=2`、`Type=6` |

> **档位与样品类型不符时，每一张谱都会返回"无命中"，包括标准参考谱，且没有任何报错。**
> 这是本插件最容易踩的坑，`nist_check` 的第一要务就是拦住它。

### 4. 在 profile 里配置本机路径

插件自带的 bundle 只放与机器无关的默认值；每台机器不同的路径写在 profile 的 `cordis.patch.yml`
里（`prepare-runtime.ps1` 会把这一段打印出来）：

```yaml
- id: nist
  config:
    graceMs: 5000
    requestTimeoutMs: 900000
    searchTimeoutS: 300
    pythonPath: <本仓库目录>/.venv/Scripts/python.exe
    programPath: <运行副本目录>/nistms.exe
    workDir: <运行副本目录>
    libraryDirs:
      - <NIST 程序目录>/mainlib
      - <NIST 程序目录>/replib
      - <NIST 程序目录>/nist_ri
    spectrumType: ei
    topN: 10
```

脚本按上面"`-LibraryDirs` 的默认值"打印这一段，所以实际列出的就是它核对过的那几个目录。
YAML 里写路径建议用正斜杠（`C:/NIST/mainlib`）或给含 `#`、空格的路径加单引号。

**patch 会整块替换该行的 `config`，所以要用的键必须全部写出来。**

| 键 | 必需 | 说明 |
|---|---|---|
| `programPath` | 是 | **运行副本**里的 `nistms.exe`。指向 `nistms$.exe` 会被直接拒绝：那只是个启动器 |
| `workDir` | 是 | 运行副本目录；**必须**与 `programPath` 所在目录相同（见下） |
| `libraryDirs` | 是 | 要核对的库目录（本插件只读它们），每个应含 `LIBSIGN.MSD` |
| `pythonPath` | 否 | 装了 `pymzML` 的解释器；默认用本仓库下的 `.venv`。**显式给出且路径不存在时装配期直接报错** |
| `spectrumType` | 否 | `ei` 或 `msms`，默认 `ei`；调用时可逐次覆盖。**必须与运行副本的档位一致**（`ei` 配 Mode=1/Type=1，`msms` 配 Mode=2/Type=6） |
| `topN` | 否 | 报告显示多少条命中，默认 10；不得超过 NIST 的 `Hits to Print` |
| `searchTimeoutS` | 否 | 等完成信号的时限，默认 300 秒 |
| `graceMs` / `requestTimeoutMs` | 否 | 进程树终止宽限（默认 5000 ms）与单次 worker 请求上限（默认 900000 ms）。后者**不覆盖检索本身的等待**——等完成信号发生在插件的 Node 层，由 `searchTimeoutS` 限定 |
| `iniPath` | 否 | 副本的 `nistms.ini`（Windows 下大小写不敏感；脚本与 CLI 里写作 `nistms.INI`，是同一个文件）；默认 `<workDir>/nistms.ini`。**必须位于 `workDir` 内**（见下） |
| `outputDir` | 否 | 固定产物目录（**本插件的产物根**）；默认写调用会话工作区的 `output/dsh-nist` |
| `winIniPath` | 否 | `nist_check` 会读它取 `WorkDir32`，作为一条**上下文**信息（`workdir-context`）；默认 Windows 上取 `%windir%\WIN.INI`。插件只读这个文件、从不修改，也**不**按它定位文件 |
| `autoTuneIni` | 否 | 仅声明意图，**未实现**：插件永不修改 NIST 配置 |

配置在装配时校验：`programPath` 不存在或指向 `nistms$.exe`、`workDir` 与 `programPath` 不同目录、
`iniPath` 落在 `workDir` 之外、`libraryDirs` 为空、`spectrumType` 取值非法、`pythonPath` 显式给出却不存在，
都会**当场报错**，而不是等到第一次调用才失败。

**两处位置必须是"自动化真正用的那个"，否则拒绝加载（装配期）也会在预检里报 FAIL：**

- **`workDir` 必须与 `programPath` 所在目录相同。** 自动化从**程序目录**里读定位文件 `AUTOIMP.MSD`（这是
  实测结论，不是手册写的），进程也以 `workDir` 为工作目录启动。指向别处 = 定位文件写进没人读的目录 →
  检索徒劳等满 `searchTimeoutS` 再报超时；指向**真实安装目录**还会往里写文件，违反"不污染安装"。
  > 注意：这**不是** NIST 手册里 `WorkDir32` 指的那个目录，别按手册设。
- **`iniPath` 必须位于 `workDir` 内。** 预检读的是你交给它的那份档案；如果那不是运行副本自己的
  `nistms.ini`，它就会用别的文件的档位回一句"runtime profile is EI"，而检索实际跑在另一个档位上——
  结果是每一张谱都"无命中"且不报错。预检现在会点名"你校验的是 X、而自动化读的是 Y"。

## 使用

```
nist_check   spectrumType=ei

nist_search  source=C:/data/sample.mzML               retentionTimeMin=15.9459  spectrumType=ei   minRelativePercent=1.0
nist_search  source=C:/out/spectrum_rt15.9459min.csv  spectrumType=ei
nist_search  source=C:/out/run.mzML                   retentionTimeMin=12.34    spectrumType=msms  msLevel=2

nist_hits    resultPath=C:/out/dsh-nist/logs/r20260101-120000.SRCRESLT.txt
```

`nist_search` 的主要参数：

| 参数 | 说明 |
|---|---|
| `source` | mzML，或 `mz,intensity` 两列的峰表 CSV。按**文件内容**识别格式，不看扩展名。**请写绝对路径**：传相对路径不会报错，而是按 worker 的工作目录（`<本仓库目录>/python`）去找，找不到时的错误里也不说它找过哪里 |
| `spectrumType` | `ei`（默认）或 `msms` |
| `retentionTimeMin` | 保留时间（分钟）；mzML 必需，峰表 CSV 忽略 |
| `mode` | `nearest`（默认，最近一张谱）、`apex`（窗口内最强的一张）、`window`（窗口内所有谱合并）；峰表 CSV 只支持 `nearest`。**窗口跨越多个 MS 级数时会被拒绝**（见下） |
| `windowMin` | `apex` / `window` 的窗口半宽，默认 0.05 分钟 |
| `msLevel` | 限定 MS 级数，如 2 表示只找 MS2 谱。`msms` 检索**必须**落到 MS2 及以上：选中的若是 MS1 谱，会以 `MS_LEVEL_NOT_MS2` 拒绝而不是提交 |
| `precursorMz` | MS/MS 的母离子 m/z；覆盖文件里读到的值 |
| `mzMin` / `mzMax` / `minIntensity` / `minRelativePercent` | 提交前的峰过滤；`minRelativePercent` 按基峰百分比裁掉弱峰（默认 0 = 不裁） |
| `mergeTolerance` | `window` 合并时视为同一峰的 m/z 跨度，默认 0.01 Da |
| `peakBudgetBytes` | 提交谱**峰表块**的字节预算，默认 `140000`（NIST 声明的谱图上限）。超预算时按强度从最弱开始裁，报告写明裁了多少。调大不会突破 NIST 自己的限制（它仍会裁，而且那一刀不会被报告） |
| `topN` | 报告显示多少条命中 |
| `outputDir` | 产物目录（**本插件的产物根**）；默认是调用会话工作区的 `output/dsh-nist` |

几点行为约定：

- **MS/MS 必须有母离子**：优先从 mzML 的 precursor 列表读；读不到就**不猜**，直接报错要求显式传
  `precursorMz`。EI 谱不接受母离子，传了会被省略并给出一条警告。
- **MS/MS 必须落在 MS2 及以上**：`msms` 检索若选中一张 MS1 谱，会以 `MS_LEVEL_NOT_MS2` 拒绝，并告诉你
  传 `msLevel=2`。MS1 谱没有碎片，拿去查 Tandem 库会稳稳地返回到似是而非的命中，所以这里不"自动挑一张
  MS2"也不提交——由你决定要看哪个级数。峰表 CSV 不含级数信息，这种情况下只给警告（**无法验证 ≠ 通过**）。
- **`window` 不跨 MS 级数**：窗口里同时含 MS1 与 MS2 时以 `MIXED_MS_LEVEL_WINDOW` 拒绝，错误里点名实际
  出现过的级数。把前体离子谱和产物离子谱相加会造出一张**从未被采集过**的谱。
- 报告第 1 节同时给出 `msLevel`（选中的级数）与 `msLevels`（参与合并的全部级数）；峰表 CSV 两者都显示 `—`。
- **`requestedRetentionTimeMin` 与 `retentionTimeMin` 都会记录**：前者是你请求的时刻，后者是**实际使用**的那张
  扫描（`apex`/`window` 模式下通常是 apex 扫描的时间，与请求值不同）。只记一个的报告无法被复现。
- **"无法理解的命中行"与"没有命中"是两件不同的事**：结果文件里有本工具不认识的命中行时，工具标题与报告都会
  明说"有 N 行未被理解、命中可能丢失"，**不会**说成"库中没有该化合物"，并指向归档的原始结果供人工核对。
- 想要的保留时间离最近一张谱超过 1 分钟时，会给出警告（通常意味着选错了 run 或时间点）。
- 单张谱超过 `peakBudgetBytes`（默认 140000 字节）时，插件会按强度裁掉最弱的峰，并在报告里写明裁了多少。
  裁剪在**一次遍历**内决定，不随峰数反复重渲染（早先的逐峰试渲染版本会让一张几十万峰的谱跑满 worker
  的请求上限才被杀掉）。量级与依据见 `python/nist_reader/msp.py` 里 `_normalize_peaks` 的 docstring。
- **检索结束后进程一定被停止，且会等到退出被观测到**：超时、没有结果文件、成功三条出口都走同一个
  终止路径。残留一个 `nistms.exe` 会让后续每一次检索都被预检的并发检查拒绝。
- **取消调用会真的停掉检索**：取消后**一个轮询周期（400 ms）内**抛 `ABORTED`，停掉本次启动的 NIST 实例，
  并释放检索锁（此前取消被完全忽略，会一直等到 `searchTimeoutS`，期间还占着锁）。若取消发生在进程启动
  **之前**，错误会说"没有启动任何实例"——不会让你去找一个根本不存在的进程。
  > 取消与超时一样会把运行副本的定位文件留在原地供查看；下一次检索会覆盖它。
- 选谱结果、过滤参数、NIST 档位等都会写进报告的**参数快照** —— 没有它，同一个结果无法解释也无法复现。
  快照记的是**实际生效的值**（不只是显式传的那些）：`mode` / `windowMin` / `merge` / `mergeTolerance` /
  `mzMin` / `mzMax` / `minIntensity` / `minRelativePercent` / `peakBudgetBytes` / `name` 全部落在第 3 节，
  未给的记其默认值、未设上限的记 `null`。两个只差一个参数的检索，**快照必然不同**。
  其中两项**当前没有对外开关**，快照里恒为默认值：`merge` 恒为 `sum`（`window` 只按强度**相加**合并，
  这一点与 `dsh-ms` 的 `ms_spectrum` 不同，后者可按 `mean` 合并），`name` 恒为按"文件名 + RT + 级数"
  生成的查询名（级数无法确定时写 `MS?`）。
- **上一轮的残留标记不会被"尽力删除"糊过去**：每次检索前必须先清掉 `SRCREADY.TXT` 与 `SRCRESLT.TXT`。
  清不掉（别的进程占着、权限不足、路径不是预期的文件）就以 `STALE_MARKER` **拒绝开跑**，并告诉你清哪个文件——
  否则上一轮的命中会被当成这一轮的。清理只在**开跑之前**是硬条件；跑完之后的清理是尽力而为。
- **并发探测"答不出来"报 WARN，不报 OK**：`nist_check` 用 `tasklist` 确认没有别的 NIST 实例在跑；探测本身
  失败（被策略拦、超时）时给 `warn` 并写明底层错误，**不再**谎称"没有实例在运行"。WARN 不会拦住检索。
- **归档写在最前面**：NIST 的原始结果先落盘，再写命中表与报告。任何一步失败都至少留下原始输出；
  而且 **`finalize` 失败时不会删除运行副本里的结果文件**（没有归档时那是唯一的一份），失败的错误里会带上
  `queryPath` / `resultPath` / `runId`，事后可用 `nist_hits` 补解析。

### 产物

默认落在调用会话工作区的 `output/dsh-nist/` 下，按 run 编号命名。

**统一布局下没有多出来的一层插件名**：传进来的 `outputDir` 就是下面这张表的根。所以要在 profile 里
固定它时，**写到插件这一层**（`<某个目录>/output/dsh-nist`）；只写到 `output/` 会让产物落在没有插件名的
目录里，与 `dsh-ms`、`dsh-gate` 的产物混在一起。

| 产物 | 路径（相对 `output/dsh-nist/`） |
|---|---|
| MSP 查询谱 | `queries/<run>.msp` |
| 完整命中表 | `hits/<run>.hits.csv` |
| 报告 | `reports/<run>.report.md` |
| 参数快照 | `logs/<run>.snapshot.json` |
| NIST 原始结果（归档） | `logs/<run>.SRCRESLT.txt` |

`nist_hits` 只写其中两样：命中表与报告。它**不写快照文件**（那份快照只出现在报告的参数快照一节里），
也没有原始结果归档——它读的就是你交给它的那份结果文件。

每次检索结束后，运行副本里的瞬态文件（定位文件、完成信号、结果文件）会被清掉；NIST 自己的状态文件
（`.HLM`、`.WRN`、数据库表）保持不动，原始结果在清理前已归档到上面最后一行的位置。

**写入顺序是有意的**：NIST 原始结果的归档**最先**写，然后是命中表、报告、快照。所以即使后面的某一步失败，
`logs/<run>.SRCRESLT.txt` 也已经落盘，可以直接交给 `nist_hits` 重新解析。相应地，**`finalize` 失败时
运行副本里的结果文件不会被删除**——没有归档时那是唯一的一份；它会在下一次检索开跑前由残留标记守卫处理。

## 已知限制

- **一次只跑一个检索**：NIST 的工作目录是单例、文件名固定，所以插件把整条"准备 → 检索 → 收尾"序列
  串行化，第二个检索会排队等待而不是互相覆盖。但这个锁**只在同一个插件进程内有效**：两个 `dsh` 进程
  （例如 `dsh web` 与一次 CLI 运行）各有各的队列，它们之间唯一的保护是检索前用 `tasklist` 做的一次探测
  ——那是一次"先看后做"，两边都可能先看到"没有实例在跑"。**同一个运行副本不要同时交给两个进程用。**
- **需要桌面会话**：`nistms.exe` 是 GUI 程序，没有桌面上下文时导入与检索会失败。
- **只在 Windows 上可用**：并发探测用 `tasklist`，副本的工作目录上下文读 `WIN.INI`，检索本体是
  `nistms.exe`。其他平台上没有可用的路径（见"准备清单"第 1 条）。
- **只支持 `ei` 与 `msms` 两种档位**，且每次调用只针对一个档位。
- **只做谱图检索**：按名称 / 分子式 / CAS 检索库属于 NIST GUI 的强项，本插件不做。
- **检索期间机器上不能有另一个 NIST 实例**：运行中的实例会吞掉新的启动参数并让新进程立刻退出，
  预检会检测并拒绝。
- **`nistms$.exe` 不可用**：它只是个启动器，不含自动化实现。
- **工具描述、schema 与代码注释用英文，报告正文用中文；Python 侧产生的警告条目也是英文**，
  所以中文报告里会混有英文警告。工具描述面向模型（英文更准），警告文本当前未中文化——
  它们不参与任何判据，只影响阅读。

## 开发与测试

```powershell
# Python：单元测试
& .\.venv\Scripts\python.exe -W ignore::ResourceWarning -m unittest discover -s tests\python -p "test_*.py"

# Node：插件层测试（用注入的 spawn 与临时运行副本，不启动 NIST）
node tests\plugin.test.mjs

# 一次性环境检查（与 nist_check 同一套检查，供脚本调用）
$env:PYTHONPATH = "$PWD\python"   # nist_bridge 在 python\ 下，venv 里没有把它装进去
& .\.venv\Scripts\python.exe -m nist_bridge --preflight
```

**Python 套件不是"任何机器上都等价"的**：只要机器上找不到一份真实转换产物，取谱层（mzML 后端）的用例
就整体 skip——本机当前 **110 项、其中 23 项 skip**（两类原因分别是 `no real mzML run found` 与
`no real mzML fixture available`）。**skip 不等于通过**，所谓"全绿"在这 23 项上是空的。要覆盖 mzML
路径，按下面的 `DSH_NIST_REAL_DATA` 指一份真数据；也请用 `.venv` 里的解释器跑——`package.json` 的
`test:python` 用的是 PATH 上的 `python`（本机实测那个解释器没有 `pymzML`），真数据到位后那些用例
照样会 skip。

`--preflight` 与工具 `nist_check` 用的是同一套检查，但少了工具层独有的两项：它不带 `WIN.INI` 的
上下文行，也拿不到插件层那次权威的"运行副本可写"探测（此时可写性只会给 WARN）。它读 4 个环境变量：
`DSH_NIST_DEST`（运行副本目录）、`DSH_NIST_PROFILE`（`ei` / `msms`）、`DSH_NIST_HITS`（命中数）、
`DSH_NIST_LIBS`（库目录，按路径分隔符分隔）。

`tests/fixtures/` 里是**合成的** NIST 结果文件样本：格式与 NIST 实际输出一致（含 `CAS:0`、
名字带逗号与结尾横线、多库来源、RI、无命中行等边界），但化合物名是编造的。这样解析器得到同等强度
的覆盖，而仓库里**不含任何库派生数据**。生成方式见 `tests/fixtures/generate.mjs`。

需要真实转换数据的用例（mzML 后端）默认跳过；要跑它们，指向一份自己的 mzML：

```powershell
$env:DSH_NIST_REAL_DATA = '<某个 run 的 mzML 路径>'
$env:DSH_NIST_REAL_RT   = '15.9459'    # 该 run 里你要选的那张谱的保留时间
```

`tests/acceptance.mjs` 是**运维用的端到端验收**，不是可移植测试：它需要一个真实的 NIST 安装并会
写运行副本、把产物写在 `<本仓库目录>\scratch\acceptance\`（已被 `.gitignore` 排除）。用环境变量配置：

```powershell
$env:DSH_NIST_RUNTIME = '<运行副本目录>'
$env:DSH_NIST_SAMPLE  = '<要检索的峰表 CSV 或 mzML>'
$env:DSH_NIST_RT      = '15.9459'       # mzML 输入时必填
$env:DSH_NIST_TYPE    = 'ei'            # 可选：'ei'（默认）或 'msms'
$env:DSH_NIST_LIBS    = '<库A;库B>'      # 可选：要核对的库目录，默认取安装目录下的 mainlib、replib
$env:DSH_NIST_INSTALL = '<未改动的安装目录>'   # 可选：结尾核对它有没有被污染，默认取副本的上一级
node tests\acceptance.mjs
```

设计与实现细节见《dsh-nist 设计与实现说明》—— 该文档**不在本插件仓库内**，位于工作区
`docs/dsh-nist/dsh-nist-设计与实现说明.md`；边界、创建路线、真 bug 与修订记录等历史档案见同目录的
`dsh-nist-设计说明.md`。

## 许可与合规

本仓库的代码以 MIT 许可发布（见 `LICENSE`）。**NIST 的程序与库内容是商业授权产品，本仓库不含、
也不得包含任何 NIST 文件或由其导出的数据**：

- 不要提交 `nistms.exe` / DLL、库文件（`.dbu` / `.inu` / `.sdb`）、或任何导出的 MSP / SDF。
- 运行副本（程序文件的拷贝）由使用者在自己机器上生成，**不入库、不分发**。
- `.gitignore` 已排除 `.venv/`、`node_modules/`、`output/`、`scratch/`、`__pycache__/` 与导出的库内容
  （`exports/`、`*.msp.bak`）。`output/` 那一条只在部署把 `outputDir` 钉回仓库内时才起作用。
