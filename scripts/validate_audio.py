"""Fully decode staged ALAC and import only files matching source QA."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
from uuid import uuid4

from mutagen import MutagenError
from mutagen.mp4 import MP4

import library_index
from project_paths import FFMPEG_BIN, ROOT, configure_environment, scoped
import task_store
from task_store import ActiveInstanceError, generate_task_id, utc_now

STAGING = ROOT / "staging"
LIBRARY = ROOT / "library"
QUARANTINE = ROOT / "quarantine"
TOOL_HINT = "Install or restore FFmpeg and ffprobe, and set AMDOWNLOAD_FFMPEG_BIN to their bin directory."


class ValidationErrorBase(RuntimeError):
    outcome = "retryable"
    reason = "validation_unavailable"
    retry_hint = "Check access to the file and retry."

    def __init__(self, message: str, *, reason: str | None = None, retry_hint: str | None = None):
        super().__init__(message)
        if reason is not None:
            self.reason = reason
        if retry_hint is not None:
            self.retry_hint = retry_hint

    @property
    def retryable(self) -> bool:
        return self.outcome == "retryable"


class ToolUnavailableError(ValidationErrorBase):
    reason = "tool_unavailable"
    retry_hint = TOOL_HINT


class QualityReferenceError(ValidationErrorBase):
    reason = "missing_quality_reference"
    retry_hint = "Restore the source quality report or reconnect to Apple Music and retry the lookup."


class NoAlacReferenceError(ValidationErrorBase):
    outcome = "no_alac"
    reason = "no_alac_source"
    retry_hint = None


class FileDefectError(ValidationErrorBase):
    outcome = "quarantined"
    reason = "validation_failed"
    retry_hint = None


class DestinationConflictError(ValidationErrorBase):
    outcome = "needs_review"
    reason = "destination_exists"
    retry_hint = None

    def __init__(self, existing_path: Path):
        super().__init__("The destination already exists")
        self.existing_path = existing_path


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _tool_path(tool_name: str, ffmpeg_bin: Path) -> Path:
    tool = ffmpeg_bin / tool_name
    try:
        if tool.is_file():
            return tool
    except OSError:
        raise ToolUnavailableError(f"Could not access {tool_name}") from None
    raise ToolUnavailableError(f"{tool_name} is missing")


def require_validation_tools(ffmpeg_bin: Path = FFMPEG_BIN) -> None:
    for tool in ("ffprobe.exe", "ffmpeg.exe"):
        _tool_path(tool, ffmpeg_bin)


def _run_media_tool(tool_name, args, *, ffmpeg_bin=FFMPEG_BIN, timeout=45):
    tool = _tool_path(tool_name, ffmpeg_bin)
    try:
        result = subprocess.run([str(tool), "-protocol_whitelist", "file,pipe", *args],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ToolUnavailableError(f"{tool_name} timed out") from None
    except OSError:
        raise ToolUnavailableError(f"Could not execute {tool_name}") from None
    # Windows returns unsigned NTSTATUS codes. A normal FFmpeg failure can
    # also be a sharing/loader/configuration error. Require media evidence.
    diagnostic = result.stderr.strip().lower()
    access_error = any(text in diagnostic for text in (
        "permission denied", "access is denied", "access denied", "sharing violation",
        "no such file or directory", "used by another process", "resource temporarily unavailable",
        "input/output error", "cannot allocate memory", "operation not permitted", "dll not found"))
    media_error = any(text in diagnostic for text in (
        "invalid data found", "invalid audio", "invalid packet", "corrupt", "partial file",
        "moov atom not found", "error reading header", "error while decoding", "error decoding",
        "decode error", "invalid frame", "invalid sample", "truncated", "end of file",
        "overread", "packet too small", "header missing", "invalid nal", "invalid residual"))
    if (result.returncode < 0 or result.returncode >= 0xC0000000 or access_error
            or (result.returncode or diagnostic) and not media_error):
        raise ToolUnavailableError(f"{tool_name} failed to run reliably (exit {result.returncode})")
    return result


def _mp4_tags(path: Path) -> dict:
    # Mutagen can wrap a failed open, including FileNotFoundError, in MutagenError.
    with path.open("rb") as stream:
        try:
            return MP4(stream).tags or {}
        except (MutagenError, ValueError, EOFError, struct.error, IndexError) as error:
            if isinstance(error.__cause__, OSError):
                raise error.__cause__
            raise FileDefectError("Invalid MP4 container", reason="invalid_container") from None


def _song_id(tags: dict) -> str:
    values = tags.get("cnID", [])
    if not values or not re.fullmatch(r"[0-9]+", str(values[0])):
        raise FileDefectError("An embedded Apple song ID is required", reason="missing_song_id")
    return str(values[0])


def catalog_id(path: Path) -> str:
    return _song_id(_mp4_tags(path))


def read_quality(path: Path, *, root: Path = ROOT) -> dict:
    path = scoped(path, root / "reports", root=root)
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise QualityReferenceError("Missing or unreadable source quality reference") from None


def _valid_variant(item):
    if not isinstance(item, dict) or item.get("codec") not in {
            "alac", "aac", "aac-binaural", "aac-downmix", "ec3", "ac3"}:
        return False
    if library_index.channel_count(item["channels"]) < 1:
        return False
    if item["codec"] == "alac":
        return (all(type(item[key]) is int and item[key] > 0 for key in ("sample_rate", "bit_depth"))
                and item["codec_id"] == f"audio-alac-stereo-{item['sample_rate']}-{item['bit_depth']}")
    patterns = {"aac": r"stereo-\d{3}", "aac-binaural": r"stereo-\d{3}-binaural",
                "aac-downmix": r"stereo-\d{3}-downmix", "ec3": r"(?:atmos|ec3)-\d{4}", "ac3": r"ac3-\d{3}"}
    return re.fullmatch("audio-" + patterns[item["codec"]], item["codec_id"]) is not None


def quality_spec(quality: dict) -> dict | None:
    """Validate report fields before using them as evidence against an audio file."""
    try:
        variants = quality["qualities"]
        if not isinstance(variants, list) or not variants or not all(map(_valid_variant, variants)):
            raise ValueError
        alac = [item for item in variants if item["codec"] == "alac"]
        expected, best = quality["selected_alac"], quality["selected_not_dominated_by_another_alac"]
        duration = quality["duration_ms"]
        if (not isinstance(quality["title"], str) or not quality["title"].strip()
                or not re.fullmatch(r"[0-9]+", quality["song_id"])
                or type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0):
            raise ValueError
        if expected is None:
            if alac or best is not False or quality.get("selected_media_duration_seconds") is not None:
                raise ValueError
            return None
        measured = quality["selected_media_duration_seconds"]
        if (best is not True or type(measured) not in (int, float) or not math.isfinite(measured)
                or measured <= 0 or abs(measured - duration / 1000) > 0.25
                or not isinstance(expected, dict) or expected.get("codec", "alac") != "alac"
                or not _valid_variant({"codec": "alac", **expected})):
            raise ValueError
        keys = ("codec_id", "sample_rate", "bit_depth", "channels")
        if not any(all(item[key] == expected[key] for key in keys) for item in alac):
            raise ValueError
        if any(item["bit_depth"] >= expected["bit_depth"] and item["sample_rate"] >= expected["sample_rate"]
               and item["codec_id"] != expected["codec_id"] for item in alac):
            raise ValueError
        return expected
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    raise QualityReferenceError("The source quality reference is incomplete or invalid")


def _probe_audio(path: Path, ffmpeg_bin: Path) -> dict:
    probe = _run_media_tool("ffprobe.exe", ["-v", "error", "-select_streams", "a", "-show_entries",
                            "stream=index,codec_name,sample_rate,channels,bits_per_sample,bits_per_raw_sample,duration:format=duration,format_name",
                            "-of", "json", str(path)], ffmpeg_bin=ffmpeg_bin)
    if probe.returncode:
        raise FileDefectError("ffprobe could not inspect the completed file", reason="ffprobe_rejected_file")
    try:
        info = json.loads(probe.stdout)
    except ValueError:
        raise ToolUnavailableError("ffprobe did not return a readable inspection report") from None
    if not isinstance(info, dict) or not isinstance(info.get("streams"), list):
        raise ToolUnavailableError("ffprobe returned an incomplete report")
    streams = info["streams"]
    if len(streams) != 1:
        raise FileDefectError("Exactly one audio stream is required", reason="invalid_stream_count")
    stream = streams[0]
    try:
        return {"codec": stream.get("codec_name"), "sample_rate": int(stream.get("sample_rate", 0)),
                "bit_depth": int(stream.get("bits_per_raw_sample") or stream.get("bits_per_sample") or 0),
                "channels": int(stream.get("channels", 0)),
                "duration_seconds": float(stream.get("duration") or info["format"]["duration"])}
    except (KeyError, TypeError, ValueError):
        raise FileDefectError("The audio stream lacks readable format details", reason="invalid_audio_stream") from None


def check(path: Path, *, quality_data=None, quality_path=None, root: Path = ROOT,
          ffmpeg_bin: Path = FFMPEG_BIN) -> dict:
    path = scoped(path, root / "staging", root=root)
    tags = _mp4_tags(path)
    song_id = _song_id(tags)
    quality = quality_data if quality_data is not None else read_quality(
        quality_path or root / "reports" / "quality" / f"{song_id}.json", root=root)
    expected = quality_spec(quality)
    require_validation_tools(ffmpeg_bin)
    actual = _probe_audio(path, ffmpeg_bin)
    if expected is None:
        if actual["codec"] != "alac":
            raise FileDefectError("The staged file is non-ALAC", reason="codec_is_not_alac")
        raise NoAlacReferenceError("The source has no accepted ALAC rendition")

    source_duration = quality["selected_media_duration_seconds"]
    decode = _run_media_tool("ffmpeg.exe", ["-hide_banner", "-nostdin", "-v", "error", "-xerror",
                             "-err_detect", "explode", "-i", str(path), "-map", "0:a:0", "-progress",
                             "pipe:1", "-f", "null", "-"], ffmpeg_bin=ffmpeg_bin, timeout=300)
    progress = dict(line.split("=", 1) for line in decode.stdout.splitlines() if "=" in line)
    out_time = progress.get("out_time_us", "0")
    decoded_seconds = int(out_time) / 1_000_000 if out_time.lstrip("-").isdigit() else 0.0
    metadata = {key: (tags.get(atom) or [""])[0] for key, atom in
                (("title", "\xa9nam"), ("artist", "\xa9ART"), ("album", "\xa9alb"))}
    checks = {
        "codec_is_alac": actual["codec"] == "alac",
        "sample_rate_matches_source": actual["sample_rate"] == expected["sample_rate"],
        "effective_bit_depth_matches_source": actual["bit_depth"] == expected["bit_depth"],
        "channels_match_source": actual["channels"] == library_index.channel_count(expected["channels"]),
        "highest_available_specification_confirmed": quality["selected_not_dominated_by_another_alac"],
        "container_duration_matches_media": abs(actual["duration_seconds"] - source_duration) <= 0.02,
        "decoded_duration_matches_media": abs(decoded_seconds - source_duration) <= 0.02,
        "duration_matches_catalog": abs(actual["duration_seconds"] - quality["duration_ms"] / 1000) <= 0.25,
        "full_decode_exit_success": decode.returncode == 0,
        "no_decoder_error_output": not decode.stderr.strip(),
        "decode_reached_end": progress.get("progress") == "end",
        "metadata_present": all(metadata.values()),
        "title_matches_catalog": metadata["title"] == quality["title"],
        "embedded_song_id_matches_catalog": song_id == quality["song_id"],
    }
    return {"song_id": song_id, "file": str(path), "metadata": metadata, "actual": actual,
            "expected": expected, "source_media_duration_seconds": source_duration,
            "decoded_duration_seconds": decoded_seconds, "checks": checks, "passed": all(checks.values()),
            "sha256": digest(path), "bytes": path.stat().st_size, "decoder_exit_code": decode.returncode,
            "decoder_error_output_present": bool(decode.stderr.strip()), "network_protocols_allowed": ["file", "pipe"],
            "checked_at_utc": utc_now(), "signed_urls_saved": False}


def _staged_relative(path: Path, root: Path) -> Path:
    relative = path.relative_to(root / "staging")
    if relative.parts[0] == ".tasks" and len(relative.parts) > 2:
        return Path(*relative.parts[2:])
    return relative


def _move_no_replace(source: Path, target: Path) -> None:
    # Windows rename is atomic on the project volume and fails if the target exists.
    if os.name == "nt":
        source.rename(target)
    else:
        os.link(source, target)
        source.unlink()


def move_audio_only(path: Path, base: Path, *, root: Path = ROOT) -> Path:
    root = root.resolve()
    path = scoped(path, root / "staging", root=root)
    destination = scoped(base / _staged_relative(path, root), base, root=root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise DestinationConflictError(destination)
    try:
        _move_no_replace(path, destination)
    except FileExistsError:
        raise DestinationConflictError(destination) from None
    return destination


def _sidecars(path: Path, destination: Path, *, include_cover: bool) -> list[dict]:
    sidecars = [{"source": str(path.with_suffix(ext)), "target": str(destination.with_suffix(ext)),
                 "action": "move"} for ext in (".lrc", ".ttml")]
    if include_cover:
        sidecars.extend({"source": str(cover), "target": str(destination.with_name(cover.name)), "action": "copy"}
                        for cover in sorted(path.parent.glob("cover.*")))
    return sidecars


def _copy_no_replace(source: Path, target: Path, base: Path, root: Path) -> None:
    temporary = scoped(target.with_name(f".{target.name}.{uuid4().hex}.tmp"), base, root=root)
    try:
        shutil.copy2(source, temporary)
        _move_no_replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _transfer_plan(sidecars: list[dict], base: Path, root: Path, *, required=False) -> dict:
    result = {"lyrics_moved": [], "covers_copied": [], "pending_sidecars": [], "errors": []}
    for sidecar in sidecars:
        try:
            source = scoped(Path(sidecar["source"]), root / "staging", root=root)
            target = scoped(Path(sidecar["target"]), base, root=root)
            if target.is_file() or (not required and not source.is_file()):
                continue
            if not source.is_file():
                raise FileNotFoundError("Journaled sidecar is missing")
            moving = sidecar["action"] == "move"
            try:
                if moving:
                    _move_no_replace(source, target)
                else:
                    _copy_no_replace(source, target, base, root)
            except FileExistsError:
                if target.is_file():  # Another track may share the same cover.
                    continue
                raise
            if not target.is_file():
                raise FileNotFoundError("Sidecar transfer did not produce a file")
            result["lyrics_moved" if moving else "covers_copied"].append(str(target))
        except (OSError, ValueError, RuntimeError) as error:
            result["pending_sidecars"].append(sidecar)
            result["errors"].append({**sidecar, "error_type": type(error).__name__})
    return result


def transfer_sidecars(staged_audio_path: Path, destination_audio_path: Path, base: Path, *, root: Path = ROOT) -> dict:
    staged = scoped(staged_audio_path, root / "staging", root=root)
    destination = scoped(destination_audio_path, base, root=root)
    return _transfer_plan(_sidecars(staged, destination, include_cover=True), base, root)


def move_audio(path: Path, base: Path, *, root: Path = ROOT) -> Path:
    if base == root / "quarantine":
        return Path(quarantine_staged_file(path, root=root)["destination"])
    destination = move_audio_only(path, base, root=root)
    transfer_sidecars(path, destination, base, root=root)
    return destination


def quarantine_staged_file(path: Path, *, root: Path = ROOT) -> dict:
    root = root.resolve()
    path = scoped(path, root / "staging", root=root)
    base = root / "quarantine"
    relative = _staged_relative(path, root)
    destination = scoped(base / relative, base, root=root)
    destination.parent.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            _move_no_replace(path, destination)
            break
        except FileExistsError:
            unique = relative.with_stem(f"{relative.stem}-{uuid4().hex[:8]}")
            destination = scoped(base / unique, base, root=root)
    sidecars = _transfer_plan(_sidecars(path, destination, include_cover=False), base, root)
    return {"destination": str(destination), "quarantine_path": str(destination), "quarantined": True,
            "sidecars": sidecars, "sidecar_errors": sidecars["errors"]}


def _index_path(root: Path) -> Path:
    return scoped(root / "reports" / "library-index.json", root / "reports", root=root)


def redact_message(value) -> str:
    message = re.sub(r"(?i)(?:https?|skd)://[^\s]+|\bbearer\s+[^\s]+|eyJ[\w=-]+\.[\w=-]+\.[\w=-]+",
                     "[redacted]", str(value))
    return re.sub(r"""(?i)(?:apple[ _-]?id|password|passwd|token|authorization|credentials?|username|2fa)"""
                  r"""['"]?\s*[:=]\s*[^\r\n]+|[\w.%+-]+@[\w.-]+\.[a-z]{2,}(?::\S+)?""",
                  "[redacted]", message)


def _error_message(error: Exception) -> str:
    return " ".join(redact_message(error).split())[:300]


def _retry_import(record: dict, stage: str, reason: str, error: Exception | None = None) -> None:
    hint = ("Release any locks on the library index and retry to finish the import."
            if stage == "index_pending" else "Restore access to the sidecar paths and retry to finish the import.")
    record.update(status="retryable", stage=stage, reason=reason, imported=False, retry_hint=hint)
    if error is not None:
        record.update(error_type=type(error).__name__, error_message=_error_message(error))


def _finish_import(record: dict, pending: dict, *, root: Path, index_writer, sidecar_transfer,
                   checkpoint=None, recovering=False) -> dict:
    base = root / "library"
    destination = scoped(Path(pending["destination"]), base, root=root)
    staged = scoped(Path(pending["staged_path"]), root / "staging", root=root)
    plan = pending.get("pending_sidecars")
    try:
        if plan is not None:
            sidecars = _transfer_plan(plan, base, root, required=True)
        else:
            sidecars = (sidecar_transfer or transfer_sidecars)(staged, destination, base, root=root)
    except (OSError, ValueError, RuntimeError) as error:
        sidecars = {"lyrics_moved": [], "covers_copied": [], "pending_sidecars": plan,
                    "errors": [{"source": str(staged), "target": str(destination),
                                "error_type": type(error).__name__}]}

    record.update(sidecars=sidecars, sidecar_errors=sidecars["errors"], pending_sidecars=sidecars["pending_sidecars"])
    pending["pending_sidecars"] = sidecars["pending_sidecars"]
    try:
        library_index.record_pending_index(root, pending)
        if checkpoint is not None:
            checkpoint(record)
        record["indexed"] = False
        index_path = _index_path(root)
        entry = library_index.build_index_entry(destination, pending["sha256"], pending["metadata"],
                                               pending["audio"], pending["validated_at_utc"],
                                               codec_id=pending.get("codec_id"), task_id=pending.get("task_id"),
                                               source=pending.get("source"))
        committed, existing = library_index.commit_pending_entry(index_path, pending, entry, writer=index_writer)
        if not committed:
            record.update(status="needs_review", stage="complete", reason="index_conflict", imported=False,
                          existing_library_path=existing)
            record.pop("retry_hint", None)
            return record
    except Exception as error:
        _retry_import(record, "index_pending", "index_write_failed", error)
        return record

    record["indexed"] = True
    try:
        if sidecars["errors"]:
            pending["index_written"] = True
            library_index.record_pending_index(root, pending)
            missing = any(item["error_type"] == "FileNotFoundError" for item in sidecars["errors"])
            _retry_import(record, "sidecar_pending", "sidecar_missing" if missing else "sidecar_transfer_failed")
        else:
            library_index.clear_pending_index(root, destination)
            record.update(status="imported", stage="complete", imported=True)
            for key in ("reason", "retry_hint", "error_type", "error_message"):
                record.pop(key, None)
            if recovering:
                record["recovered_index"] = True
    except (OSError, ValueError) as error:
        _retry_import(record, "index_pending", "pending_index_update_failed", error)
    return record


def import_validated_record(path: Path, record: dict, *, root: Path = ROOT, task_id: str | None = None,
                            source_info: dict | None = None, index_writer=None, sidecar_transfer=None,
                            checkpoint=None) -> dict:
    root = root.resolve()
    path = scoped(path, root / "staging", root=root)
    base = root / "library"
    destination = scoped(base / _staged_relative(path, root), base, root=root)
    if destination.exists():
        raise DestinationConflictError(destination)
    codec_id = record["expected"].get("codec_id") if task_id else None
    prior = library_index.load_index(_index_path(root)).get(record["song_id"])
    pending = {"song_id": record["song_id"], "staged_path": str(path), "destination": str(destination),
               "prior_index_entry": prior,
               "library_path": str(destination), "sha256": record["sha256"], "metadata": record["metadata"],
               "audio": record["actual"], "validated_at_utc": record["checked_at_utc"], "codec_id": codec_id,
               "task_id": task_id, "source": source_info, "pending_sidecars": None, "index_written": False}
    # The recovery information survives termination immediately after the rename.
    library_index.record_pending_index(root, pending)
    try:
        move_audio_only(path, base, root=root)
    except (OSError, DestinationConflictError):
        library_index.clear_pending_index(root, destination)
        raise

    record.update(library_path=str(destination), destination=str(destination), audio_moved=True,
                  indexed=False, audio=pending["audio"], validated_at_utc=pending["validated_at_utc"],
                  source=source_info, codec_id=codec_id, prior_index_entry=prior)
    try:
        record["sha256_after_move"] = digest(destination)
    except OSError as error:
        _retry_import(record, "index_pending", "library_file_unreadable", error)
        return record
    record["file_unchanged_by_import"] = record["sha256_after_move"] == record["sha256"]
    if not record["file_unchanged_by_import"]:
        record.update(status="needs_review", stage="complete", imported=False, reason="post_move_hash_mismatch")
        return record
    _retry_import(record, "index_pending", "index_pending")
    return _finish_import(record, pending, root=root, index_writer=index_writer,
                          sidecar_transfer=sidecar_transfer, checkpoint=checkpoint)


def recover_pending_import(pending: dict, *, root: Path = ROOT, index_writer=None,
                           sidecar_transfer=None, checkpoint=None) -> dict:
    root = root.resolve()
    destination = scoped(Path(pending["destination"]), root / "library", root=root)
    record = {**pending, "file": pending["staged_path"], "destination": str(destination),
              "library_path": str(destination), "audio_moved": True, "passed": True,
              "indexed": bool(pending.get("index_written")), "actual": pending["audio"],
              "checked_at_utc": pending["validated_at_utc"], "signed_urls_saved": False}
    _retry_import(record, "index_pending", "index_pending")
    try:
        record["sha256_after_move"] = digest(destination)
    except OSError as error:
        _retry_import(record, "index_pending", "library_file_unreadable", error)
        record["retry_hint"] = "Restore access to the audio at the reported library path and retry."
        return record
    record["file_unchanged_by_import"] = record["sha256_after_move"] == pending["sha256"]
    if not record["file_unchanged_by_import"]:
        record.update(status="needs_review", stage="complete", reason="post_move_hash_mismatch", indexed=False)
        record.pop("retry_hint")
        return record
    return _finish_import(record, dict(pending), root=root, index_writer=index_writer,
                          sidecar_transfer=sidecar_transfer, checkpoint=checkpoint, recovering=True)


def failure_record(path: Path, error: ValidationErrorBase) -> dict:
    record = {"file": str(path), "passed": False, "status": error.outcome, "reason": error.reason,
              "error_type": type(error).__name__, "error_message": _error_message(error),
              "quarantined": False, "retained_in_staging": path.is_file(),
              "signed_urls_saved": False}
    if error.retry_hint:
        record["retry_hint"] = error.retry_hint
    if isinstance(error, DestinationConflictError):
        record["existing_library_path"] = str(error.existing_path)
    return record


def validate_staged_file(path: Path, *, root: Path = ROOT, ffmpeg_bin: Path = FFMPEG_BIN,
                         quality_data=None, quality_path=None, import_files=True,
                         task_id=None, source_info=None, index_writer=None, sidecar_transfer=None,
                         checkpoint=None) -> dict:
    path = scoped(path, root / "staging", root=root)
    record = {}
    try:
        record = check(path, quality_data=quality_data, quality_path=quality_path, root=root, ffmpeg_bin=ffmpeg_bin)
        if not record["passed"]:
            record["failed_checks"] = [key for key, passed in record["checks"].items() if not passed]
            raise FileDefectError("The staged file failed one or more validation checks")
        if import_files:
            return import_validated_record(path, record, root=root, task_id=task_id, source_info=source_info,
                                           index_writer=index_writer, sidecar_transfer=sidecar_transfer,
                                           checkpoint=checkpoint)
        record["status"] = "validated"
    except ValidationErrorBase as error:
        failure = failure_record(path, error)
        if isinstance(error, DestinationConflictError):
            failure["passed"] = record["passed"]
        record.update(failure)
        if isinstance(error, FileDefectError):
            record.setdefault("failed_checks", [error.reason])
            if not import_files:
                record["status"] = "failed"
            else:
                try:
                    record.update(quarantine_staged_file(path, root=root), retained_in_staging=False)
                except (OSError, ValueError) as isolation_error:
                    record.update(status="retryable", reason="quarantine_move_failed",
                                  isolation_error_type=type(isolation_error).__name__,
                                  retry_hint="Restore access to staging and quarantine, then retry.")
        elif "song_id" not in record:
            try:
                record["song_id"] = catalog_id(path)
            except (FileDefectError, OSError):
                pass
    except (OSError, ValueError) as error:
        record.update(failure_record(path, ValidationErrorBase("Validation could not access project files")),
                      error_type=type(error).__name__)
    return record


def _task_record(path, task_id, args, runner):
    """Use only the owning task's saved evidence, even for a check without --import."""
    root = runner.root
    try:
        if args.import_files:
            task = runner.retry_task(task_id, staged_path=path, fetch_quality=args.fetch_quality)
        else:
            task = task_store.load_task_record(root, task_id)
        track, = [t for t in task["tracks"] if t.get("staged_path") and Path(t["staged_path"]) == path]
    except (LookupError, FileNotFoundError, ValueError):
        return {"task_id": task_id, "file": str(path), "status": "needs_review", "passed": False,
                "reason": "task_checkpoint_missing", "retained_in_staging": path.is_file(), "signed_urls_saved": False}
    if not args.import_files:
        artifacts = task_store.task_artifacts_dir(root, task_id)
        reference = scoped(artifacts / "quality" / f"{track['song_id']}.json", artifacts, root=root)
        return {**validate_staged_file(path, root=root, quality_path=reference, ffmpeg_bin=runner.ffmpeg_bin,
                                       import_files=False), "task_id": task_id}
    report = {}
    if track.get("validation_report_path"):
        artifacts = task_store.task_artifacts_dir(root, task_id)
        report_path = scoped(Path(track["validation_report_path"]), artifacts, root=root)
        if report_path.is_file():
            report = json.loads(report_path.read_text(encoding="utf-8"))
    return {**report, **track, "file": str(path), "signed_urls_saved": False}


def _standalone_record(path: Path, args, runner) -> dict:
    from music_qa import report_fields
    from pipeline_source import SessionUnavailableError

    root, ffmpeg_bin = runner.root, runner.ffmpeg_bin
    pending = library_index.find_pending_index(root, staged_path=path)
    parts = path.relative_to(root / "staging").parts
    owner = (pending or {}).get("task_id")
    if parts and parts[0].casefold() == ".tasks":
        if len(parts) < 3 or (owner and owner.casefold() != parts[1].casefold()):
            raise ValueError("Invalid task staging path")
        owner = owner or parts[1]
    if owner:
        return _task_record(path, owner, args, runner)
    if args.import_files and pending and not path.exists():
        return recover_pending_import(pending, root=root)
    quality_path = None
    if args.fetch_quality:
        try:
            song_id = catalog_id(path)
        except (FileDefectError, OSError):
            pass  # The shared validator records and handles the file outcome.
        else:
            quality_path = scoped(root / "reports" / "quality" / f"{song_id}.json", root / "reports", root=root)
            try:
                quality_spec(read_quality(quality_path, root=root))
            except QualityReferenceError:
                try:
                    require_validation_tools(ffmpeg_bin)
                    session, regions = runner.online_session()
                    quality = session.inspect_track_quality(song_id, regions[0], session.language, regions)
                    library_index.atomic_write_json(quality_path, report_fields(quality))
                except SessionUnavailableError as error:
                    failure = QualityReferenceError("The Apple Music session is unavailable for source verification",
                                                    reason="quality_lookup_failed", retry_hint=error.retry_hint)
                    return {**failure_record(path, failure), "song_id": song_id}
                except ValidationErrorBase as error:
                    return {**failure_record(path, error), "song_id": song_id}
    return validate_staged_file(path, root=root, quality_path=quality_path, ffmpeg_bin=ffmpeg_bin,
                                import_files=args.import_files)


def main(args, *, root: Path = ROOT, ffmpeg_bin: Path = FFMPEG_BIN) -> bool:
    from pipeline import PipelineRunner

    with PipelineRunner(root=root, ffmpeg_bin=ffmpeg_bin) as runner:
        root = runner.root
        staging = scoped(root / "staging", root / "staging", root=root)
        paths = [Path(value) for value in args.files] if args.files else sorted(staging.rglob("*.m4a"))
        paths = [scoped(path, staging, root=root) for path in paths]
        if args.import_files and not args.files:
            for pending in library_index.load_pending_index(root).values():
                path = scoped(Path(pending["staged_path"]), staging, root=root)
                if path not in paths:
                    paths.append(path)
        if not paths:
            print("No staged M4A files need validation.")
            return True

        directory = scoped(root / "reports" / "validation", root / "reports", root=root)
        results = []
        for path in dict.fromkeys(paths):
            record = _standalone_record(path, args, runner)
            if record["status"] == "retryable" and args.import_files and record.get("task_id"):
                record["retry_command"] = task_store.retry_command(root, record["task_id"])
            elif record["status"] == "retryable":
                fetch_quality = args.fetch_quality or record["reason"] in {"missing_quality_reference", "quality_lookup_failed"}
                fetch = " --fetch-quality" if fetch_quality else ""
                action = " --import" if args.import_files else ""
                record["retry_command"] = f'"{sys.executable}" -B "{root / "scripts" / "validate_audio.py"}"{action}{fetch} "{path}"'
            if song_id := record.get("song_id"):
                report_path = scoped(directory / f"{song_id}.json", directory, root=root)
                library_index.atomic_write_json(report_path, record)
            results.append(record)
            print(json.dumps(record, ensure_ascii=False), flush=True)

        while True:
            run_path = scoped(directory / "runs" / f"{generate_task_id(root)}.json", directory, root=root)
            if not run_path.exists():
                break
        library_index.atomic_write_json(run_path, results)
        library_index.atomic_write_json(scoped(directory / "latest-run.json", directory, root=root), results)
        return all(record["status"] in {"validated", "imported"} for record in results)


if __name__ == "__main__":
    configure_environment()
    # Share the exception classes with the runner when this file is used as the entry point.
    sys.modules["validate_audio"] = sys.modules[__name__]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*")
    parser.add_argument("--import", dest="import_files", action="store_true")
    parser.add_argument("--fetch-quality", action="store_true")
    try:
        raise SystemExit(0 if main(parser.parse_args()) else 1)
    except (KeyboardInterrupt, EOFError):
        print("Validation/import cancelled.")
        raise SystemExit(130)
    except ActiveInstanceError as error:
        print(str(error))
        raise SystemExit(2)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Validation/import stopped ({type(error).__name__}).")
        raise SystemExit(1)
