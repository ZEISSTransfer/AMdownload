"""Exercise offline validation, import, playback and quarantine with synthetic audio."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

sys.dont_write_bytecode = True

import backend
import library_index
from project_paths import FFMPEG_BIN, ROOT, configure_environment, require_tools
import validate_audio


STANDARD = (44100, 16)
HI_RES = (96000, 24)
STANDARD_ID = "900000001"
STANDARD_SECONDS = 35
HI_RES_ID = "900000002"
RUNTIME_PATHS = (
    "app", "backend", "packages", "library", "staging", "quarantine",
    "state", "reports", "logs", "cache", "data.img",
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def create_work_dir(requested):
    """Validate both the requested path and its resolved location before writing."""
    default_parent = ROOT / "tmp"
    non_project_temps = set()
    for name in ("TEMP", "TMP", "TMPDIR"):
        if temp := os.environ.get(name):
            temp_path = Path(os.path.abspath(temp))
            non_project_temps.update(path for path in (temp_path, temp_path.resolve())
                                     if not path.is_relative_to(default_parent))
    candidate = requested or default_parent / f"synthetic-library-{uuid4().hex[:8]}"
    candidate = Path(os.path.abspath(candidate.expanduser()))

    def check_location(path):
        require(os.name != "nt" or path.drive.casefold() == "d:",
                "The work directory must be on drive D.")
        require(not ROOT.is_relative_to(path)
                and not any(path.is_relative_to(ROOT / name) for name in RUNTIME_PATHS),
                "The work directory overlaps the project root or its runtime data.")
        require(not any(path.is_relative_to(temp) for temp in non_project_temps),
                "The work directory must be outside non-project TEMP/TMP/TMPDIR directories.")

    check_location(candidate)
    work_dir = candidate.resolve()
    check_location(work_dir)
    if requested is None:
        require(work_dir.parent == default_parent, "The default work directory must be under project tmp.")
    if work_dir.exists():
        require(work_dir.is_dir() and not any(work_dir.iterdir()), "The work directory must be empty.")
    work_dir.mkdir(parents=True, exist_ok=requested is not None)
    return work_dir


def copy_scripts(root):
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for source in (ROOT / "scripts").glob("*.py"):
        shutil.copy2(source, scripts / source.name)
    (root / "tmp").mkdir()


def run(root, command, *, expected_code=0, extra_env=None):
    temp = str(root / "tmp")
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.update(TEMP=temp, TMP=temp, TMPDIR=temp, AMDOWNLOAD_FFMPEG_BIN=str(FFMPEG_BIN),
               XDG_CACHE_HOME=str(root / "cache"), XDG_CONFIG_HOME=str(root / "state" / "config"),
               PIP_CACHE_DIR=str(root / "cache" / "pip"), UV_CACHE_DIR=str(root / "cache" / "uv"),
               SDL_AUDIODRIVER="dummy")
    env.update(extra_env or {})
    result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=60)
    if result.returncode != expected_code:
        output = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"{subprocess.list2cmdline(command)} exited {result.returncode}, "
                           f"expected {expected_code}. {output}")
    return result.stdout


def run_script(root, name, *args, expected_code=0, extra_env=None):
    return run(root, [sys.executable, "-B", str(root / "scripts" / name), *args],
               expected_code=expected_code, extra_env=extra_env)


def require_backend_stopped(root):
    """Inspect the main supervisor and QEMU processes without opening backend-control.json."""
    command = r"""
$ErrorActionPreference = 'Stop'
$scriptPath = [regex]::Escape($env:AMDOWNLOAD_SYNTHETIC_SUPERVISOR)
$daemon = '(?:^|\s)"?' + $scriptPath + '"?\s+daemon\s*$'
try {
    $active = Get-CimInstance Win32_Process -Property ExecutablePath,CommandLine | Where-Object {
        $_.ExecutablePath -eq $env:AMDOWNLOAD_SYNTHETIC_QEMU -or $_.CommandLine -match $daemon
    }
} catch [Microsoft.Management.Infrastructure.CimException] {
    if ($_.FullyQualifiedErrorId -notlike 'HRESULT 0x80041003,*') { throw }
    # Restricted Windows sessions can deny WMI while allowing process enumeration.
    $active = Get-Process -Name qemu-system-x86_64 -ErrorAction SilentlyContinue | Where-Object {
        -not $_.Path -or $_.Path -eq $env:AMDOWNLOAD_SYNTHETIC_QEMU
    }
}
if ($active) { throw 'Stop the main workspace backend before running the synthetic regression.' }
exit 0
"""
    run(root, ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command], extra_env={
        "AMDOWNLOAD_SYNTHETIC_SUPERVISOR": str(ROOT / "scripts" / "backend.py"),
        "AMDOWNLOAD_SYNTHETIC_QEMU": str(backend.QEMU),
    })


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def catalog_metadata(song_id):
    return {"title": f"Synthetic Track {song_id}", "artist": "Synthetic Artist",
            "album": f"Synthetic Album {song_id}"}


def ffmpeg(root, *args):
    run(root, [str(FFMPEG_BIN / "ffmpeg.exe"), "-hide_banner", "-nostdin", "-v", "error",
               "-protocol_whitelist", "file,pipe", *args])


def make_audio(root, song_id, *, seconds=5, spec=STANDARD, frequency=440, codec="alac",
               title=None, include_id=True):
    from mutagen.mp4 import MP4

    sample_rate, bit_depth = spec
    metadata = catalog_metadata(song_id)
    path = root / "staging" / metadata["artist"] / metadata["album"] / f"{song_id}.m4a"
    path.parent.mkdir(parents=True, exist_ok=True)
    if codec == "aac":
        encoding = ["-c:a", "aac", "-b:a", "256k"]
    else:
        sample_format = "s32p" if bit_depth == 24 else "s16p"
        encoding = ["-c:a", "alac", "-sample_fmt", sample_format, "-bits_per_raw_sample", str(bit_depth)]
    ffmpeg(root, "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate={sample_rate}:duration={seconds}",
           "-ac", "2", *encoding, "-movflags", "+faststart", str(path))

    media = MP4(path)
    if media.tags is None:
        media.add_tags()
    media["\xa9nam"] = [title if title is not None else metadata["title"]]
    media["\xa9ART"] = [metadata["artist"]]
    media["\xa9alb"] = [metadata["album"]]
    if include_id:
        media["cnID"] = [int(song_id)]
    media.save()
    return path


def add_rich_tags(root, path, *, title, artist, album):
    from mutagen.mp4 import MP4, MP4Cover

    cover = path.with_name("cover.png")
    ffmpeg(root, "-f", "lavfi", "-i", "color=c=navy:s=32x32", "-frames:v", "1", "-update", "1", str(cover))
    media = MP4(path)
    media.update({"©nam": [title], "©ART": [artist], "©alb": [album], "aART": ["Album Artist"],
                  "trkn": [(3, 9)], "disk": [(2, 2)], "©day": ["2018-11-07"], "purd": ["2018-11-06"],
                  "©gen": ["J-Pop"], "©wrt": ["作曲者"], "©pub": ["Fixture Records"], "cprt": ["© Fixture"],
                  "plID": [910000100], "atID": [910000500], "rtng": [2],
                  "----:com.apple.iTunes:ISRC": [b"JPABC1800001"], "----:com.apple.iTunes:BARCODE": [b"0043210123456"],
                  "covr": [MP4Cover(cover.read_bytes(), imageformat=MP4Cover.FORMAT_PNG)],
                  "©lyr": ["歌詞 · lyrics\nLine 2"]})
    media.save()
    path.with_suffix(".lrc").write_text("[00:00.00]合成歌詞\n", encoding="utf-8")
    return cover


def write_quality(root, path, song_id, spec):
    duration = float(run(root, [str(FFMPEG_BIN / "ffprobe.exe"), "-v", "error",
                               "-protocol_whitelist", "file,pipe", "-select_streams", "a:0",
                               "-show_entries", "stream=duration", "-of", "default=nw=1:nk=1", str(path)]))
    sample_rate, bit_depth = spec
    selected = {"codec_id": f"audio-alac-stereo-{sample_rate}-{bit_depth}", "bit_depth": bit_depth,
                "sample_rate": sample_rate, "channels": "2", "average_bitrate": sample_rate * bit_depth * 2}
    quality = {
        "song_id": song_id,
        "storefront": "cn",
        **catalog_metadata(song_id),
        "duration_ms": round(duration * 1000),
        "isrc": None,
        "audio_traits": ["lossless", "hi-res-lossless"] if spec == HI_RES else ["lossless"],
        "qualities": [{"codec": "alac", **selected}],
        "selected_alac": selected,
        "selected_media_duration_seconds": duration,
        "selected_not_dominated_by_another_alac": True,
        "queried_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "signed_urls_saved": False,
    }
    folder = root / "reports" / "quality"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{song_id}.json").write_text(json.dumps(quality, indent=2), encoding="utf-8")
    return quality


def validate(root, path, *, import_files=True, expected_code=0, extra_env=None):
    args = ["--import"] if import_files else []
    run_dir = root / "reports" / "validation" / "runs"
    before = set(run_dir.glob("*.json"))
    run_script(root, "validate_audio.py", *args, str(path), expected_code=expected_code, extra_env=extra_env)
    folder = root / "reports" / "validation"
    record, = read_json(folder / "latest-run.json")
    new_run, = set(run_dir.glob("*.json")) - before
    require(read_json(new_run) == [record], "The independent validation run differs from latest-run.json.")
    require(record["file"] == str(path), "The validation report names a different input.")
    if "song_id" in record:
        require(read_json(folder / f"{record['song_id']}.json") == record,
                "The per-track validation report differs from latest-run.json.")
    return record


def require_accepted(record, song_id):
    checks = record.get("checks", {})
    require(record.get("song_id") == song_id and record.get("passed") is True
            and len(checks) == 14 and all(value is True for value in checks.values()),
            f"Expected all 14 validation checks to pass for {song_id}. {record}")


def verify_import(root, song_id, seconds, spec, expected_ids):
    path = make_audio(root, song_id, seconds=seconds, spec=spec)
    lyrics = path.with_suffix(".lrc")
    lyrics.write_text("[00:00.00]Synthetic test tone\n", encoding="utf-8")
    cover = path.with_name("cover.jpg")
    ffmpeg(root, "-f", "lavfi", "-i", "color=c=navy:s=64x64", "-frames:v", "1", "-update", "1", str(cover))
    write_quality(root, path, song_id, spec)

    index_path = root / "reports" / "library-index.json"
    index = read_json(index_path) if index_path.exists() else {}
    before, lyrics_hash, cover_hash = map(sha256, (path, lyrics, cover))
    record = validate(root, path)
    require_accepted(record, song_id)
    destination = root / "library" / path.relative_to(root / "staging")
    require(record.get("imported") is True and record.get("file_unchanged_by_import") is True
            and record["destination"] == str(destination), "The import report did not confirm an unchanged move.")
    require(not path.exists() and not lyrics.exists(), "Imported audio or lyrics remained in staging.")
    require(before == record["sha256"] == record["sha256_after_move"] == sha256(destination),
            "The imported audio SHA-256 differs from the fixture.")
    require(sha256(destination.with_suffix(".lrc")) == lyrics_hash, "The imported lyrics differ from the fixture.")
    require(sha256(destination.with_name("cover.jpg")) == sha256(cover) == cover_hash,
            "The library cover or staged copy differs from the fixture.")
    actual = record["actual"]
    require((actual["sample_rate"], actual["bit_depth"]) == spec, "The measured audio specification differs.")
    index[song_id] = {"file": str(destination), "sha256": before, "metadata": catalog_metadata(song_id),
                      "audio": actual, "validated_at_utc": record["checked_at_utc"]}
    require(set(index) == expected_ids and read_json(index_path) == index, "The library index differs from expected.")
    return {"exit_code": 0, "song_id": song_id, "checks_passed": len(record["checks"]), "actual": actual,
            "sha256": before, "imported": True, "file_unchanged_by_import": True,
            "lyrics_moved": True, "cover_copied": True, "indexed_song_ids": sorted(index)}


def verify_playback(root):
    require_backend_stopped(root)
    run_script(root, "playback_check.py")
    require_backend_stopped(root)
    report = read_json(root / "reports" / "independent-playback.json")
    check, = report["checks"]
    require(report["all_passed"] is True and check["song_id"] == STANDARD_ID and check["passed"] is True
            and check["wrapper_running"] is False and check["file_hash_unchanged"] is True
            and check["seek_position_seconds"] == 30 and check["tested_seconds"] == 3
            and check["audio_muted_for_automated_check"] is True,
            f"The playback report did not confirm the expected offline test. {report}")
    return {"exit_code": 0, "all_passed": report["all_passed"], **check}


def library_snapshot(root):
    library = root / "library"
    index = root / "reports" / "library-index.json"
    return ({path.relative_to(library): sha256(path) for path in library.rglob("*") if path.is_file()},
            index.read_bytes())


def verify_rejection(root, path, *, failed_checks=(), error_type=None, import_files=True):
    before = library_snapshot(root)
    audio_hash = sha256(path)
    record = validate(root, path, import_files=import_files, expected_code=1)
    require(record["passed"] is False, "The validation report did not record a failure.")
    if error_type is not None:
        require(record.get("error_type") == error_type, f"Expected {error_type}. {record}")
    require(all(record.get("checks", {}).get(check) is False for check in failed_checks),
            f"Expected these validation checks to fail: {failed_checks}. {record}")
    if import_files:
        target = root / "quarantine" / path.relative_to(root / "staging")
        require(not path.exists() and record.get("destination") == str(target) and sha256(target) == audio_hash,
                "The rejected file did not move intact to quarantine.")
        if "error_type" in record:
            require(record.get("quarantined") is True, f"The report did not confirm quarantine. {record}")
    else:
        require(path.is_file() and sha256(path) == audio_hash and "destination" not in record,
                "Validation without --import must leave the file intact in staging.")
    after = library_snapshot(root)
    require(after[0] == before[0], "Rejected audio changed the library files.")
    require(after[1] == before[1], "Rejected audio changed the library index bytes.")
    return {"exit_code": 1, "validation_passed": False, "quarantined": import_files,
            "staged_file_retained": not import_files, "library_unchanged": True, "library_index_unchanged": True,
            "failed_checks": {name: record["checks"][name] for name in failed_checks},
            **{key: record[key] for key in ("song_id", "error_type", "decoder_exit_code",
                                            "decoder_error_output_present") if key in record}}


def verify_invalid_container(root):
    path = root / "staging" / "invalid-container.m4a"
    path.write_bytes(b"\x00\xffSynthetic invalid MP4 container.\n")
    return verify_rejection(root, path)


def verify_empty_quarantine(root):
    empty = root / "empty-quarantine"
    copy_scripts(empty)
    require(not (empty / "staging").exists() and not (empty / "reports").exists(),
            "The quarantine fixture needs a fresh root.")
    run_script(empty, "check_quarantine.py")
    report = read_json(empty / "reports" / "quarantine-fixture-check.json")
    require(report["return_code"] == 1 and all(report[key] is True for key in
            ("passed", "staged_fixture_removed", "quarantined", "library_index_unchanged")),
            f"The empty-root quarantine check failed. {report}")
    target = Path(report["quarantine_file"])
    require(target.parent == empty / "quarantine" / "_controlled_negative" and target.is_file(),
            "The empty-root quarantine fixture is missing.")
    require(not (empty / "reports" / "validation" / "latest-run.json").exists()
            and not (empty / "reports" / "library-index.json").exists(),
            "The empty-root quarantine check left a validation report or library index.")
    return {"exit_code": 0, **report}


def verify_mismatch(root, song_id, failed_checks, *, reference=STANDARD, **audio_options):
    path = make_audio(root, song_id, **audio_options)
    write_quality(root, path, song_id, reference)
    return verify_rejection(root, path, failed_checks=failed_checks)


def verify_truncated_audio(root):
    song_id = "900000004"
    path = make_audio(root, song_id)
    write_quality(root, path, song_id, STANDARD)
    trimmed_size = path.stat().st_size * 3 // 4
    with path.open("r+b") as stream:
        stream.truncate(trimmed_size)
    result = verify_rejection(root, path)
    require(result.get("decoder_exit_code", 0) != 0 or result.get("decoder_error_output_present") is True,
            "The decoder did not report the truncated ALAC frames.")
    return result


def verify_missing_id(root):
    song_id = "900000007"
    path = make_audio(root, song_id, include_id=False)
    write_quality(root, path, song_id, STANDARD)
    return verify_rejection(root, path, error_type="FileDefectError")


def verify_retention(root, path, status, reason, *, import_files=True, extra_env=None):
    before = library_snapshot(root)
    original = sha256(path)
    record = validate(root, path, expected_code=1, import_files=import_files, extra_env=extra_env)
    require(record["status"] == status and record["reason"] == reason and record["retained_in_staging"]
            and not record["quarantined"] and sha256(path) == original and library_snapshot(root) == before,
            f"The failed operation did not retain the original audio and library. {record}")
    quarantine = root / "quarantine" / path.relative_to(root / "staging")
    require(not quarantine.exists(), "A retryable or conflicting file entered quarantine.")
    if status == "retryable":
        require(record["retry_hint"] and record["retry_command"], "The retry instructions are missing.")
    return record


def verify_overwrite_protection(root):
    path = make_audio(root, STANDARD_ID, seconds=STANDARD_SECONDS, frequency=523)
    original = root / "library" / path.relative_to(root / "staging")
    original_hash, duplicate_hash = map(sha256, (original, path))
    require(original_hash != duplicate_hash, "The overwrite fixture must differ from the original.")
    before = library_snapshot(root)
    require_accepted(validate(root, path, import_files=False), STANDARD_ID)
    require(library_snapshot(root) == before, "Checking the duplicate changed the original library or index.")
    record = verify_retention(root, path, "needs_review", "destination_exists")
    require(record["existing_library_path"] == str(original), "The existing library path was omitted.")
    return {"exit_code": 1, "status": record["status"], "reason": record["reason"],
            "original_sha256": original_hash, "duplicate_sha256": duplicate_hash, "staged_file_retained": True}


def verify_missing_quality(root):
    song_id = "900000008"
    path = make_audio(root, song_id)
    require(not (root / "reports" / "quality" / f"{song_id}.json").exists(),
            "The missing-quality fixture must have no source reference.")
    for import_files in (False, True):
        verify_retention(root, path, "retryable", "missing_quality_reference", import_files=import_files)
    write_quality(root, path, song_id, STANDARD)
    require_accepted(validate(root, path), song_id)
    return {"song_id": song_id, "status_before_retry": "retryable", "imported_after_retry": True}


def verify_missing_tool(root):
    song_id = "900000009"
    path = make_audio(root, song_id)
    write_quality(root, path, song_id, STANDARD)
    missing = root / "tmp" / "missing-media-tools"
    missing.mkdir()
    verify_retention(root, path, "retryable", "tool_unavailable", extra_env={"AMDOWNLOAD_FFMPEG_BIN": str(missing)})
    require_accepted(validate(root, path), song_id)
    return {"song_id": song_id, "status_before_retry": "retryable", "imported_after_retry": True}


def seed_legacy_index(root, song_id=STANDARD_ID):
    """Write the original five-key entry using a BOM as older deployments may do."""
    path = make_audio(root, song_id, seconds=STANDARD_SECONDS)
    quality = write_quality(root, path, song_id, STANDARD)
    record = validate_audio.check(path, root=root, quality_data=quality)
    require_accepted(record, song_id)
    destination = validate_audio.move_audio_only(path, root / "library", root=root)
    entry = {"file": str(destination), "sha256": sha256(destination), "metadata": record["metadata"],
             "audio": record["actual"], "validated_at_utc": record["checked_at_utc"]}
    index = root / "reports" / "library-index.json"
    index.write_text(json.dumps({song_id: entry}, ensure_ascii=False), encoding="utf-8-sig")
    return entry


def verify_half_import(root):
    song_id = "900000010"
    path = make_audio(root, song_id)
    quality = write_quality(root, path, song_id, STANDARD)
    index_path = root / "reports" / "library-index.json"
    before = index_path.read_bytes()

    def fail_index(*_):
        require(not path.exists(), "The write failure was injected before audio moved.")
        require(library_index.find_pending_index(root, staged_path=path)["sha256"] == original,
                "The recovery store was missing when the write failed.")
        raise PermissionError("Synthetic index write failure")

    original = sha256(path)
    record = validate_audio.validate_staged_file(path, root=root, quality_data=quality, index_writer=fail_index)
    destination = Path(record["destination"])
    require(record["status"] == "retryable" and record["stage"] == "index_pending"
            and sha256(destination) == original and index_path.read_bytes() == before,
            "A half import lost the audio location or changed the index.")
    recovered = validate(root, path)
    require(recovered["recovered_index"] and recovered["indexed"] and recovered["imported"]
            and read_json(index_path)[song_id]["sha256"] == original
            and not library_index.load_pending_index(root), "Offline standalone recovery did not backfill the index.")
    return {"song_id": song_id, "legacy_index_unchanged_on_failure": True, "recovered_index": True}


def verify_legacy_index(root):
    isolated = root / "legacy-index"
    copy_scripts(isolated)
    legacy = seed_legacy_index(isolated)
    new_id = "900000011"
    path = make_audio(isolated, new_id, seconds=STANDARD_SECONDS)
    write_quality(isolated, path, new_id, STANDARD)
    require_accepted(validate(isolated, path), new_id)
    index = read_json(isolated / "reports" / "library-index.json")
    require(index[STANDARD_ID] == legacy and len(index) == 2, "The original flat index entry changed.")
    run_script(isolated, "playback_check.py")
    result = read_json(isolated / "reports" / "independent-playback.json")
    require(result["all_passed"] and len(result["checks"]) == 2, "Legacy playback did not pass for both entries.")
    return {"legacy_entry_preserved": True, "playback_checks": len(result["checks"])}


def verify_sidecar_failure(root):
    song_id = "900000012"
    path = make_audio(root, song_id)
    lyrics = path.with_suffix(".lrc")
    lyrics.write_text("[00:00.00]Synthetic lyrics\n", encoding="utf-8")
    quality = write_quality(root, path, song_id, STANDARD)
    from unittest.mock import patch

    move = validate_audio._move_no_replace

    def fail_lyrics(source, destination):
        if source == lyrics:
            raise PermissionError("Synthetic sidecar move failure")
        move(source, destination)

    with patch.object(validate_audio, "_move_no_replace", side_effect=fail_lyrics):
        record = validate_audio.validate_staged_file(path, root=root, quality_data=quality)
    destination = Path(record["destination"])
    error, = record["sidecar_errors"]
    require(record["stage"] == "sidecar_pending" and record["indexed"] and destination.is_file()
            and error["source"] == str(lyrics) and error["target"] == str(destination.with_suffix(".lrc"))
            and lyrics.is_file(), "The sidecar failure hid the already-moved audio or discarded the lyrics.")
    recovered = validate(root, path)
    require(recovered["imported"] and recovered["recovered_index"] and not lyrics.exists()
            and destination.with_suffix(".lrc").is_file() and not library_index.load_pending_index(root),
            "The standalone retry did not finish the sidecar transfer.")
    return {"song_id": song_id, "audio_location_reported": True, "lyrics_recovered": True}


def verify_rich_tag_inspection(root):
    song_id = "900000013"
    path = make_audio(root, song_id, seconds=2)
    quality = write_quality(root, path, song_id, STANDARD)
    minimal = validate_audio.check(path, root=root, quality_data=quality)
    require(minimal["tag_warnings"] == [], "A minimal catalog reference produced advisory warnings.")
    missing = validate_audio.check(path, root=root, quality_data={**quality, "has_artwork": True, "has_lyrics": True})
    require_accepted(missing, song_id)
    require(missing["tag_warnings"] == ["Cover missing (catalog lists artwork)", "Lyrics missing (catalog lists lyrics)"],
            "Expected cover and lyrics gaps were not reported.")

    metadata = {"title": "光 (Remastered 2018) (feat. Guest)", "artist": "宇多田 ヒカル", "album": "初恋 - EP"}
    cover = add_rich_tags(root, path, **metadata)
    quality.update(metadata, album_artist="Album Artist", disc_number=2, track_number=4, track_count=18,
                   release_date="2018-11-06", album_release_date="2018-11-07", record_label="Fixture Records",
                   isrc="JPABC1800002", has_artwork=True, has_time_synced_lyrics=True)
    quality["selected_alac"]["media_url"] = "https://cdn.invalid/private-stream.m3u8?sig=fixture"
    record = validate_audio.validate_staged_file(path, root=root, quality_data=quality)
    require_accepted(record, song_id)
    require(record["metadata"] == metadata, "Rich tags expanded Stage 0 metadata.")
    tags, assets = record["tags"], record["assets"]
    expected_tags = {**metadata, "album_artist": "Album Artist", "track_number": 3, "track_count": 9,
                     "disc_number": 2, "disc_count": 2, "album_release_date": "2018-11-07", "purchase_date": "2018-11-06",
                     "genre_names": ["J-Pop"], "composer": "作曲者", "record_label": "Fixture Records", "copyright": "© Fixture",
                     "song_id": song_id, "album_id": "910000100", "artist_id": "910000500", "rating": 2,
                     "content_rating": "clean", "isrc": "JPABC1800001", "upc": "0043210123456",
                     "edition_markers": ["Remastered 2018", "EP"], "edition": "Remastered 2018 / EP"}
    require(all(tags.get(key) == value for key, value in expected_tags.items()), "MP4 tags or edition cues were lost.")
    destination = Path(record["library_path"])
    require(assets["cover"]["embedded"] == [{"format": "png", "bytes": cover.stat().st_size}]
            and assets["cover"]["sidecars"][0]["file"] == str(destination.with_name("cover.png"))
            and assets["lyrics"]["embedded"] == {"present": True, "characters": len("歌詞 · lyrics\nLine 2")}
            and assets["lyrics"]["sidecars"][0]["file"] == str(destination.with_suffix(".lrc")),
            "Embedded assets or destination sidecars were not inspected.")
    require(record["tag_warnings"] == ["Track number differs (file 3, catalog 4)",
                                       "ISRC differs (file JPABC1800001, catalog JPABC1800002)"],
            "Advisory tag audit missed a conflict or compared per-disc and album totals.")
    require(record["signed_urls_saved"] is False and "https://" not in json.dumps(record)
            and "Line 2" not in json.dumps(record), "Validation output included a media URL or embedded lyrics content.")
    entry = read_json(root / "reports" / "library-index.json")[song_id]
    require(set(entry) == {"file", "sha256", "metadata", "audio", "validated_at_utc"} and entry["metadata"] == metadata,
            "Rich tags changed the standalone index shape.")
    before = library_snapshot(root)
    inspected = validate_audio.inspect_library_artifact(destination, root=root)
    require(inspected["tags"] == tags and inspected["assets"] == assets and library_snapshot(root) == before,
            "Read-only library inspection changed the artifact or index.")
    return {"validation_checks": 14, "warnings": len(record["tag_warnings"]), "standalone_index_keys": len(entry)}


def verify_unusual_atoms_and_scope(root):
    from mutagen.mp4 import MP4Cover
    from unittest.mock import patch

    song_id = "900000014"
    path = make_audio(root, song_id, seconds=2)
    quality = write_quality(root, path, song_id, STANDARD)
    atoms = dict(validate_audio._mp4_tags(path))
    atoms.update({"trkn": [()], "disk": [(2, 0)], "covr": [None, MP4Cover(b"abc", imageformat=42)],
                  "©lyr": None, "rtng": [[]], "plID": None, "©gen": [None, "Pop"], "©pub": [None],
                  "----:com.apple.iTunes:ISRC": [b"\xffabc"], "aART": ["Bearer private"]})
    with patch.object(validate_audio, "_mp4_tags", return_value=atoms):
        record = validate_audio.check(path, root=root, quality_data=quality)
        require_accepted(record, song_id)
        tags = record["tags"]
        require(tags["disc_number"] == 2 and "disc_count" not in tags and "track_number" not in tags
                and tags["isrc"] == "\ufffdabc" and tags["embedded_cover"] == [{"format": "unknown", "bytes": 3}]
                and not tags["embedded_lyrics"]["present"] and "private" not in json.dumps(record),
                "A malformed optional atom affected strict validation or leaked a credential.")
        from music_qa import report_fields
        atoms["©nam"] = ["Song https://private.invalid/one"]
        reference = report_fields({**quality, "title": atoms["©nam"][0]})
        require("private.invalid" not in json.dumps(reference) and validate_audio.check(
            path, root=root, quality_data=reference)["passed"], "Redaction caused a false title mismatch.")
        atoms["©nam"] = ["Song https://private.invalid/two"]
        require(not validate_audio.check(path, root=root, quality_data=reference)["checks"]["title_matches_catalog"],
                "Distinct titles collapsed into the same redacted label.")
        dest = validate_audio.move_audio_only(path, root / "library", root=root)
        atoms.update(trkn=[None], disk=[(None, None)], covr=None)
        inspected = validate_audio.inspect_library_artifact(dest, root=root)
        require(not inspected["tags"]["embedded_cover"] and "disc_number" not in inspected["tags"],
                "Malformed file tags broke read-only inspection.")
    library = root / "library"
    (dest.parent / "cover.m4a").touch()
    assets = validate_audio.inspect_sidecar_assets(dest, library, root=root)
    require(not any(item["format"] == "m4a" for item in assets["cover"]["sidecars"]), "Audio was reported as artwork.")
    invalid = [library / ".." / "outside.m4a"]
    if os.name == "nt":
        import _winapi
        from project_paths import scoped_files
        junction = library / "redirect"
        _winapi.CreateJunction(str(root / "staging"), str(junction))
        try:
            list(scoped_files(library, "*.m4a", root=root))
        except ValueError:
            pass
        else:
            raise AssertionError("Recursive enumeration followed a foreign junction")
        invalid.extend((junction / path.name, Path(str(dest) + ":stream")))
    for outside in invalid:
        for inspect in (validate_audio.inspect_library_artifact,
                        lambda p, root: validate_audio.inspect_sidecar_assets(p, library, root=root)):
            try:
                inspect(outside, root=root)
            except ValueError:
                continue
            raise AssertionError("Inspection accepted an out-of-scope path")
    return {"malformed_atoms": True, "blocked_paths": len(invalid)}


def exercise(root, cases):
    def case(name, check, *args, **kwargs):
        try:
            cases[name] = {"passed": True, **check(root, *args, **kwargs)}
        except Exception as error:
            cases[name] = {"passed": False, "error": f"{type(error).__name__}: {error}"}
            raise

    case("standard_alac_import", verify_import, STANDARD_ID, STANDARD_SECONDS, STANDARD, {STANDARD_ID})
    case("offline_playback", verify_playback)
    case("hi_res_alac_import", verify_import, HI_RES_ID, 5, HI_RES, {STANDARD_ID, HI_RES_ID})
    case("invalid_container", verify_invalid_container)
    case("empty_root_quarantine", verify_empty_quarantine)
    case("aac_rejection", verify_mismatch, "900000003", ("codec_is_alac",), codec="aac")
    case("truncated_alac", verify_truncated_audio)
    case("spec_mismatch", verify_mismatch, "900000005",
         ("sample_rate_matches_source", "effective_bit_depth_matches_source"), reference=HI_RES)
    case("title_mismatch", verify_mismatch, "900000006", ("title_matches_catalog",), title="Different Title")
    case("missing_song_id", verify_missing_id)
    case("same_path_overwrite_protection", verify_overwrite_protection)
    case("missing_quality", verify_missing_quality)
    case("missing_tool_retains_staged_file", verify_missing_tool)
    case("half_import_index_recovery", verify_half_import)
    case("legacy_index_compatibility", verify_legacy_index)
    case("sidecar_failure_reports_audio_location", verify_sidecar_failure)
    case("rich_tags_assets_and_advisory_audit", verify_rich_tag_inspection)
    case("unusual_atoms_and_scope", verify_unusual_atoms_and_scope)


def cleanup_work_dir(work_dir):
    require(work_dir.resolve(strict=True) == work_dir, "The work directory changed during verification.")
    shutil.rmtree(work_dir)


def main(args):
    report = {"all_passed": False, "work_dir": None, "temp_removed": False, "cases": {}}
    work_dir = None
    try:
        work_dir = create_work_dir(args.work_dir)
        report["work_dir"] = str(work_dir)
        configure_environment()
        require_tools("ffmpeg.exe", "ffprobe.exe", "ffplay.exe")
        copy_scripts(work_dir)
        require_backend_stopped(work_dir)
        exercise(work_dir, report["cases"])
        require_backend_stopped(work_dir)
        report["all_passed"] = True
    except (Exception, KeyboardInterrupt) as error:
        report["error"] = f"{type(error).__name__}: {error}"
    finally:
        if work_dir is not None and not args.keep_temp:
            try:
                cleanup_work_dir(work_dir)
                report["temp_removed"] = True
            except (OSError, RuntimeError) as error:
                report.update(all_passed=False, cleanup_error=f"{type(error).__name__}: {error}")
    print(json.dumps(report, indent=2))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, help="Isolated empty directory on drive D (default: project tmp).")
    parser.add_argument("--keep-temp", action="store_true", help="Keep the work directory after a successful run.")
    raise SystemExit(main(parser.parse_args()))
