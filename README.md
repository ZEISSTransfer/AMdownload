<div align="center">

# AMdownload

**A Windows-first Apple Music lossless archival, full-decode integrity verification, and local library workflow.**

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%20x64-0078D6.svg)](#prerequisites)
[![Audio](https://img.shields.io/badge/Audio-ALAC%20up%20to%2024--bit%2F192kHz-FA243C.svg)](#key-features)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-9.0.2%20Baseline-007808.svg)](#prerequisites)

**English** | [简体中文](README.zh-CN.md)

</div>

---

## Overview

**AMdownload** integrates [AppleMusicDecrypt](https://github.com/WorldObservationLog/AppleMusicDecrypt/tree/e1fc954b1dcbe300e2f731e8dc42899d050f22e2), the local QEMU-hosted [wrapper-lite](https://github.com/SyngUp/wrapper/tree/e51e370a6b0660ed9d722fff1add079098aeb935) account backend, and an **FFmpeg**-based verification pipeline into a reproducible Windows workflow.

Rather than dumping raw downloads directly into your collection, AMdownload enforces a strict **stage → verify → import** discipline: downloaded tracks land in `staging/` first, are checked against catalog metadata and source stream specifications, undergo a strict full-track decode to confirm zero corruption, and are only then moved into `library/` with an updated local index.

---

## Key Features

- **Pinned, Reproducible Setup**: A single PowerShell setup script fetches and SHA-256 verifies pinned upstream Windows packages, extracts them with path-traversal guards, isolates project caches, and renders your local downloader configuration—no manual Python installation needed.
- **Privacy-Focused Local Account Backend**: Runs `wrapper-lite` inside a local QEMU VM bound strictly to `127.0.0.1:12340`. A patched initramfs keeps login arguments and 6-digit 2FA codes strictly in guest RAM (never written to host logs or command-line arguments). Supports Windows Hypervisor Platform (WHPX) with automatic TCG fallback and clean disk sync/unmount on shutdown.
- **Staging-First Verification & Library Import**:
  - Downloads go to `staging/` first.
  - Before import, AMdownload queries source catalog metadata and available ALAC stream specs, inspects the file via `ffprobe` (codec, sample rate, effective bit depth, channels, duration), and runs `ffmpeg -xerror -err_detect explode` across the entire track.
  - Verified files (along with `.lrc` lyrics and album cover art) are moved to `library/`, re-hashed (SHA-256) to verify zero corruption during move, and recorded in `reports/library-index.json`. Failed files are isolated into `quarantine/` without ever overwriting existing library entries.
- **Independent Offline Playback**: Imported tracks can be played locally with the backend completely stopped via `Play-Library.cmd` or any audio player of your choice.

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
| **Python** | **Not required separately** (bundled inside the pinned upstream downloader archive) |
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

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\Setup-AMdownload.ps1
```

Setup verifies and unpacks the pinned upstream archives, renders `config.toml` from [config/downloader.toml](config/downloader.toml), patches the local guest initramfs, and creates local working directories.

> **Cached Archives & Re-running Setup**:
> - If you already have the pinned ZIP archives (or if upstream `nightly.link` GitHub Actions artifacts have expired), place them into `packages/` using the exact filenames listed in [scripts/Get-DeploymentPackages.ps1](scripts/Get-DeploymentPackages.ps1); setup validates their SHA-256 before reusing them.
> - Re-running setup preserves your existing installation and account disk. If you manually edited `app/.../config.toml`, move it aside before re-running to regenerate from the template.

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

### Repository & Runtime Layout

```text
AMdownload/
├── *.cmd                             # Root double-click launchers
├── config/
│   └── downloader.toml               # Default config template (renders @STAGING@ on setup)
├── scripts/
│   ├── Setup-AMdownload.ps1          # One-command Windows bootstrap
│   ├── Get-DeploymentPackages.ps1    # Pinned upstream commits, artifact URLs & SHA-256 manifest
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

- [ ] **Unified Download & Verification Pipeline**: Combine download and validation into a single seamless per-track workflow with real-time status, resumable validation, safe shared-cover archiving for albums, and smart deduplication keyed by track ID + audio quality tier.
- [ ] **Selectable Quality Tiers (ALAC & Standard AAC)**: Keep ALAC as default while offering standard stereo AAC tiers dynamically derived from each track's manifest, allowing multiple quality tiers of the same track to coexist cleanly.
- [ ] **Multi-Region Single-Account Support**: Remove hardcoded `cn` region assumptions, dynamically detect active account storefront and catalog language, and handle cross-region share links gracefully.
- [ ] **Desktop GUI + CLI Mode**: Build a clean graphical interface covering login/2FA, progress tracking, and "Open Folder" actions while retaining a lightweight CLI entry point (replacing the built-in playback menu).
- [ ] **In-App Catalog Search**: Search tracks, artists, albums, and editions directly inside the app without copying URLs from a browser.
- [ ] **Multi-Account Profiles (Future)**: Manage isolated per-account data disks locally with safe switching and optional proxy forwarding.
- [ ] **Ready-to-Use Releases**: Provide pre-packaged Windows releases for frictionless onboarding.

---

## Upstream Projects & Acknowledgments

| Component | Repository | Pinned Revision / Baseline | License |
| --- | --- | --- | --- |
| **AppleMusicDecrypt** | [WorldObservationLog/AppleMusicDecrypt](https://github.com/WorldObservationLog/AppleMusicDecrypt/tree/e1fc954b1dcbe300e2f731e8dc42899d050f22e2) | `e1fc954b1dcb` | AGPL-3.0 |
| **wrapper-lite** | [SyngUp/wrapper](https://github.com/SyngUp/wrapper/tree/e51e370a6b0660ed9d722fff1add079098aeb935) *(formerly WorldObservationLog/wrapper)* | `e51e370a6b06` | MIT |
| **FFmpeg** | [FFmpeg](https://ffmpeg.org/) (`ffmpeg` / `ffprobe` / `ffplay`) | 9.0.2 baseline (external) | LGPL / GPL |

Exact upstream commits, artifact IDs, and SHA-256 digests are pinned in [scripts/Get-DeploymentPackages.ps1](scripts/Get-DeploymentPackages.ps1).

---

## Contributing

Issues and pull requests are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md) before submitting, and make sure no personal credentials, `data.img` files, or copyrighted media are ever included.

---

## License & Disclaimer

- Licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** — see [LICENSE](LICENSE).
- **Disclaimer**: This repository only contains Windows integration scripts, local backend control utilities, and audio verification tools. It does **not** host or distribute copyrighted media, DRM keys, or proprietary Apple binaries. Use this tool strictly for personal archival and educational purposes with a valid Apple Music subscription, in compliance with applicable laws and the [Apple Media Services Terms and Conditions](https://www.apple.com/legal/internet-services/itunes/).
