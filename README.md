# AMdownload

AMdownload 把 Apple Music 下载器、账号后端和音频验收工具接到 Windows 命令行。下载的文件先进入暂存区，验收器核对曲目 ID、编码、采样率、位深和时长，并用 FFmpeg 解码整首音频。校验通过后，文件移入本地曲库并写入索引。

## 当前状态

本仓库保存 Stage 0 的 Windows x64 集成脚本与下载器配置。当前支持 Apple Music 国区订阅和 ALAC。只有曲目通过完整解码和规格校验，验收器才将它收入曲库。

## 首次部署

1. 将仓库克隆到当前 Windows 用户可写的目录。账号会话保存在本机，请选择自己的私有目录。
2. 单独安装含 `ffmpeg.exe`、`ffprobe.exe`、`ffplay.exe` 的 Windows 版 FFmpeg。将三个程序所在的 `bin` 目录加入用户 `PATH`，或用用户环境变量 `AMDOWNLOAD_FFMPEG_BIN` 指定这个目录。原先把固定版本 FFmpeg 与项目并排安装的布局也受支持。基线采用 FFmpeg 9.0.2。
3. 在项目根目录打开 PowerShell，运行下面的命令。它会获取并校验两份固定版本的上游安装包，然后展开运行环境、生成本机配置并准备后端。Python 随下载器安装包提供。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Setup-AMdownload.ps1
```

如已有这两个版本的 ZIP，可按[依赖清单中的文件名](scripts/Get-DeploymentPackages.ps1)放入 `packages/`，安装脚本会先核对 SHA-256。重新执行安装会复用现有安装和账号盘。如果你自行编辑过下载器配置，安装会提示保留副本；将该文件移开后再运行，可从[项目模板](config/stage0.toml)重新生成配置。

## 已部署环境中的使用顺序

1. 首次使用或会话失效时，双击 `Login-AMdownload.cmd`，在本地窗口完成账号登录和双重认证。
2. 双击 `Start-AMdownload.cmd` 进入下载器。输入 `qa <分享链接>` 查询可用音质，输入 `dl <分享链接>` 下载。等任务完成后按 F10 正常退出。
3. 双击 `Validate-And-Import.cmd` 验收暂存区中的音频。查询源规格时需联网。通过的文件进入 `library/`，查询失败的文件留在 `staging/` 待重试，未通过文件检查的条目会尝试移入 `quarantine/`。
4. 双击 `Play-Library.cmd`，从库索引选择已入库的曲目播放。

当前版本遇到同名目标会拒绝覆盖，重复提交前可先查看曲库。验收报告与库索引在运行时生成。

## 代码与依赖

| 位置 | 用途 |
| --- | --- |
| 根目录的 `.cmd` | 登录、启动与停止后端、下载、验收和播放入口 |
| [scripts/](scripts/) | Windows 集成脚本、音频验收和开发检查 |
| [Get-DeploymentPackages.ps1](scripts/Get-DeploymentPackages.ps1) | 记录上游提交、构建产物及 SHA-256 校验值 |

下载器使用 [AppleMusicDecrypt](https://github.com/WorldObservationLog/AppleMusicDecrypt/tree/e1fc954b1dcbe300e2f731e8dc42899d050f22e2)，账号后端使用 [wrapper-lite](https://github.com/SyngUp/wrapper/tree/e51e370a6b0660ed9d722fff1add079098aeb935)。本地验收和播放使用 FFmpeg、ffprobe 和 ffplay。安装包、账号会话、音频文件与运行报告保存在使用者自己的机器上。
