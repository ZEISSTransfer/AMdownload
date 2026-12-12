# Changelog

All notable changes to **AMdownload** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) once tagged releases begin.

## [Unreleased]

### Added
- Stage 1 single-entry pipeline and fault-tolerance foundation (`scripts/pipeline.py`, `scripts/pipeline_source.py`, `scripts/task_store.py`, `scripts/library_index.py`, `scripts/workspace_lock.py`):
  - Chains source QA, strict ALAC download into isolated per-task staging (`staging/.tasks/<task_id>/`), `ffprobe` + full `ffmpeg` decode verification, library import, independent per-task records (`reports/tasks/<task_id>.json`), resumable `--retry`, and path-validated Windows Explorer folder opening under `Start-AMdownload.cmd`.
  - Enforces strict task isolation so new submissions never scan or modify leftover staged files from earlier tasks.
  - Adds write-ahead pending-import journaling (`reports/validation/pending-index.json`) with prior-entry conflict checks so interrupted index or sidecar transfers recover offline without clobbering newer entries while remaining compatible with existing Stage 0 flat `reports/library-index.json` files.
  - Adds cross-session Windows byte-range workspace locks (`scripts/workspace_lock.py`) and supervisor-identity-verified backend lifecycle ownership (`scripts/backend.py`) to prevent concurrent index races or accidental shutdown of another window's backend.
- Offline end-to-end pipeline and pinned upstream adapter regression suites (`scripts/verify_stage1_pipeline.py` with 28 cases and `scripts/verify_stage1_adapter.py` with 4 cases), plus expanded fault-tolerance coverage in `scripts/verify_synthetic_library.py` (16 cases).
- Account-free synthetic library regression (`scripts/verify_synthetic_library.py`) covering two ALAC import tiers, muted offline playback, quarantine, and overwrite protection in an isolated D-drive directory.
- Rewritten bilingual documentation (`README.md` in English as primary, `README.zh-CN.md` in Simplified Chinese) with architecture diagram, security model, troubleshooting notes, and project roadmap.
- GNU Affero General Public License v3.0 (`LICENSE`).
- Open-source community files (`CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`, and GitHub Issue / Pull Request templates).

### Changed
- Routed `Start-AMdownload.cmd`, `scripts/Start-AMdownload.ps1`, and `scripts/launch.py` default entry points to the single-entry pipeline (`run` / `retry` / `tasks` / `open`), retaining the pinned upstream TUI behind `launch.py tui` / `Start-AMdownload.ps1 -Tui` (`-Legacy`) and preserving `Play-Library.cmd` and `Validate-And-Import.cmd`.
- Enabled Python UTF-8 mode (`-X utf8`) and stream reconfiguration across root `.cmd` / `.ps1` launchers and `scripts/project_paths.py` so redirected CLI output on Chinese Windows handles Unicode metadata cleanly.
- Renamed the default downloader config template to `config/downloader.toml` and updated setup output messaging accordingly.
- Sharpened project positioning, tool-selection guidance, and near-term roadmap in `README.md` and `README.zh-CN.md` to focus on Docker-free Windows ALAC archival and strict full-decode verification.

### Fixed
- Prevented missing or abnormally exiting `ffmpeg`/`ffprobe` binaries, missing/inconsistent source QA references, and destination conflicts from falsely quarantining valid staged audio; only concrete media defects move to `quarantine/`.
- Routed task-owned staged files and pending-index recovery records in standalone `Validate-And-Import.cmd` / `scripts/validate_audio.py` through their owning task checkpoints instead of global lookup fallbacks.
- Added log redaction, disabled log export, and blocked out-of-scope music-video writes in the diagnostic upstream UI (`scripts/music_runtime.py`), and ensured repeated `UpstreamSession` lifecycles close and evict cached `Decryptor` singletons cleanly.
- Smoke checks now record backend readiness and acceleration and verify account status for signed-in and unauthenticated sessions.
- Quarantine checks and validation reports now create missing parent directories for fresh project roots.
- Restored clean Windows setup for AppleMusicDecrypt using a verified source commit, standalone WinPython 3.12.10, and hash-locked dependencies. Setup continues to reuse working installations and verified legacy bundles. Source installs use the separate `wrapper-lite` backend for QEMU.

## [0.1.0] - 2026-12-02

### Added
- Reproducible Windows x64 deployment workflow (`scripts/Setup-AMdownload.ps1`) with SHA-256 verification and safe archive extraction for pinned `AppleMusicDecrypt` and `wrapper-lite` builds.
- Local QEMU-backed account service controller (`scripts/backend.py`, `scripts/login_transport.py`, `scripts/service_control.py`) with:
  - Patched initramfs keeping login arguments and 2FA codes strictly in guest RAM (never persisted to host logs or command-line arguments).
  - Automatic WHPX acceleration with TCG fallback and graceful guest disk sync/unmount on shutdown.
  - Loopback-only HTTP binding (`127.0.0.1:12340`).
- Staging-first download workflow and standalone audio validation & import pipeline (`scripts/validate_audio.py`, `scripts/music_qa.py`):
  - Queries catalog metadata and available ALAC stream specifications from the active Apple Music CN session.
  - Verifies container/stream metadata via `ffprobe` and performs strict full-track decoding via `ffmpeg -xerror -err_detect explode`.
  - Moves verified tracks (with lyrics and cover art) into `library/`, verifies pre-/post-move SHA-256 digests, and records entries in `reports/library-index.json`.
  - Isolates failed or corrupt files into `quarantine/` without overwriting existing library files.
- Double-click `.cmd` launchers for login, backend lifecycle, downloading, validation/import, and offline local playback (`Play-Library.cmd`).
- Project-relative path resolution (`scripts/project_paths.py`) and configurable external FFmpeg lookup (`AMDOWNLOAD_FFMPEG_BIN` or `PATH`).
- Development and verification utilities (`smoke_check.py`, `check_quarantine.py`, `check_no_alac.py`, `playback_check.py`, and login transport probes).
