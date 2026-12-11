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
from project_paths import FFMPEG_BIN, ROOT, configure_environment, require_tools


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


def run_script(root, name, *args, expected_code=0):
    return run(root, [sys.executable, "-B", str(root / "scripts" / name), *args],
               expected_code=expected_code)


def require_backend_stopped(root):
    """Inspect the main supervisor and QEMU processes without opening backend-control.json."""
    command = r"""
$ErrorActionPreference = 'Stop'
$scriptPath = [regex]::Escape($env:AMDOWNLOAD_SYNTHETIC_SUPERVISOR)
$daemon = '(?:^|\s)"?' + $scriptPath + '"?\s+daemon\s*$'
$active = Get-CimInstance Win32_Process -Property ExecutablePath,CommandLine | Where-Object {
    $_.ExecutablePath -eq $env:AMDOWNLOAD_SYNTHETIC_QEMU -or $_.CommandLine -match $daemon
}
if ($active) { throw 'Stop the main workspace backend before running the synthetic regression.' }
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
    run(root, [str(FFMPEG_BIN / "ffmpeg.exe"), "-hide_banner", "-nostdin", "-v", "error", *args])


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


def validate(root, path, *, import_files=True, expected_code=0):
    args = ["--import"] if import_files else []
    run_script(root, "validate_audio.py", *args, str(path), expected_code=expected_code)
    folder = root / "reports" / "validation"
    record, = read_json(folder / "latest-run.json")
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
    return verify_rejection(root, path, error_type="RuntimeError")


def verify_overwrite_protection(root):
    path = make_audio(root, STANDARD_ID, seconds=STANDARD_SECONDS, frequency=523)
    original = root / "library" / path.relative_to(root / "staging")
    original_hash, duplicate_hash = map(sha256, (original, path))
    require(original_hash != duplicate_hash, "The overwrite fixture must differ from the original.")
    before = library_snapshot(root)
    require_accepted(validate(root, path, import_files=False), STANDARD_ID)
    require(library_snapshot(root) == before, "Checking the duplicate changed the original library or index.")
    result = verify_rejection(root, path, error_type="RuntimeError")
    return {
        **result,
        "original_sha256": original_hash,
        "duplicate_sha256": duplicate_hash,
        "stage0_note": (
            "Existing library file and index preserved; duplicate copy quarantined "
            "(Stage 1 will replace quarantine with deduplication)"
        ),
    }


def verify_missing_quality(root):
    song_id = "900000008"
    path = make_audio(root, song_id)
    require(not (root / "reports" / "quality" / f"{song_id}.json").exists(),
            "The missing-quality fixture must have no source reference.")
    return {"song_id": song_id,
            "without_import": verify_rejection(root, path, error_type="FileNotFoundError", import_files=False),
            "with_import": verify_rejection(root, path, error_type="FileNotFoundError")}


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


def main(args):
    report = {"all_passed": False, "work_dir": None, "temp_removed": False, "cases": {}}
    try:
        work_dir = create_work_dir(args.work_dir)
        report["work_dir"] = str(work_dir)
        configure_environment()
        require_tools("ffmpeg.exe", "ffprobe.exe", "ffplay.exe")
        copy_scripts(work_dir)
        require_backend_stopped(work_dir)
        exercise(work_dir, report["cases"])
        require_backend_stopped(work_dir)
        if not args.keep_temp:
            require(work_dir.resolve(strict=True) == work_dir, "The work directory changed during verification.")
            shutil.rmtree(work_dir)
            report["temp_removed"] = True
        report["all_passed"] = True
    except (Exception, KeyboardInterrupt) as error:
        report["error"] = f"{type(error).__name__}: {error}"
    print(json.dumps(report, indent=2))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, help="Isolated empty directory on drive D (default: project tmp).")
    parser.add_argument("--keep-temp", action="store_true", help="Keep the work directory after a successful run.")
    raise SystemExit(main(parser.parse_args()))
