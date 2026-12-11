<div align="center">

# AMdownload

**A Windows-native, Docker-free Apple Music ALAC archival workflow with strict full-decode integrity verification and transparent local library indexing.**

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
- Care about **actual specs and library integrity**: you want verified ALAC specs without silent downgrades, full-track decode verification, and no overwriting of existing files in your main library. A single per-track result showing region and edition is planned for the first trial.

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
    B --> C[Start-AMdownload.cmd<br/>AppleMusicDecrypt TUI]
    C -->|Strict highest ALAC| D[(staging/)]
    D --> E[Validate-And-Import.cmd<br/>Source QA + ffprobe + full decode]
    E -->|All checks passed| F[(library/<br/>+ library-index.json)]
    E -->|Source lookup failed| D
    E -->|Integrity check failed| G[(quarantine/)]
    F --> H[Play-Library.cmd<br/>or any local audio player]
```

---

## Current Scope & Limitations

- **OS**: Windows 10 / 11 (x64).
- **Region**: Currently targets active **Apple Music Mainland China (`cn`)** subscriptions.
- **Audio Format**: Strictly downloads highest available **ALAC** (up to 24-bit / 192 kHz, no lossy fallback or automatic repair), alongside embedded metadata, `.lrc` lyrics (with translations/pronunciations), and high-resolution JPG cover art.
- **Interface**: Currently CLI/TUI-driven with separate download and validation entry points. Existing files at the destination path are never overwritten. See the [Roadmap](#roadmap) for upcoming improvements.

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
2. **Download**: Double-click `Start-AMdownload.cmd`. Run `qa <share-url>` to inspect available qualities or `dl <share-url>` to download. Press `F10` once downloads finish so the backend shuts down cleanly.
3. **Validate & Import**: Double-click `Validate-And-Import.cmd` (requires network access for catalog QA). Valid tracks move to `library/`, failed lookups remain in `staging/` for retry, and invalid files move to `quarantine/`.
4. **Play Locally**: Double-click `Play-Library.cmd` to play imported tracks offline, or open `library/` directly in your preferred audio player.

---

## Entry Points & Project Layout

### Root Launchers

| Launcher | Purpose |
| --- | --- |
| `Login-AMdownload.cmd` | Local interactive login + 2FA and session verification |
| `Start-AMdownload.cmd` | Starts the local backend, opens the downloader TUI, and cleanly stops the backend on exit |
| `Validate-And-Import.cmd` | Verifies staged tracks (metadata + `ffprobe` + full `ffmpeg` decode) and imports into `library/` |
| `Play-Library.cmd` | Offline menu for playing validated tracks via `ffplay` |
| `Start-Backend.cmd` / `Stop-Backend.cmd` | Manually start or cleanly stop the local QEMU backend |

### Development Checks

Run the account-free synthetic library regression from the repository root with the backend stopped.

```powershell
.\app\amd-e1fc954b1dcb\.venv\python.exe -B .\scripts\verify_synthetic_library.py
```

The regression uses local FFmpeg to check two ALAC import tiers, muted offline playback, quarantine, and overwrite protection. It prints JSON and uses an isolated directory under `tmp/` on drive D. Use `--work-dir` to select another empty directory on drive D or `--keep-temp` to retain a successful run. Failed runs are retained for diagnosis.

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
│   ├── project_paths.py              # Project-relative paths & FFmpeg resolution
│   ├── launch.py                     # Unified launcher & backend lifecycle orchestration
│   ├── backend.py                    # QEMU daemon, WHPX/TCG fallback & clean guest shutdown
│   ├── login_transport.py            # Guest-RAM 2FA relay transport
│   ├── service_control.py            # Bounded guest service termination helper
│   ├── validate_audio.py             # ffprobe spec check, full FFmpeg decode & import/quarantine engine
│   ├── music_qa.py                   # Catalog & source stream spec lookup (no signed URLs saved)
│   ├── music_runtime.py              # Headless upstream runtime bridge
│   ├── play_library.py               # Local offline playback menu
│   └── smoke_check.py, etc.          # Smoke checks, quarantine fixture tests & login probes
│
│  Generated locally at runtime (strictly excluded via .gitignore):
├── app/                              # Unpacked AppleMusicDecrypt runtime & bundled Python
├── backend/                          # Unpacked wrapper-lite, QEMU & local session disk (data.img)
├── packages/                         # Cached, SHA-256-verified upstream ZIP archives
├── staging/                          # Pre-validation download staging area
├── library/                          # Verified local lossless library
├── quarantine/                       # Isolated failed or corrupt files
├── reports/                          # Version lock, library-index.json & validation reports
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

- [ ] **Verify a fallback for `wrapper-lite`** before the pinned artifact expires on 2027-02-05. Keep the verified cache available in the meantime. Complete account-free setup and self-checks in a clean Windows location, and test the archival workflow with synthetic audio in an empty library.
- [ ] **Single-Submission Download, Verify & Import**: Combine downloading, source QA, full-track decode verification, and library import into one cohesive workflow—showing per-track outcomes (`imported`, `already in library`, or exact failure/retry state), supporting resumable validation after transient network errors, safely archiving shared album cover art, and opening the target folder directly (replacing the temporary CLI playback menu).
- [ ] **Clear Provenance, Deduplication & Cross-Region Handling**: Show artist, title, album/edition, verified ALAC spec, link region, account region, and the storefront actually queried (when known) for each track, validating cross-region links with a single CN account in the first round. Skip same-ID, same-tier tracks only after verifying the original file; if a same-spec duplicate is already on disk, compare PCM to keep the original file and tags when they match, and mark differing content for review. Allow partial album completion (such as `9/10`) for tracks known to be AAC-only, clearly separated from retryable lookup failures.
- [ ] **Streamlined First-Run Onboarding**: Polish the end-to-end path from GitHub clone to setup, initial 2FA login, first verified archive, and contextual troubleshooting so a new Windows user can follow the README independently.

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
