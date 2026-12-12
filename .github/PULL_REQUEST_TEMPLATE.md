## 变更说明 / Summary

<!-- 请简明说明本次 PR 解决的问题或新增的功能 -->

## 相关 Issue / Related Issue

<!-- 例如：Closes #12 -->

## 验证情况 / Verification

- **测试环境**：Windows 版本 / FFmpeg 版本 / WHPX 或 TCG
- **运行过的检查**：
  - [ ] `prepare.py` / `Setup-AMdownload.ps1`
  - [ ] `verify_synthetic_library.py` / `verify_stage1_pipeline.py` / `verify_stage1_adapter.py`
  - [ ] `smoke_check.py`
  - [ ] `check_quarantine.py`
  - [ ] 其他验证（请在下方说明）

## 提交前自查 / Checklist

- [ ] 未硬编码任何本机盘符或个人路径（统一通过 `scripts/project_paths.py` 解析）
- [ ] 未包含任何个人会话文件（`data.img`）、凭据、Token、日志或受版权保护的音频文件
- [ ] 遵循 `.gitattributes` 的换行符规范（`.py`/`.toml`/`.md` 为 LF，`.ps1`/`.cmd` 为 CRLF）
- [ ] 如涉及用户可见行为或配置模板变化，已同步更新 `README.md` / `README.zh-CN.md` / `CHANGELOG.md`
