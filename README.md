<div align="center">

# AMdownload

**Lightweight, quick-to-deploy Apple Music ALAC lossless downloader for Windows, with full-track FFmpeg verification.**

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%20x64-0078D6.svg)](#prerequisites)
[![Audio](https://img.shields.io/badge/Audio-ALAC%20up%20to%2024--bit%2F192kHz-FA243C.svg)](#key-features)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-9.0.2%20Baseline-007808.svg)](#prerequisites)

**English** | [简体中文](README.zh-CN.md)

</div>

---

## Overview

**AMdownload** integrates [AppleMusicDecrypt](https://github.com/WorldObservationLog/AppleMusicDecrypt/tree/e1fc954b1dcbe300e2f731e8dc42899d050f22e2), the local QEMU-hosted [wrapper-lite](https://github.com/SyngUp/wrapper/tree/e51e370a6b0660ed9d722fff1add079098aeb935) account backend, and an **FFmpeg**-based verification pipeline into a reproducible Windows workflow for archiving **true ALAC lossless audio** (up to 24-bit / 192 kHz).

AMdownload focuses on two specific pain points on Windows:
1. **Lower setup friction for ALAC on Windows x64**: No Docker Desktop or WSL2 required—a single bootstrap script prepares the local QEMU backend and isolated Python environment from verified upstream archives. [Current installation requirements](#3-run-initial-setup)
2. **Verifiable archival over blind downloading**: Every track lands in `staging/` first, is checked against catalog metadata and source ALAC stream specifications (with no silent lossy fallback), undergoes a strict full-track FFmpeg decode to confirm zero corruption, and only then moves into `library/` with a local index record.

---

## Who This Is For (and When to Use Something Else)

**AMdownload is a good fit if you:**
- Use **Windows (x64)** and want **true Apple Music ALAC lossless** without installing Docker Desktop, configuring WSL2, or manually building a `wrapper` container.
- Care about **actual specs and library integrity**: you want verified ALAC specs without silent downgrades, full-track decode verification, and no overwriting of existing files in your main library. Each track result reports measured ALAC specs, edition cues, catalog/account region provenance, and deduplication or partial-album status.

**Consider another tool instead if you:**
- Primarily want **AAC, Dolby Atmos, or Music Videos**, need **macOS / Linux / Docker** support, or want a mature all-in-one graphical desktop client today. Community tools such as [gamdl](https://github.com/glomatico/gamdl), [wenfeng110402/AppleMusic-Downloader](https://github.com/wenfeng110402/AppleMusic-Downloader), and [Casper-Feehily/AppleMusic-Downloader-enhanced](https://github.com/Casper-Feehily/AppleMusic-Downloader-enhanced) (which also supports ALAC via a self-hosted `wrapper-v2` Docker container) are better suited for those workflows.

---

## Key Features

- **Pinned, Docker-Free Windows Setup**: A single PowerShell setup script fetches and SHA-256 verifies pinned upstream Windows packages, extracts them with path-traversal guards, isolates project caches, and renders your local downloader configuration—no Docker Desktop, WSL2, or manual Python installation needed.
- **Privacy-Focused Local Account Backend**: Runs `wrapper-lite` inside a local QEMU VM bound strictly to `127.0.0.1:12340`. A patched initramfs keeps login arguments and 6-digit 2FA codes strictly in guest RAM (never written to host logs or command-line arguments). Supports Windows Hypervisor Platform (WHPX) with automatic TCG fallback and clean disk sync/unmount on shutdown.
- **Staging-First Verification & Library Import**:
  - Downloads go to `staging/` first so partial or unverified files never pollute your collection.
  - Before import, AMdownload queries source catalog metadata and available ALAC stream specs, inspects the file via `ffprobe` (codec, sample rate, effective bit depth, channels, duration), and runs `ffmpeg -xerror -err_detect explode` across the entire track—with no silent fallback to lossy audio.
  - Verified files (along with `.lrc` lyrics and album cover art) are moved to `library/`, re-hashed (SHA-256) to verify zero corruption during move, and recorded in `reports/library-index.json`. Failed files are isolated into `quarantine/` without ever overwriting existing library entries.
- **Decoupled Offline Playback**: AMdownload focuses on archival rather than building a full music player. Imported tracks can be played with the backend completely stopped via your preferred local player (e.g., foobar2000, MusicBee) or the temporary `Play-Library.cmd` menu.

---

## Workflow

```mermaid
flowchart LR
    A[Setup-AMdownload.ps1<br/>Fetch & verify pinned builds] --> B[Login-AMdownload.cmd<br/>Local QEMU login & 2FA]
    B --> C[Start-AMdownload.cmd<br/>Single-entry pipeline]
    C --> Q[Source QA + library lookup]
    Q -->|Verified song ID and ALAC tier| I
    Q -->|Strict ALAC to per-task staging| D[ffprobe + full decode]
    D -->|Verified PCM duplicate| I
    D -->|All checks passed| E[(library/ + library-index.json<br/>+ reports/tasks/&lt;task_id&gt;.json)]
    D -->|Tool / lookup / index error| F[(Retained for retry<br/>--retry &lt;task_id&gt;)]
    D -->|Audio defect| G[(quarantine/)]
    D -->|Path, PCM or index conflict| H[needs_review<br/>no overwrite]
    E --> I[Open destination folder<br/>or Play-Library.cmd]
```

---

## Current Scope & Limitations

- **OS**: Windows 10 / 11 (x64).
- **Region**: Runtime lookups use the signed-in account's reported regions and support cross-region share links. Offline regression and live **Apple Music Mainland China (`cn`)** single-track and cross-region three-case regression passed on 2026-12-13; live whole-album regression and non-CN account login, restart recovery, and import remain pending.
- **Audio Format**: Strictly downloads highest available **ALAC** (up to 24-bit / 192 kHz, no lossy fallback or automatic repair), alongside embedded metadata, `.lrc` lyrics (with translations/pronunciations), and high-resolution JPG cover art.
- **Interface**: Single-entry CLI and interactive launcher (`Start-AMdownload.cmd`) chaining source QA, strict ALAC download, full-track decode verification, library import, resumable retry, and optional Explorer folder opening. The upstream TUI (`launch.py tui` / `Start-AMdownload.ps1 -Tui`), standalone `Validate-And-Import.cmd`, and `Play-Library.cmd` remain available for diagnostics and legacy staging. Existing library files are never overwritten.

---

## Prerequisites

| Requirement | Details |
| --- | --- |
| **OS** | Windows 10 / 11 x64 (WHPX recommended for fast VM boot; automatically falls back to TCG emulation if unavailable) |
| **FFmpeg** | External Windows build containing `ffmpeg.exe`, `ffprobe.exe`, and `ffplay.exe` (tested baseline: **FFmpeg 9.0.2**), added to `PATH` or configured via `AMDOWNLOAD_FFMPEG_BIN` |
| **Python** | Setup installs pinned standalone WinPython 3.12.10 into `app/amd-e1fc954b1dcb/.venv` or reuses a verified legacy bundle. |
| **Subscription** | An active Apple Music CN subscription capable of receiving 2FA verification codes |

---

## Quick Start

### 1. Clone into a Private Writable Directory

Account session state (`data.img`) is stored inside your local project directory—clone into a private folder owned by your Windows user:

```powershell
git clone https://github.com/ZEISSTransfer/AMdownload.git
cd AMdownload
```

### 2. Configure FFmpeg

Install a Windows FFmpeg build (baseline 9.0.2) that includes `ffmpeg.exe`, `ffprobe.exe`, and `ffplay.exe`, then either add its `bin` folder to your `PATH` or set the `AMDOWNLOAD_FFMPEG_BIN` user environment variable:

```powershell
[Environment]::SetEnvironmentVariable("AMDOWNLOAD_FFMPEG_BIN", "D:\Tools\ffmpeg\bin", "User")
```

*(Reopen PowerShell after setting the environment variable.)*

### 3. Run Initial Setup

Run setup from the project root in PowerShell.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Setup-AMdownload.ps1
```

On a fresh install, setup verifies each file in the pinned AppleMusicDecrypt source archive (`e1fc954b1dcb`), unpacks standalone WinPython 3.12.10, and checks SHA-256 hashes when installing pinned Python dependencies. No manual Python installation is needed. `wrapper-lite` remains a separate pinned dependency and supplies QEMU. Its current artifact expires on 2027-02-05.

Setup then renders `config.toml` from the template, patches the local guest initramfs, and creates local working directories. [Default configuration template](config/downloader.toml)

- **Re-running setup** preserves working installations and the account disk. If you manually edited `app/.../config.toml`, move it aside before re-running to regenerate it from the template.
- **Cached packages** are automatically reused after verification. The legacy bundle is `packages/AppleMusicDecrypt-e1fc954b1dcb-Windows.zip`. Use `-AppleMusicDecryptMode Source` to select the source packages or `-AppleMusicDecryptMode Legacy` to require the verified legacy bundle.
- **Setup failures** report the affected archive or Python step. Check the retained `.partial` file for download failures and `logs/setup-applemusicdecrypt-*.log` for Python installation and import details.

### 4. Daily Usage

1. **Sign In**: Double-click `Login-AMdownload.cmd` and complete Apple ID + 6-digit 2FA authentication in the local terminal window.
2. **Download, Verify & Import (Single Entry)**: Double-click `Start-AMdownload.cmd` (or pass a share URL directly on the command line):
   - Paste an Apple Music song, album, or playlist share link. AMdownload queries source specs, downloads strict ALAC into an isolated per-task staging directory (`staging/.tasks/<task_id>/`), runs `ffprobe` + full `ffmpeg` decode verification, imports passed tracks into `library/`, updates `reports/library-index.json`, and saves an independent task record at `reports/tasks/<task_id>.json`.
   - Each submission processes only its own audio. The summary may count other staged files.
   - A verified match on song ID and measured ALAC tier skips the download. Missing files can be downloaded again. The first tier uses the song ID as its index key. Additional tiers use `<song_id>::<codec_id>` and need distinct paths. A staged copy must pass validation and match the library file's decoded PCM SHA-256 before cleanup removes its lyrics and audio. PCM and path conflicts keep the staged file for review.
   - A partial album receipt shows counts such as `Completed 9/10 audio tracks`. Retry processes only the tracks listed as retryable. An AAC-only track remains listed as missing.
   - Verified artwork can be reused across processes via a canonical cover source-key hash (normalizing Apple image CDN host shards without persisting URLs) paired with index-backed SHA-256, JPEG/PNG structure, and audio-integrity checks. Missing, modified, or damaged local artwork falls back to an anonymous HTTPS fetch (without catalog credentials) to embed official artwork in the new track without overwriting any existing library cover; missing covers are still archived.
   - Shared covers wait until retries finish. A folder with remaining audio, a pending import or a track under review keeps its covers. Otherwise, AMdownload archives missing covers alongside imported tracks without replacing existing artwork, recording `archived_to_library` for covers newly written by the task and `kept_existing_library_cover` when existing library artwork was preserved. A folder with cleaned duplicates and no imports can discard its staged covers (`cleaned_after_duplicate`), while a folder with only quarantined tracks keeps them in staging. Completed tasks with no pending records or leftover files automatically prune their empty `staging/.tasks/<task_id>/` workspace.
   - A track result shows the artist, title, album, edition cues and order when available. The audio specification is marked `source` before measurement and `measured` after probing or verifying an indexed file. File tags, embedded and sidecar artwork and lyrics, and advisory warnings accompany validated imports. A library hit shows the incoming catalog labels and the existing file's own labels, order and assets without changing the file or index.
   - Results distinguish the link storefront, signed-in regions, queried catalog and verified availability. These regions provide no evidence of recording master origin. Language evidence is marked as a response header, an inferred catalog default or unknown. A request for `ja-JP` with only `ja` listed does not establish fallback. Failed track lookups retain the failed stage, region checks and any catalog preview already received.
   - Task records retain identifiers for retry and omit share and media URLs. Pass `--language ja` with a new link to override the configured language. Retries keep the original request. If a refreshed reference changes the staged track's title or tier, validation pauses for the original reference.
   - Enter `o` / `open` or pass `--open-folder` to reveal imported or reused files in Windows Explorer, including completed tracks from partial albums.
   - If FFmpeg/ffprobe is missing/crashes, catalog lookup fails transiently, or writing the index/sidecar fails after move, AMdownload retains the file with an actionable retry command (`retry` in interactive mode or `Start-AMdownload.cmd --retry <task_id>`). Actual corrupt or non-ALAC files are moved to `quarantine/`.
   - Type `exit` when finished so a backend started by this window shuts down cleanly (an already-running backend is left running).
3. **Play Locally or Troubleshoot**: Open the imported folder directly in your preferred audio player, or double-click `Play-Library.cmd` to test offline playback via `ffplay`. `Validate-And-Import.cmd` remains available for standalone staging recovery, and `scripts/Start-AMdownload.ps1 -Tui` (or `-Legacy`) opens the pinned upstream diagnostic UI with redacted logs.

---

## Entry Points & Project Layout

### Root Launchers

| Launcher | Purpose |
| --- | --- |
| `Login-AMdownload.cmd` | Local interactive login + 2FA and session verification |
| `Start-AMdownload.cmd` | Single-entry interactive/CLI pipeline: source QA, strict ALAC download, full decode, import, retry (`--retry`), and folder opening (`--open-folder`) |
| `Validate-And-Import.cmd` | Standalone validator/importer for legacy `staging/` files and task-owned pending checkpoints |
| `Play-Library.cmd` | Offline menu for playing validated tracks via `ffplay` |
| `Start-Backend.cmd` / `Stop-Backend.cmd` | Manually start or cleanly stop the local QEMU backend |

### Development Checks

Run the account-free offline regression suites from the repository root with the backend stopped:

```powershell
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\scripts\verify_synthetic_library.py
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\scripts\verify_stage1_pipeline.py
.\app\amd-e1fc954b1dcb\.venv\python.exe -X utf8 -B .\scripts\verify_stage1_adapter.py
```

- `scripts/verify_synthetic_library.py` (20 cases) checks strict standalone validation, PCM duplicate cleanup, tier coexistence and muted playback, quarantine and overwrite protection, interrupted import recovery, and the five-key Stage 0 index in an isolated D-drive directory under `tmp/`.
- `scripts/verify_stage1_pipeline.py` (51 top-level cases, including the adapter subprocess) checks isolated receipts, verified library reuse and reacquisition, PCM conflicts, second-tier recovery, cover source-key/structure/privacy rules, crash-recoverable cover copy/finalization journals and report refresh, empty task-staging pruning, 9/10 completion and selective retry, Explorer targets, and path/redaction boundaries.
- `scripts/verify_stage1_adapter.py` (16 cases) uses mocked HTTP with the real pinned upstream adapter. It checks catalog and session handling, cross-process and in-process cover reuse (including CDN shard normalization, anonymous cover transport, concurrent coalescing, local damage/tamper fallback without overwrite, PNG embedding, track-specific/playlist artwork separation, legacy index fallback, and file-scope boundaries), rejection of staged AAC and wrong-tier ALAC as existing downloads, sibling staged-path protection, album sidecar failures, cross-region lookups, and diagnostic UI redaction and file scope.

The offline cross-region regression uses synthetic 96 kHz/24-bit ALAC and mocked catalog responses. JP《光》 and US《Hikari》 reuse one CN file with independent receipts, both before download and after staged PCM comparison. US《赤黑断龙》 covers a missing US catalog entry, CN unavailability, rate limiting, service failure and timeout. Live CN-account cross-region three-case regression passed on 2026-12-13; live whole-album regression and non-CN account verification remain pending.

With the bundled Python, standalone QA accepts `scripts/music_qa.py --storefront JP --language ja <song_id>`. Without an override it uses the first signed-in region and prefers the configured language. For legacy staged files, `validate_audio.py` accepts these options with `--fetch-quality`. Task-owned files use their saved task settings. Standalone imports retain the five-key Stage 0 index entries and all 14 strict checks.

`scripts/smoke_check.py` records backend readiness and acceleration and verifies the downloader's account status for both signed-in and unauthenticated sessions. `scripts/check_quarantine.py` can verify invalid-container quarantine in a fresh project root.

### Repository & Runtime Layout

```text
AMdownload/
├── *.cmd                             # Root double-click launchers
├── config/
│   ├── applemusicdecrypt-source.sha256     # Pinned source file hashes
│   ├── applemusicdecrypt-requirements.lock.txt # Pinned Windows Python dependencies and hashes
│   └── downloader.toml               # Default config template (renders @STAGING@ on setup)
├── scripts/
│   ├── Setup-AMdownload.ps1          # One-command Windows bootstrap
│   ├── Get-DeploymentPackages.ps1    # Download and verify pinned deployment packages
│   ├── DeploymentPackages.ps1        # Package pins and shared archive verification
│   ├── Expand-DeploymentPackages.ps1 # Path-safe archive extraction
│   ├── prepare.py                    # Local config rendering & guest initramfs patching
│   ├── project_paths.py              # Project-relative paths, scoped() path guard & FFmpeg resolution
│   ├── launch.py                     # Unified launcher (run/retry/tasks/open/tui) & backend lifecycle
│   ├── pipeline.py                   # Single-entry orchestrator, selective retry & Explorer folder opener
│   ├── pipeline_source.py            # Share URL parser & lazy pinned AppleMusicDecrypt adapter
│   ├── catalog_metadata.py           # Storefront languages, editions, and source provenance
│   ├── task_store.py                 # Independent per-task records & single-instance RunLock
│   ├── library_index.py              # Atomic Stage 0-compatible library index & pending-import journal
│   ├── workspace_lock.py             # Cross-session Windows byte-range lock helper
│   ├── backend.py                    # QEMU daemon, WHPX/TCG fallback, ownership guards & clean shutdown
│   ├── login_transport.py            # Guest-RAM 2FA relay transport
│   ├── service_control.py            # Bounded guest service termination helper
│   ├── validate_audio.py             # ffprobe spec check, full FFmpeg decode, quarantine & import recovery
│   ├── music_qa.py                   # Catalog & source stream spec lookup (no signed URLs saved)
│   ├── music_runtime.py              # Headless upstream runtime bridge & redacted diagnostic UI
│   ├── play_library.py               # Local offline playback menu
│   └── verify_*.py / smoke_check.py  # Offline regression suites, smoke checks, quarantine & login probes
│
│  Generated locally at runtime (strictly excluded via .gitignore):
├── app/                              # Unpacked AppleMusicDecrypt runtime & bundled Python
├── backend/                          # Unpacked wrapper-lite, QEMU & local session disk (data.img)
├── packages/                         # Cached, SHA-256-verified upstream ZIP archives
├── staging/                          # Pre-validation staging area (including per-task .tasks/<task_id>/)
├── library/                          # Verified local lossless library
├── quarantine/                       # Isolated failed or corrupt files
├── reports/                          # Version lock, library-index.json, tasks/<task_id>.json & validation runs
└── state/ & logs/ & cache/ & tmp/    # Local control pipes, redacted logs & isolated caches
```

---

## Security & Privacy

See [SECURITY.md](SECURITY.md) for the full security model. In short:
- Credentials and 2FA codes stay strictly in QEMU guest RAM and are never written to host logs or command lines.
- The local backend binds exclusively to `127.0.0.1:12340`.
- `ffprobe`, `ffmpeg`, and `ffplay` run with `-protocol_whitelist file,pipe`.
- Never share a signed-in local working directory, as `backend/.../qemu/data.img` contains your personal session state.

---

## Roadmap

AMdownload is intentionally focused on **strict ALAC archival on Windows** rather than trying to become an all-in-one multi-format downloader or built-in music player. Near-term work focuses on completing a clean, single-submission archival loop ready for first-round real-world trials:

- [x] **Single-Entry Pipeline & Fault Tolerance**: Combined source QA, strict ALAC download, full-track decode verification, library import, independent per-task records, resumable retry (missing tools, lookup failures, interrupted index/sidecar updates), cross-session locking, and Explorer folder opening into `Start-AMdownload.cmd`, while retaining `Play-Library.cmd` and the redacted diagnostic TUI. Verified offline and on live CN single-track runs.
- [x] **Metadata and Cross-Region Provenance**: Track results and pipeline index entries include editions, order, file tags, assets, and region/language evidence. Login and lookup use the account's reported regions. Verified offline and on live CN cross-region runs.
- [x] **Deduplication, Album Finalization & CN Cross-Region Regression**: Covers same-ID/tier library reuse, staged AAC/wrong-tier rejection, PCM duplicate verification and cleanup, tier coexistence, deferred shared artwork finalization, partial album completion (9/10 missing-track vs. retryable reporting), offline cross-region regression, and live CN-account three-case verification (2026-12-13).
- [x] **Cross-Process Same-Album Cover Reuse & Receipt Refinement**: Reuse verified existing library artwork across processes via canonical source-key hashing, anonymous network fallback, and index-backed SHA-256/structure/audio checks (without persisting URLs or overwriting existing covers); distinguish newly archived (`archived_to_library`) vs. preserved (`kept_existing_library_cover`) covers in task receipts; record per-track `cover_acquisition` and optional `cover_source`; and prune empty completed task staging directories. Verified offline.
- [ ] **Live Whole-Album & Incremental Album Track Regression**: Verify full-album submission, in-process artwork caching, and zero-request cover reuse when appending tracks to an existing album on a live CN account.
- [ ] **CLI Output Polish, Quick-Start Onboarding & First-Round Trial**: Refine human-facing CLI output, tighten end-to-end setup/2FA/troubleshooting docs, and run first-round external trials.
- [ ] **Non-CN Live Account Verification & `wrapper-lite` Fallback**: Verify non-CN login, restart recovery, and import when an account is available, and validate a `wrapper-lite` fallback before the pinned artifact expires on 2027-02-05 (retaining the verified local cache in the meantime).

*Deferred until after first-round trial feedback*: further capabilities—such as bit-verified lossless ALAC → FLAC export for non-ALAC players/DAPs, batch auditing of existing local libraries, or a minimal graphical wrapper—will be scoped only where real usage warrants them.

---

## Upstream Projects & Acknowledgments

| Component | Repository | Pinned Revision / Baseline | License |
| --- | --- | --- | --- |
| **AppleMusicDecrypt** | [WorldObservationLog/AppleMusicDecrypt](https://github.com/WorldObservationLog/AppleMusicDecrypt/tree/e1fc954b1dcbe300e2f731e8dc42899d050f22e2) | `e1fc954b1dcb` | AGPL-3.0 |
| **WinPython** | [winpython/winpython](https://github.com/winpython/winpython/releases/tag/16.6.20250620final) | `16.6.20250620final` / Python 3.12.10 | MIT |
| **wrapper-lite** | [SyngUp/wrapper](https://github.com/SyngUp/wrapper/tree/e51e370a6b0660ed9d722fff1add079098aeb935) *(formerly WorldObservationLog/wrapper)* | `e51e370a6b06` | MIT |
| **FFmpeg** | [FFmpeg](https://ffmpeg.org/) (`ffmpeg` / `ffprobe` / `ffplay`) | 9.0.2 baseline (external) | LGPL / GPL |

Upstream commits, release tags, artifact IDs, and archive SHA-256 digests are pinned in [scripts/DeploymentPackages.ps1](scripts/DeploymentPackages.ps1). The source file and Python dependency hashes are recorded in [config/applemusicdecrypt-source.sha256](config/applemusicdecrypt-source.sha256) and [config/applemusicdecrypt-requirements.lock.txt](config/applemusicdecrypt-requirements.lock.txt).

---

## Contributing

Issues and pull requests are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md) before submitting, and make sure no personal credentials, `data.img` files, or copyrighted media are ever included.

---

## License & Disclaimer

- Licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** — see [LICENSE](LICENSE).
- **Disclaimer**: This repository only contains Windows integration scripts, local backend control utilities, and audio verification tools. It does **not** host or distribute copyrighted media, DRM keys, or proprietary Apple binaries. Use this tool strictly for personal archival and educational purposes with a valid Apple Music subscription, in compliance with applicable laws and the [Apple Media Services Terms and Conditions](https://www.apple.com/legal/internet-services/itunes/).
