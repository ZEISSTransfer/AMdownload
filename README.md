<div align="center">

# AMdownload

**面向 Windows 的 Apple Music 无损音频下载、全曲完整性校验与本地曲库归档工具**

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%20x64-0078D6.svg)](#环境要求)
[![Audio](https://img.shields.io/badge/Audio-ALAC%20up%20to%2024--bit%2F192kHz-FA243C.svg)](#核心特性)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-9.0.2%20Baseline-007808.svg)](#环境要求)

**简体中文** | [English](README.en.md)

</div>

---

## 项目简介

**AMdownload** 将 Apple Music 下载引擎（[AppleMusicDecrypt](https://github.com/WorldObservationLog/AppleMusicDecrypt/tree/e1fc954b1dcbe300e2f731e8dc42899d050f22e2)）、本地 QEMU 账号后端（[wrapper-lite](https://github.com/SyngUp/wrapper/tree/e51e370a6b0660ed9d722fff1add079098aeb935)）以及基于 **FFmpeg** 的音频验收流程整合为一套可复现的 Windows 本地工作流。

与直接手动拼装命令行工具不同，AMdownload 聚焦于**部署可复现、账号凭据隔离、先验收后入库**：所有下载文件先进入暂存区，经源规格核对与整首无错误解码校验通过后，才会移入正式本地曲库并写入索引，确保入库音频完整、规格真实且脱离账号后端仍可独立播放。

---

## 核心特性

- **版本锁定与一键初始化**：通过 PowerShell 引导脚本获取并校验固定版本的上游构建（SHA-256 完整性校验、防路径穿越安全解压、项目内隔离缓存），无需手工配置 Python 环境。
- **隐私优先的本地账号后端**：在本地 QEMU 虚拟机中托管 `wrapper-lite`，自动修补 initramfs 使账号凭据与 2FA 验证码仅留存来宾内存（RAM），不写入宿主日志或命令行参数；支持 WHPX 硬件加速并自动回退 TCG，退出时优雅同步并卸载数据盘。
- **暂存 → 全曲验收 → 入库流水线**：
  - 下载结果先落入 `staging/`，避免半成品或损坏文件污染正式曲库。
  - 入库前自动比对源曲目元数据与最高可用 ALAC 规格，通过 `ffprobe` 校验编码、采样率、有效位深、声道数与时长，并使用 `ffmpeg -xerror -err_detect explode` 完整解码整首至末尾。
  - 校验通过且确认移动前后 SHA-256 一致后，连同歌词（`.lrc`）与专辑封面一并归档至 `library/` 并写入 `reports/library-index.json`；异常文件自动移入 `quarantine/` 隔离，绝不静默覆盖曲库已有文件。
- **脱离后端独立播放**：已入库曲目可通过本地菜单（`Play-Library.cmd`）或任意你偏好的第三方无损播放器直接离线播放。

---

## 工作流程

```mermaid
flowchart LR
    A[Setup-AMdownload.ps1<br/>拉取并校验固定依赖] --> B[Login-AMdownload.cmd<br/>本地 QEMU 登录与 2FA]
    B --> C[Start-AMdownload.cmd<br/>AppleMusicDecrypt TUI]
    C -->|默认最高可用 ALAC| D[(staging/ 暂存区)]
    D --> E[Validate-And-Import.cmd<br/>源规格查询 + ffprobe + 全曲解码]
    E -->|全部校验通过| F[(library/ 本地曲库<br/>+ library-index.json)]
    E -->|源查询失败| D
    E -->|文件校验失败| G[(quarantine/ 隔离区)]
    F --> H[Play-Library.cmd<br/>或第三方播放器离线播放]
```

---

## 当前支持范围与已知限制

- **支持系统**：Windows 10 / 11（x64）。
- **订阅与地区**：当前版本面向拥有有效订阅的 **Apple Music 中国大陆区（`cn`）** 账号。
- **音频规格**：当前默认采用严格 **ALAC** 策略（最高 24-bit / 192 kHz，关闭有损自动降级与自动修复），同时保存内嵌完整元数据、`.lrc` 歌词（含翻译与音译）及高分辨率 JPG 专辑封面。
- **交互形态**：当前为命令行 / TUI 双入口形态（下载与验收入库分开执行）；遇目标路径已存在同名文件时会拒绝覆盖以保护曲库安全。后续版本规划见[发展路线图](#发展路线图)。

---

## 环境要求

| 依赖项 | 说明 |
| --- | --- |
| **操作系统** | Windows 10 / 11 x64（建议启用 Windows Hypervisor Platform / WHPX 以加速本地后端启动；未启用时将自动回退至 TCG 软件模拟） |
| **FFmpeg** | 需单独安装包含 `ffmpeg.exe`、`ffprobe.exe`、`ffplay.exe` 的 Windows 版 FFmpeg（测试基线：**FFmpeg 9.0.2**），并将 `bin` 目录加入 `PATH` 或配置环境变量 `AMDOWNLOAD_FFMPEG_BIN` |
| **Python 运行时** | **无需手动安装**（随固定版本的上游下载器安装包提供独立 `.venv`） |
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

在项目根目录打开 PowerShell，运行一键初始化脚本：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Setup-AMdownload.ps1
```

该脚本会自动完成：
1. 下载并核对两份固定版本上游压缩包的 SHA-256；
2. 安全解压运行环境至 `app/` 与 `backend/`；
3. 根据 [config/downloader.toml](config/downloader.toml) 生成适配当前安装路径的本地配置文件；
4. 修补本地 QEMU 后端的 initramfs 镜像并创建所需运行目录。

> **离线缓存与复用提示**：
> - 如果你已持有对应版本的上游 ZIP，可按 [scripts/Get-DeploymentPackages.ps1](scripts/Get-DeploymentPackages.ps1) 中的文件名直接放入 `packages/`，脚本会优先校验本地文件 SHA-256 并跳过下载。
> - 注：上游默认下载地址为 `nightly.link` 托管的 GitHub Actions 构建产物，可能存在构建过期情况；若远端归档失效，可将校验匹配的本地包放入 `packages/` 后重新运行初始化。
> - 重复运行初始化脚本会复用现有运行环境与账号会话盘；若你曾手动修改下载器生成的 `config.toml`，脚本会中止并提示保留副本，移开后再运行即可从模板重新生成。

### 4. 日常使用流程

1. **首次登录或会话失效时**：双击 `Login-AMdownload.cmd`，在本地控制台按提示输入 Apple ID、密码及 6 位 2FA 验证码。登录完成后会自动核验账号会话状态。
2. **查询音质与下载**：双击 `Start-AMdownload.cmd` 启动下载器界面：
   - 查询可用音质：`qa <Apple Music 分享链接>`
   - 下载曲目/专辑：`dl <Apple Music 分享链接>`
   - 任务全部结束后按 `F10` 正常退出（后端会自动安全关闭）。
3. **全曲验收并入库**：双击 `Validate-And-Import.cmd`（源规格查询需联网）：
   - 校验通过的曲目移入 `library/`，并更新 `reports/library-index.json`；
   - 因网络波动导致源规格查询失败的文件保留在 `staging/`，稍后重试即可；
   - 损坏或不符合规格的文件会移入 `quarantine/` 隔离，方便人工排查。
4. **本地播放**：双击 `Play-Library.cmd`，从曲库索引中选择已入库曲目直接播放（无需启动账号后端）；也可直接用 foobar2000、MusicBee 等第三方播放器打开 `library/` 目录。

---

## 入口脚本与目录结构

### 根目录快捷入口

| 入口文件 | 功能说明 |
| --- | --- |
| `Login-AMdownload.cmd` | 在本地交互窗口完成账号登录与双重认证，并验证会话可用性 |
| `Start-AMdownload.cmd` | 自动启动本地后端并进入下载器界面，退出时自动安全关停后端 |
| `Validate-And-Import.cmd` | 对 `staging/` 中的待验音频执行源规格核对、全曲解码验收并移入 `library/` |
| `Play-Library.cmd` | 从 `reports/library-index.json` 选择已入库曲目，通过 `ffplay` 离线播放 |
| `Start-Backend.cmd` / `Stop-Backend.cmd` | 手动单独启动或优雅停止本地 QEMU 账号后端 |

### 仓库结构与运行时目录

```text
AMdownload/
├── *.cmd                         # 根目录一键交互入口
├── config/
│   └── downloader.toml           # 固定版下载器的默认配置模板（含 @STAGING@ 占位符）
├── scripts/
│   ├── Setup-AMdownload.ps1      # 一键初始化入口
│   ├── Get-DeploymentPackages.ps1# 固定上游提交、产物地址与 SHA-256 锁定清单
│   ├── Expand-DeploymentPackages.ps1 # 带路径安全检查的归档解压脚本
│   ├── prepare.py                # 渲染本机配置与修补后端 initramfs
│   ├── project_paths.py          # 项目相对路径与 FFmpeg 目录统一解析
│   ├── launch.py                 # 统一启动器（登录、启停、客户端生命周期）
│   ├── backend.py                # QEMU 后端守护进程、WHPX/TCG 自动切换与优雅停机
│   ├── login_transport.py        # 基于来宾内存文件的本地 2FA 通信中继
│   ├── service_control.py        # 来宾服务进程组受限关闭脚本
│   ├── validate_audio.py         # ffprobe 规格核对、FFmpeg 全曲解码与入库/隔离引擎
│   ├── music_qa.py               # 曲目目录与源音质规格查询（不保存签名 URL）
│   ├── music_runtime.py          # 上游无头运行时封装
│   ├── play_library.py           # 本地曲库简易播放菜单
│   └── smoke_check.py 等         # 冒烟检查、坏文件隔离验证、离线播放验证与登录探针
│
│  以下目录在运行期按需生成，均已被 .gitignore 隔离，绝不纳入版本控制：
├── app/                          # 解压后的上游 AppleMusicDecrypt 运行时与独立 Python
├── backend/                      # 解压后的上游 wrapper-lite、QEMU 与本机账号盘 data.img
├── packages/                     # 下载并经 SHA-256 校验的上游 ZIP 归档缓存
├── staging/                      # 待验收音频暂存区
├── library/                      # 通过全曲校验的正式本地曲库
├── quarantine/                   # 未通过验收的异常文件隔离区
├── reports/                      # 版本锁定文件、曲库索引（library-index.json）与验收报告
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

AMdownload 正在持续演进，目标是成为面向更广泛用户的开箱即用型 Apple Music 本地音频归档工具：

- [ ] **下载与验收入库一体化**：合并下载与验收为单次流畅提交，支持逐曲实时状态展示、中断续验、同专辑共享封面安全归档，以及基于「曲目 ID + 实际音质档位」的智能去重（库中已有同档成品时直接定位本地目录，跨区同档音频自动比对去重）。
- [ ] **多音质档位选择**：在默认无损 ALAC 之外新增标准立体声 **AAC** 选项，按曲目源清单动态展示可用档位，支持同一曲目的不同音质档位共存入库。
- [ ] **全区单账号支持**：解除外层地区硬编码限制，动态适配当前登录账号所属区域与目录语言，优化跨区分享链接识别与错误原因提示。
- [ ] **现代化桌面图形界面（GUI）与 CLI 双模式**：提供美观易用的图形界面（集成首次登录、2FA 验证、逐曲进度与「打开所在文件夹」），同时保留轻量级命令行入口，并用目录快捷跳转替代内置简易播放器。
- [ ] **应用内曲目搜索**：支持直接在应用内按关键词搜索曲目、艺人、专辑与不同发行版本并一键下载，无需频繁往返浏览器复制链接。
- [ ] **多账号配置切换（远期规划）**：支持本地隔离保存多个账号数据盘并安全切换，按需支持外区网络代理配置。
- [ ] **开箱即用 Release 打包分发**：提供包含固定运行时依赖的打包发布方案，降低普通用户上手门槛。

---

## 上游组件与致谢

本项目站在优秀开源社区项目的肩膀上构建，并严格锁定了经过实测验证的上游提交：

| 组件 | 上游仓库 | 锁定版本 / 基线 | 许可证 |
| --- | --- | --- | --- |
| **AppleMusicDecrypt** | [WorldObservationLog/AppleMusicDecrypt](https://github.com/WorldObservationLog/AppleMusicDecrypt/tree/e1fc954b1dcbe300e2f731e8dc42899d050f22e2) | `e1fc954b1dcb` | AGPL-3.0 |
| **wrapper-lite** | [SyngUp/wrapper](https://github.com/SyngUp/wrapper/tree/e51e370a6b0660ed9d722fff1add079098aeb935) *(原 WorldObservationLog/wrapper)* | `e51e370a6b06` | MIT |
| **FFmpeg** | [FFmpeg](https://ffmpeg.org/)（`ffmpeg` / `ffprobe` / `ffplay`） | 9.0.2 基线（外部安装） | LGPL / GPL |

完整的上游提交哈希、构建产物编号与 SHA-256 校验值记录在 [scripts/Get-DeploymentPackages.ps1](scripts/Get-DeploymentPackages.ps1)。

---

## 参与贡献

欢迎提交 Issue 反馈问题、提出建议或发起 Pull Request！提交前请先阅读 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [SECURITY.md](SECURITY.md)，特别注意切勿在 Issue 或 PR 中附带个人账号信息、会话盘或受版权保护的音频文件。

---

## 开源许可与免责声明

- 本项目采用 **GNU Affero General Public License v3.0 (AGPL-3.0)** 开源协议，完整条款见 [LICENSE](LICENSE)。
- **免责声明**：本仓库仅提供 Windows 集成脚本、本地服务控制与音频完整性校验工具，**不托管、不包含亦不分发任何受版权保护的音频文件、DRM 密钥或 Apple 专有组件**。请仅在你拥有合法有效的 Apple Music 付费订阅前提下，将本工具用于个人学习、技术研究与本地音频归档，并自觉遵守所在地法律法规及 [Apple 媒体服务条款](https://www.apple.com.cn/legal/internet-services/itunes/cn/terms.html)。任何因违规使用或传播受版权保护内容引发的法律后果均由使用者自行承担。
