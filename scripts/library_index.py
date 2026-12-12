"""Atomic stores for the flat library index and imports awaiting completion."""

from contextlib import contextmanager
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import struct
from typing import Any
from uuid import uuid4

from catalog_metadata import (MAX_COVER_BYTES, cover_acquisition_fields, cover_source_fields, is_sha256,
                              is_valid_cover_bytes, normalize_cover_format, normalize_cover_size, redact_message,
                              report_safe, source_fields)
from project_paths import scoped


def atomic_write_json(path: Path, data: Any) -> None:
    path = scoped(path, path.parent, root=path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = scoped(path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp"),
                       path.parent, root=path.parent)
    stream = temporary.open("x", encoding="utf-8")
    try:
        with stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _scoped_index(index_path: Path) -> Path:
    reports = index_path.parent
    if reports.name.casefold() == "validation":
        reports = reports.parent
    if reports.name.casefold() != "reports":
        raise ValueError("Expected an index inside reports")
    return scoped(index_path, reports, root=reports.parent)


def _unique_fields(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate index field")
    return result


def load_index(index_path: Path) -> dict[str, dict]:
    index_path = _scoped_index(index_path)
    try:
        index = json.loads(index_path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_fields)
    except FileNotFoundError:
        return {}
    if not isinstance(index, dict):
        raise ValueError("The index must contain a JSON object")
    return index


def save_index(index_path: Path, index: dict[str, dict]) -> None:
    atomic_write_json(_scoped_index(index_path), report_safe(index))


def commit_pending_entry(index_path: Path, pending: dict, entry: dict, *, writer=None) -> tuple[bool, str | None]:
    """Compare the exact prepared/prior snapshot under the caller's RunLock."""
    index = load_index(index_path)
    song_id = pending["song_id"]
    key = pending_key(pending, entry)
    if key is None:
        return False, None
    duplicate = duplicate_tier_entry(index, song_id, key, infer_entry_codec_id(entry))
    if duplicate is not None:
        return False, duplicate.get("file")
    current = index.get(key)
    if current == entry:
        return True, None
    if current != pending.get("prior_index_entry") or (current is None and key in index):
        return False, current.get("file") if isinstance(current, dict) else None
    index[key] = entry
    (writer or save_index)(index_path, index)
    return True, None


def build_index_entry(destination: Path | str, sha256: str, metadata: dict, audio: dict,
                      validated_at_utc: str, *, codec_id: str | None = None,
                      task_id: str | None = None, source: dict | None = None,
                      tags: dict | None = None, assets: dict | None = None,
                      tag_warnings: list | None = None, cover_source: dict | None = None) -> dict:
    entry = {"file": str(destination), "sha256": sha256,
             "metadata": {key: metadata[key] for key in ("title", "artist", "album")},
             "audio": audio, "validated_at_utc": validated_at_utc}
    if task_id is not None:
        entry.update((key, value) for key, value in (("codec_id", codec_id), ("task_id", task_id),
                                                    ("source", source_fields(source) if source else source),
                                                    ("tags", tags), ("assets", assets),
                                                    ("tag_warnings", tag_warnings),
                                                    ("cover_source", cover_source_fields(cover_source)))
                     if value is not None)
    return report_safe(entry)


def channel_count(channels: str | int) -> int:
    return int(str(channels).split("/", 1)[0])


def parse_index_key(key: str) -> tuple[str, str | None]:
    match = isinstance(key, str) and re.fullmatch(
        r"([1-9][0-9]*)(?:::(audio-alac-stereo-[1-9][0-9]*-[1-9][0-9]*))?", key)
    return match.groups() if match else ("", None)


def codec_id_for_audio(audio: dict | None) -> str | None:
    if (isinstance(audio, dict) and audio.get("codec") == "alac"
            and type(audio.get("channels")) is int and audio["channels"] == 2
            and all(type(audio.get(key)) is int and audio[key] > 0 for key in ("sample_rate", "bit_depth"))):
        return f"audio-alac-stereo-{audio['sample_rate']}-{audio['bit_depth']}"
    return None


def infer_entry_codec_id(entry: dict) -> str | None:
    if not isinstance(entry, dict):
        return None
    measured = codec_id_for_audio(entry.get("audio"))
    return measured if entry.get("codec_id") in (None, measured) else None


def pending_key(pending, entry):
    song_id, codec = pending["song_id"], infer_entry_codec_id(entry)
    key = pending.get("index_key")
    if key is None:  # Journals predating composite keys always targeted the bare ID.
        key = song_id
    owner, tier = parse_index_key(key)
    if owner and owner == song_id and codec and tier in (None, codec) and pending.get("codec_id") in (None, codec):
        return key
    return None


def tier_matches(entry: dict, expected_alac: dict | None) -> bool:
    codec = infer_entry_codec_id(entry)
    if not codec:
        return False
    if expected_alac is None:
        return True
    try:
        return (isinstance(expected_alac, dict) and expected_alac.get("codec", "alac") == "alac"
                and codec == expected_alac.get("codec_id", codec)
                and codec == codec_id_for_audio({**expected_alac, "codec": "alac",
                                                 "channels": channel_count(expected_alac["channels"])}))
    except (KeyError, TypeError, ValueError):
        return False


def matching_index_entries(index: dict, song_id: str, expected_alac: dict | None = None) -> list[tuple[str, dict]]:
    matches = []
    for key, entry in index.items():
        owner, tier = parse_index_key(key)
        if (owner and owner == song_id and tier_matches(entry, expected_alac)
                and tier in (None, infer_entry_codec_id(entry))):
            matches.append((key, entry))
    return sorted(matches)


def other_tier_entries(index: dict, song_id: str, expected_alac: dict) -> list[tuple[str, dict]]:
    return [(key, entry) for key, entry in matching_index_entries(index, song_id)
            if not tier_matches(entry, expected_alac)]


def select_index_key(index: dict, song_id: str, codec_id: str | None, *, missing_keys=()) -> str:
    bare = index.get(song_id)
    existing_codec = infer_entry_codec_id(bare) if isinstance(bare, dict) else None
    composite = f"{song_id}::{codec_id}"
    if isinstance(bare, dict) and existing_codec == codec_id:
        return song_id
    if codec_id and composite in index:
        return composite
    if codec_id and existing_codec is not None and song_id not in missing_keys:
        return composite
    return song_id


def duplicate_tier_entry(index: dict, song_id: str, key: str, codec_id: str | None) -> dict | None:
    if codec_id:
        return next((entry for other_key, entry in matching_index_entries(index, song_id)
                     if other_key != key and infer_entry_codec_id(entry) == codec_id), None)
    return None


def find_verified_library_entry(index: dict, song_id: str, expected_alac: dict | None, *,
                                library_root: Path, digest_fn, verify_audio_fn=None) -> dict | None:
    """Verify both the file digest and the actual audio, even for legacy entries."""
    if verify_audio_fn is None:
        from functools import partial
        from validate_audio import verify_library_audio
        verify_audio_fn = partial(verify_library_audio, root=library_root.parent)
    for _, entry in matching_index_entries(index, song_id, expected_alac):
        try:
            if not valid_entry(entry):
                continue
            path = scoped(Path(entry["file"]), library_root, root=library_root.parent)
            if not path.is_file():
                continue
        except (KeyError, OSError, TypeError, ValueError, RuntimeError):
            continue
        try:
            if digest_fn(path) != entry["sha256"]:
                continue
        except OSError:
            continue
        result = verify_audio_fn(path, song_id, expected_alac or entry["audio"])
        if (result.get("ok") if isinstance(result, dict) else result):
            return entry
    return None


def valid_entry(entry):
    return (isinstance(entry, dict) and isinstance(entry.get("file"), str)
            and Path(entry["file"]).is_absolute() and Path(entry["file"]).suffix.lower() == ".m4a"
            and redact_message(entry["file"]) == entry["file"]
            and isinstance(entry.get("metadata"), dict)
            and all(isinstance(entry["metadata"].get(k), str) and entry["metadata"][k].strip()
                    for k in ("title", "artist", "album"))
            and isinstance(entry.get("validated_at_utc"), str) and bool(entry["validated_at_utc"].strip())
            and isinstance(entry.get("sha256"), str) and bool(re.fullmatch("[0-9a-f]{64}", entry["sha256"])))


def _regular_single_link_file(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def check_media_path(path, base, root):
    """Check unresolved ancestors too. Some Windows reparse tags are not symlinks."""
    if scoped(path, base, root=root) != path:
        raise ValueError("Unexpected media redirect")
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or (current == path and not _regular_single_link_file(info))):
            raise ValueError("Unsafe media path")


@contextmanager
def _media_reader(path, base, root, limit=None):
    check_media_path(path, base, root)
    before = os.lstat(path)
    if (not _regular_single_link_file(before) or not before.st_ino or before.st_size <= 0
            or limit is not None and before.st_size > limit):
        raise ValueError("Invalid media file")

    def verify(info):
        if (not _regular_single_link_file(info) or not os.path.samestat(before, info)
                or (info.st_size, info.st_mtime_ns) != (before.st_size, before.st_mtime_ns)):
            raise ValueError("Media changed while reading")

    with path.open("rb") as stream:
        verify(os.fstat(stream.fileno()))
        verify(os.lstat(path))
        yield stream, before.st_size
        verify(os.fstat(stream.fileno()))
        check_media_path(path, base, root)
        verify(os.lstat(path))


def read_cover_bytes(path, base, root):
    """Single bounded read for both legacy sidecars and trusted artwork."""
    with _media_reader(path, base, root, MAX_COVER_BYTES) as (stream, size):
        data = stream.read(MAX_COVER_BYTES + 1)
        if len(data) != size:
            raise ValueError("Cover changed while reading")
        return data


def read_verified_cover_bytes(path: Path, library_root: Path, *, root: Path, expected_format: str,
                              expected_sha256: str, expected_bytes: int | None = None) -> bytes | None:
    if (not normalize_cover_format(expected_format) or not is_sha256(expected_sha256)
            or (expected_bytes is not None and (type(expected_bytes) is not int
                                                or not 0 < expected_bytes <= MAX_COVER_BYTES))):
        return None
    try:
        data = read_cover_bytes(path, library_root, root)
    except (OSError, ValueError, RuntimeError):
        return None
    if ((expected_bytes is None or len(data) == expected_bytes) and is_valid_cover_bytes(data, expected_format)
            and hashlib.sha256(data).hexdigest() == expected_sha256):
        return data
    return None


def find_verified_cover(index: dict, source_key_sha256: str, cover_format: str, cover_size: str, *,
                        library_root: Path, root: Path | None = None) -> tuple[bytes, dict] | None:
    from mutagen import MutagenError
    from mutagen.mp4 import MP4, MP4Cover

    cover_format, cover_size = normalize_cover_format(cover_format), normalize_cover_size(cover_size)
    if not isinstance(index, dict) or not is_sha256(source_key_sha256) or not cover_format or not cover_size:
        return None
    root = library_root.parent if root is None else root
    try:
        library_root = scoped(library_root, library_root, root=root)
    except (OSError, ValueError, RuntimeError):
        return None
    image_format = MP4Cover.FORMAT_PNG if cover_format == "png" else MP4Cover.FORMAT_JPEG
    for key in sorted(key for key in index if parse_index_key(key)[0]):
        entry = index[key]
        if not valid_entry(entry) or (source := cover_source_fields(entry.get("cover_source"))) is None:
            continue
        if (source["source_key_sha256"], source["format"], source["size"]) != (
                source_key_sha256, cover_format, cover_size):
            continue
        try:
            audio_path = scoped(Path(entry["file"]), library_root, root=root)
            with _media_reader(audio_path, library_root, root) as (audio, _):
                if hashlib.file_digest(audio, "sha256").hexdigest() != entry["sha256"]:
                    continue
                audio.seek(0)
                tags = MP4(audio).tags or {}
                if (list(map(str, tags.get("cnID", ()))) != [parse_index_key(key)[0]]
                        or not any(isinstance(atom, MP4Cover) and atom.imageformat == image_format
                                   and len(atom) == source["bytes"] and hashlib.sha256(atom).hexdigest() == source["sha256"]
                                   for atom in tags.get("covr", ()))):
                    continue
            cover_path = scoped(audio_path.parent / source["file"], library_root, root=root)
        except (OSError, ValueError, RuntimeError, TypeError, MutagenError, EOFError, IndexError, OverflowError, struct.error):
            continue
        data = read_verified_cover_bytes(cover_path, library_root, root=root, expected_format=cover_format,
                                         expected_sha256=source["sha256"], expected_bytes=source["bytes"])
        if data is not None:
            meta = {**source, "origin": "library_reused", "reused_from": cover_path.relative_to(library_root).as_posix()}
            meta = cover_acquisition_fields(meta)
            return data, meta
    return None


def pending_index_path(root: Path) -> Path:
    return scoped(root / "reports" / "validation" / "pending-index.json", root / "reports", root=root)


def load_pending_index(root: Path) -> dict[str, dict]:
    pending = load_index(pending_index_path(root))
    for key, item in pending.items():
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("staged_path", "destination")):
            raise ValueError("Invalid pending import")
        destination = scoped(Path(item["destination"]), root / "library", root=root)
        scoped(Path(item["staged_path"]), root / "staging", root=root)
        if key != _path_key(destination):
            raise ValueError("Invalid pending destination")
    return pending


def _path_key(path: Path | str) -> str:
    return os.path.normcase(str(path))


def record_pending_index(root: Path, entry: dict) -> None:
    destination = scoped(Path(entry["destination"]), root / "library", root=root)
    scoped(Path(entry["staged_path"]), root / "staging", root=root)
    pending = load_pending_index(root)
    previous = pending.get(_path_key(destination))
    if previous is not None and any(previous.get(k) != entry.get(k) for k in ("task_id", "staged_path", "song_id", "sha256")):
        raise ValueError("Another import owns this pending destination")
    pending[_path_key(destination)] = entry
    atomic_write_json(pending_index_path(root), report_safe(pending))


def find_pending_index(root: Path, *, staged_path: Path | None = None,
                       destination: Path | None = None, song_id: str | None = None) -> dict | None:
    if staged_path is None and destination is None and song_id is None:
        raise ValueError("A staged path, library path, or song ID is required")
    pending = load_pending_index(root)
    if destination is not None:
        destination = scoped(destination, root / "library", root=root)
        candidates = [pending.get(_path_key(destination))]
    else:
        candidates = pending.values()
    if staged_path is not None:
        staged_path = scoped(staged_path, root / "staging", root=root)
    for entry in candidates:
        if (entry and (song_id is None or entry.get("song_id") == song_id)
                and (staged_path is None or _path_key(entry["staged_path"]) == _path_key(staged_path))):
            return entry
    return None


def clear_pending_index(root: Path, destination: Path | str) -> None:
    destination = scoped(Path(destination), root / "library", root=root)
    pending = load_pending_index(root)
    if pending.pop(_path_key(destination), None) is not None:
        atomic_write_json(pending_index_path(root), report_safe(pending))
