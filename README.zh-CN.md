<div align="center">

# AMdownload

**轻量化、可快速部署的 Windows Apple Music 真 ALAC 无损下载工具，每首歌入库前经 FFmpeg 全曲验真。**

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%20x64-0078D6.svg)](#环境要求)
[![Audio](https://img.shields.io/badge/Audio-ALAC%20up%20to%2024--bit%2F192kHz-FA243C.svg)](#核心特性)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-9.0.2%20Baseline-007808.svg)](#环境要求)

[English](README.md) | **简体中文**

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
- **订阅与地区**：运行时按登录账号实际地区处理并支持跨区分享链接；已完成全套离线回归及 **Apple Music 中国大陆区（`cn`）** 单账号单曲与跨区三例实机回归（2026-12-13）。整张专辑实机回归以及非国区账号登录、重启恢复与入库仍待实机验证。
- **音频规格**：当前默认采用严格 **ALAC** 策略（最高 24-bit / 192 kHz，关闭有损自动降级与自动修复），同时保存内嵌完整元数据、`.lrc` 歌词（含翻译与音译）及高分辨率 JPG 专辑封面。
- **交互形态**：现已提供单入口命令行与交互主入口（`Start-AMdownload.cmd`），一次贴链接即串联源规格核对、严格 ALAC 下载、全曲解码验收、入库、断点重试与打开目标目录；上游 TUI（`launch.py tui` / `Start-AMdownload.ps1 -Tui`）、独立 `Validate-And-Import.cmd` 与 `Play-Library.cmd` 保留用于诊断或旧暂存处理。正式库已有文件绝不覆盖。

---

## 环境要求

| 依赖项 | 说明 |
| --- | --- |
| **操作系统** | Windows 10 / 11 x64（建议启用 Windows Hypervisor Platform / WHPX 以加速本地后端启动；未启用时将自动回退至 TCG 软件模拟） |
| **FFmpeg** | 需单独安装包含 `ffmpeg.exe`、`ffprobe.exe`、`ffplay.exe` 的 Windows 版 FFmpeg（测试基线：**FFmpeg 9.0.2**），并将 `bin` 目录加入 `PATH` 或配置环境变量 `AMDOWNLOAD_FFMPEG_BIN` |
| **Python 运行时** | 初始化脚本将固定版本的独立 WinPython 3.12.10 安装到 `app/amd-e1fc954b1dcb/.venv`，或复用已通过校验的旧版安装包。 |
| **Apple Music 订阅** | 有效的 Apple Music 中国大陆区订阅账号（需可接收 6 位双重认证验证码） |

---

## 快速开始

### 1. 克隆仓库

将仓库克隆到**当前 Windows 用户私有且可写的目录**（账号会话数据盘 `data.img` 将保存在本机项目目录内，请勿放置在公共共享路径）：

```powershell
git clone https://github.com/ZEISSTransfer/AMdownload.git
cd AMdownload
```

### 2. 配置外部 FFmpeg

下载并解压包含 `ffmpeg.exe`、`ffprobe.exe`、`ffplay.exe` 的 Windows 版 FFmpeg（推荐 [gyan.dev](https://www.gyan.dev/ffmpeg/builds/) 或官方构建，基线版本 9.0.2），采用以下任一方式让 AMdownload 找到它：

- **方式 A（推荐）**：设置用户环境变量 `AMDOWNLOAD_FFMPEG_BIN` 指向 FFmpeg 的 `bin` 目录：
  ```powershell
  [Environment]::SetEnvironmentVariable("AMDOWNLOAD_FFMPEG_BIN", "D:\Tools\ffmpeg\bin", "User")
  ```
  *(设置后请重新打开终端窗口使环境变量生效)*
- **方式 B**：将 FFmpeg 的 `bin` 目录加入系统或用户 `PATH`。

### 3. 初始化运行环境

在项目根目录打开 PowerShell，运行初始化脚本。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Setup-AMdownload.ps1
```

首次安装时，脚本会逐文件核验固定版本 AppleMusicDecrypt（`e1fc954b1dcb`）的源码包，解压独立的 WinPython 3.12.10，并在安装锁定的 Python 依赖时校验 SHA-256。无需手动安装 Python。`wrapper-lite` 是单独锁定的依赖，由它提供 QEMU，当前构建产物将于 2027-02-05 到期。

随后，脚本会根据模板生成 `config.toml`，修补本地虚拟机的 initramfs 镜像，并创建所需运行目录。[默认配置模板](config/downloader.toml)

- **重复运行初始化**会复用可用的运行环境与账号会话盘。如果手动修改过 `app/.../config.toml`，请先移开该文件，再运行脚本从模板重新生成。
- **缓存归档**通过校验后会自动复用。旧版安装包为 `packages/AppleMusicDecrypt-e1fc954b1dcb-Windows.zip`。使用 `-AppleMusicDecryptMode Source` 可选择源码安装，使用 `-AppleMusicDecryptMode Legacy` 则要求存在通过校验的旧版安装包。
- **初始化失败**时会显示出错的归档或 Python 步骤。下载失败时可检查保留的 `.partial` 文件，Python 安装及导入详情见 `logs/setup-applemusicdecrypt-*.log`。

### 4. 日常使用流程

1. **首次登录或会话失效时**：双击 `Login-AMdownload.cmd`，在本地控制台按提示输入 Apple ID、密码及 6 位 2FA 验证码。登录完成后会自动核验账号会话状态。
2. **单入口下载、验收并入库**：双击 `Start-AMdownload.cmd`（也可在命令行直接传入分享链接）：
   - 粘贴 Apple Music 单曲、专辑或歌单分享链接；程序自动核对源档位、按任务隔离目录（`staging/.tasks/<task_id>/`）下载严格 ALAC、完成 `ffprobe` 与 `ffmpeg` 全曲解码校验、移入 `library/` 并更新 `reports/library-index.json`，同时写入独立任务记录 `reports/tasks/<task_id>.json`。
   - 每次提交只处理本任务的音频。汇总时可能会统计其他任务的暂存文件数。
   - 曲目 ID 与实测 ALAC 档位一致且原文件通过核验时，跳过下载。原文件缺失时可以补下。首个档位以曲目 ID 为索引键，其他档位使用 `<song_id>::<codec_id>`，需分别存放。同档暂存副本通过验收且解码后的 PCM SHA-256 一致时，才清理其独占歌词和音频。PCM 不一致或路径冲突时，保留暂存文件待复核。
   - 专辑部分完成时显示完成曲数，例如 `Completed 9/10 audio tracks`。重试只处理列为可重试的曲目。仅有 AAC 的曲目列为不可重试的缺曲。
   - 已建立可信来源绑定的曲库封面可跨进程复用：适配层按规范化封面来源哈希（统一 Apple 图片 CDN 主机分片且不落盘任何原始 URL）结合 `library-index.json`、SHA-256、JPEG/PNG 结构与对应音频完整性核验复用本地封面；若本地封面缺失、被用户替换或损坏，则自动通过无目录凭据的匿名 HTTPS 请求回退拉取官方原图并嵌入新曲，同时绝不覆盖曲库已有封面（缺失时正常归档补齐）。
   - 整个任务结束重试后，再按目录处理共享封面。目录内还有音频、待补记的入库记录或待复核曲目时保留封面。其余目录中，有入库曲目时补齐曲库封面并保留已有封面，回执中明确区分本任务新写入（`archived_to_library`）与保留已有封面（`kept_existing_library_cover`）。无新入库曲目但已清理同档副本时，可清理暂存封面（`cleaned_after_duplicate`）；全部隔离时，封面留在暂存区。任务完结且无待处理记录或残留文件时，自动清理空的 `staging/.tasks/<task_id>/` 目录。
   - 逐曲回执按可用信息显示艺人、歌名、专辑、版本和碟序曲序。音频规格在测量前标为 `source`（源档位），探测文件或核实已有索引后标为 `measured`（实测档位）。入库时记录文件标签、内嵌及附属封面与歌词状态、标签提示。命中已有成品时分别展示本次目录标签与原文件的标签、曲序和附件，保留原文件和索引。
   - 回执区分链接区、登录账号地区、实际查询目录区和已验证可用区。不能据此推断录音母带产地。返回语言标明依据，包括响应头、目录默认语言推断或未知。请求 `ja-JP` 而目录只列出 `ja` 时，无法仅凭这一点确认发生了语言回退。单曲查询失败时保留失败阶段、各区检查结果和已取得的目录预览。
   - 任务记录保留重试所需的标识，不保存分享链接或媒体网址。提交新链接时可用 `--language ja` 覆盖配置语言，重试沿用原请求。若重查结果与暂存时的标题或档位不一致，验收会暂停，等待恢复原始源规格报告。
   - 输入 `o` / `open` 或在命令行加 `--open-folder`，即可在资源管理器中定位新入库或复用的文件，部分完成的专辑也可打开已完成曲目的目录。
   - 若遇到缺工具/工具异常退出、源查询临时失败、或移库后写索引/附属文件失败，程序会保留文件并给出可复制的重试命令（交互模式输入 `retry`，或运行 `Start-AMdownload.cmd --retry <task_id>`）；确认为损坏或非 ALAC 的文件会移入 `quarantine/` 隔离。
   - 输入 `exit` 退出；仅当本次窗口自己启动了后端时才会自动安全关停（复用已有后端时不会误停）。
3. **本地播放与诊断入口**：可直接用 foobar2000、MusicBee 等第三方播放器打开目标文件夹，或双击 `Play-Library.cmd` 离线试听。`Validate-And-Import.cmd` 仍可用于独立暂存补验，`scripts/Start-AMdownload.ps1 -Tui`（或 `-Legacy`）可启动带日志脱敏的上游诊断界面。

---

## 入口脚本与目录结构

### 根目录快捷入口

| 入口文件 | 功能说明 |
| --- | --- |
| `Login-AMdownload.cmd` | 在本地交互窗口完成账号登录与双重认证，并验证会话可用性 |
| `Start-AMdownload.cmd` | 单入口日常主程序：串联源核对、严格 ALAC 下载、全曲解码、入库、断点重试（`--retry`）与打开目标目录（`--open-folder`） |
| `Validate-And-Import.cmd` | 独立验收与补记入口，兼容旧暂存文件并自动路由任务归属记录 |
| `Play-Library.cmd` | 从 `reports/library-index.json` 选择已入库曲目，通过 `ffplay` 离线播放 |
| `Start-Backend.cmd` / `Stop-Backend.cmd` | 手动单独启动或优雅停止本地 QEMU 账号后端 |

### 开发自检

关闭后端后，在仓库根目录运行无账号离线回归套件：

```powershell
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\scripts\verify_synthetic_library.py
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\scripts\verify_stage1_pipeline.py
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\scripts\verify_stage1_adapter.py
```

- `scripts/verify_synthetic_library.py`（20 项用例）在 D 盘 `tmp/` 隔离目录验证独立严格验收、PCM 副本清理、异档共存及静音播放、坏文件隔离、覆盖保护、断点补记和 Stage 0 五字段索引。
- `scripts/verify_stage1_pipeline.py`（51 项顶层用例，含适配器子进程）离线验证独立回执、曲库成品核验和缺失补下、PCM 冲突、第二档位断点恢复、封面来源键/结构校验与隐私白名单、崩溃可恢复的封面复制/收尾日志与验收报告刷新、空任务暂存目录清理、9/10 部分完成和选择性重试、资源管理器定位及路径/脱敏边界。
- `scripts/verify_stage1_adapter.py`（16 项用例）通过模拟 HTTP 传输验证真实锁定上游适配器，包括目录查询和会话、跨进程与同进程封面复用（CDN 分片归一化、匿名无凭据获取、并发合并、本地损坏/篡改回退且不覆盖、PNG 嵌入、曲目专属/歌单异封面隔离、旧版索引兼容与文件边界）、同名暂存 AAC 或错误档位 ALAC 的识别、同任务未决暂存路径保护、专辑附属文件异常、跨区三例以及诊断界面的脱敏和文件范围。

跨区三例使用合成的 96 kHz/24-bit ALAC 和模拟目录响应完成离线回归。JP《光》和 US《Hikari》在下载前命中和暂存后核对 PCM 两种情况下，均复用同一份 CN 成品，各自生成独立回执。US《赤黑断龙》分别验证美区目录查无、国区不可用、限流、服务故障和超时。国区单账号跨区三例实机回归已通过（2026-12-13）；整张专辑实机回归与非国区账号仍待实机验证。

使用随附 Python 执行独立源规格查询时，`scripts/music_qa.py` 支持 `--storefront JP --language ja`，默认使用首个登录地区并优先使用配置语言。独立验收旧暂存文件时，`validate_audio.py` 需配合 `--fetch-quality` 使用这两个选项。已有任务的文件沿用任务设置。独立入库保留 Stage 0 的五字段索引和全部 14 项严格检查。

`scripts/smoke_check.py` 记录后端就绪状态及加速模式，并核对下载器在已登录和未登录时报告的账号状态。`scripts/check_quarantine.py` 支持在全新的项目根目录中验证无效容器的隔离流程。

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
│   ├── library_index.py          # 兼容 Stage 0 的原子曲库索引与待补记恢复日志
│   ├── workspace_lock.py         # 跨 Windows 会话字节范围文件锁
│   ├── backend.py                # QEMU 后端守护进程、WHPX/TCG 自动切换、所有权保护与优雅停机
│   ├── login_transport.py        # 基于来宾内存文件的本地 2FA 通信中继
│   ├── service_control.py        # 来宾服务进程组受限关闭脚本
│   ├── validate_audio.py         # ffprobe 规格核对、FFmpeg 全曲解码、隔离与断点补记引擎
│   ├── music_qa.py               # 曲目目录与源音质规格查询（不保存签名 URL）
│   ├── music_runtime.py          # 上游无头运行时封装与脱敏诊断界面
│   ├── play_library.py           # 本地曲库简易播放菜单
│   └── verify_*.py / smoke_check.py # 离线回归套件、冒烟检查、坏文件隔离与登录探针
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

## 发展路线图

AMdownload 有意保持克制与聚焦：专注做好 **Windows 下的严格真 ALAC 无损归档与验真**，不追求成为大而全的多格式下载器或内置音乐播放器。近期目标是打通一条顺手、可交付他人首轮试用的归档闭环：

- [x] **单入口主链路与容错**：已在 `Start-AMdownload.cmd` 串联源规格核对、严格 ALAC 下载、全曲解码验收、入库、独立任务记录、断点续验重试（缺工具/异常退出/源查询失败/移库后写索引或附属文件失败）、跨会话运行锁与目标文件夹定位，同时保留 `Play-Library.cmd` 与脱敏诊断 TUI；已完成离线回归及国区单曲实机验证。
- [x] **元数据、来源与跨区处理**：回执与主流程曲库索引保存版本、曲序、文件标签、封面与歌词以及地区和语言依据；登录与目录查询使用账号实际地区，已完成离线回归及国区跨区实机验证。
- [x] **去重、专辑收尾与国区跨区三例回归**：覆盖按 ID 和实测档位去重、暂存 AAC/错档防护、同档副本 PCM 核对与清理、异档共存、专辑延迟共享封面收尾、部分完成（9/10 缺曲与可重试拆分），以及跨区三例离线回归与国区单账号实机回归（2026-12-13）。
- [x] **同专辑跨进程封面复用与回执细分**：在适配层按规范化封面来源哈希、匿名网络回退与曲库索引的 SHA-256/结构/音频校验跨进程复用本地已有封面（不落盘 URL 且绝不覆盖已有封面）；区分新归档（`archived_to_library`）与保留已有封面（`kept_existing_library_cover`）的收尾回执；记录逐曲 `cover_acquisition` 与可选 `cover_source`，并自动清理已完成任务的空暂存目录（已完成离线回归）。
- [ ] **整张专辑与同专辑追加单曲实机回归**：在国区实机验证整张专辑批量提交、同进程缓存与跨进程追加单曲 0 次封面请求。
- [ ] **打磨 CLI 展示、快速开始引导并开展首轮试用**：优化终端摘要可读性，补齐从 GitHub 克隆、环境准备、2FA 登录到按情境排错的清晰引导，再开展首轮外部试用。
- [ ] **非国区账号实机验收与 `wrapper-lite` 备选跟进**：按可用时机补齐非国区账号登录/重启恢复/入库验证，并在 `2027-02-05` 到期前验证 `wrapper-lite` 备选来源（在此期间保留通过校验的本地缓存）。

*首轮试用后的备选方向（暂不预先堆叠）*：诸如面向不支持 ALAC 设备/随身播放器的真无损 FLAC 校验导出、本地既有无损曲库批量体检或极简图形入口等能力，将完全基于真实使用反馈再决定是否排期。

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
