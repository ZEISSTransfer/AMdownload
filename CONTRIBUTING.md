# 参与贡献 / Contributing to AMdownload

感谢你对 **AMdownload** 的关注！无论是提交 Bug 反馈、改进文档、完善脚本，还是协助推进路线图中的新功能，都非常欢迎。

---

## 1. 本地开发环境准备

1. Fork 本仓库并克隆到本地**当前用户的私有可写目录**（Windows 10/11 x64）。
2. 安装外部 FFmpeg（包含 `ffmpeg.exe`、`ffprobe.exe`、`ffplay.exe`，当前基线版本为 FFmpeg 9.0.2），加入 `PATH` 或配置 `AMDOWNLOAD_FFMPEG_BIN`。
3. 在项目根目录执行初始化脚本以展开固定版本的上游运行时与 Python 虚拟环境：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Setup-AMdownload.ps1
```

> **注意**：`app/`、`backend/`、`packages/`、`library/`、`staging/`、`quarantine/`、`state/`、`logs/`、`reports/` 等运行期目录均已由 `.gitignore` 隔离，切勿强制提交（`git add -f`）。

---

## 2. 安全与隐私红线（提交前必查）

由于本项目涉及本地 Apple ID 登录与音频归档，所有 Issue、PR 与代码变更必须严格遵守以下原则：

- **绝不提交个人会话与凭据**：严禁上传 `data.img`、Apple ID 邮箱、密码、2FA 验证码、Bearer Token、签名后的 `m3u8` URL 或个人日志文件。
- **绝不提交受版权保护的媒体文件**：严禁上传 `.m4a`、`.alac`、`.aac`、`.lrc`、`cover.jpg` 等真实音乐或封面素材。
- **绝不写死本机路径**：所有项目目录和工具路径必须通过 [scripts/project_paths.py](scripts/project_paths.py) 动态解析，禁止硬编码盘符或个人用户名路径（如 `D:\...`、`C:\Users\...`）。
- **保持日志脱敏**：新增日志输出不得打印原始凭据、令牌或签名链接。

---

## 3. 代码风格与规范

- **换行符约定**（由 [.gitattributes](.gitattributes) 管理）：
  - `.py`、`.toml`、`.md`、`.yml` 使用 `LF`
  - `.ps1`、`.cmd` 使用 `CRLF`
- **编码格式**：统一使用 `UTF-8`（无 BOM）。
- **配置变更**：如需修改下载器默认配置，请修改模板文件 [config/downloader.toml](config/downloader.toml)，而非直接修改运行生成的 `app/.../config.toml`。
- **上游边界**：尽量在外层 `scripts/` 中封装集成与校验逻辑，避免直接魔改 `app/` 或 `backend/` 解压出的上游目录，以保持可复现性。

---

## 4. 提交前的验证检查

在提交 Pull Request 前，请按改动范围运行相关离线检查（均使用合成测试数据，无需 Apple Music 账号，通过项目内置 Python 运行）：

```powershell
# 1. 无账号离线回归套件（需先关闭本地后端）
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\tests\verify_synthetic_library.py
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\tests\verify_pipeline.py
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\tests\verify_adapter.py

# 2. 配置、依赖与环境路径自检（后端与账号状态冒烟检查）
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\tests\smoke_check.py

# 3. 受控坏文件隔离流程验证（不触碰真实曲库）
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\tests\check_quarantine.py
```

<a id="cli-preview"></a>

### CLI 离线验收

交互界面位于 `scripts/cli_ui/`。修改界面时请保留上游元数据原文，并检查英文控件在窄窗口中的显示。依赖单独安装到 `app/cli-ui-<哈希>/`。变更依赖时同步更新 `config/cli-ui.lock.txt` 和 `scripts/DeploymentPackages.ps1` 中的 `$UiLockHash`。

在项目根目录的 Windows Terminal 中运行以下命令。预览使用合成数据，无需登录，也不会向曲库写入文件。

```powershell
$python = '.\app\amd-e1fc954b1dcb\.venv\python.exe'
& $python -X utf8 -B .\tests\verify_cli_ui.py
& $python -X utf8 -B .\tests\verify_cli_console.py
& $python -X utf8 -B .\tests\preview_cli.py --frames --once
```

- 在最后一条命令末尾加 `--idle` 可只查看初始状态，加 `--single --japanese` 可检查日文单曲。生成的 `tmp/cli-*.png` 是根据应用渲染帧重建的预览图，不含系统窗口边框。
- 用 `--manual` 替换 `--frames --once` 可手动试用。输入草稿后按 F2、F3 检查草稿保留，按 Esc 返回跟随模式。完成后用 `demo` 重放，输入 `exit` 退出。
- 分别检查 80×24 和 120×30 窗口。确认任务结束后回执只出现一次，输入栏恢复终端原色。涉及启动入口时，另测 `AMDOWNLOAD_UI=0`、重定向和 JSON 输出。

提交 PR 时，请在描述中明确说明：
- 本次变更解决的问题或新增的能力；
- 在什么环境下进行了测试（Windows 版本、FFmpeg 版本、是否开启 WHPX、是否涉及真实账号测试）；
- `git status` 确认未包含任何运行期产出或个人隐私文件。

---

## 5. 许可协议说明

本项目采用 **GNU Affero General Public License v3.0 (AGPL-3.0)** 开源。你向本仓库提交的任何贡献将默认按照相同的 [LICENSE](LICENSE) 条款对外授权。
