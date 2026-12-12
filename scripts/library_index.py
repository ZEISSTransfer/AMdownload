"""Atomic stores for the flat library index and imports awaiting completion."""

import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from catalog_metadata import report_safe, source_fields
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


def load_index(index_path: Path) -> dict[str, dict]:
    try:
        index = json.loads(index_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(index, dict):
        raise ValueError("The index must contain a JSON object")
    return index


def save_index(index_path: Path, index: dict[str, dict]) -> None:
    atomic_write_json(index_path, index)


def commit_pending_entry(index_path: Path, pending: dict, entry: dict, *, writer=None) -> tuple[bool, str | None]:
    """Compare the exact prepared/prior snapshot under the caller's RunLock."""
    index = load_index(index_path)
    song_id = pending["song_id"]
    current = index.get(song_id)
    if current == entry:
        return True, None
    if current != pending.get("prior_index_entry"):
        return False, current.get("file") if isinstance(current, dict) else None
    index[song_id] = entry
    (writer or save_index)(index_path, index)
    return True, None


def build_index_entry(destination: Path | str, sha256: str, metadata: dict, audio: dict,
                      validated_at_utc: str, *, codec_id: str | None = None,
                      task_id: str | None = None, source: dict | None = None,
                      tags: dict | None = None, assets: dict | None = None,
                      tag_warnings: list | None = None) -> dict:
    entry = {"file": str(destination), "sha256": sha256,
             "metadata": {key: metadata[key] for key in ("title", "artist", "album")},
             "audio": audio, "validated_at_utc": validated_at_utc}
    if task_id is not None:
        entry.update((key, value) for key, value in (("codec_id", codec_id), ("task_id", task_id),
                                                    ("source", source_fields(source) if source else source),
                                                    ("tags", tags), ("assets", assets),
                                                    ("tag_warnings", tag_warnings)) if value is not None)
    return report_safe(entry)


def channel_count(channels: str | int) -> int:
    return int(str(channels).split("/", 1)[0])


def infer_entry_codec_id(entry: dict) -> str | None:
    if entry.get("codec_id") is not None:
        return entry["codec_id"]
    audio = entry.get("audio") or {}
    if audio.get("codec") == "alac" and audio.get("channels") == 2:
        if audio.get("sample_rate") and audio.get("bit_depth"):
            return f"audio-alac-stereo-{audio['sample_rate']}-{audio['bit_depth']}"
    return None


def find_verified_library_entry(index: dict, song_id: str, expected_alac: dict | None, *,
                                library_root: Path, digest_fn) -> dict | None:
    try:
        entry = index[song_id]
        if not isinstance(entry["metadata"], dict) or not isinstance(entry["validated_at_utc"], str):
            return None
        path = scoped(Path(entry["file"]), library_root, root=library_root.parent)
        if expected_alac is not None:
            audio = entry["audio"]
            if (audio["codec"] != "alac" or audio["sample_rate"] != expected_alac["sample_rate"]
                    or audio["bit_depth"] != expected_alac["bit_depth"]
                    or audio["channels"] != channel_count(expected_alac["channels"])):
                return None
        if path.is_file() and digest_fn(path) == entry["sha256"]:
            return entry
    except (KeyError, OSError, TypeError, ValueError, RuntimeError):
        pass
    return None


def pending_index_path(root: Path) -> Path:
    return scoped(root / "reports" / "validation" / "pending-index.json", root / "reports", root=root)


def load_pending_index(root: Path) -> dict[str, dict]:
    return load_index(pending_index_path(root))


def _path_key(path: Path | str) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def record_pending_index(root: Path, entry: dict) -> None:
    destination = scoped(Path(entry["destination"]), root / "library", root=root)
    scoped(Path(entry["staged_path"]), root / "staging", root=root)
    pending = load_pending_index(root)
    pending[_path_key(destination)] = report_safe(entry)
    atomic_write_json(pending_index_path(root), pending)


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
        atomic_write_json(pending_index_path(root), pending)
