"""Fully decode staged ALAC and import only files matching source QA."""

from contextvars import ContextVar
import hashlib
import json
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
from uuid import uuid4

from mutagen import MutagenError
from mutagen.mp4 import MP4, MP4Cover

from catalog_metadata import (MAX_COVER_BYTES, CatalogParser, cover_acquisition_fields, cover_source_fields,
                              default_language_for_regions, extract_edition_markers, format_edition, is_valid_cover_bytes,
                              normalize_region, redact_message, report_safe, safe_metadata_text, source_fields)
import library_index
from music_qa import audio_fields, catalog_fields, report_fields
from project_paths import FFMPEG_BIN, ROOT, configure_environment, scoped, scoped_files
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

    def __init__(self, message: str, *, reason: str | None = None, retry_hint: str | None = None,
                 lookup_details: dict | None = None):
        super().__init__(message)
        self.lookup_details = lookup_details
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

    def __init__(self, existing_path: Path, *, detail=None, pcm_match=None, pcm_sha256=None,
                 existing_pcm_sha256=None):
        super().__init__("The destination already exists")
        self.existing_path = existing_path
        self.conflict_detail = detail
        self.pcm_match = pcm_match
        self.pcm_sha256 = pcm_sha256
        self.existing_pcm_sha256 = existing_pcm_sha256


class DuplicateConflictError(ValidationErrorBase):
    outcome = "needs_review"
    retry_hint = None

    def __init__(self, existing_path: Path | None, *, reason="pcm_mismatch", detail=None, pcm_match=None,
                 pcm_sha256=None, existing_pcm_sha256=None):
        super().__init__("The staged audio needs review against the indexed file", reason=reason)
        self.existing_path = existing_path
        self.conflict_detail = detail
        self.pcm_match = pcm_match
        self.pcm_sha256 = pcm_sha256
        self.existing_pcm_sha256 = existing_pcm_sha256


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
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if tool_name == "ffplay.exe" else 0,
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
    # AVERROR_INVALIDDATA is also a high-bit value on Windows (0xBEBBB1B7).
    if (result.returncode < 0 or result.returncode >= 0xC0000000 or access_error
            or result.returncode in (0x80000003, 0x80000004)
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


def _atoms(tags, key):
    values = tags.get(key) if tags is not None else None
    return values if isinstance(values, (list, tuple)) else ()


def resolve_trusted_cover_source(destination: Path, tags: dict, cover_acquisition: dict | None, *,
                                 root: Path) -> dict | None:
    acquisition = cover_acquisition_fields(cover_acquisition)
    if acquisition is None or _matching_cover_atom(tags, acquisition) is None:
        return None
    base = root / "library"
    file = f"cover.{acquisition['format']}"
    try:
        library_index.check_media_path(destination, base, root)
        if destination.suffix.lower() != ".m4a" or not destination.is_file():
            return None
        target = scoped(destination.parent / file, base, root=root)
    except (OSError, ValueError, RuntimeError):
        return None
    if _verified_cover(target, base, root, acquisition) is not None:
        return cover_source_fields({**acquisition, "file": file})
    return None


def _verified_cover(path, base, root, acquisition):
    return library_index.read_verified_cover_bytes(path, base, root=root, expected_format=acquisition["format"],
                                                   expected_sha256=acquisition["sha256"],
                                                   expected_bytes=acquisition["bytes"])


def _matching_cover_atom(tags, acquisition):
    expected = MP4Cover.FORMAT_PNG if acquisition["format"] == "png" else MP4Cover.FORMAT_JPEG
    for item in _atoms(tags, "covr"):
        if (getattr(item, "imageformat", expected) == expected
                and is_valid_cover_bytes(item, acquisition["format"]) and len(item) == acquisition["bytes"]
                and hashlib.sha256(item).hexdigest() == acquisition["sha256"]):
            return bytes(item)
    return None


def _song_id(tags: dict) -> str:
    values = _atoms(tags, "cnID")
    if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]*", str(values[0])):
        raise FileDefectError("An embedded Apple song ID is required", reason="missing_song_id")
    return str(values[0])


def catalog_id(path: Path) -> str:
    return _song_id(_mp4_tags(path))


def extract_file_tags(tags):
    """Read known MP4 atoms without including image bytes or lyrics text."""
    text_atoms = {"title": "©nam", "artist": "©ART", "album": "©alb", "album_artist": "aART",
                  "album_release_date": "©day", "purchase_date": "purd", "composer": "©wrt",
                  "record_label": "©pub", "copyright": "cprt", "isrc": "----:com.apple.iTunes:ISRC",
                  "upc": "----:com.apple.iTunes:BARCODE"}
    result = {}
    for key, atom in text_atoms.items():
        values = _atoms(tags, atom)
        if values:
            value = values[0]
            if isinstance(value, bytes):
                value = value.decode("utf-8", errors="replace")
            if value := safe_metadata_text(value):
                result[key] = value
    if genres := _atoms(tags, "©gen"):
        result["genre_names"] = [value for item in genres if (value := safe_metadata_text(item))]
    for atom, number, count in (("trkn", "track_number", "track_count"), ("disk", "disc_number", "disc_count")):
        if (values := _atoms(tags, atom)) and isinstance(values[0], (list, tuple)):
            result.update((key, value) for key, value in zip((number, count), values[0])
                          if type(value) is int and value > 0)
    for atom, key in (("cnID", "song_id"), ("plID", "album_id"), ("atID", "artist_id")):
        if (values := _atoms(tags, atom)) and type(values[0]) is int and values[0] > 0:
            result[key] = str(values[0])
    if (ratings := _atoms(tags, "rtng")) and type(ratings[0]) is int:
        result.update(rating=ratings[0], content_rating={0: "unrated", 1: "explicit", 2: "clean"}.get(ratings[0]))
    formats = {MP4Cover.FORMAT_JPEG: "jpeg", MP4Cover.FORMAT_PNG: "png"}
    result["embedded_cover"] = [{"format": formats.get(item.imageformat, "unknown"), "bytes": len(item)}
                                for item in _atoms(tags, "covr") if isinstance(item, MP4Cover) and item]
    characters = sum(len(item) for item in _atoms(tags, "©lyr") if isinstance(item, str) and item.strip())
    result["embedded_lyrics"] = {"present": bool(characters), "characters": characters}
    markers = extract_edition_markers(title=result.get("title"), album=result.get("album"),
                                      is_compilation=(tags or {}).get("cpil"))
    result.update(edition_markers=markers, edition=format_edition(markers))
    return result


_COVER_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".avif"}


def _covers(directory, root):
    directory = scoped(directory, directory, root=root)
    for path in sorted(directory.glob("cover.*")):
        if path.stem.lower() == "cover" and path.suffix.lower() in _COVER_EXTENSIONS:
            yield path


def inspect_sidecar_assets(audio_path, base, *, root=ROOT):
    audio_path = scoped(audio_path, base, root=root)
    results = {}
    for key, candidates in (("cover", _covers(audio_path.parent, root)),
                            ("lyrics", [audio_path.with_suffix(ext) for ext in (".lrc", ".ttml")])):
        files = []
        for candidate in candidates:
            try:
                path = scoped(candidate, audio_path.parent, root=root)
                if path == candidate and path.is_file():
                    files.append({"file": str(path), "format": candidate.suffix.lstrip(".").lower(),
                                  "bytes": path.stat().st_size})
            except (OSError, ValueError, RuntimeError):
                continue
        results[key] = {"sidecars": files}
    return results


def _artifact_assets(path, base, tags, root):
    assets = inspect_sidecar_assets(path, base, root=root)
    assets["cover"]["embedded"] = tags["embedded_cover"]
    assets["lyrics"]["embedded"] = tags["embedded_lyrics"]
    return assets


def inspect_library_artifact(path, *, root=ROOT):
    path = scoped(path, root / "library", root=root)
    tags = extract_file_tags(_mp4_tags(path))
    return {"tags": tags, "assets": _artifact_assets(path, root / "library", tags, root), "edition": tags["edition"]}


_AUDIT_TAGS = {
    "artist": ("artist", "Artist"), "album": ("album", "Album"), "album_artist": ("album_artist", "Album artist"),
    "album_id": ("album_id", "Album ID"), "track_number": ("track_number", "Track number"),
    "disc_number": ("disc_number", "Disc number"), "album_release_date": ("album_release_date", "Album date"),
    "release_date": ("purchase_date", "Track date"), "genre_names": ("genre_names", "Genres"),
    "composer": ("composer", "Composer"), "record_label": ("record_label", "Record label"),
    "copyright": ("copyright", "Copyright"), "isrc": ("isrc", "ISRC"), "upc": ("upc", "UPC"),
    "content_rating": ("content_rating", "Content rating"),
}
_AUDIT_FIELDS = {*_AUDIT_TAGS, "track_count", "has_artwork", "has_lyrics", "has_time_synced_lyrics"}


def audit_tags(file_tags, assets, quality):
    """Compare known catalog expectations without adding any validation gates."""
    warnings = []
    quality = catalog_fields(quality or {})
    fields = _AUDIT_TAGS
    # The ripper embeds the track total for each disc. The catalog gives the album total.
    if file_tags.get("disc_count") == 1:
        fields = {**fields, "track_count": ("track_count", "Track count")}
    for key, (file_key, label) in fields.items():
        if expected := quality.get(key):
            actual = file_tags.get(file_key)
            if actual is None or actual == []:
                warnings.append(f"{label} missing from file tags")
            elif actual != expected:
                warnings.append(f"{label} differs (file {actual}, catalog {expected})")
    cover = file_tags.get("embedded_cover") or any(item["bytes"] for item in assets.get("cover", {}).get("sidecars", []))
    lyrics = (file_tags.get("embedded_lyrics") or {}).get("present") or any(
        item["bytes"] for item in assets.get("lyrics", {}).get("sidecars", []))
    if quality.get("has_artwork") is True and not cover:
        warnings.append("Cover missing (catalog lists artwork)")
    if (quality.get("has_lyrics") is True or quality.get("has_time_synced_lyrics") is True) and not lyrics:
        warnings.append("Lyrics missing (catalog lists lyrics)")
    return report_safe(warnings)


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
        return (library_index.channel_count(item["channels"]) == 2
                and all(type(item[key]) is int and item[key] > 0 for key in ("sample_rate", "bit_depth"))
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
    if probe.returncode or probe.stderr.strip():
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
    if not isinstance(stream, dict):
        raise ToolUnavailableError("ffprobe returned a malformed stream report")
    try:
        return {"codec": stream.get("codec_name"), "sample_rate": int(stream.get("sample_rate", 0)),
                "bit_depth": int(stream.get("bits_per_raw_sample") or stream.get("bits_per_sample") or 0),
                "channels": int(stream.get("channels", 0)),
                "duration_seconds": float(stream.get("duration") or info["format"]["duration"])}
    except (KeyError, TypeError, ValueError):
        raise FileDefectError("The audio stream lacks readable format details", reason="invalid_audio_stream") from None


def _decoded_seconds(result):
    progress = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    out_time = progress.get("out_time_us", "")
    if not result.returncode and not result.stderr.strip() and (
            progress.get("progress") != "end" or not re.fullmatch(r"-?\d+", out_time)):
        raise ToolUnavailableError("ffmpeg returned incomplete decode progress")
    return (int(out_time) / 1_000_000 if out_time.lstrip("-").isdigit() else 0.0), progress.get("progress")


def pcm_sha256(path: Path, *, root: Path = ROOT, ffmpeg_bin: Path = FFMPEG_BIN,
               actual: dict | None = None) -> tuple[str, dict]:
    """Hash native PCM from a scoped ALAC file in one strict decode."""
    base = root / ("library" if path.is_relative_to(root / "library") else "staging")
    path = scoped(path, base, root=root)
    actual = actual or _probe_audio(path, ffmpeg_bin)
    if (actual["codec"] != "alac" or actual["bit_depth"] not in (16, 24, 32)
            or actual["sample_rate"] <= 0 or actual["channels"] <= 0):
        raise FileDefectError("A supported ALAC stream is required for PCM hashing", reason="pcm_decode_failed")
    result = _run_media_tool("ffmpeg.exe", ["-hide_banner", "-nostdin", "-v", "error", "-xerror",
                             "-err_detect", "explode", "-i", str(path), "-map", "0:a:0",
                             "-progress", "pipe:1", "-c:a", f"pcm_s{actual['bit_depth']}le",
                             "-f", "hash", "-hash", "sha256", "-"],
                             ffmpeg_bin=ffmpeg_bin, timeout=300)
    seconds, _ = _decoded_seconds(result)
    if (result.returncode or result.stderr.strip() or seconds <= 0
            or not math.isfinite(actual["duration_seconds"]) or abs(seconds - actual["duration_seconds"]) > 0.02):
        raise FileDefectError("Could not decode and hash the complete ALAC stream", reason="pcm_decode_failed")
    hashes = re.findall(r"^SHA256=([0-9a-f]{64})$", result.stdout, re.MULTILINE)
    if len(hashes) != 1:
        raise ToolUnavailableError("ffmpeg did not return a readable PCM digest")
    return hashes[0], actual


def verify_library_audio(path: Path, song_id: str, expected_alac: dict, *, root: Path = ROOT,
                         ffmpeg_bin: Path = FFMPEG_BIN) -> dict:
    path = scoped(path, root / "library", root=root)
    try:
        if catalog_id(path) != song_id:
            return {"ok": False, "detail": "song_id_mismatch"}
        actual = _probe_audio(path, ffmpeg_bin)
        if actual["codec"] != "alac":
            return {"ok": False, "detail": "codec_is_not_alac"}
        if not library_index.tier_matches({"audio": actual}, expected_alac):
            return {"ok": False, "detail": "tier_mismatch"}
        pcm, _ = pcm_sha256(path, root=root, ffmpeg_bin=ffmpeg_bin, actual=actual)
    except FileDefectError as error:
        return {"ok": False, "detail": error.reason}
    except OSError:
        return {"ok": False, "detail": "library_file_unreadable"}
    return {"ok": True, "audio": actual, "pcm_sha256": pcm}


def inspect_existing_library_match(index: dict, song_id: str, expected_alac: dict, *, root: Path = ROOT,
                                   ffmpeg_bin: Path = FFMPEG_BIN, source_duration=None) -> dict:
    base = root / "library"
    info = {"match": None, "index_key": None, "library_path": None, "pcm_sha256": None,
            "missing_entries": [], "missing_keys": [], "unverified_entries": [],
            "other_tier_entries": [], "unverified_other_tier_entries": []}
    matches = dict(library_index.matching_index_entries(index, song_id, expected_alac))
    others = dict(library_index.other_tier_entries(index, song_id, expected_alac))
    for key, entry in index.items():
        if key != song_id and not (isinstance(key, str) and key.startswith(song_id + "::")):
            continue
        if not isinstance(entry, dict):
            info["unverified_entries"].append((key, entry, None, "invalid_index_entry"))
            continue
        try:
            path = scoped(Path(entry["file"]), base, root=root)
            if not Path(entry["file"]).is_absolute() or str(path) != redact_message(path) or path.suffix.lower() != ".m4a":
                raise ValueError("Sensitive library path")
        except (KeyError, OSError, TypeError, ValueError, RuntimeError):
            info["unverified_entries"].append((key, entry, None, "invalid_index_path"))
            continue
        try:
            try:
                path.stat()
            except FileNotFoundError:
                info["missing_keys"].append(key)
                if key not in others or key == song_id and not matches:
                    info["missing_entries"].append((key, entry, path))
                continue
            if not path.is_file() or not library_index.valid_entry(entry):
                detail = "invalid_index_entry"
            elif key not in matches and key not in others:
                detail = "inconsistent_index_tier"
            elif key in matches and len(matches) > 1:
                detail = "duplicate_index_tier"
            elif digest(path) != entry["sha256"]:
                detail = "sha256_mismatch"
            else:
                expected = entry["audio"] if key in others else expected_alac
                verified = verify_library_audio(path, song_id, expected, root=root, ffmpeg_bin=ffmpeg_bin)
                if not verified["ok"]:
                    detail = verified["detail"]
                elif key in others:
                    info["other_tier_entries"].append({"index_key": key, "file": str(path), "audio": verified["audio"],
                                                       "codec_id": library_index.infer_entry_codec_id(entry)})
                    continue
                elif source_duration is not None and abs(verified["audio"]["duration_seconds"] - source_duration) > 0.02:
                    detail = "source_duration_mismatch"
                else:
                    info.update(match={**entry, "audio": verified["audio"], "file": str(path)},
                                index_key=key, library_path=path, pcm_sha256=verified["pcm_sha256"])
                    continue
        except OSError:
            detail = "library_file_unreadable"
        if key in others and library_index.valid_entry(entry):
            info["unverified_other_tier_entries"].append((key, entry, path, detail))
        else:
            info["unverified_entries"].append((key, entry, path, detail))

    if info["unverified_entries"]:
        info["match"] = None
    elif len(matches) > 1:
        info["unverified_entries"].append((song_id, None, None, "duplicate_index_tier"))
    return info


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
    decoded_seconds, progress = _decoded_seconds(decode)
    metadata = {key: (_atoms(tags, atom) or [""])[0] for key, atom in
                (("title", "\xa9nam"), ("artist", "\xa9ART"), ("album", "\xa9alb"))}
    title_matches = metadata["title"] == quality["title"]
    if "title_sha256" in quality:
        title_matches = (safe_metadata_text(metadata["title"]) == quality["title"]
                         and hashlib.sha256(metadata["title"].encode("utf-8")).hexdigest() == quality["title_sha256"])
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
        "decode_reached_end": progress == "end",
        "metadata_present": all(isinstance(value, str) and value.strip() for value in metadata.values()),
        "title_matches_catalog": title_matches,
        "embedded_song_id_matches_catalog": song_id == quality["song_id"],
    }
    file_tags = extract_file_tags(tags)
    assets = _artifact_assets(path, root / "staging", file_tags, root)
    catalog = catalog_fields(quality)
    tag_expectations = {key: value for key, value in catalog.items() if key in _AUDIT_FIELDS}
    return {"song_id": song_id, "file": str(path),
            "metadata": {key: safe_metadata_text(value) or "" for key, value in metadata.items()}, "actual": actual,
            "catalog": catalog, "source": source_fields(quality),
            "tags": file_tags, "assets": assets, "tag_warnings": audit_tags(file_tags, assets, tag_expectations),
            "tag_expectations": tag_expectations, "expected": audio_fields(expected), "source_media_duration_seconds": source_duration,
            "decoded_duration_seconds": decoded_seconds, "checks": checks, "passed": all(checks.values()),
            "sha256": digest(path), "bytes": path.stat().st_size, "decoder_exit_code": decode.returncode,
            "decoder_error_output_present": bool(decode.stderr.strip()), "network_protocols_allowed": ["file", "pipe"],
            "checked_at_utc": utc_now(), "signed_urls_saved": False}


def _staged_relative(path: Path, root: Path) -> Path:
    relative = path.relative_to(root / "staging")
    if relative.parts[0].casefold() == ".tasks" and len(relative.parts) > 2:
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


def _sidecars(path: Path, destination: Path, *, include_cover: bool, root: Path) -> list[dict]:
    sidecars = [{"source": str(path.with_suffix(ext)), "target": str(destination.with_suffix(ext)),
                 "action": "move"} for ext in (".lrc", ".ttml")]
    if include_cover:
        sidecars.extend({"source": str(cover), "target": str(destination.with_name(cover.name)), "action": "copy"}
                        for cover in _covers(path.parent, root))
    return sidecars


def _copy_no_replace(source: Path, target: Path, base: Path, root: Path, *, data: bytes | None = None) -> None:
    source = scoped(source, root / "staging", root=root)
    target = scoped(target, base, root=root)
    temporary = scoped(target.with_name(f".{target.name}.{uuid4().hex}.tmp"), base, root=root)
    if data is None:
        data = library_index.read_cover_bytes(source, root / "staging", root)
    if not 0 < len(data) <= MAX_COVER_BYTES:
        raise ValueError("Invalid cover size")
    stream = temporary.open("xb")
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        library_index.check_media_path(temporary, base, root)
        scoped(target, base, root=root)
        _move_no_replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _transfer_plan(sidecars: list[dict], base: Path, root: Path, *, required=False,
                   cover_acquisition=None, embedded_tags=None) -> dict:
    result = {"lyrics_moved": [], "covers_copied": [], "covers_preserved": [], "pending_sidecars": [], "errors": []}
    for sidecar in sidecars:
        try:
            source = scoped(Path(sidecar["source"]), root / "staging", root=root)
            target = scoped(Path(sidecar["target"]), base, root=root)
            if source != Path(sidecar["source"]) or target != Path(sidecar["target"]):
                raise ValueError("Sidecar redirects are unsafe")
            moving = sidecar["action"] == "move"
            if not moving and cover_acquisition and target.name.lower() != f"cover.{cover_acquisition['format']}":
                # A different format can belong to a sibling still awaiting import.
                continue
            if target.is_file():
                if not moving:
                    result["covers_preserved"].append(str(target))
                continue
            if not source.is_file() and (moving or not cover_acquisition):
                if not required:
                    continue
                raise FileNotFoundError("Journaled sidecar is missing")
            try:
                if moving:
                    _move_no_replace(source, target)
                elif cover_acquisition:
                    # The shared sidecar may have been overwritten (or removed).
                    # Only copy the bytes this audio actually embeds.
                    data = _matching_cover_atom(embedded_tags, cover_acquisition)
                    if data is None:
                        raise ValueError("Staged cover does not match this track")
                    _copy_no_replace(source, target, base, root, data=data)
                else:
                    _copy_no_replace(source, target, base, root)
            except FileExistsError:
                if scoped(target, base, root=root) == target and target.is_file():
                    if not moving:
                        result["covers_preserved"].append(str(target))
                    continue
                raise
            if not target.is_file():
                raise FileNotFoundError("Sidecar transfer did not produce a file")
            result["lyrics_moved" if moving else "covers_copied"].append(str(target))
        except (OSError, ValueError, RuntimeError) as error:
            result["pending_sidecars"].append(sidecar)
            result["errors"].append({**sidecar, "error_type": type(error).__name__})
    return result


_transfer_context = ContextVar("transfer_context", default=None)


def transfer_sidecars(staged_audio_path: Path, destination_audio_path: Path, base: Path, *, root: Path = ROOT,
                      cover_acquisition=None, embedded_tags=None) -> dict:
    staged = scoped(staged_audio_path, root / "staging", root=root)
    destination = scoped(destination_audio_path, base, root=root)
    context = _transfer_context.get()
    if context and context[:2] == (staged, destination):
        cover_acquisition, embedded_tags = context[2:]
    return _transfer_plan(_sidecars(staged, destination, include_cover=True, root=root), base, root,
                          cover_acquisition=cover_acquisition_fields(cover_acquisition), embedded_tags=embedded_tags)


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
    sidecars = _transfer_plan(_sidecars(path, destination, include_cover=False, root=root), base, root)
    return {"destination": str(destination), "quarantine_path": str(destination), "quarantined": True,
            "sidecars": sidecars, "sidecar_errors": sidecars["errors"]}


def _index_path(root: Path) -> Path:
    return scoped(root / "reports" / "library-index.json", root / "reports", root=root)


def _error_message(error: Exception) -> str:
    return " ".join(redact_message(error).split())[:300]


def _retry_import(record: dict, stage: str, reason: str, error: Exception | None = None) -> None:
    hint = ("Release any locks on the library index and retry to finish the import."
            if stage == "index_pending" else "Restore access to the sidecar paths and retry to finish the import.")
    record.update(status="retryable", stage=stage, reason=reason, imported=False, retry_hint=hint)
    if error is not None:
        record.update(error_type=type(error).__name__, error_message=_error_message(error))


def _pending_entry(pending):
    return library_index.build_index_entry(pending["destination"], pending["sha256"], pending["metadata"],
                                           pending["audio"], pending["validated_at_utc"],
                                           codec_id=pending.get("codec_id"), task_id=pending.get("task_id"),
                                           source=pending.get("source"), tags=pending.get("tags"),
                                           assets=pending.get("assets"), tag_warnings=pending.get("tag_warnings"),
                                           cover_source=pending.get("cover_source"))


def _refresh_artifact(pending, destination, root):
    tags = pending.get("tags")
    if not isinstance(tags, dict) or not {"embedded_cover", "embedded_lyrics"} <= tags.keys():
        tags = extract_file_tags(_mp4_tags(destination))
    assets = _artifact_assets(destination, root / "library", tags, root)
    expectations = pending.get("tag_expectations")
    if expectations is None:
        expectations = pending.get("catalog_audit_context") or pending.get("catalog")
    if expectations is None:
        # Older journals may have warnings but no expectations to re-audit.
        warnings = list(pending.get("tag_warnings") or [])
        for key, label in (("cover", "Cover"), ("lyrics", "Lyrics")):
            if any(item["bytes"] for item in assets[key]["sidecars"]):
                warnings = [item for item in warnings if not item.startswith(f"{label} missing (catalog lists ")]
    else:
        warnings = audit_tags(tags, assets, expectations)
    return {"tags": tags, "assets": assets, "tag_warnings": warnings}


def _index_conflict(record, existing):
    record.update(status="needs_review", stage="complete", reason="index_conflict", imported=False,
                  indexed=False, existing_library_path=existing)
    record.pop("retry_hint", None)
    return record


def _recovered_cover_copies(pending, staged, destination, acquisition, known, root):
    """Verify a cover left between the no-replace copy and its journal write."""
    recovered = set()
    for file, before in (pending.get("cover_targets_before") or {}).items():
        if before is not False or Path(file) in known:
            continue
        try:
            target = scoped(Path(file), root / "library", root=root)
            if (target.parent != destination.parent or target.stem.lower() != "cover"
                    or target.suffix.lower() not in _COVER_EXTENSIONS or not target.is_file()):
                continue
            if acquisition:
                if target.name.lower() != f"cover.{acquisition['format']}":
                    continue
                verified = _verified_cover(target, root / "library", root, acquisition) is not None
            else:
                # Legacy copies have no acquisition digest. Match the staged
                # sibling for attribution without creating a trusted binding.
                source = scoped(staged.with_name(target.name), root / "staging", root=root)
                verified = (library_index.read_cover_bytes(source, root / "staging", root)
                            == library_index.read_cover_bytes(target, root / "library", root))
            if verified:
                recovered.add(target)
        except (OSError, ValueError, RuntimeError):
            continue
    return recovered


def _finish_import(record: dict, pending: dict, *, root: Path, index_writer, sidecar_transfer,
                   checkpoint=None, recovering=False) -> dict:
    base = root / "library"
    destination = scoped(Path(pending["destination"]), base, root=root)
    staged = scoped(Path(pending["staged_path"]), root / "staging", root=root)
    plan = pending.get("pending_sidecars")
    try:
        index_path = _index_path(root)
        if recovering:
            # Check before moving even one sidecar. A crash can land the exact
            # prepared index write before the journal acknowledges it.
            index = library_index.load_index(index_path)
            prepared = _pending_entry(pending)
            key = library_index.pending_key(pending, prepared)
            if key is None:
                return _index_conflict(record, None)
            duplicate = library_index.duplicate_tier_entry(
                index, pending["song_id"], key, library_index.infer_entry_codec_id(prepared))
            if duplicate is not None:
                return _index_conflict(record, duplicate.get("file"))
            current = index.get(key)
            if current == prepared:
                pending["prior_index_entry"] = record["prior_index_entry"] = current
                pending["index_written"] = record["indexed"] = True
            elif current != pending.get("prior_index_entry") or (current is None and key in index):
                # Replaying an already upgraded legacy journal is a no-op only
                # when *all* fields of the reconstructed entry still match.
                legacy = not {"tags", "assets", "tag_warnings", "cover_acquisition", "cover_source"} & pending.keys()
                if (not legacy or current is None
                        or current != _pending_entry({**pending, **_refresh_artifact(pending, destination, root)})):
                    return _index_conflict(record, current.get("file") if isinstance(current, dict) else None)
                pending["prior_index_entry"] = record["prior_index_entry"] = current
                pending["index_written"] = record["indexed"] = True
    except (OSError, ValueError, RuntimeError) as error:
        _retry_import(record, "index_pending", "index_read_failed", error)
        return record
    acquisition = cover_acquisition_fields(pending.get("cover_acquisition"))
    embedded_tags = None
    try:
        cover_options = {}
        if acquisition is not None:
            embedded_tags = _mp4_tags(destination)
            cover_options = {"cover_acquisition": acquisition, "embedded_tags": embedded_tags}
        if recovering and acquisition is not None:
            cover = staged.with_name(f"cover.{acquisition['format']}")
            cover_target = destination.with_name(cover.name)
            snapshot = pending.get("cover_targets_before") or {}
            expected_cover = any(Path(file) == cover_target for file in snapshot)
            if (expected_cover and not os.path.lexists(cover_target) and not cover.is_file() and plan is None):
                plan = _sidecars(staged, destination, include_cover=False, root=root)
                plan = [item for item in plan if Path(item["source"]).is_file()]
        if plan is not None:
            for item in plan:
                source, target = Path(item["source"]), Path(item["target"])
                if (source.parent != staged.parent or target.parent != destination.parent
                        or not ((item["action"] == "move" and source.suffix.lower() in {".lrc", ".ttml"}
                                 and source.stem == staged.stem and target == destination.with_suffix(source.suffix))
                                or (item["action"] == "copy" and source.stem.lower() == "cover"
                                    and source.suffix.lower() in _COVER_EXTENSIONS
                                    and target.name == source.name))):
                    raise ValueError("Invalid journaled sidecar")
            if recovering and acquisition is not None:
                # A completed copy can disappear while another obligation
                # keeps the import pending. Recheck this track's own artwork.
                planned = {Path(item["target"]) for item in plan}
                if ((cover.is_file() or expected_cover) and cover_target not in planned
                        and not os.path.lexists(cover_target)):
                    plan = [*plan, {"source": str(cover), "target": str(cover_target), "action": "copy"}]
            sidecars = _transfer_plan(plan, base, root, required=True, **cover_options)
        elif sidecar_transfer is not None:
            # Legacy callbacks accept only root. Preserve the binding when they
            # delegate to transfer_sidecars, without retrying a partial transfer.
            token = _transfer_context.set((staged, destination, acquisition, embedded_tags))
            try:
                sidecars = sidecar_transfer(staged, destination, base, root=root)
            finally:
                _transfer_context.reset(token)
        else:
            sidecars = transfer_sidecars(staged, destination, base, root=root, **cover_options)
    except (OSError, ValueError, RuntimeError) as error:
        sidecars = {"lyrics_moved": [], "covers_copied": [], "covers_preserved": [], "pending_sidecars": plan,
                    "errors": [{"source": str(staged), "target": str(destination),
                                "error_type": type(error).__name__}]}

    copied = {Path(file) for file in pending.get("covers_copied") or ()}
    preserved = {Path(file) for file in pending.get("covers_preserved") or ()}
    copied.update(map(Path, sidecars.get("covers_copied", ())))
    if recovering:
        copied.update(_recovered_cover_copies(pending, staged, destination, acquisition, copied | preserved, root))
    preserved.update(map(Path, sidecars.get("covers_preserved", ())))
    history = {"covers_copied": sorted(map(str, copied)), "covers_preserved": sorted(map(str, preserved - copied))}
    sidecars.update(history)
    record.update(history)
    pending.update(history)
    if "cover_targets_before" in pending:
        record["cover_targets_before"] = pending["cover_targets_before"]
    record.update(sidecars=sidecars, sidecar_errors=sidecars["errors"], pending_sidecars=sidecars["pending_sidecars"])
    pending["pending_sidecars"] = sidecars["pending_sidecars"]
    try:
        refreshed = _refresh_artifact(pending, destination, root)
        record.update(refreshed)
        pending.update(refreshed)
        cover_source = resolve_trusted_cover_source(destination, embedded_tags, acquisition, root=root)
        for item in (record, pending):
            for key, value in (("cover_acquisition", acquisition), ("cover_source", cover_source)):
                if value is None:
                    item.pop(key, None)
                else:
                    item[key] = value
        library_index.record_pending_index(root, pending)
        if checkpoint is not None:
            checkpoint(record)
        entry = _pending_entry(pending)
        committed, existing = library_index.commit_pending_entry(index_path, pending, entry, writer=index_writer)
        if not committed:
            return _index_conflict(record, existing)
    except Exception as error:
        _retry_import(record, "index_pending", "index_refresh_failed" if record["indexed"] else "index_write_failed", error)
        return record

    record["indexed"] = True
    if "index_written" in record:
        record["index_written"] = True
    try:
        if sidecars["errors"]:
            pending["index_written"] = True
            pending["prior_index_entry"] = record["prior_index_entry"] = entry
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


def existing_artifact_fields(entry, *, root):
    """Use the same fresh inspection for pre-download and post-validation hits."""
    path = scoped(Path(entry["file"]), root / "library", root=root)
    inspected = inspect_library_artifact(path, root=root)
    tags = inspected["tags"]
    metadata = {key: tags.get(key) or safe_metadata_text(entry["metadata"][key])
                for key in ("title", "artist", "album")}
    source = source_fields(entry.get("source"))
    edition = (tags.get("edition") or (source.get("returned_labels") or {}).get("edition")
               or format_edition(extract_edition_markers(title=metadata["title"], album=metadata["album"])))
    warnings = entry.get("tag_warnings")
    return report_safe(dict(library_path=str(path), existing_library_path=str(path), sha256=entry["sha256"],
                            metadata=metadata, audio=entry["audio"], validated_at_utc=entry["validated_at_utc"],
                            indexed=True, tags=tags, assets=inspected["assets"], existing_edition=edition,
                            existing_source=source or None, tag_warnings=[w for w in warnings if isinstance(w, str)]
                            if isinstance(warnings, list) else []))


def _cleanup_staged_duplicate(path, record, match_info, staged_pcm, root):
    existing = match_info["match"]
    existing_path = str(match_info["library_path"])
    removed = []
    record.update(existing_library_path=existing_path, duplicate_verified=True, duplicate_cleanup_files=removed,
                  pcm_verified=True, pcm_match=True, pcm_sha256=staged_pcm, existing_pcm_sha256=match_info["pcm_sha256"])
    try:
        fields = existing_artifact_fields(existing, root=root)
        if digest(match_info["library_path"]) != existing["sha256"] or digest(path) != record["sha256"]:
            raise DuplicateConflictError(Path(existing_path), reason="file_changed_during_verification")
        # Remove the audio last so a failed lyric cleanup can be retried from staging.
        candidates = [path.with_suffix(".lrc"), path.with_suffix(".ttml"), path]
        for candidate in candidates:
            if scoped(candidate, root / "staging", root=root) != candidate:
                raise ValueError("Duplicate cleanup path was redirected")
        for candidate in candidates:
            try:
                scoped(candidate, path.parent, root=root).unlink()
                removed.append(str(candidate))
            except FileNotFoundError:
                if candidate == path:
                    raise
    except (DuplicateConflictError, ToolUnavailableError):
        raise
    except FileDefectError:
        raise DuplicateConflictError(Path(existing_path), reason="existing_file_unverified") from None
    except OSError as error:
        record.update(status="retryable", stage="staged_pending_validation", imported=False,
                      reason="duplicate_cleanup_failed", retained_in_staging=path.is_file(),
                      error_type=type(error).__name__,
                      retry_hint="Close any programs using the staged duplicate or lyrics, then retry.")
        return record
    except (ValueError, RuntimeError):
        raise DuplicateConflictError(Path(existing_path), reason="unsafe_duplicate_cleanup_path") from None
    record.update(status="already_in_library", stage="complete", imported=False, passed=True,
                  staged_sha256=record["sha256"], index_key=match_info["index_key"], duplicate_cleaned=True,
                  retained_in_staging=False, **fields)
    record.update(source_fields(record.get("source")))
    return record


def _destination_conflict_detail(destination, index, song_id, other_tiers, root):
    if any(Path(tier["file"]) == destination for tier in other_tiers):
        return "different_tier_path_conflict"
    for key, entry in index.items():
        owner = library_index.parse_index_key(key)[0]
        if not owner or not isinstance(entry, dict):
            continue
        try:
            if scoped(Path(entry["file"]), root / "library", root=root) == destination:
                return "different_tier_path_conflict" if owner == song_id else "different_song_path_conflict"
        except (KeyError, OSError, TypeError, ValueError, RuntimeError):
            continue
    return "unindexed_destination"


def import_validated_record(path: Path, record: dict, *, root: Path = ROOT, ffmpeg_bin: Path = FFMPEG_BIN,
                            task_id: str | None = None,
                            source_info: dict | None = None, index_writer=None, sidecar_transfer=None,
                            checkpoint=None, cover_acquisition=None) -> dict:
    root = root.resolve()
    path = scoped(path, root / "staging", root=root)
    base = root / "library"
    destination = scoped(base / _staged_relative(path, root), base, root=root)
    if any(redact_message(value) != str(value) for value in (path, destination)):
        raise ValidationErrorBase("Rename the sensitive file path before import", reason="private_file_path")
    acquisition = cover_acquisition_fields(cover_acquisition)
    if acquisition is not None:
        record["cover_acquisition"] = acquisition
    index = library_index.load_index(_index_path(root))
    song_id, expected = record["song_id"], record["expected"]
    match_info = inspect_existing_library_match(index, song_id, expected, root=root, ffmpeg_bin=ffmpeg_bin,
                                                source_duration=record["source_media_duration_seconds"])
    if match_info["match"] is not None:
        if source_info:
            record["source"] = source_fields(source_info)
        staged_pcm, _ = pcm_sha256(path, root=root, ffmpeg_bin=ffmpeg_bin, actual=record["actual"])
        existing_path, existing_pcm = match_info["library_path"], match_info["pcm_sha256"]
        if staged_pcm == existing_pcm:
            return _cleanup_staged_duplicate(path, record, match_info, staged_pcm, root)
        conflict = {"detail": "pcm_mismatch", "pcm_match": False, "pcm_sha256": staged_pcm,
                    "existing_pcm_sha256": existing_pcm}
        if destination == existing_path:
            raise DestinationConflictError(existing_path, **conflict)
        raise DuplicateConflictError(existing_path, **conflict)

    if match_info["unverified_entries"]:
        _, _, existing_path, detail = match_info["unverified_entries"][0]
        if destination == existing_path:
            raise DestinationConflictError(existing_path, detail=f"existing_file_unverified:{detail}")
        raise DuplicateConflictError(existing_path, reason="existing_file_unverified", detail=detail)

    if missing := match_info["missing_entries"]:
        record["replaced_missing_library_path"] = str(missing[0][2])
    other_tiers = match_info["other_tier_entries"]
    if other_tiers:
        record["coexisting_library_tiers"] = [{key: tier[key] for key in ("codec_id", "file", "audio")}
                                              for tier in other_tiers]
    if destination.exists():
        detail = _destination_conflict_detail(destination, index, song_id, other_tiers, root)
        raise DestinationConflictError(destination, detail=detail)
    effective_codec_id = expected.get("codec_id") or library_index.codec_id_for_audio(record["actual"])
    index_key = library_index.select_index_key(index, song_id, effective_codec_id, missing_keys=match_info["missing_keys"])
    prior = index.get(index_key)
    codec_id = effective_codec_id if task_id is not None else None
    source_info = source_fields(source_info or record.get("source") or {}) or None
    pending = {"song_id": song_id, "index_key": index_key, "staged_path": str(path), "destination": str(destination),
               "signed_urls_saved": False, "prior_index_entry": prior,
               "library_path": str(destination), "sha256": record["sha256"], "metadata": record["metadata"],
               "audio": record["actual"], "validated_at_utc": record["checked_at_utc"], "codec_id": codec_id,
               "tags": record.get("tags"), "tag_expectations": record.get("tag_expectations"),
               "task_id": task_id, "source": source_info, "pending_sidecars": None, "index_written": False,
               "covers_copied": [], "covers_preserved": [],
               "cover_targets_before": {str(destination.with_name(cover.name)):
                                        os.path.lexists(destination.with_name(cover.name))
                                        for cover in _covers(path.parent, root)
                                        if not acquisition or cover.name.lower() == f"cover.{acquisition['format']}"}}
    if acquisition is not None:
        pending["cover_acquisition"] = acquisition
    pending.update((key, record[key]) for key in ("replaced_missing_library_path", "coexisting_library_tiers")
                   if key in record)
    # The recovery information survives termination immediately after the rename.
    library_index.record_pending_index(root, pending)
    try:
        move_audio_only(path, base, root=root)
    except (OSError, DestinationConflictError):
        library_index.clear_pending_index(root, destination)
        raise

    record.update(library_path=str(destination), destination=str(destination), audio_moved=True,
                  cover_targets_before=pending["cover_targets_before"], covers_copied=[], covers_preserved=[],
                  indexed=False, audio=pending["audio"], validated_at_utc=pending["validated_at_utc"],
                  source=source_info, codec_id=codec_id, index_key=index_key, prior_index_entry=prior)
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
    if checkpoint is not None and pending["cover_targets_before"]:
        # The task can recover independently if the primary journal is lost
        # immediately after publishing a sidecar.
        checkpoint(record)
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
    # Only the prepared comparison needs the previous binding. Failure reports
    # must never assert that a missing or changed file is still trusted.
    record.pop("cover_source", None)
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
    if isinstance(error, (DestinationConflictError, DuplicateConflictError)):
        if error.existing_path is not None:
            record["existing_library_path"] = str(error.existing_path)
        for key in ("conflict_detail", "pcm_match", "pcm_sha256", "existing_pcm_sha256"):
            if (value := getattr(error, key)) is not None:
                record[key] = value
    record.update(lookup_failure_fields(error))
    return record


def lookup_failure_fields(error):
    details = error.lookup_details or {}
    result = source_fields(details)
    if isinstance(source := details.get("source"), dict):
        result["source"] = source_fields(source)
    if isinstance(preview := details.get("catalog_preview"), dict):
        result["catalog_preview"] = {**catalog_fields(preview), **source_fields(preview)}
    if "checked_regions" in details:
        checks = source_fields({"lookup_checks": details["checked_regions"]})["lookup_checks"]
        result.update(checked_regions=checks, lookup_checks=checks)
    return result


def validate_staged_file(path: Path, *, root: Path = ROOT, ffmpeg_bin: Path = FFMPEG_BIN,
                         quality_data=None, quality_path=None, import_files=True,
                         task_id=None, source_info=None, index_writer=None, sidecar_transfer=None,
                         checkpoint=None, cover_acquisition=None) -> dict:
    path = scoped(path, root / "staging", root=root)
    if path.suffix.lower() != ".m4a":
        raise ValueError("Expected a staged M4A file")
    record = {}
    try:
        record = check(path, quality_data=quality_data, quality_path=quality_path, root=root, ffmpeg_bin=ffmpeg_bin)
        if acquisition := cover_acquisition_fields(cover_acquisition):
            record["cover_acquisition"] = acquisition
        if not record["passed"]:
            record["failed_checks"] = [key for key, passed in record["checks"].items() if not passed]
            raise FileDefectError("The staged file failed one or more validation checks")
        if import_files:
            return import_validated_record(path, record, root=root, ffmpeg_bin=ffmpeg_bin, task_id=task_id, source_info=source_info,
                                           index_writer=index_writer, sidecar_transfer=sidecar_transfer,
                                           checkpoint=checkpoint, cover_acquisition=acquisition)
        record["status"] = "validated"
    except ValidationErrorBase as error:
        failure = failure_record(path, error)
        if isinstance(error, (DestinationConflictError, DuplicateConflictError)):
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
                else:
                    if tags := record.get("tags"):
                        isolated = Path(record["quarantine_path"])
                        record["assets"] = _artifact_assets(isolated, root / "quarantine", tags, root)
                        record["tag_warnings"] = audit_tags(tags, record["assets"], record.get("tag_expectations"))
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
        storefront, language = getattr(args, "storefront", None), getattr(args, "language", None)
        try:
            song_id = catalog_id(path)
        except (FileDefectError, OSError):
            pass  # The shared validator records and handles the file outcome.
        else:
            quality_path = scoped(root / "reports" / "quality" / f"{song_id}.json", root / "reports", root=root)
            try:
                quality = read_quality(quality_path, root=root)
                quality_spec(quality)
                catalog_region = normalize_region(quality.get("catalog_region") or quality.get("storefront"))
                if (quality["song_id"] != song_id or storefront and storefront != catalog_region
                        or language and language.lower() != str(quality.get("requested_language")).lower()):
                    raise QualityReferenceError("The cached reference used a different storefront or language")
            except QualityReferenceError:
                try:
                    require_validation_tools(ffmpeg_bin)
                    session, regions = runner.online_session()
                    storefront = storefront or regions[0]
                    language = language or default_language_for_regions(
                        regions, configured_language=getattr(session, "language", None), link_region=storefront)
                    quality = session.inspect_track_quality(song_id, storefront, language, regions)
                    quality_spec(quality)
                    if quality["song_id"] != song_id:
                        raise QualityReferenceError("The reference gives a different song ID")
                    library_index.atomic_write_json(quality_path, report_fields(quality))
                except SessionUnavailableError as error:
                    failure = QualityReferenceError("The Apple Music session is unavailable for source verification",
                                                    reason="quality_lookup_failed", retry_hint=error.retry_hint)
                    return {**failure_record(path, failure), "song_id": song_id}
                except ValidationErrorBase as error:
                    return {**failure_record(path, error), "song_id": song_id}
                except Exception:
                    error = QualityReferenceError("Catalog lookup failed", reason="quality_lookup_failed")
                    return {**failure_record(path, error), "song_id": song_id}
    return validate_staged_file(path, root=root, quality_path=quality_path, ffmpeg_bin=ffmpeg_bin,
                                import_files=args.import_files)


def main(args, *, root: Path = ROOT, ffmpeg_bin: Path = FFMPEG_BIN) -> bool:
    from pipeline import PipelineRunner

    with PipelineRunner(root=root, ffmpeg_bin=ffmpeg_bin) as runner:
        root = runner.root
        staging = scoped(root / "staging", root / "staging", root=root)
        paths = ([Path(value) for value in args.files] if args.files
                 else sorted(scoped_files(staging, "*.m4a", root=root)))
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
                if fetch_quality and getattr(args, "storefront", None):
                    fetch += f" --storefront {args.storefront}"
                if fetch_quality and getattr(args, "language", None):
                    fetch += f" --language {args.language}"
                action = " --import" if args.import_files else ""
                record["retry_command"] = f'"{sys.executable}" -B "{root / "scripts" / "validate_audio.py"}"{action}{fetch} "{path}"'
            record = report_safe(record)
            if song_id := record.get("song_id"):
                if not isinstance(song_id, str) or not re.fullmatch(r"[1-9][0-9]*", song_id):
                    raise ValueError("Invalid report song ID")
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
        return all(record["status"] in {"validated", "imported", "already_in_library"} for record in results)


if __name__ == "__main__":
    configure_environment()
    # Share the exception classes with the runner when this file is used as the entry point.
    sys.modules["validate_audio"] = sys.modules[__name__]
    parser = CatalogParser(description=__doc__)
    parser.add_argument("files", nargs="*")
    parser.add_argument("--import", dest="import_files", action="store_true")
    parser.add_argument("--fetch-quality", action="store_true")
    parser.add_catalog_options()
    args = parser.parse_args()
    if (args.storefront or args.language) and not args.fetch_quality:
        parser.error("--storefront and --language require --fetch-quality")
    try:
        raise SystemExit(0 if main(args) else 1)
    except (KeyboardInterrupt, EOFError):
        print("Validation/import cancelled.")
        raise SystemExit(130)
    except ActiveInstanceError as error:
        print(str(error))
        raise SystemExit(2)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Validation/import stopped ({type(error).__name__}).")
        raise SystemExit(1)
