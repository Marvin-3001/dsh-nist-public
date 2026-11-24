# dsh-nist

把一张质谱图变成 NIST 库匹配结果，作为工具提供给 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)。

输入是**可读的质谱文件**：mzML，或两列（`mz,intensity`）的峰表 CSV。插件自己写出 NIST 的 MSP
查询谱，用 **NIST MS Search 自带的自动化**检索本机已安装的库，产出**完整命中表 CSV** 与
**人 / agent 可读的报告 Markdown**；工具只把有界摘要渲染进对话。

三条设计底线：

- **不逆向库**：检索跑在 NIST 自己的 `nistms.exe` 里，插件不解析任何二进制库格式。
- **不污染安装**：检索在 NIST 程序目录的一份**运行副本**里进行；安装目录与库目录只被读取。
- **不改配置**：环境不合适时只报告，从不替用户改 NIST 设置。

本仓库**不发布到 npm**，只以 git 仓库的形式分发：把仓库目录链接进 DSH profile 即可（见"安装"）。

## 提供的工具

| 工具 | 作用 |
|---|---|
| `nist_check` | 只做环境预检，不检索：运行副本是否完整、档位（EI / Tandem）与请求是否一致、自动检索是否开启、命中上限、档位列出的库、**列出的库是否属于该档位的谱型与声明的库族**、已核对的库目录、库根与已安装库目录（列不出来时 `installedLibraries` 为 `null`，不是空数组）、是否已有 NIST 实例在跑（本插件自己的检索进行中时降为警告）；并列出所有已部署档位与 `auto` 能选什么 |
| `nist_search` | 主流程：选谱 → 读 mzML 头（采集元数据）→ 写 MSP 查询谱 → 驱动 NIST 检索 → 落盘 `hits.csv` + `report.md`。`profile="auto"` 可按数据自动选档位，`dryRun=true` 可只预览选择；`methodJson=` 可把上游的 `<stem>.method.json` 引进来（报告里给出方法与哈希，见下） |
| `nist_hits` | 只重新解析一份已存在的 NIST 结果文件（不启动 NIST），用于补报告或复读历史结果 |

## 准备清单

| # | 需要什么 | 谁提供 / 用途 |
|---|---|---|
| 1 | **Windows** | `nistms.exe` 是 Windows GUI 程序；并发探测调 `tasklist`，工作目录上下文读 `WIN.INI`。**没有其他平台的可用路径** |
| 2 | **NIST MS Search 程序与授权库**（含 `nistms.exe` 与 `mainlib` 等库目录） | 你自己购买安装。本插件**不分发**任何 NIST 内容 |
| 3 | **一个有桌面交互会话的运行环境** | `nistms.exe` 是 GUI 程序，没有桌面上下文时检索会失败 |
| 4 | **Python 3.11+**，读 mzML 时需要 `pymzML` | 见"安装 → 2. Python 环境"。只读峰表 CSV 时不需要任何第三方包 |
| 5 | **Node.js 22.19+ 或 24+** | 插件本体；`package.json` 的 `engines` |
| 6 | **DeepSeek Harness**（`dsh`）以及一个 profile | 你的环境 |

## 安装

### 1. 装插件

```powershell
dsh plugin --profile <profile> add <本仓库目录>
```

一条命令即可：它按 `peerDependencies` 建立依赖链接，并把这行 bundle 追加进 profile `package.json`
的 `dsh.profile.bundles`（本包声明了 `dsh.bundle.patch`，所以安装后会被自动启用）。

**手工做**则两件事都要做：加依赖 `"dsh-nist": "link:<本仓库目录>"`，**并且**把 `dsh-nist` 追加进
`dsh.profile.bundles`。只往 `package.json` 里写依赖、而没有真正安装（没有 profile 下的 `node_modules`
链接），`dsh` 启动会报 `cannot resolve profile bundle "dsh-nist"`。

安装后可以不重启先核对拼装结果（它只拼装 patch 层，不会真的启动插件）：
`dsh --profile <profile> --dump-config | Select-String -Pattern 'id: nist' -Context 0,12`。
**新增 bundle 需要重启 `dsh web` 才会生效。**

### 2. Python 环境

插件默认使用自身目录下的 `.venv`；没有 `.venv` 时退回 PATH 里的 `python`。
`requirements.txt` 钉住 `pymzML` 及其传递依赖 `numpy`、`regex` 的精确版本：

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

只读峰表 CSV（两列 `mz,intensity`）时，这个文件一个包都不需要装——`pymzML` 仅用于读 mzML。

### 3. 准备运行副本（一个档位一份）

NIST 的自动化会在**程序目录**里写定位文件与结果文件，所以不能把它指向安装目录。仓库自带脚本
完成这件事：复制程序目录顶层的文件（不复制库子目录）、以 NIST 自己的 `settings_<TYPE>.INI`
为模板生成副本的 `nistms.ini`、把自动化依赖的设置写好。

```powershell
.\tools\prepare-runtime.ps1 -Source <NIST 程序目录> -Profile ei -Library mainlib `
    -Name ei-mainlib -Dest <运行副本目录-ei> -Hits 10

.\tools\prepare-runtime.ps1 -Source <NIST 程序目录> -Profile msms -Library hr_msms_nist.001 `
    -Family hr -Name msms-hr -Dest <运行副本目录-msms> -Hits 10
```

它校验 `-Source` 里确实有 `nistms.exe`；把程序目录**顶层全部文件**复制到 `-Dest`（库子目录不复制）；
生成副本的 `nistms.ini` 时只改这几类行：

- `[MAIN] Mode` 与 `[Search Options] Type`（按 `-Profile`：`ei` = 1/1，`msms` = 2/6）；
- `Automatic=1`（NIST 的 Tandem 模板自带 `Automatic=0`，原样用会“导入但不检索”）；
- `Hits to Print`（按 `-Hits`；NIST 模板默认只有 2）；
- `[Libraries]` 的**每一个非空** `Library_n` 槽位 = `-Library`（**库名**，不是路径）。

`Order_n` 与其余行逐字节不变（含换行）；构建后会读回并核对行数、CRLF 数、非目标行与这几个值，
再用插件自己的预检核对一遍，任一硬项不合格即退出并删掉半成品。

**库必须与档位同侧**：`-Profile ei` 配 `mainlib` / `replib`，`-Profile msms` 配
`hr_msms_nist.001` / `lr_msms_nist.001` / `apci_msms_nist.001`，并在给了 `-Family` 时与之一致。
不一致会在构建阶段直接拒绝——这两种错配都表现为“每张谱都无命中、且不报错”，留给检索阶段发现
就等于把错误写进档案。用户自己的库（名字里不含 `_msms`）不会被猜，只给一条“这个脚本无法核对”
的提示。

**预检的并发项在构建阶段不阻断**：`prepare-runtime.ps1` 用 `--preflight --static` 核对副本本身，
所以哪怕你正开着 NIST MS Search 也能建副本；`nist_check` 的并发检查照旧生效。

**`-Library` 是单数**：NIST 的自动化一次只落在清单里的一个槽位（MS Search 3.0 实测），把多个
库名写进一个档位只会制造“我在查多个库”的错觉。把**所有**非空槽位填成同一个库，则“有效槽位是
第几个”不再影响结果；要查另一个库，就再建一个档位（副本）。

其余参数：

| 参数 | 说明 |
|---|---|
| `-Dest` | 副本位置；默认 `<Source>-runtime-<Name>` |
| `-Name` | 档位名（配置里的键）；默认 `<Profile>-<Library>` |
| `-Family` | 供自动选择匹配的库族：`mainlib` / `hr` / `lr` / `apci`（大小写自动归一；不在枚举里的值会被参数校验拒绝）。EI 默认 `mainlib`；Tandem 建议显式给 |
| `-Force` | 覆盖已存在的副本；旧副本先改名为 `<Dest>.bak-<时间戳>`，不直接删 |
| `-DryRun` | 只打印会改的行，不复制、不写盘、不预检 |
| `-LibraryDirs` | **要核对**的库目录，默认就是 `-Library` 指向的目录。它只决定预检核对哪几个目录，不决定检索范围 |

`-Library` 只接受**库名**；传一个完整路径时脚本取它的最后一段并打印一行提示（`Library_n`
里写的也是这个名字，写路径会让档位什么都检索不到）。

副本通过自己的 `nistms.ini` 里那条**绝对路径** `Library Directory` 读原库，所以**不需要复制库文件**。

**若手工做这件事**，必须同时满足：档位与样品一致（见下表）、`[Search Options] Automatic=1`、
`Hits to Print` ≥ 你要的命中数、`[Libraries]` 的每个非空槽位都是你要检索的库。

| 样品 | `-Profile` | `nistms.ini` 关键项 |
|---|---|---|
| GC-EI / 标称质量 EI | `ei` | `Mode=1`、`Type=1` |
| LC-MS/MS / 高分辨 MS/MS | `msms` | `Mode=2`、`Type=6` |

> **档位与样品类型不符时，每一张谱都会返回“无命中”，包括标准参考谱，且没有任何报错。**
> 这是本插件最容易踩的坑，`nist_check` 的第一要务就是拦住它。`profile="auto"` 则按数据里的
> 电离方式与 MS 级别自动选，选不出来时明确拒绝（见“自动选档位”）。

### 4. 在 dsh profile 里配置 NIST 档位

插件自带的 bundle 只放与机器无关的默认值；每台机器不同的路径写在 dsh profile 的
`cordis.patch.yml` 里（`prepare-runtime.ps1` 会把这一段打印出来）：

```yaml
- id: nist
  config:
    graceMs: 5000
    requestTimeoutMs: 900000
    searchTimeoutS: 300
    pythonPath: <本仓库目录>/.venv/Scripts/python.exe
    defaultProfile: ei-mainlib
    profiles:
      ei-mainlib:
        spectrumType: ei
        libraryFamily: mainlib
        programPath: <运行副本目录-ei>/nistms.exe
        workDir: <运行副本目录-ei>
        libraryDirs:
          - <NIST 程序目录>/mainlib
        topN: 10
      msms-hr:
        spectrumType: msms
        libraryFamily: hr
        programPath: <运行副本目录-msms>/nistms.exe
        workDir: <运行副本目录-msms>
        libraryDirs:
          - <NIST 程序目录>/hr_msms_nist.001
        topN: 10
```

YAML 里写路径建议用正斜杠（`C:/NIST/mainlib`）或给含 `#`、空格的路径加单引号。
**patch 会整块替换该行的 `config`，所以要用的键必须全部写出来。**

| 键 | 必需 | 说明 |
|---|---|---|
| `profiles` | 是* | 档位名 → 档位设置。名字会进报告的 `profile.ProfileName`；`auto` 是保留名，不能用作档位名 |
| `defaultProfile` | 否 | 调用方不指定时用哪个档位。只有一个档位时可省略；多个档位时**必须**给（或能让 `spectrumType` 唯一匹配） |
| 档位的 `spectrumType` | 是 | `ei` 或 `msms`。同一个谱型**允许**多个档位（例如 `msms-hr` 与 `msms-lr`） |
| 档位的 `libraryFamily` | 否 | `mainlib` / `hr` / `lr` / `apci`，供 `profile="auto"` 精确匹配。EI 缺省按 `mainlib`；Tandem 缺省时 auto 只能在该谱型**唯一**时使用并记警告 |
| 档位的 `programPath` | 是 | **运行副本**里的 `nistms.exe`。指向 `nistms$.exe` 会被直接拒绝：它是负责单实例转交的启动器，自动化实现在 `nistms.exe` 里 |
| 档位的 `workDir` | 是 | 运行副本目录；**必须**与 `programPath` 所在目录相同（见下） |
| 档位的 `libraryDirs` | 是 | 要核对的库目录（本插件只读它们），每个应含 `LIBSIGN.MSD`。建议只写该档位检索的那个库 |
| 档位的 `iniPath` | 否 | 副本自己的 `nistms.ini`；默认 `<workDir>/nistms.ini`。**必须是这个文件**——同目录里的 `settings_EI.INI` 之类不算（见下） |
| 档位的 `topN` | 否 | 该档位报告显示多少条命中，默认取全局 `topN` |
| `pythonPath` | 否 | 装了 `pymzML` 的解释器；默认用本仓库下的 `.venv`。**显式给出且路径不存在时装配期直接报错** |
| `searchTimeoutS` | 否 | 等完成信号的时限，默认 300 秒 |
| `graceMs` / `requestTimeoutMs` | 否 | 进程树终止宽限（默认 5000 ms）与单次 worker 请求上限（默认 900000 ms）。后者**不覆盖检索本身的等待**——等完成信号发生在插件的 Node 层，由 `searchTimeoutS` 限定 |
| `outputDir` | 否 | 固定产物目录（**本插件的产物根**）；默认写调用会话工作区的 `output/dsh-nist` |
| `winIniPath` | 否 | `nist_check` 读它取 `WorkDir32`，作为一条**上下文**信息；默认取 `%windir%\WIN.INI`。插件只读这个文件、从不修改，也**不**按它定位文件 |
| `autoTuneIni` | 否 | 仅声明意图，**未实现**：插件永不修改 NIST 配置 |

\* 旧的**单档位扁平写法**（顶层 `programPath` / `workDir` / `libraryDirs` / `spectrumType`）仍然可用：
装配时会被当作“一个以谱型命名的档位”（EI 的 `libraryFamily` 记为 `mainlib`），不需要立刻迁移。
但 `profiles` 与顶层的 `programPath`/`workDir`/`iniPath`/`libraryDirs` **不能同时出现**——两份路径
会让“当前跑的是哪个副本”变得无法判定，装配期直接拒绝。

配置在**装配时**校验：`programPath` 不存在或指向 `nistms$.exe`、`workDir` 与 `programPath` 不同目录、
`iniPath` 不是 `<workDir>/nistms.ini`、两个档位共用同一个 `workDir`、`libraryDirs` 为空、
`spectrumType` 取值非法、`defaultProfile` 不存在、`profiles` 与顶层路径混用、档位名重复或用了 `auto`、
`pythonPath` 显式给出却不存在，都会**当场报错**，而不是等到第一次调用才失败。

**下面三处必须是"自动化真正用的那个"，否则装配期就拒绝加载，预检里也会报 FAIL：**

- **`workDir` 必须与 `programPath` 所在目录相同。** 自动化从**程序目录**里读定位文件 `AUTOIMP.MSD`，
  进程也以 `workDir` 为工作目录启动。指向别处 = 定位文件写进没人读的目录 → 检索徒劳等满
  `searchTimeoutS` 再报超时；指向**真实安装目录**还会往里写文件，违反"不污染安装"。
  > 这**不是** NIST 手册里 `WorkDir32` 指的那个目录，别按手册设。
- **`iniPath` 必须是 `<workDir>/nistms.ini` 这个文件。** 自动化只打开它。运行副本里同时还有 NIST
  自己的 `settings_EI.INI` / `settings_MSMS.INI` / `settings_PEP.INI`，把 `iniPath` 指向其中任何一份，
  预检就会用那份文件的档位回一句"runtime profile is EI"，而检索实际跑在另一个档位上——结果是每一张谱
  都"无命中"且不报错。装配期会拒绝，预检会点名"你校验的是 X、而自动化读的是 Y"。
- **一个档位一份副本。** 副本自己的 `nistms.ini` 才是"档位"，所以两个档位共用同一个 `workDir`
  只会让其中一个的 `libraryFamily` 变成空话；装配期按 `workDir` 查重并拒绝。

## 使用

```
nist_check   profile=ei-mainlib

nist_search  source=C:/data/sample.mzML   retentionTimeMin=15.9459  profile=ei-mainlib  minRelativePercent=1.0
nist_search  source=C:/data/sample.mzML   retentionTimeMin=15.9459  profile=auto  dryRun=true
nist_search  source=C:/data/sample.mzML   retentionTimeMin=0.5048   profile=auto  readMsLevel=2
nist_search  source=C:/out/run.mzML       retentionTimeMin=12.34    spectrumType=msms  readMsLevel=2

nist_hits    resultPath=C:/out/dsh-nist/logs/r20260101-120000-000-01.SRCRESLT.txt
```

`nist_search` 的主要参数：

| 参数 | 说明 |
|---|---|
| `source` | mzML，或 `mz,intensity` 两列的峰表 CSV。按**文件内容**识别格式，不看扩展名。**请写绝对路径**：传相对路径不会报错，而是按 worker 的工作目录去找，找不到时的错误里也不说它找过哪里 |
| `profile` | 配置里的档位名，或 `auto`。**`auto` 按数据自动选**，选不出来时抛出证据与建议，不回落（见下） |
| `spectrumType` | `ei` 或 `msms`，是“该谱型唯一档位”的简写；同谱型有多个档位时会被 `PROFILE_AMBIGUOUS` 拒绝，要求用 `profile=`。不能与 `profile="auto"` 同时给 |
| `dryRun` | `true` 时只做选谱、选档、预检，**不启动 NIST**；返回推断、档位、检查项与查询路径。用于先看 `auto` 会选什么 |
| `allowSparse` | 只提交 **1–4 个峰**的谱时用。1 峰等于没有碎片谱形（MRM/SRM 与 SIM 就是这样：每张扫描只有一个产物离子），2–4 峰低于匹配因子能用的信息量，两种都以 `SPECTRUM_TOO_SPARSE` 拒绝；传 `true` 才提交，并在 warnings 里点名"是因为你放行才提交的" |
| `retentionTimeMin` | 保留时间（分钟）；mzML 必需，峰表 CSV 忽略 |
| `mode` | `nearest`（默认，最近一张谱）、`apex`（窗口内最强的一张）、`window`（窗口内所有谱合并）；峰表 CSV 只支持 `nearest`。**窗口跨越多个 MS 级数时会被拒绝**（见下） |
| `windowMin` | `apex` / `window` 的窗口半宽，默认 0.05 分钟 |
| `readMsLevel` | 限定 MS 级数，如 2 表示只找 MS2 谱。`msms` 检索**必须**落到 MS2 及以上：选中的若是 MS1 谱，会以 `MS_LEVEL_NOT_MS2` 拒绝而不是提交 |
| `precursorMz` | MS/MS 的母离子 m/z；覆盖文件里读到的值 |
| `mzMin` / `mzMax` / `minIntensity` / `minRelativePercent` | 提交前的峰过滤；`minRelativePercent` 按基峰百分比裁掉弱峰（默认 0 = 不裁） |
| `mergeTolerance` | `window` 合并时视为同一峰的 m/z 跨度，默认 0.01 Da |
| `peakBudgetBytes` | 提交谱**峰表块**的字节预算，默认 `140000`（NIST 声明的谱图上限），最小 1000。超预算时按强度从最弱开始裁，报告写明裁了多少。调大不会突破 NIST 自己的限制（它仍会裁，而且那一刀不会被报告） |
| `topN` | 报告显示多少条命中（至少 1）；默认取该档位的 `topN` |
| `name` | 写进 MSP 与报告的查询名；省略时按“文件名 + RT + 级数”生成，这份自动名正是把一次检索追回到那张扫描的依据 |
| `methodJson` | 可选：上游转换器写在 mzML 旁边的 `<stem>.method.json`（`dsh-ms` 会写）。传了就会读它、记下**它自己的 sha256**，并把路径/状态/方法名/方法文件哈希印进报告第 1 节——mzML 不携带 LC 方法，没有它，报告答不出“这条谱来自哪个梯度/柱温”。文件缺失或读不出会以 `METHOD_SNAPSHOT_MISSING` / `METHOD_SNAPSHOT_UNREADABLE` 拒绝，**不会**挂一个空块 |
| `outputDir` | 产物目录（**本插件的产物根**）；默认是调用会话工作区的 `output/dsh-nist` |

`topN` / `peakBudgetBytes` 的下限在调用层校验（参数 schema 只有类型与枚举，表达不了数值边界）：
`topN=0` 会以 `BAD_ARG` 拒绝，而不是生成一份“有命中但没有标题”的报告。

### 采集元数据（`acquisition`）

**每一次检索都会读 mzML 头**，不只是 `auto`：机型、电离方式、分析器、以及文件列出的**全部**
源文件（`sourceFiles`）与 `<run>` 真正指向的那一个（`defaultSourceFile`）。这些事实进三处——
返回值的 `query.acquisition`、报告的「提交的查询谱」表、以及快照的 `snapshot.acquisition`。
报告里源文件写成「N 个：前三个…」，因为一份安捷伦 `.d` 转出来的 mzML 会把 `AcqData/` 下每个
文件都列成源文件，把第一个当"源文件"会说成 `Contents.xml`。

- **机型按 PSI-MS 本体归属识别**（Thermo 把机型写成 `cvParam name="Test Orbitrap"`），
  也认字面名 `instrument model`（安捷伦/QTOF）。本体用本机 pymzML 的 obo 缓存，**不联网**；
  缓存里没有可用版本时只按名称匹配，并在 `modelNote` 里说明，不会猜一个机型。
- 峰表 CSV 的 `acquisition` 是 `notApplicable: true` 加原因：这种输入本身不携带采集元数据。
- `dryRun=true` 也会返回 `query`，所以「它从文件里读到了什么」在真正检索之前就能看到。

### 方法快照（`methodJson`）

mzML 的**文件头不携带 LC 方法**（梯度、柱温、进样参数只在厂商 `.d` 里）。所以一次检索如果只
归档 mzML，报告答不出"这条谱来自哪个方法"。把上游写的 `<stem>.method.json` 传进来即可：

```text
nist_search  source=C:/out/run.mzML  retentionTimeMin=15.54  readMsLevel=2  profile=auto \
             methodJson=C:/out/run.method.json
```

- 读的是**那份文件**：记它自己的 `sha256`，并取出方法块的状态（`method.status` / `msStatus` /
  `gcStatus`）、方法名、以及每个方法文件的哈希（数量有上限，完整列表在 `methodSnapshot.files`）。
- 三处可见：返回值的 `query.methodSnapshot`、报告的「提交的查询谱」表（`method.json` /
  `method.json sha256` / `method.status` / `method.identity.name` / `method.files`）、
  快照的 `snapshot.methodSnapshot`。
- **缺失或读不出会被拒绝**（`METHOD_SNAPSHOT_MISSING` / `METHOD_SNAPSHOT_UNREADABLE`），
  不挂空块——空块会被读成"方法为空"。不传就整块不出现。

### 自动选档位（`profile="auto"`）

`auto` 只读 mzML 头里的 `instrumentConfiguration`（**电离方式**与**分析器**），加上选中扫描的
MS 级别与母离子、以及文件里 MS1/MS2 的条数，按固定规则判定：

| 数据 | 判定 |
|---|---|
| `electron ionization` + 选中 MS1 | `ei` / `mainlib` |
| `electrospray` / `microelectrospray` / `APCI` + 选中 MS2 + 母离子 | `msms`；分析器含 TOF/Orbitrap/FT-ICR 选 `hr`，只有四极/离子阱选 `lr`，APCI 选 `apci` |
| 同上但选中 MS1 且文件里有 MS2 | `INFERENCE_WRONG_LEVEL`，提示 `readMsLevel=2` 并确认母离子 |
| 同上但只有 MS1 | `INFERENCE_UNSUPPORTED`（LC-MS1 没有本插件支持的检索类型） |
| `electron ionization` + 选中 MS2 | `INFERENCE_UNSUPPORTED`（EI-MS/MS） |
| 没写电离方式 + MS2 + 母离子 | `msms`（`supported`，并声明 EI-MS/MS 不能排除） |
| 没写电离方式 + MS1、峰表 CSV、头读不出 | 拒绝，要求显式 `profile=` |

- 判定结果是**离散的** `verdict` / `confidence`（`decisive` / `supported`），没有“0.87 像 EI”这种数字；
  证据（电离、分析器、选中扫描、MS1/MS2 计数）写进快照的 `inference`，同一份数据重跑得到同一判定。
- **不回落**：判定需要 `msms` 而本机没有 Tandem 档位时，报 `PROFILE_NOT_DEPLOYED`，列出已部署档位
  与构建命令；不会拿 EI 档位硬查。
- 单库安装也能用：一个档位合法；`nist_check` 会说明“auto 只能选它”。数据不匹配时仍然报错，
  要强制使用只能显式 `profile=<名字>`。
- **判定没给出库族时（`libraryFamily: null`，例如 ESI-MS2 但文件没写分析器）**：若该谱型只有一个
  档位，就用它，并把"选它是因为它是唯一的、不是因为证据指向它"写进这次检索的 warnings；有多个档位
  则报 `PROFILE_AMBIGUOUS`。
- 峰表 CSV 没有元数据；`auto` 一律拒绝，显式 `profile=` 仍可查。

几点行为约定：

- **MS/MS 必须有母离子**：优先从 mzML 的 precursor 列表读；读不到就**不猜**，直接报错要求显式传
  `precursorMz`。EI 谱不接受母离子，传了会被省略并给出一条警告。
- **MS/MS 必须落在 MS2 及以上**：`msms` 检索若选中一张 MS1 谱，会以 `MS_LEVEL_NOT_MS2` 拒绝，并告诉你
  传 `readMsLevel=2`。MS1 谱没有碎片，拿去查 Tandem 库会稳稳地返回到似是而非的命中，所以这里不"自动挑一张
  MS2"也不提交——由你决定要看哪个级数。峰表 CSV 不含级数信息，这种情况下只给警告（**无法验证 ≠ 通过**）。
- **峰数太少的谱不送去查库**：判据是**最终提交的那张峰表**的峰数（`minRelativePercent` 与
  `peakBudgetBytes` 都裁完之后），不是文件里原始的峰数——否则会拿 NIST 根本看不到的峰来下结论。
  1 个峰以 `SPECTRUM_TOO_SPARSE` 拒绝（等于没有碎片谱形：MRM/SRM 与 SIM 的每张扫描只有一个产物离子，
  该用 transition 定量，而不是查库）；2–4 个峰同样拒绝（低于匹配因子能用的信息量），但允许用
  `allowSparse=true` 显式放行——合法的稀疏 EI 谱存在，所以这里不用一个拍脑袋的"<5 一律拒绝"。
  拒绝发生在**写查询之前**：被拒的一次不会留下 MSP 或快照，也不会有 NIST 实例被启动。
  `dryRun=true` 时改成警告（"真检索会被拒"），否则预览就看不到 `auto` 的判定了。预览**不启动 NIST**、
  不产生命中表与报告，但会写下那份查询 MSP（与真检索相同）；快照由检索收尾时写，所以磁盘上不会留下快照。
- **`window` 不跨 MS 级数**：窗口里同时含 MS1 与 MS2 时以 `MIXED_MS_LEVEL_WINDOW` 拒绝，错误里点名实际
  出现过的级数。把前体离子谱和产物离子谱相加会造出一张**从未被采集过**的谱。
- 报告第 1 节同时给出 `readMsLevel`（选中的级数）与 `msLevels`（参与合并的全部级数）；峰表 CSV 两者都显示 `—`。
- **`requestedRetentionTimeMin` 与 `retentionTimeMin` 都会记录**：前者是你请求的时刻，后者是**实际使用**的那张
  扫描（`apex`/`window` 模式下通常是 apex 扫描的时间，与请求值不同）。只记一个的报告无法被复现。
- **"无法理解的命中行"与"没有命中"是两件不同的事**：结果文件里有本工具不认识的命中行时，工具标题与报告都会
  明说"有 N 行未被理解、命中可能丢失"，**不会**说成"库中没有该化合物"，并指向归档的原始结果供人工核对。
- 想要的保留时间离最近一张谱超过 1 分钟时，会给出警告（通常意味着选错了 run 或时间点）。
- 单张谱超过 `peakBudgetBytes`（默认 140000 字节）时，插件会按强度裁掉最弱的峰，并在报告里写明裁了多少。
  裁剪在**一次遍历**内决定，不随峰数反复重渲染，所以一张几十万峰的谱也不会跑满 worker 的请求上限。
- **检索结束后进程一定被停止，且会等到退出被观测到**：超时、没有结果文件、成功三条出口都走同一个
  终止路径。残留一个 `nistms.exe` 会让后续每一次检索都被预检的并发检查拒绝。
- **取消调用会真的停掉检索**：取消后**一个轮询周期（400 ms）内**抛 `ABORTED`，停掉本次启动的 NIST 实例，
  并释放检索锁，而不是一直等到 `searchTimeoutS`。若取消发生在进程启动**之前**，错误会说"没有启动任何
  实例"——不会让你去找一个根本不存在的进程。取消与超时一样会把运行副本的定位文件留在原地供查看；
  下一次检索会覆盖它。
- 选谱结果、过滤参数、NIST 档位等都会写进报告的**参数快照** —— 没有它，同一个结果无法解释也无法复现。
  快照记的是**实际生效的值**（不只是显式传的那些）：`mode` / `windowMin` / `merge` / `mergeTolerance` /
  `mzMin` / `mzMax` / `minIntensity` / `minRelativePercent` / `peakBudgetBytes` / `name` 全部落在第 3 节，
  未给的记其默认值、未设上限的记 `null`。两个只差一个参数的检索，**快照必然不同**。
  其中 `merge` **当前没有对外开关**，快照里恒为默认值 `sum`（`window` 只按强度**相加**合并）；
  `name` 有参数（见上），省略时记的是按"文件名 + RT + 级数"生成的那个（级数无法确定时写 `MS?`）。
- 档位里的事实都记在第 3 节的 `profile.` 行里，**含义各不相同**：
  - `profile.ProfileName` / `profile.RuntimeDir`：这次跑的是哪个档位、哪个运行副本；
  - `profile.Mode` / `Type` / `Automatic` / `Hits to Print` / `IniPath`：该副本 INI 的档位事实；
  - `profile.LibraryFamily`：这次生效的库族声明（EI 缺省记 `mainlib`；Tandem 未声明时不出现）。
    它是 `auto` 选档位的依据，预检会拿它与 `[Libraries]` 列出的库名交叉核对；
  - `profile.LibrariesListedInProfile`：`IniPath` 的 `[Libraries]` 里 `Library_n` **列出**的库名（数组，
    按 `n` 升序）。它不证明这些库存在或可用；
  - `profile.LibraryDirsVerifiedByPreflight`：预检**确认存在 `LIBSIGN.MSD`** 的目录（数组，按配置顺序）。
    核对失败的目录**不写入**（它出现在预检的 `fail` 项里）。它**不代表检索范围**；
  - `profile.LibraryRoot`：INI 的 `[MAIN] Library Directory`，库名落到的那个根目录；
  - `profile.InstalledLibraryDirs`：该根目录下带 `LIBSIGN.MSD` 的子目录（只读扫描，不代表检索范围）。

  前四个库事实**不必彼此相同**：核对哪几个目录由 `libraryDirs` 决定，档位列出哪些库由 `nistms.ini`
  决定，实际检索只落在其中一个槽位。它们记成**数组**而不是拼成一个字符串，所以不存在“分隔符与值
  混淆”；`[]` 表示“档位里一个库都没列”，**键不出现**表示“这份 INI 里读不到库清单”——两种状态刻意区分。
- 用 `profile="auto"` 时，快照还会多一个顶层 `inference`：判定（`verdict`/`confidence`/`spectrumType`/
  `libraryFamily`）、理由、证据数组与建议。判定是代码规则，不是模型判断；没有 `inference` 的旧快照照常渲染。
- **上一轮的残留标记不会被"尽力删除"糊过去**：每次检索前必须先清掉 `SRCREADY.TXT` 与 `SRCRESLT.TXT`。
  清不掉（别的进程占着、权限不足、路径不是预期的文件）就以 `STALE_MARKER` **拒绝开跑**，并告诉你清哪个
  文件——否则上一轮的命中会被当成这一轮的。清理只在**开跑之前**是硬条件；跑完之后的清理是尽力而为。
- **并发探测"答不出来"报 WARN，不报 OK**：`nist_check` 用 `tasklist` 确认没有别的 NIST 实例在跑；探测本身
  失败（被策略拦、超时）时给 `warn` 并写明底层错误，不会谎称"没有实例在运行"。WARN 不会拦住检索。

### 产物

默认落在调用会话工作区的 `output/dsh-nist/` 下，按 run 编号命名。检索运行的编号形如
`r20260101-120000-000-01`（秒 + 毫秒 + 进程内序号），`nist_hits` 的形如
`parse-<毫秒 base36>-<序号>`；两者都带进程内序号，同一毫秒内的两次调用也各得一份产物。
产物**独占创建**：同名文件已存在时**拒绝写**并报 `RUN_ID_CONFLICT`，而不是覆盖——那个名字是错误
文案与报告引用的证据名，覆盖它等于把被引用的东西换掉。

传进来的 `outputDir` **就是下面这张表的根**，插件不会再往下加一层自己的名字。所以要在 profile 里固定它
时，**写到插件这一层**（`<某个目录>/output/dsh-nist`）；只写到 `output/` 会让产物落在一个没有插件名的
目录里，与工作区里别的东西混在一起。

| 产物 | 路径（相对 `output/dsh-nist/`） |
|---|---|
| MSP 查询谱 | `queries/<run>.msp` |
| 完整命中表 | `hits/<run>.hits.csv` |
| 报告 | `reports/<run>.report.md` |
| 参数快照 | `logs/<run>.snapshot.json` |
| NIST 原始结果（归档） | `logs/<run>.SRCRESLT.txt` |

`nist_hits` 只写其中两样：命中表与报告。它**不写快照文件**（那份快照只出现在报告的参数快照一节里），
也没有原始结果归档——它读的就是你交给它的那份结果文件。它的报告里**不会出现 `profile`**：
这一路径没有检索，也就没有"当时的档位与库"可记，写今天的配置等于伪造。要看原检索的档位与库，
读那次 run 的报告或 `logs/<run>.snapshot.json`。

每次检索结束后，运行副本里的瞬态文件（定位文件、完成信号、结果文件）会被清掉；NIST 自己的状态文件
（`.HLM`、`.WRN`、数据库表）保持不动，原始结果在清理前已归档到上面最后一行的位置。

**写入顺序是有意的**：NIST 原始结果的归档**最先**写，然后是命中表、报告、快照。任何一步失败都至少留下
原始输出；而且 `finalize` 失败时**不会删除运行副本里的结果文件**（没有归档时那是唯一的一份），失败的
错误里会带上 `queryPath` / `resultPath` / `runId`，事后可用 `nist_hits` 补解析。

## 已知限制

- **一次只跑一个检索**：NIST 的工作目录是单例、文件名固定，所以插件把整条"准备 → 检索 → 收尾"序列
  串行化，第二个检索会排队等待而不是互相覆盖。但这个锁**只在同一个插件进程内有效**：两个 `dsh` 进程
  （例如 `dsh web` 与一次 CLI 运行）各有各的队列，它们之间唯一的保护是检索前用 `tasklist` 做的一次探测
  ——那是一次"先看后做"，两边都可能先看到"没有实例在跑"。**同一个运行副本不要同时交给两个进程用。**
- **只在 Windows 的桌面会话里可用**：`nistms.exe` 是 GUI 程序，没有桌面上下文时导入与检索会失败；
  并发探测用 `tasklist`，副本的工作目录上下文读 `WIN.INI`。
- **只支持 `ei` 与 `msms` 两种档位**，且每次调用只针对一个档位。Peptide 档位（NIST 的
  `settings_PEP.INI`）与 Tandem 的 HiRes/NoPrecursor 检索**尚未支持**。
- **一个档位一份运行副本**：副本是程序目录顶层文件的完整拷贝（库文件不复制），所以每多一个档位
  就多一份程序文件占用。D-1 选择的是“整副本”，没有做硬链接/瘦副本。
- **`auto` 只做有证据的选择**：LC-MS1（只有 MS1 的 ESI/APCI）、EI-MS/MS、没写电离方式的 MS1、
  峰表 CSV 都会被拒绝并给出理由；要强行检索只能显式 `profile=<名字>`。判定依赖 mzML 头里的
  `instrumentConfiguration`，不写电离方式的文件会落到“证据不足”。
- **机型的识别依赖本机 pymzML 的 obo 缓存**（判断 accession 是否属于机型子树）。缓存里没有可用
  版本时不会联网下载，只按字面名 `instrument model` 匹配，结果里以 `modelNote` 说明——此时一个
  用 cvParam 写机型的文件（Thermo）会读不到机型，但不影响判定。
- **`libraryFamily` 是配置里的声明，不是从库文件读出来的**：预检只能按库目录名核对（`hr_msms*` /
  `lr_msms*` / `apci_msms*` / `mainlib` / `replib` / `nist_ri`）。用户自己的库名无法归类，此时只给
  一条“无法核对”的警告，不会替你猜一个族——`auto` 仍按配置里的声明选，所以那个声明要你自己保证。
- **一次检索只落在档位清单里的一个库上**（NIST MS Search 3.0 实测）：检索目标是 `nistms.ini` 的
  `[Libraries]` 里**第 3 个 `Library_n`** 指向的那个库；其余槽位填什么都不影响这次检索，该槽位为空时
  NIST 会完成导入却不写结果文件（插件报 `NO_RESULT_FILE`）。`prepare-runtime.ps1` 的 `-Library`
  因此是单数：它把**所有**非空槽位填成同一个库，让“有效槽位是第几个”不影响结果；
  **“这次到底搜了哪个库”以命中表的 `library` 列与报告里的库信息为准**，不是清单的长度。
- **只做谱图检索**：按名称 / 分子式 / CAS 检索库属于 NIST GUI 的强项，本插件不做。
- **检索期间机器上不能有另一个 NIST 实例**：运行中的实例会吞掉新的启动参数并让新进程立刻退出，
  预检会检测并拒绝。例外只有一种：`nist_check` 不取检索锁，所以它可能在**本插件自己**的检索进行中
  被调用；此时那条检查降为警告并说明"看到的实例多半是本插件自己的"，避免让人去关一个正在干活的进程。
- **`nistms$.exe` 不作为入口**：它的职责是把调用转交给已在运行的实例（单实例转交），而本插件自己铺设定位文件、自行串行化检索，因此直接使用 `nistms.exe`——自动化实现就在它里面。
- **报告正文是中文，Python 侧产生的警告条目是英文**：中文报告里会混有英文警告。它们不参与任何判据，
  只影响阅读。

## 参与开发


## 许可与合规

本仓库的代码以 MIT 许可发布（见 [`LICENSE`](LICENSE)）。**该许可只覆盖本仓库的源代码**，不覆盖
**NIST/EPA/NIH Mass Spectral Library**、**NIST MS Search 程序**，也不覆盖由它们派生的任何数据。
