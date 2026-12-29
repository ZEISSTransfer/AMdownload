<div align="center">

# AMdownload

**轻量化、可快速部署的 Windows Apple Music 真 ALAC 无损下载工具，每首歌入库前经 FFmpeg 全曲验真。**

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%20x64-0078D6.svg)](#环境要求)
[![Audio](https://img.shields.io/badge/Audio-ALAC%20up%20to%2024--bit%2F192kHz-FA243C.svg)](#核心特性)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-9.0.2%20Baseline-007808.svg)](#环境要求)

[English](README.md) | **简体中文**

[快速开始](#快速开始) · [首个任务](#first-task) · [遇到问题时](#遇到问题时)

</div>

---

## 项目简介

**AMdownload** 将 Apple Music 下载引擎（[AppleMusicDecrypt](https://github.com/WorldObservationLog/AppleMusicDecrypt/tree/e1fc954b1dcbe300e2f731e8dc42899d050f22e2)）、本地 QEMU 账号后端（[wrapper-lite](https://github.com/SyngUp/wrapper/tree/e51e370a6b0660ed9d722fff1add079098aeb935)）以及基于 **FFmpeg** 的全曲验收流程整合为一套可复现的 Windows 本地工作流，专注**真 ALAC 无损音频（最高 24-bit / 192 kHz）的获取与归档**。

项目聚焦解决 Windows 下收藏 Apple Music 无损曲库时的两段核心痛点：
1. **降低 Windows x64 下部署 ALAC 环境的门槛**：无需安装 Docker Desktop 或配置 WSL2，一条引导脚本即可基于已校验的上游压缩包准备本地 QEMU 后端与隔离 Python 环境。[当前安装条件](#3-初始化运行环境)
2. **先验真、后入库的透明归档**：所有下载文件先落入 `staging/`，核对目录元数据与最高可用 ALAC 源规格（绝不静默降级为有损格式），经 FFmpeg 整首无错误解码校验通过后才移入 `library/` 并写入曲库索引，确保入库成品完整、规格真实且脱离账号后端仍可独立播放。

---

## 适用人群与工具选型说明

**以下场景适合使用 AMdownload：**
- 你在 **Windows（x64）** 上希望获取 **Apple Music 原生 ALAC 无损**，但不想为了下歌去折腾 WSL2、Docker Desktop 或手动寻找 APK 构建 `wrapper` 容器。
- 你在意**实际规格、全曲验收与正式库安全**：希望核对实测 ALAC 规格、杜绝静默降级、完成全曲解码验收，且不覆盖正式曲库中的已有文件。每条逐曲回执都会清楚交代实测 ALAC 规格、发行版本、目录/账号地区来源，以及去重或专辑部分完成状态。

**以下场景更建议直接使用其他成熟开源项目：**
- 如果你主要需求是下载 **AAC、杜比全景声（Dolby Atmos）或 MV**，或者需要 **macOS / Linux / Docker** 跨平台支持以及现成的全功能图形化桌面端，推荐直接选用 [gamdl](https://github.com/glomatico/gamdl)、[wenfeng110402/AppleMusic-Downloader](https://github.com/wenfeng110402/AppleMusic-Downloader) 或 [Casper-Feehily/AppleMusic-Downloader-enhanced](https://github.com/Casper-Feehily/AppleMusic-Downloader-enhanced)（该增强版支持通过自建 `wrapper-v2` Docker 容器下载 ALAC）。

---

## 核心特性

- **版本锁定与免 Docker 一键初始化**：通过 PowerShell 引导脚本获取并校验固定版本的上游构建（SHA-256 完整性校验、防路径穿越安全解压、项目内隔离缓存），无需安装 Docker Desktop、WSL2 或手工配置 Python 环境。
- **隐私优先的本地账号后端**：在本地 QEMU 虚拟机中托管 `wrapper-lite`，自动修补 initramfs 使账号凭据与 2FA 验证码仅留存来宾内存（RAM），不写入宿主日志或命令行参数；支持 WHPX 硬件加速并自动回退 TCG，退出时优雅同步并卸载数据盘。
- **暂存 → 全曲验收 → 入库流水线**：
  - 下载结果先落入 `staging/`，避免半成品或损坏文件污染正式曲库。
  - 入库前自动比对源曲目元数据与最高可用 ALAC 规格，通过 `ffprobe` 校验编码、采样率、有效位深、声道数与时长，并使用 `ffmpeg -xerror -err_detect explode` 完整解码整首至末尾，绝不静默降级为有损格式。
  - 校验通过且确认移动前后 SHA-256 一致后，连同歌词（`.lrc`）与专辑封面一并归档至 `library/` 并写入 `reports/library-index.json`；异常文件自动移入 `quarantine/` 隔离，绝不静默覆盖曲库已有文件。
- **下载归档与播放解耦**：AMdownload 专注做好可靠归档，不重造全功能播放器。已入库曲目脱离账号后端即可直接用 foobar2000、MusicBee 等你偏好的本地无损播放器打开，或通过当前临时保留的 `Play-Library.cmd` 试听验证。

---

## 工作流程

```mermaid
flowchart LR
    A[Setup-AMdownload.ps1<br/>拉取并校验固定依赖] --> B[Login-AMdownload.cmd<br/>本地 QEMU 登录与 2FA]
    B --> C[Start-AMdownload.cmd<br/>单入口主链路]
    C --> Q[源规格核对 + 曲库查询]
    Q -->|曲目 ID 和实测 ALAC 档位核验通过| I
    Q -->|严格 ALAC 至任务专属暂存| D[ffprobe + 全曲解码]
    D -->|同档副本 PCM 核验一致| I
    D -->|全部校验通过| E[(library/ + library-index.json<br/>+ reports/tasks/&lt;task_id&gt;.json)]
    D -->|缺工具 / 源查询 / 写索引失败| F[(保留文件等待续验<br/>--retry &lt;task_id&gt;)]
    D -->|音频本身不合格| G[(quarantine/ 隔离区)]
    D -->|路径、PCM 或索引冲突| H[needs_review 待复核<br/>不覆盖正式库]
    E --> I[打开目标文件夹<br/>或 Play-Library.cmd]
```

---

## 当前支持范围与已知限制

- **支持系统**：Windows 10 / 11（x64）。
- **订阅与地区**：运行时按登录账号实际地区处理并支持跨区分享链接；当前主要基于 **Apple Music 中国大陆区（`cn`）** 账号完成单曲与跨区链路验证，整张专辑批量实机场景与非国区账号尚未充分验证。
- **音频规格**：当前默认采用严格 **ALAC** 策略（最高 24-bit / 192 kHz，关闭有损自动降级与自动修复），同时保存内嵌完整元数据、`.lrc` 歌词（含翻译与音译）及高分辨率 JPG 专辑封面。
- **交互形态**：现已提供单入口命令行与交互主入口（`Start-AMdownload.cmd`），一次贴链接即串联源规格核对、严格 ALAC 下载、全曲解码验收、入库、断点重试与打开目标目录；上游 TUI（`launch.py tui` / `Start-AMdownload.ps1 -Tui`）、独立 `Validate-And-Import.cmd` 与 `Play-Library.cmd` 保留用于诊断或旧暂存处理。正式库已有文件绝不覆盖。

---

## 环境要求

| 依赖项 | 说明 |
| --- | --- |
| **操作系统** | Windows 10 / 11 x64（建议启用 Windows Hypervisor Platform / WHPX 以加速本地后端启动；未启用时将自动回退至 TCG 软件模拟） |
| **FFmpeg** | 需单独安装包含 `ffmpeg.exe`、`ffprobe.exe`、`ffplay.exe` 的 Windows 版 FFmpeg（测试基线：**FFmpeg 9.0.2**），并将 `bin` 目录加入 `PATH` 或配置环境变量 `AMDOWNLOAD_FFMPEG_BIN` |
| **Python 运行时** | 初始化脚本将固定版本的独立 WinPython 3.12.10 安装到 `app/amd-e1fc954b1dcb/.venv`，或复用已通过校验的旧版安装包。 |
| **账号** | 有效的 Apple Music 订阅，以及可接收双重认证验证码的受信任设备或电话号码。目前主要用中国大陆区账号实测。 |

---

## 快速开始

请在 Windows 10 或 11 x64 上打开 PowerShell。克隆命令需要 Git，初始化需要联网并提前准备外部 FFmpeg。脚本会安装 Python 和 QEMU。已完成安装且登录仍有效时，可直接跳到[运行首个任务](#first-task)。

### 1. 克隆仓库

将仓库克隆到**当前 Windows 用户私有且可写的目录**（账号会话数据盘 `data.img` 将保存在本机项目目录内，请勿放置在公共共享路径）：

```powershell
git clone https://github.com/ZEISSTransfer/AMdownload.git
Set-Location AMdownload
```

### 2. 配置外部 FFmpeg

下载并解压包含 `ffmpeg.exe`、`ffprobe.exe`、`ffplay.exe` 的 Windows 版 FFmpeg（推荐 [gyan.dev](https://www.gyan.dev/ffmpeg/builds/) 或官方构建，基线版本 9.0.2），采用以下任一方式让 AMdownload 找到它：

- **方式 A（推荐）**：设置用户环境变量 `AMDOWNLOAD_FFMPEG_BIN` 指向 FFmpeg 的 `bin` 目录：
  ```powershell
  $bin = 'C:\Tools\ffmpeg\bin'  # 改成实际目录
  Get-Item "$bin\ffmpeg.exe", "$bin\ffprobe.exe", "$bin\ffplay.exe" -ErrorAction Stop
  $env:AMDOWNLOAD_FFMPEG_BIN = $bin
  [Environment]::SetEnvironmentVariable('AMDOWNLOAD_FFMPEG_BIN', $bin, 'User')
  ```
  先确认三个文件都存在，再执行最后两行，分别用于当前 PowerShell 和以后启动的窗口。
- **方式 B**：将 FFmpeg 的 `bin` 目录加入系统或用户 `PATH`。执行 `Get-Command ffmpeg.exe, ffprobe.exe, ffplay.exe`，确认三项都指向同一目录。

### 3. 初始化运行环境

在项目根目录打开 PowerShell，运行初始化脚本。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Setup-AMdownload.ps1
```

看到 `AMdownload is configured. Open Login-AMdownload.cmd for the first login.` 即表示初始化完成。若提前停止，请先按报错提示处理，再从项目根目录重新运行。

首次安装时，脚本会逐文件核验固定版本 AppleMusicDecrypt（`e1fc954b1dcb`）的源码包，解压独立的 WinPython 3.12.10，并在安装锁定的 Python 依赖时校验 SHA-256。无需手动安装 Python。QEMU 由单独锁定的 `wrapper-lite` 提供，[当前构建产物](https://github.com/SyngUp/wrapper/actions/runs/42351661878/artifacts/13565524179)将于 2027-02-05 到期。到期会影响重新下载，请保留 `packages/` 中已通过校验的缓存。

随后，脚本会根据模板生成 `config.toml`，修补本地虚拟机的 initramfs 镜像，并创建所需运行目录。[默认配置模板](config/downloader.toml)

- **重复运行初始化**会复用可用的运行环境与账号会话盘。如果手动修改过 `app/.../config.toml`，请先移开该文件，再运行脚本从模板重新生成。
- **缓存归档**通过校验后会自动复用。旧版安装包为 `packages/AppleMusicDecrypt-e1fc954b1dcb-Windows.zip`。使用 `-AppleMusicDecryptMode Source` 可选择源码安装，使用 `-AppleMusicDecryptMode Legacy` 则要求存在通过校验的旧版安装包。
- **初始化失败**时会显示出错的归档或 Python 步骤。下载失败时可检查保留的 `.partial` 文件，Python 安装及导入详情见 `logs/setup-applemusicdecrypt-*.log`。

### 4. 登录并确认会话有效

1. 在项目目录双击 `Login-AMdownload.cmd`。在本机窗口依次输入 Apple ID 和密码，输入密码时屏幕不会显示字符。
2. 等窗口明确提示 `2FA code` 再输入六位验证码。验证码同样隐藏，留空直接回车会取消本次登录。
3. 看到 `The Apple Music session is ready for …` 和账号地区后，说明会话验证通过。此后只需在会话失效或不可用时重新登录。

**要等多久？** 登录会沿用上次记录的加速方式。首次没有记录时默认用软件模拟（TCG），可能需要几分钟。常规后端启动会优先尝试 Windows 虚拟机监控程序平台（WHPX），失败时可回退到 TCG。WHPX 通常更快。登录中继的总超时设为 12 分钟，提交验证码后的各阶段另有更短的超时。请保持窗口打开，等它报告结果。

<a id="first-task"></a>

### 5. 运行首个任务并找到文件

1. 双击 `Start-AMdownload.cmd`。看到 `Ready` 后，先选一首你有权归档的单曲，粘贴 Apple Music 分享链接并回车。
2. 等待最终回执。传输到 100% 后还要校验和入库。单曲回执中，`Available 1 / Missing 0` 表示文件已可用。`Added 1` 表示新入库，`Existing 1` 表示复用了已核验的曲库文件。
3. 输入 `o` 并回车，在资源管理器中打开目标目录，核对曲名和发行版本。标题栏显示目录地区，详细地区与音频规格见 `reports/tasks/<task_id>.json`。完成后输入 `exit` 退出。

### 遇到问题时

| 现象 | 下一步 |
| --- | --- |
| 提示缺少 FFmpeg 工具 | 回到第 2 步核对目录。修改环境变量后重新打开启动窗口。 |
| 登录失败或出现 `session_unavailable` | 若有 `reports/login-attempt.json`，先查看最后一个登录阶段。关闭任务窗口，重新登录并等到地区确认提示。 |
| `Missing` 大于零 | 输入 `tasks` 查看最近的任务 ID。若回执给出 `retry <task_id>`，处理原因后复制该命令重试。单独输入 `retry` 会选择最近一个可重试任务。 |
| 出现 `Review` 或 `Failed`，没有重试命令 | 查看任务记录中对应曲目的原因，保留原位的暂存文件。仅提供 AAC 的曲目无法通过 ALAC 验收。 |
| 界面显示错乱 | 关闭启动窗口，在项目根目录的 PowerShell 中依次执行 `$env:AMDOWNLOAD_UI = '0'` 和 `.\Start-AMdownload.cmd`，即可使用原文本入口。 |

## 任务处理与回执说明

1. **单曲、专辑和歌单的处理与恢复**
   - 粘贴 Apple Music 单曲、专辑或歌单分享链接；程序自动核对源档位、按任务隔离目录（`staging/.tasks/<task_id>/`）下载严格 ALAC、完成 `ffprobe` 与 `ffmpeg` 全曲解码校验、移入 `library/` 并更新 `reports/library-index.json`，同时写入独立任务记录 `reports/tasks/<task_id>.json`。
   - 每次提交只处理本任务的音频。汇总时可能会统计其他任务的暂存文件数。
   - 曲目 ID 与实测 ALAC 档位一致且原文件通过核验时，跳过下载。原文件缺失时可以补下。首个档位以曲目 ID 为索引键，其他档位使用 `<song_id>::<codec_id>`，需分别存放。同档暂存副本通过验收且解码后的 PCM SHA-256 一致时，才清理其独占歌词和音频。PCM 不一致或路径冲突时，保留暂存文件待复核。
   - 专辑部分完成时回执可显示 `Available 9 / Missing 1`。重试只处理列为可重试的曲目。仅有 AAC 的曲目列为不可重试的缺曲。
   - 已建立可信来源绑定的曲库封面可跨进程复用：适配层按规范化封面来源哈希（统一 Apple 图片 CDN 主机分片且不落盘任何原始 URL）结合 `library-index.json`、SHA-256、JPEG/PNG 结构与对应音频完整性核验复用本地封面；若本地封面缺失、被用户替换或损坏，则自动通过无目录凭据的匿名 HTTPS 请求回退拉取官方原图并嵌入新曲，同时绝不覆盖曲库已有封面（缺失时正常归档补齐）。
   - 整个任务结束重试后，再按目录处理共享封面。目录内还有音频、待补记的入库记录或待复核曲目时保留封面。其余目录中，有入库曲目时补齐曲库封面并保留已有封面，回执中明确区分本任务新写入（`archived_to_library`）与保留已有封面（`kept_existing_library_cover`）。无新入库曲目但已清理同档副本时，可清理暂存封面（`cleaned_after_duplicate`）；全部隔离时，封面留在暂存区。任务完结且无待处理记录或残留文件时，自动清理空的 `staging/.tasks/<task_id>/` 目录。
   - 逐曲回执按可用信息显示艺人、歌名、专辑、版本和碟序曲序。音频规格在测量前标为 `source`（源档位），探测文件或核实已有索引后标为 `measured`（实测档位）。入库时记录文件标签、内嵌及附属封面与歌词状态、标签提示。命中已有成品时分别展示本次目录标签与原文件的标签、曲序和附件，保留原文件和索引。
   - 回执区分链接区、登录账号地区、实际查询目录区和已验证可用区。不能据此推断录音母带产地。返回语言标明依据，包括响应头、目录默认语言推断或未知。请求 `ja-JP` 而目录只列出 `ja` 时，无法仅凭这一点确认发生了语言回退。单曲查询失败时保留失败阶段、各区检查结果和已取得的目录预览。
   - 任务记录保留重试所需的标识，不保存分享链接或媒体网址。提交新链接时可用 `--language ja` 覆盖配置语言，重试沿用原请求。若重查结果与暂存时的标题或档位不一致，验收会暂停，等待恢复原始源规格报告。
   - 输入 `o` / `open` 或在命令行加 `--open-folder`，即可在资源管理器中定位新入库或复用的文件，部分完成的专辑也可打开已完成曲目的目录。
   - 若遇到缺工具/工具异常退出、源查询临时失败、或移库后写索引/附属文件失败，程序会保留文件并给出可复制的重试命令（交互模式输入 `retry`，或运行 `Start-AMdownload.cmd --retry <task_id>`）；确认为损坏或非 ALAC 的文件会移入 `quarantine/` 隔离。
   - 输入 `exit` 退出；仅当本次窗口自己启动了后端时才会自动安全关停（复用已有后端时不会误停）。
2. **本地播放与诊断入口**：可直接用 foobar2000、MusicBee 等第三方播放器打开目标文件夹，或双击 `Play-Library.cmd` 离线试听。`Validate-And-Import.cmd` 仍可用于独立暂存补验，`scripts/Start-AMdownload.ps1 -Tui`（或 `-Legacy`）可启动带日志脱敏的上游诊断界面。

---

### 默认双栏交互界面

启动后显示 `Ready`，输入 `?` 并回车查看帮助。操作提示和状态使用英文，歌名、专辑名和艺人名保留上游目录返回的语言。安装后可用随包 Python 运行[离线预览](CONTRIBUTING.md#cli-preview)。

新部署默认安装界面依赖，可给 `Setup-AMdownload.ps1` 加 `-IncludeCliUI:$false` 跳过。旧版随包 Python 3.12 x64 环境可在项目根目录运行一次 `powershell -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\Install-CliUI.ps1 -Download`。离线安装可先在联网副本运行 `.\scripts\Get-DeploymentPackages.ps1 -CliUIOnly`，复制 `packages\cli-ui-wheels` 后运行同一安装命令并去掉 `-Download`。依赖按 `config/cli-ui.lock.txt` 的哈希分目录存放，升级和回退保留旧目录，不修改上游环境。

直接双击 `Start-AMdownload.cmd` 即可进入新界面。深色真彩终端会在任务取得封面后自动显示封面和自适应主题，无需设置环境变量。Windows Terminal 启动时查询当前标签页的背景色，传统 Windows 控制台读取当前调色板。浅色、背景无法识别、色深不足或设置了 `NO_COLOR` 时使用原生文字。不会为了预览另行请求封面。

启动和解析时沿用终端原色，读取到封面后自动切换到专辑配色。没有可用封面时保持原色。标题栏显示资源类型、曲目所在的目录地区和目标格式 ALAC。目录地区尚未确定时使用链接地区。频谱图标随封面取色、随传输事件变化。单曲视图把歌名、艺人、专辑和传输进度放在封面右侧。专辑和歌单保留曲目列表。

Windows Terminal 报告支持 Sixel 且字符格匹配时，封面随窗口大小调整，最大 320×320 像素。建议使用至少 120 列、30 行。其余深色真彩环境使用半块字符。任务期间会临时调整支持该功能的终端的背景和标题，结束后恢复，不改全局主题或系统窗口边框。

输入链接后仍可继续编辑。F2 切换迷你栏，F3 切换详情，两者都保留草稿。功能键被占用时输入 `m` 或 `d` 并回车。PgUp / PgDn 翻页，Ctrl + ↑ / ↓ 逐曲查看，Esc 恢复跟随。完成后可用 F2 或 F3 回看上次结果，Esc 收起回看区。回执保留在终端历史中。

用 `queue` 查看等待项，`drop 2` 移除第二项。`tasks` 可随时查询。链接、`retry` 与 `open` 按顺序执行。忙时再次输入 `exit` 确认，当前操作完成后退出，未启动项丢弃。

启动时不会联网安装。设置 `$env:AMDOWNLOAD_UI = '0'` 恢复文本模式。缺输入依赖或重定向时自动使用文本模式，缺 Pillow 时省略封面。单次链接、JSON、诊断入口保持原有行为。

## 入口脚本与目录结构

### 根目录快捷入口

| 入口文件 | 功能说明 |
| --- | --- |
| `Login-AMdownload.cmd` | 在本地交互窗口完成账号登录与双重认证，并验证会话可用性 |
| `Start-AMdownload.cmd` | 单入口日常主程序：串联源核对、严格 ALAC 下载、全曲解码、入库、断点重试（`--retry`）与打开目标目录（`--open-folder`） |
| `Validate-And-Import.cmd` | 独立验收与补记入口，兼容旧暂存文件并自动路由任务归属记录 |
| `Play-Library.cmd` | 从 `reports/library-index.json` 选择已入库曲目，通过 `ffplay` 离线播放 |
| `Start-Backend.cmd` / `Stop-Backend.cmd` | 手动单独启动或优雅停止本地 QEMU 账号后端 |

### 仓库结构与运行时目录

```text
AMdownload/
├── *.cmd                         # 根目录一键交互入口
├── config/
│   ├── applemusicdecrypt-source.sha256     # 固定版本源码的逐文件哈希
│   ├── applemusicdecrypt-requirements.lock.txt # 固定的 Windows Python 依赖及哈希
│   └── downloader.toml           # 固定版下载器的默认配置模板（含 @STAGING@ 占位符）
├── scripts/
│   ├── Setup-AMdownload.ps1      # 一键初始化入口
│   ├── Get-DeploymentPackages.ps1 # 下载并核验固定版本的部署归档
│   ├── DeploymentPackages.ps1    # 部署版本锁定信息与归档校验
│   ├── Expand-DeploymentPackages.ps1 # 带路径安全检查的归档解压脚本
│   ├── prepare.py                # 渲染本机配置与修补后端 initramfs
│   ├── project_paths.py          # 项目相对路径、scoped() 路径边界校验与 FFmpeg 解析
│   ├── launch.py                 # 统一启动器（run/retry/tasks/open/tui）与后端生命周期
│   ├── pipeline.py               # 单入口任务编排、断点续验与 Explorer 目标定位
│   ├── pipeline_source.py        # 分享链接解析与惰性上游 AppleMusicDecrypt 适配器
│   ├── catalog_metadata.py       # 目录语言、发行版本与来源信息
│   ├── task_store.py             # 独立任务记录存储与单实例 RunLock
│   ├── library_index.py          # 原子曲库索引与待补记恢复日志
│   ├── workspace_lock.py         # 跨 Windows 会话字节范围文件锁
│   ├── backend.py                # QEMU 后端守护进程、WHPX/TCG 自动切换、所有权保护与优雅停机
│   ├── login_transport.py        # 基于来宾内存文件的本地 2FA 通信中继
│   ├── service_control.py        # 来宾服务进程组受限关闭脚本
│   ├── validate_audio.py         # ffprobe 规格核对、FFmpeg 全曲解码、隔离与断点补记引擎
│   ├── music_qa.py               # 曲目目录与源音质规格查询（不保存签名 URL）
│   ├── music_runtime.py          # 上游无头运行时封装与脱敏诊断界面
│   ├── play_library.py           # 本地曲库简易播放菜单
│   └── playback_check.py         # 本地离线播放校验辅助脚本
├── tests/                        # 面向开发者的无账号离线回归测试（见 CONTRIBUTING.md）
│
│  以下目录在运行期按需生成，均已被 .gitignore 隔离，绝不纳入版本控制：
├── app/                          # 解压后的上游 AppleMusicDecrypt 运行时与独立 Python
├── backend/                      # 解压后的上游 wrapper-lite、QEMU 与本机账号盘 data.img
├── packages/                     # 下载并经 SHA-256 校验的上游 ZIP 归档缓存
├── staging/                      # 待验收音频暂存区（含按任务隔离的 .tasks/<task_id>/）
├── library/                      # 通过全曲校验的正式本地曲库
├── quarantine/                   # 未通过验收的异常文件隔离区
├── reports/                      # 版本锁定、曲库索引（library-index.json）、任务记录（tasks/）与验收报告
├── state/ & logs/ & cache/ & tmp/# 本地后端控制句柄、运行日志与隔离缓存
```

---

## 安全与隐私设计

AMdownload 在设计上尽量将账号风险与本地媒体安全控制在最小边界内（详见 [SECURITY.md](SECURITY.md)）：

- **凭据仅驻留来宾内存**：登录参数和 6 位 2FA 验证码通过定制 initramfs 仅存放于 QEMU 内存文件，不出现在宿主命令行参数，也不写入任何宿主日志。
- **纯本机回环通信**：账号后端仅绑定 `127.0.0.1:12340`，不向外部网络开放监听端口。
- **媒体工具禁网白名单**：`ffprobe`、`ffmpeg`、`ffplay` 均显式指定 `-protocol_whitelist file,pipe`，避免解析本地媒体时发生意外网络请求。
- **日志脱敏与数据隔离**：后端日志自动对 Bearer Token / JWT 做脱敏处理；账号数据盘 `data.img`、个人曲库及报告全部由 `.gitignore` 隔离在本机。**切勿将已登录的本地目录整体打包分享给他人。**

---

## 上游组件与致谢

本项目站在优秀开源社区项目的肩膀上构建，并严格锁定了经过实测验证的上游提交：

| 组件 | 上游仓库 | 锁定版本 / 基线 | 许可证 |
| --- | --- | --- | --- |
| **AppleMusicDecrypt** | [WorldObservationLog/AppleMusicDecrypt](https://github.com/WorldObservationLog/AppleMusicDecrypt/tree/e1fc954b1dcbe300e2f731e8dc42899d050f22e2) | `e1fc954b1dcb` | AGPL-3.0 |
| **WinPython** | [winpython/winpython](https://github.com/winpython/winpython/releases/tag/16.6.20250620final) | `16.6.20250620final` / Python 3.12.10 | MIT |
| **wrapper-lite** | [SyngUp/wrapper](https://github.com/SyngUp/wrapper/tree/e51e370a6b0660ed9d722fff1add079098aeb935) *(原 WorldObservationLog/wrapper)* | `e51e370a6b06` | MIT |
| **FFmpeg** | [FFmpeg](https://ffmpeg.org/)（`ffmpeg` / `ffprobe` / `ffplay`） | 9.0.2 基线（外部安装） | LGPL / GPL |

上游提交哈希、发行标签、构建产物编号与归档 SHA-256 校验值记录在 [scripts/DeploymentPackages.ps1](scripts/DeploymentPackages.ps1)。源码文件及 Python 依赖的哈希分别记录在 [config/applemusicdecrypt-source.sha256](config/applemusicdecrypt-source.sha256) 和 [config/applemusicdecrypt-requirements.lock.txt](config/applemusicdecrypt-requirements.lock.txt)。

---

## 参与贡献

欢迎提交 Issue 反馈问题、提出建议或发起 Pull Request！提交前请先阅读 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [SECURITY.md](SECURITY.md)，特别注意切勿在 Issue 或 PR 中附带个人账号信息、会话盘或受版权保护的音频文件。

---

## 开源许可与免责声明

- 本项目采用 **GNU Affero General Public License v3.0 (AGPL-3.0)** 开源协议，完整条款见 [LICENSE](LICENSE)。
- **免责声明**：本仓库仅提供 Windows 集成脚本、本地服务控制与音频完整性校验工具，**不托管、不包含亦不分发任何受版权保护的音频文件、DRM 密钥或 Apple 专有组件**。请仅在你拥有合法有效的 Apple Music 付费订阅前提下，将本工具用于个人学习、技术研究与本地音频归档，并自觉遵守所在地法律法规及 [Apple 媒体服务条款](https://www.apple.com.cn/legal/internet-services/itunes/cn/terms.html)。任何因违规使用或传播受版权保护内容引发的法律后果均由使用者自行承担。
