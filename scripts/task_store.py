"""Independent task records and the Windows single-instance guard."""

from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets

import backend
from catalog_metadata import report_safe
from library_index import atomic_write_json
from project_paths import ROOT, scoped, scoped_files
from workspace_lock import LockBusyError, workspace_lock

COMPLETE = {"imported", "already_in_library"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def generate_task_id(root: Path = ROOT) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    while True:
        task_id = f"{stamp}-{secrets.token_hex(3)}"
        if not task_record_path(root, task_id).exists() and not task_artifacts_dir(root, task_id).exists():
            return task_id


def tasks_dir(root: Path = ROOT) -> Path:
    return scoped(root / "reports" / "tasks", root / "reports", root=root)


def task_artifacts_dir(root: Path, task_id: str) -> Path:
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
        raise ValueError("Invalid task ID")
    return scoped(tasks_dir(root) / task_id, tasks_dir(root), root=root)


def task_record_path(root: Path, task_id: str) -> Path:
    task_artifacts_dir(root, task_id)
    return scoped(tasks_dir(root) / f"{task_id}.json", tasks_dir(root), root=root)


def task_staging_dir(root: Path, task_id: str) -> Path:
    task_artifacts_dir(root, task_id)  # Apply the same ID validation used for reports.
    directory = root / "staging" / ".tasks" / task_id
    return scoped(directory, directory, root=root)


def create_task_record(root: Path, *, reference=None, url_type=None,
                       target_id=None, link_region=None, account_regions=None, catalog_region=None,
                       requested_language=None) -> dict:
    task_id = generate_task_id(root)
    return {"task_id": task_id, "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "task_record_path": str(task_record_path(root, task_id)),
            "artifacts_dir": str(task_artifacts_dir(root, task_id)), "input_url": None,
            "reference": reference, "url_type": url_type, "target_id": target_id,
            "link_region": link_region, "account_regions": account_regions or [],
            "account_region": account_regions[0] if account_regions else None,
            "catalog_region": catalog_region, "requested_language": requested_language,
            "attempt_count": 1, "attempts": [], "tracks": [], "signed_urls_saved": False}


def compute_task_status(tracks: list[dict], *, task_error: dict | None = None) -> str:
    if not tracks:
        return "retryable" if task_error and task_error.get("retryable") else "failed"
    statuses = {track["status"] for track in tracks} - {"skipped"}
    if statuses & COMPLETE:
        if statuses - COMPLETE:
            return "partial"
        return "imported" if "imported" in statuses else "already_in_library"
    if "retryable" in statuses:
        return "retryable"
    return "needs_review" if "needs_review" in statuses else "failed"


def destination_files(root: Path, task: dict, *, complete_only=False) -> list[Path]:
    paths = []
    for track in task["tracks"]:
        if track.get("library_path") and (track["status"] in COMPLETE or (not complete_only and track.get("indexed"))):
            try:
                path = scoped(Path(track["library_path"]), root / "library", root=root)
                if path.is_file() and path not in paths:
                    paths.append(path)
            except (ValueError, OSError, RuntimeError):
                continue
    return paths


def retry_command(root: Path, task_id: str) -> str:
    return f'"{root / "Start-AMdownload.cmd"}" --retry {task_id}'


def missing_tracks(tracks: list[dict]) -> list[dict]:
    fields = ("reason", "title", "artist", "disc_number", "track_number", "lookup_stage")
    return report_safe([{"song_id": track["song_id"], "status": track["status"], "retryable": track["status"] == "retryable",
             **{key: track[key] for key in fields if track.get(key) is not None}}
            for track in tracks if track["status"] not in COMPLETE and track["status"] != "skipped"])


def save_task_record(root: Path, task: dict) -> Path:
    task_error = task.get("task_error")
    counts = Counter(track["status"] for track in task["tracks"])
    audio_total = len(task["tracks"]) - counts["skipped"]
    completed = sum(counts[status] for status in COMPLETE)
    task["updated_at_utc"] = utc_now()
    task["summary"] = {"total": len(task["tracks"]), **counts,
                       "retryable": counts["retryable"] or int(bool(task_error and task_error.get("retryable"))),
                       "audio_total": audio_total, "completed": completed, "missing": audio_total - completed}
    task["missing_tracks"] = missing_tracks(task["tracks"])
    task["status"] = compute_task_status(task["tracks"], task_error=task_error)
    task["destination_folders"] = list(dict.fromkeys(str(path.parent) for path in destination_files(root, task)))
    if task["summary"]["retryable"]:
        task["retry_hint"] = retry_command(root, task["task_id"])
    else:
        task.pop("retry_hint", None)
    path = task_record_path(root, task["task_id"])
    task["signed_urls_saved"] = False
    atomic_write_json(path, report_safe(task))
    return path


def load_task_record(root: Path, task_id: str) -> dict:
    data = json.loads(task_record_path(root, task_id).read_text(encoding="utf-8-sig"))
    if (not isinstance(data, dict) or data.get("task_id") != task_id
            or not isinstance(data.get("tracks"), list) or not isinstance(data.get("created_at_utc"), str)):
        raise ValueError("Invalid task record")
    if old_url := data.get("input_url"):
        from pipeline_source import submission_reference
        data["reference"] = submission_reference(old_url)
    data["input_url"] = None
    data.pop("resolved_url", None)
    return report_safe(data)


def list_task_records(root: Path, limit: int | None = 20) -> list[dict]:
    candidates = sorted(tasks_dir(root).glob("*.json"), reverse=True)
    records = []
    for path in candidates:
        try:
            records.append(load_task_record(root, path.stem))
        except (OSError, ValueError):
            continue
    # The IDs have second resolution; use the persisted timestamp to order ties.
    records.sort(key=lambda task: (task["created_at_utc"], task["task_id"]), reverse=True)
    return records[:limit]


def find_latest_retryable_task(root: Path) -> dict | None:
    return next((task for task in list_task_records(root, limit=None) if task["summary"]["retryable"]), None)


def find_latest_task(root: Path) -> dict | None:
    return next(iter(list_task_records(root, limit=1)), None)


def count_staged_audio(root: Path, *, exclude_paths: set[Path] | None = None) -> int:
    staging = scoped(root / "staging", root / "staging", root=root)
    excluded = {scoped(path, staging, root=root) for path in exclude_paths or ()}
    return sum(path not in excluded for path in scoped_files(staging, "*.m4a", root=root))


class ActiveInstanceError(RuntimeError):
    def __init__(self):
        super().__init__("Another AMdownload window is active. Use that window or close it before retrying.")


class RunLock:
    """Keep the kernel lock separate from the atomically replaced PID marker."""

    def __init__(self, root: Path = ROOT, *, identity_fn=backend.identity):
        self.root = root.resolve()
        self.path = scoped(self.root / "state" / "pipeline-run.lock", self.root / "state", root=self.root)
        self.identity = identity_fn
        self.owner = None

    def _read_owner(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}

    def __enter__(self):
        lock = workspace_lock(self.root, "pipeline-run.lck")
        try:
            lock.__enter__()
        except LockBusyError:
            raise ActiveInstanceError() from None
        self._lock = lock
        try:
            previous = self._read_owner()
            pid = previous.get("pid")
            if isinstance(pid, int) and pid > 0 and previous.get("identity"):
                if self.identity(pid) == previous["identity"]:
                    raise ActiveInstanceError()
            current = self.identity(os.getpid())
            if not current:
                raise RuntimeError("Could not verify the current Windows process identity")
            self.owner = {"pid": os.getpid(), "identity": current, "nonce": secrets.token_hex(8)}
            atomic_write_json(self.path, self.owner)
        except BaseException:
            self._lock.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        try:
            path = scoped(self.path, self.root / "state", root=self.root)
            if self.owner and self.owner["pid"] == os.getpid() and self._read_owner() == self.owner:
                path.unlink(missing_ok=True)
        finally:
            self.owner = None
            self._lock.__exit__(None, None, None)
