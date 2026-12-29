# Changelog

All notable changes to **AMdownload** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) once tagged releases begin.

## [Unreleased]

### Added
- The default interactive CLI now shows single tracks, albums and playlists with a persistent command line, live transfer metrics and per-track results. F2 toggles the mini view and F3 toggles details without clearing a draft. Links, retries and folder requests run one at a time.
- English controls preserve catalog titles and artist names. The CLI uses native terminal colors until artwork arrives. Compatible Windows Terminal sessions display up to 320×320 Sixel artwork. The preview reuses existing cover data.
- Setup installs isolated, hash-pinned UI dependencies. Existing installations can run `scripts/Install-CliUI.ps1 -Download`. Set `AMDOWNLOAD_UI=0` for the original prompt. One-shot commands, JSON output and upstream diagnostic modes keep their previous behavior.
- Offline UI tests and a synthetic Windows Terminal preview are documented in [CONTRIBUTING.md](CONTRIBUTING.md).
- Single-entry pipeline and fault-tolerance foundation (`scripts/pipeline.py`, `scripts/pipeline_source.py`, `scripts/task_store.py`, `scripts/library_index.py`, `scripts/workspace_lock.py`):
  - Chains source QA, strict ALAC download into isolated per-task staging (`staging/.tasks/<task_id>/`), `ffprobe` + full `ffmpeg` decode verification, library import, independent per-task records (`reports/tasks/<task_id>.json`), resumable `--retry`, and path-validated Windows Explorer folder opening under `Start-AMdownload.cmd`.
  - Limits validation and import to the owning task. The summary counts other staged audio files separately.
  - Adds write-ahead pending-import journaling (`reports/validation/pending-index.json`) with prior-entry conflict checks so interrupted index or sidecar transfers recover offline without clobbering newer entries while remaining compatible with existing flat `reports/library-index.json` files.
  - Adds cross-session Windows byte-range workspace locks (`scripts/workspace_lock.py`) and supervisor-identity-verified backend lifecycle ownership (`scripts/backend.py`) to prevent concurrent index races or accidental shutdown of another window's backend.
- Track results and pipeline imports now retain catalog editions and order, measured ALAC format, MP4 tags, embedded and sidecar cover and lyrics status, and advisory tag warnings. Existing five-key standalone index entries can surface file tags and assets through read-only inspection.
- Verified library reuse by song ID and measured ALAC tier. Missing files can be reacquired. Staged copies are cleaned only after a full PCM SHA-256 match, and conflicts retain the staged audio for review. Distinct tiers can coexist in the backward-compatible flat index and recover independently from interrupted imports.
- Task receipts and summaries report completed audio counts and group missing tracks by retryability. Shared album covers remain staged during retries and are finalized once the folder is clear and its tracks have settled, recording per-cover `archived_to_library`, `kept_existing_library_cover`, or `cleaned_after_duplicate` actions and pruning empty completed task staging workspaces (`staging/.tasks/<task_id>/`).
- Cross-process verified cover reuse (`scripts/catalog_metadata.py`, `scripts/library_index.py`, `scripts/pipeline_source.py`, `scripts/validate_audio.py`, `scripts/pipeline.py`):
  - Computes URL-free canonical cover source-key hashes (normalizing Apple `is[0-9]+(-ssl)?.mzstatic.com` CDN host shards) and validates JPEG/PNG structure, SHA-256, single-link file identity, and indexed audio integrity before reusing library artwork across processes (zero duplicate image GETs on verified matches).
  - Binds optional `cover_source` on main-pipeline `library-index.json` entries only when `cover_acquisition`, embedded MP4 `covr` bytes, and the library `cover.<ext>` file digest all match (preserving the five-key standalone index), records sanitized `cover_acquisition` on track receipts, and falls back to anonymous (no-Authorization) HTTPS fetches with in-flight coalescing and bounded session caching without ever overwriting existing library artwork.
  - Persists cross-attempt cover copy history and pre-copy/pre-unlink checkpoints so interrupted imports and delayed cover finalization recover accurately and refresh the latest validation report alongside task and index records.
- Account-free offline regression suites under `tests/` (`verify_synthetic_library.py`, `verify_pipeline.py`, `verify_adapter.py`) covering PCM duplicate cleanup, cross-tier playback and overwrite protection, staged AAC and wrong-tier rejection, selective album retries, cross-process and in-process cover reuse, anonymous cover transport, local cover damage/tamper fallback, crash-recoverable cover finalization, empty staging cleanup, and cross-region lookup/reuse/error handling with synthetic fixtures.
- Rewritten bilingual documentation (`README.md` in English as primary, `README.zh-CN.md` in Simplified Chinese) with architecture diagram, security model, troubleshooting notes, and project roadmap.
- GNU Affero General Public License v3.0 (`LICENSE`).
- Open-source community files (`CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`, and GitHub Issue / Pull Request templates).

### Changed
- Routed `Start-AMdownload.cmd`, `scripts/Start-AMdownload.ps1`, and `scripts/launch.py` default entry points to the single-entry pipeline (`run` / `retry` / `tasks` / `open`), retaining the pinned upstream TUI behind `launch.py tui` / `Start-AMdownload.ps1 -Tui` (`-Legacy`) and preserving `Play-Library.cmd` and `Validate-And-Import.cmd`.
- Enabled Python UTF-8 mode (`-X utf8`) and stream reconfiguration across root `.cmd` / `.ps1` launchers and `scripts/project_paths.py` so redirected CLI output on Chinese Windows handles Unicode metadata cleanly.
- Login, QA and download diagnostics use reported account regions in place of fixed CN checks. Standalone QA and validation lookups accept `--storefront` and `--language`, and cross-region lookups distinguish link-catalog absence, account-region absence and retryable failures.
- Renamed the default downloader config template to `config/downloader.toml` and updated setup output messaging accordingly.
- Sharpened project positioning, tool-selection guidance, and near-term roadmap in `README.md` and `README.zh-CN.md` to focus on Docker-free Windows ALAC archival and strict full-decode verification.

### Fixed
- Prevented missing or abnormally exiting `ffmpeg`/`ffprobe` binaries, missing/inconsistent source QA references, and destination conflicts from falsely quarantining valid staged audio; only concrete media defects move to `quarantine/`.
- Routed task-owned staged files and pending-index recovery records in standalone `Validate-And-Import.cmd` / `scripts/validate_audio.py` through their owning task checkpoints instead of global lookup fallbacks.
- Recovery checks for stale index entries before transferring sidecars and retries failed asset updates without losing the committed audio location. Standalone imports keep the five-key index format.
- Isolated response-language evidence across overlapping queries. Failed account checks retain link-catalog previews, and summaries distinguish source specifications from measured audio and existing file order from incoming catalog order.
- Removed public share URLs from task records and listings. Retry uses saved identifiers. Redacted titles retain a digest for exact validation.
- Reject inconsistent tier keys, duplicate JSON fields, and conflicting journal replays; prevent a modified unrelated tier from blocking verified reuse of an intact coexisting tier. Duplicate receipts retain incoming catalog evidence and describe the existing library artifact. Late album artwork refreshes task and index assets and warnings.
- Hardened `scripts/play_library.py`, `scripts/playback_check.py`, `scripts/project_paths.py`, and `scripts/music_runtime.py` with stricter path-scope/junction checks, shared index/digest verification, `-protocol_whitelist file,pipe` playback tool handling, staged AAC/wrong-tier rejection, sibling staged-path protection, and `MP4Cover.FORMAT_PNG` tagging when embedding valid PNG cover art.
- Prevented cover network fetches from sending catalog `Authorization` headers or leaking raw/camelCase cover URL keys into reports, isolated multi-track shared-staging cover archiving against cross-track overwrites, and extended default `--retry` discovery to recover tasks left with incomplete cover finalization.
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
- Development and verification utilities for environment smoke checks, controlled quarantine validation, and offline playback checks.
