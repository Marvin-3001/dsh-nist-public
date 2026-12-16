# dsh-nist

`dsh-nist` 为 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 提供 NIST
质谱库检索工具。输入为 mzML 或两列（`mz,intensity`）峰表 CSV；插件生成 NIST MSP 查询谱，
调用本机安装的 NIST MS Search 执行自动化检索，输出完整命中表 CSV 与 Markdown 报告。

检索由 NIST 自带的 `nistms.exe` 执行，不解析库文件；操作在程序目录的运行副本中完成，不修改
安装目录或库目录；环境不满足要求时仅报告，不修改 NIST 配置。

## 环境要求

- **Windows 与桌面交互会话**：`nistms.exe` 是 GUI 程序，并发检测使用 `tasklist`。
- **DeepSeek Harness**：DSH 0.2.0-rc.2 及以上。
- **Python 3.11+**：仅读取峰表 CSV 时不需要第三方 Python 包；读取 mzML 时需要安装
  `requirements.txt` 中的依赖。
- **NIST MS Search 与已授权库**：需自行准备，本插件不下载或分发 NIST 程序与库数据。

## 安装

下载或克隆本仓库，并在 DSH 插件面板中将仓库目录添加为本地插件。

读取 mzML 时，在仓库根目录创建 `.venv` 并安装 Python 依赖：

```powershell
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 准备运行副本

NIST 自动化会向程序目录写入定位文件与结果文件，因此运行副本不能指向安装目录。每个档位
需要使用独立的运行副本。仓库脚本会复制程序目录的顶层文件，按 NIST 模板生成副本的
`nistms.ini`，并写入自动化设置：

```powershell
.\tools\prepare-runtime.ps1 -Source <NIST 程序目录> -Profile ei -Library mainlib `
    -Name ei-mainlib -Dest <运行副本目录-ei> -Hits 10
```

## 工具

| 工具 | 功能 |
|---|---|
| `nist_check` | 仅执行环境预检，不执行检索 |
| `nist_search` | 执行完整流程：选择谱图、生成 MSP、调用 NIST 检索并输出命中表与报告 |
| `nist_hits` | 重新解析已有的 NIST 结果文件 |

## 配置

配置定义在包内的 `cordis.patch.yml` 中。在 profile 的 `cordis.patch.yml` 中使用
`- id: nist` 覆盖时，**会整体替换该条目的 `config`**，因此仍需使用的键必须全部写出。
EI 档位的最小配置如下：

```yaml
- id: nist
  config:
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
```

`workDir` 必须与 `programPath` 位于同一目录；`iniPath` 默认为 `<workDir>/nistms.ini`；
每个档位必须使用独立的运行副本。其余配置项见 `cordis.patch.yml` 中的注释。

> [!WARNING]
> NIST 库需自行购买并取得授权，本插件不分发任何 NIST 内容。档位与样品类型不匹配时，
> 每张谱均会返回“无命中”且不报错，使用前请先运行 `nist_check`。

## 许可

本仓库代码采用 MIT 许可证（见 [LICENSE](LICENSE)），该许可不适用于 NIST/EPA/NIH Mass
Spectral Library、NIST MS Search 程序及其衍生数据。
