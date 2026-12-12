"""Submit one Apple Music link, then validate and import only its tracked files."""

import argparse
from contextlib import nullcontext, redirect_stdout
from dataclasses import asdict, fields
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import backend
import library_index
from music_qa import report_fields
from pipeline_source import (DownloadOutcome, ParsedURL, ResolvedTarget, SessionUnavailableError, TrackNotFoundError,
                             TrackSpec, UnsupportedLinkError, UpstreamSession, is_allowed_apple_redirect_url,
                             parse_apple_music_url, submission_url)
from project_paths import FFMPEG_BIN, ROOT, configure_environment, scoped
import task_store
import validate_audio as validation


def open_destination_folders(paths: list[Path | str], *, root: Path = ROOT, runner=subprocess.Popen) -> list[str]:
    if any(re.search(r'["\x00-\x1f\x7f]', str(path)) for path in paths):
        raise ValueError("Invalid Explorer target")
    targets = list(dict.fromkeys(scoped(Path(path), root / "library", root=root) for path in paths))
    explorer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
    if any(re.search(r'["\x00-\x1f\x7f]', str(path)) for path in [explorer, *targets]):
        raise ValueError("Invalid Explorer command")
    targets = [path for path in targets if path.exists()]
    if len(targets) == 1 and targets[0].is_file():
        # Explorer parses commas itself, even in arguments without spaces.
        runner(f'"{explorer}" /select,"{targets[0]}"', shell=False)
        return [str(targets[0])]
    folders = list(dict.fromkeys(path if path.is_dir() else path.parent for path in targets))[:5]
    for folder in folders:
        runner(f'"{explorer}" "{folder}"', shell=False)
    return list(map(str, folders))


class PipelineRunner:
    def __init__(self, *, root=ROOT, ffmpeg_bin=FFMPEG_BIN, backend_controller=backend, session_factory=UpstreamSession,
                 folder_opener=open_destination_folders, index_writer=None, sidecar_transfer=None,
                 interactive=False, auto_open_folder=False):
        self.root = root.resolve()
        self.ffmpeg_bin = ffmpeg_bin.resolve()
        self.backend = backend_controller
        self.session_factory = session_factory
        self.folder_opener = folder_opener
        self.index_writer = index_writer
        self.sidecar_transfer = sidecar_transfer
        self.interactive = interactive
        self.auto_open_folder = auto_open_folder
        self._session = None
        self._backend_owner = None
        self._lock = None

    def __enter__(self):
        self._acquire_lock()
        return self

    def __exit__(self, *_):
        self.close()

    def _acquire_lock(self):
        if self._lock is None:
            lock = task_store.RunLock(self.root)
            lock.__enter__()
            self._lock = lock

    def close(self):
        try:
            try:
                if self._session is not None:
                    self._session.close()
            finally:
                self._session = None
                if self._backend_owner:
                    owner, self._backend_owner = self._backend_owner, None
                    self.backend.stop_if_owner(owner)
        finally:
            if self._lock is not None:
                lock, self._lock = self._lock, None
                lock.__exit__(None, None, None)

    def _ensure_backend_ready(self):
        try:
            started, owner, status = self.backend.acquire_backend()
            if started:
                self._backend_owner = owner
            if not status.get("ready", True):
                raise RuntimeError("The backend is still starting")
        except Exception:
            raise SessionUnavailableError("The backend is unavailable", reason="backend_unavailable",
                                          retry_hint="Check Start-Backend.cmd and the backend logs, then retry.") from None
        if not status.get("regions"):
            raise SessionUnavailableError("No Apple Music account is available")

    def online_session(self):
        self._ensure_backend_ready()
        try:
            if self._session is None:
                self._session = (UpstreamSession(root=self.root, ffmpeg_bin=self.ffmpeg_bin)
                                 if self.session_factory is UpstreamSession else self.session_factory())
            regions = [item.lower() for item in self._session.get_account_regions()
                       if isinstance(item, str) and re.fullmatch(r"[A-Za-z]{2}", item)]
            if not regions:
                raise SessionUnavailableError("No Apple Music account is available")
        except SessionUnavailableError:
            raise
        except Exception:
            raise SessionUnavailableError("The Apple Music session could not be initialized") from None
        return self._session, regions

    def submit_url(self, raw_url: str, *, language: str | None = None, open_folder: bool | None = None) -> dict:
        self._acquire_lock()
        url = submission_url(raw_url)
        parsed = parse_apple_music_url(url) if url else None
        invalid_language = language and not re.fullmatch(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*", language)
        task = task_store.create_task_record(self.root, input_url=url, url_type=parsed.url_type if parsed else None,
                                             target_id=parsed.target_id if parsed else None,
                                             link_region=parsed.storefront if parsed else None,
                                             requested_language=None if invalid_language else language)
        task.update(stage="resolve_pending", task_error={"reason": "resolve_pending", "retryable": True})
        task_store.save_task_record(self.root, task)
        if invalid_language:
            task.update(stage="complete", task_error={"reason": "invalid_language", "retryable": False})
        else:
            self._resolve_task(task)
        return self._finish_attempt(task, open_folder=open_folder)

    def _resolve_task(self, task: dict):
        try:
            url, language = task["input_url"], task["requested_language"]
            parsed = parse_apple_music_url(url) if url else None
            if not url or (parsed and parsed.url_type == "artist"):
                raise UnsupportedLinkError("Paste an Apple Music song, album, or playlist share link")
            if parsed and parsed.url_type == "music-video":
                target = ResolvedTarget(parsed.url, parsed.url_type, parsed.target_id, parsed.storefront,
                                        [TrackSpec(parsed.target_id, parsed.storefront, parsed.url_type)])
                online = None
            else:
                online = self.online_session()
                session, regions = online
                language = language or getattr(session, "language", "zh-Hans-CN")
                task.update(requested_language=language, account_region=regions[0], account_regions=regions)
                if isinstance(session, UpstreamSession):
                    session.requested_language = language
                target = session.resolve_url(url)
        except validation.ValidationErrorBase as error:
            task.update(stage="resolve_pending" if error.retryable else "complete",
                        task_error={"reason": error.reason, "retryable": error.retryable,
                                    "retry_hint": error.retry_hint, "error_type": type(error).__name__})
            return

        task.update(resolved_url=submission_url(target.url), url_type=target.url_type, target_id=target.target_id,
                    link_region=target.storefront, catalog_region=target.storefront, stage="tracks_pending")
        task.pop("task_error", None)
        if not target.tracks:
            task["task_error"] = {"reason": "no_tracks", "retryable": False}
        for spec in target.tracks:
            track = asdict(spec)
            track.update(task_id=task["task_id"], link_region=target.storefront, catalog_region=spec.storefront,
                         account_region=task["account_region"], account_regions=task["account_regions"],
                         requested_language=task["requested_language"], codec_id=None)
            if spec.track_type != "song":
                track.update(status="skipped", stage="complete", reason="non_audio_track")
            elif not re.fullmatch(r"[0-9]+", spec.song_id):
                track.update(status="failed", stage="complete", reason="invalid_song_id")
            else:
                track.update(status="retryable", stage="download_pending")
            task["tracks"].append(track)
        task_store.save_task_record(self.root, task)
        for track in task["tracks"]:
            if track["status"] == "retryable":
                self._process_track(task, track, online=online)

    def retry_task(self, task_id: str | None = None, *, open_folder: bool | None = None,
                   staged_path: Path | None = None, fetch_quality=True) -> dict:
        self._acquire_lock()
        task = (task_store.load_task_record(self.root, task_id) if task_id is not None
                else task_store.find_latest_retryable_task(self.root))
        if task is None:
            raise LookupError("No retryable task is available")
        previously_available = set(task_store.destination_files(self.root, task, complete_only=True))
        tracks = task["tracks"]
        if staged_path is not None:
            # The standalone importer owns only the requested file. Never start
            # other downloads or re-resolve the original album on this path.
            staged_path = self._staged_path(task, staged_path)
            tracks = [t for t in tracks if t.get("staged_path") and Path(t["staged_path"]) == staged_path]
            if not tracks:
                # A crash can leave the completed file just before the path checkpoint.
                journal = library_index.find_pending_index(self.root, staged_path=staged_path)
                if journal and journal.get("task_id") == task_id:
                    song_id = journal["song_id"]
                elif staged_path.is_relative_to(task_store.task_staging_dir(self.root, task_id)):
                    try:
                        song_id = validation.catalog_id(staged_path)
                    except (OSError, validation.FileDefectError):
                        raise LookupError("The staged song cannot be identified") from None
                else:
                    raise LookupError("The staged file has no owner")
                tracks = [t for t in task["tracks"] if t["song_id"] == song_id
                          and t["status"] == "retryable" and not t.get("staged_path")]
            if len(tracks) != 1 or task["stage"] == "resolve_pending":
                raise LookupError("No unique task checkpoint for this file")
            if tracks[0]["status"] != "retryable":
                return task
            tracks[0]["staged_path"] = str(staged_path)
        task["attempt_count"] += 1
        task_store.save_task_record(self.root, task)
        if task.get("stage") == "resolve_pending":
            self._resolve_task(task)
        else:
            for track in tracks:
                if track["status"] == "retryable":
                    self._process_track(task, track, staged_only=staged_path is not None, fetch_quality=fetch_quality)
        return self._finish_attempt(task, open_folder=open_folder, previously_available=previously_available)

    def _quality_path(self, task, track):
        artifacts = task_store.task_artifacts_dir(self.root, task["task_id"])
        return scoped(artifacts / "quality" / f"{track['song_id']}.json", artifacts, root=self.root)

    def _inspect_quality(self, task, track, online):
        try:
            session, regions = online or self.online_session()
            language = track.get("requested_language") or task["requested_language"] or session.language
            quality = session.inspect_track_quality(track["song_id"], track["storefront"], language, regions)
            validation.quality_spec(quality)
            if quality["song_id"] != track["song_id"]:
                raise ValueError("The reference gives a different song ID")
            quality = report_fields(quality)
        except TrackNotFoundError:
            raise
        except validation.QualityReferenceError as error:
            if error.reason == "alac_excluded_by_limits":
                raise
            raise validation.QualityReferenceError("The source evidence is incomplete or inconsistent",
                                                   reason="quality_lookup_failed") from None
        except SessionUnavailableError as error:
            raise validation.QualityReferenceError("The Apple Music session is unavailable for source verification",
                                                   reason="quality_lookup_failed", retry_hint=error.retry_hint) from None
        except Exception:
            raise validation.QualityReferenceError("The source lookup could not complete",
                                                   reason="quality_lookup_failed") from None
        path = self._quality_path(task, track)
        library_index.atomic_write_json(path, quality)
        track.update(quality_report_path=str(path), account_regions=regions, account_region=regions[0],
                     requested_language=language, catalog_region=track["storefront"])
        for key in ("title", "artist", "album"):
            if quality.get(key):
                track[key] = quality[key]
        selected = quality["selected_alac"]
        if selected:
            track.update(codec_id=selected.get("codec_id"), expected=selected)
        task_store.save_task_record(self.root, task)
        return quality, (session, regions)

    def _process_track(self, task, track, *, online=None, staged_only=False, fetch_quality=True):
        staged = None
        try:
            if track.get("staged_path"):
                staged = self._staged_path(task, Path(track["staged_path"]))
            if track["stage"] in {"index_pending", "sidecar_pending"} or (staged and not staged.exists()):
                if self._recover_track(task, track, staged):
                    return
            if staged and staged.is_file():
                track["stage"] = "staged_pending_validation"
                try:
                    validation.require_validation_tools(self.ffmpeg_bin)
                    quality = validation.read_quality(self._quality_path(task, track), root=self.root)
                    validation.quality_spec(quality)
                    if quality.get("song_id") != track["song_id"]:
                        raise validation.QualityReferenceError("The reference gives a different song ID")
                except validation.QualityReferenceError:
                    if not fetch_quality:
                        raise
                    quality, _ = self._inspect_quality(task, track, online)
                except validation.ToolUnavailableError as error:
                    self._save_validation(task, track, validation.failure_record(staged, error))
                    return
                self._validate_and_import_track(task, track, staged, quality)
                return

            if staged_only:
                raise validation.ValidationErrorBase("Restore the staged file or retry the original task")
            track["stage"] = "download_pending"
            track.pop("staged_path", None)
            quality, (session, _) = self._inspect_quality(task, track, online)
            selected = quality["selected_alac"]
            if selected is None:
                raise validation.NoAlacReferenceError("There is no accepted ALAC source")
            index_file = scoped(self.root / "reports" / "library-index.json", self.root / "reports", root=self.root)
            entry = library_index.find_verified_library_entry(library_index.load_index(index_file), track["song_id"],
                                                              selected, library_root=self.root / "library",
                                                              digest_fn=validation.digest)
            if entry:
                self._set_outcome(track, "already_in_library")
                track.update(library_path=entry["file"], sha256=entry["sha256"], metadata=entry["metadata"],
                             audio=entry["audio"], validated_at_utc=entry["validated_at_utc"], indexed=True)
                return
            validation.require_validation_tools(self.ffmpeg_bin)
            spec = TrackSpec(**{field.name: track[field.name] for field in fields(TrackSpec)})
            try:
                outcome = session.download_track(spec, language=track["requested_language"], quality=quality)
            except validation.ValidationErrorBase:
                raise
            except Exception as error:
                outcome = DownloadOutcome(False, status="retryable", reason="download_transient_failed",
                                          error_type=type(error).__name__)
            if outcome.staged_path:
                staged = self._staged_path(task, outcome.staged_path)
                track.update(staged_path=str(staged), stage="staged_pending_validation")
                if outcome.status == "needs_review":
                    self._save_validation(task, track, {
                        "file": str(staged), "status": "needs_review", "reason": outcome.reason,
                        "error_type": outcome.error_type, "sidecar_errors": outcome.sidecar_errors or [],
                        "passed": False, "retained_in_staging": True, "signed_urls_saved": False})
                    return
                task_store.save_task_record(self.root, task)
            if outcome.ok and staged and staged.is_file():
                self._validate_and_import_track(task, track, staged, quality)
            elif outcome.reason == "tool_unavailable" and staged:
                self._save_validation(task, track, validation.failure_record(
                    staged, validation.ToolUnavailableError("The downloader's media tool was unavailable")))
            else:
                self._set_outcome(track, "retryable" if outcome.ok else outcome.status,
                                  reason=outcome.reason or "download_output_missing", error_type=outcome.error_type,
                                  retry_hint="Check the Apple Music connection and retry.")
        except validation.ValidationErrorBase as error:
            if staged and staged.is_file():
                self._save_validation(task, track, validation.failure_record(staged, error))
            else:
                self._set_outcome(track, error.outcome, reason=error.reason, error_type=type(error).__name__,
                                  retry_hint=error.retry_hint)
        except (OSError, ValueError) as error:
            self._set_outcome(track, "retryable", reason="project_file_unavailable", error_type=type(error).__name__,
                              retry_hint="Restore access to the project files and retry.")
        except Exception as error:
            self._set_outcome(track, "retryable", reason="track_processing_failed", error_type=type(error).__name__,
                              retry_hint="Retry this track after checking the source metadata.")
        finally:
            task_store.save_task_record(self.root, task)

    def _staged_path(self, task, path: Path) -> Path:
        staging = self.root / "staging"
        path = scoped(path, staging, root=self.root)
        if path.is_relative_to(staging / ".tasks"):
            return scoped(path, task_store.task_staging_dir(self.root, task["task_id"]), root=self.root)
        return path

    def _set_outcome(self, track, status, *, reason=None, error_type=None, retry_hint=None):
        track["status"] = status
        for key in ("reason", "error_type", "retry_hint", "error_message"):
            track.pop(key, None)
        if reason:
            track["reason"] = reason
        if error_type:
            track["error_type"] = error_type
        if status == "retryable" and retry_hint:
            track["retry_hint"] = retry_hint
        if status != "retryable":
            track["stage"] = "complete"
        if track.get("staged_path"):
            try:
                path = scoped(Path(track["staged_path"]), self.root / "staging", root=self.root)
                track["retained_in_staging"] = path.is_file()
            except (OSError, ValueError, RuntimeError):
                track["retained_in_staging"] = False

    def _apply_validation(self, task, track, record):
        self._set_outcome(track, record["status"], reason=record.get("reason"), error_type=record.get("error_type"),
                          retry_hint=record.get("retry_hint"))
        for key in ("destination", "library_path", "existing_library_path", "quarantine_path", "sha256", "metadata",
                    "audio", "validated_at_utc", "indexed", "imported", "audio_moved", "sidecar_errors", "pending_sidecars",
                    "failed_checks", "file_unchanged_by_import", "recovered_index", "source", "error_message",
                    "prior_index_entry"):
            if key in record:
                track[key] = record[key]
        if record.get("stage"):
            track["stage"] = record["stage"]
        if "retained_in_staging" in record:
            track["retained_in_staging"] = record["retained_in_staging"]
        task_store.save_task_record(self.root, task)

    def _save_validation(self, task, track, record):
        self._apply_validation(task, track, record)
        directory = task_store.task_artifacts_dir(self.root, task["task_id"]) / "validation"
        attempt = task["attempt_count"]
        while True:
            path = scoped(directory / f"{track['song_id']}-attempt{attempt}.json", directory, root=self.root)
            if not path.exists():
                break
            attempt += 1
        library_index.atomic_write_json(path, {"song_id": track["song_id"], **record})
        track["validation_report_path"] = str(path)
        track.setdefault("validation_reports", []).append(str(path))

    def _validate_and_import_track(self, task, track, path, quality):
        source = {key: track[key] for key in ("link_region", "account_regions", "account_region", "catalog_region",
                                             "requested_language")}
        record = validation.validate_staged_file(path, quality_data=quality, root=self.root, ffmpeg_bin=self.ffmpeg_bin,
                                                 task_id=task["task_id"], source_info=source, index_writer=self.index_writer,
                                                 sidecar_transfer=self.sidecar_transfer,
                                                 checkpoint=lambda record: self._apply_validation(task, track, record))
        self._save_validation(task, track, record)

    def _recover_track(self, task, track, staged) -> bool:
        destination = Path(track["library_path"]) if track.get("library_path") else None
        pending = library_index.find_pending_index(self.root, staged_path=staged, destination=destination,
                                                   song_id=track["song_id"])
        if pending and pending.get("task_id") != task["task_id"]:
            pending = None
        if pending is None and destination is not None:
            pending = {key: track.get(key) for key in ("song_id", "staged_path", "library_path", "sha256", "metadata",
                                                       "audio", "validated_at_utc", "task_id", "codec_id", "source",
                                                       "pending_sidecars")}
            pending.update(destination=str(destination), index_written=track.get("indexed", False))
            if "prior_index_entry" in track:
                pending["prior_index_entry"] = track["prior_index_entry"]
        if pending is None:
            return False
        record = validation.recover_pending_import(pending, root=self.root, index_writer=self.index_writer,
                                                   sidecar_transfer=self.sidecar_transfer,
                                                   checkpoint=lambda record: self._apply_validation(task, track, record))
        self._save_validation(task, track, record)
        return True

    def _finish_attempt(self, task, *, open_folder, previously_available=()):
        if task["stage"] == "tracks_pending" and not any(t["status"] == "retryable" for t in task["tracks"]):
            task["stage"] = "complete"
        task_store.save_task_record(self.root, task)
        task["attempts"].append({"attempt": task["attempt_count"], "finished_at_utc": task_store.utc_now(),
                                 "status": task["status"], "summary": task["summary"]})
        should_open = self.auto_open_folder if open_folder is None else open_folder
        if should_open:
            files = [path for path in task_store.destination_files(self.root, task, complete_only=True)
                     if path not in previously_available]
            if files:
                try:
                    self.folder_opener(files, root=self.root)
                except OSError as error:
                    task["folder_open_error"] = type(error).__name__
        task_store.save_task_record(self.root, task)
        return task

    def open_task(self, task_id=None):
        task = (task_store.load_task_record(self.root, task_id) if task_id is not None
                else task_store.find_latest_task(self.root))
        if task is None:
            return []
        files = task_store.destination_files(self.root, task)
        return self.folder_opener(files, root=self.root) if files else []


def format_task_summary(task: dict, *, other_staged_count: int = 0) -> str:
    lines = [f"[{task['status']}] {task['task_id']}", task["task_record_path"]]
    if task_error := task.get("task_error"):
        lines.append(task_error["reason"])
        if task_error.get("retry_hint"):
            lines.append(task_error["retry_hint"])
    if task.get("link_region"):
        regions = ", ".join(task.get("account_regions", []))
        lines.append(f"Link region {task['link_region'].upper()} | Account regions {regions.upper() or 'unavailable'}")
    for track in task["tracks"]:
        name = " - ".join(filter(None, (track.get("artist"), track.get("title")))) or track["song_id"]
        album = track.get("album")
        format_info = track.get("audio") or track.get("expected") or {}
        details = [album] if album else []
        if format_info.get("sample_rate") and format_info.get("bit_depth"):
            codec = format_info.get("codec", "alac").upper()
            details.append(f"{codec} {format_info['bit_depth']}-bit / {format_info['sample_rate'] / 1000:g} kHz")
        if track.get("reason"):
            details.append(track["reason"])
        suffix = f" ({' · '.join(details)})" if details else ""
        lines.append(f"  [{track['status']}] {name}{suffix}")
        path = track.get("library_path") or track.get("quarantine_path") or track.get("staged_path")
        if path:
            lines.append(f"    {path}")
        if track.get("existing_library_path"):
            lines.append(f"    Existing library file {track['existing_library_path']}")
        if track.get("failed_checks"):
            lines.append(f"    Failed checks {', '.join(track['failed_checks'])}")
        for sidecar in track.get("sidecar_errors", []):
            lines.append(f"    Sidecar {sidecar['source']} → {sidecar['target']} ({sidecar['error_type']})")
        if track.get("retry_hint"):
            lines.append(f"    {track['retry_hint']}")
    if task.get("folder_open_error"):
        lines.append(f"Explorer could not open the destination ({task['folder_open_error']}).")
    if task.get("retry_hint"):
        lines.extend(("Retry this task", task["retry_hint"]))
    if other_staged_count:
        lines.append(f"Other tasks have {other_staged_count} staged audio files.")
    return "\n".join(lines)


def _display_summary(root: Path, task: dict) -> str:
    excluded = {Path(t["staged_path"]) for t in task["tracks"] if t.get("staged_path")}
    try:
        count = task_store.count_staged_audio(root, exclude_paths=excluded)
    except (OSError, ValueError, RuntimeError):
        return format_task_summary(task) + "\nOther staged files could not be counted."
    return format_task_summary(task, other_staged_count=count)


def _print_tasks(tasks):
    for task in tasks:
        target = task.get("resolved_url") or task.get("input_url") or "Invalid link"
        print(f"{task['task_id']} [{task['status']}] {target} ({task['summary']['retryable']} retryable)")
    if not tasks:
        print("No task records yet.")


def run_interactive(runner: PipelineRunner, *, language=None) -> int:
    guide = "Paste an Apple Music song, album, or playlist link. Commands: retry [task ID], tasks, open [task ID], help, exit."
    print(guide)
    current = None
    while True:
        try:
            line = input("AMdownload> ").strip()
            if not line:
                continue
            command, _, argument = line.partition(" ")
            if command in {"exit", "quit"}:
                return 0
            if command == "help":
                print(guide)
                continue
            if command == "tasks":
                _print_tasks(task_store.list_task_records(runner.root))
                continue
            if command in {"o", "open"}:
                if not runner.open_task(argument.strip() or (current if command == "o" else None)):
                    print("No library files are available for this task.")
                continue
            if command == "retry":
                task = runner.retry_task(argument.strip() or None)
            else:
                task = runner.submit_url(line, language=language)
            current = task["task_id"]
            print(_display_summary(runner.root, task))
            if task["destination_folders"] and not runner.auto_open_folder:
                print("Enter o to open this task's destination.")
        except (KeyboardInterrupt, EOFError):
            return 0
        except (LookupError, ValueError, FileNotFoundError):
            print("No matching task record. Use tasks to list recent submissions.")
        except OSError as error:
            print(f"The local operation could not complete ({type(error).__name__}).")


def main(action: str, argv: list[str], *, root: Path = ROOT) -> int:
    if action == "run" and argv and argv[0] in {"retry", "tasks", "open"}:
        action, argv = argv[0], argv[1:]
    parser = argparse.ArgumentParser(prog=f"launch.py {action}")
    parser.add_argument("--json", action="store_true", help="Print a structured result")
    if action in {"run", "retry"}:
        parser.add_argument("--open-folder", action="store_true")
    if action == "run":
        parser.add_argument("link", nargs="?")
        parser.add_argument("--url")
        parser.add_argument("--language")
        parser.add_argument("--retry", nargs="?", const="", metavar="TASK_ID")
    if action in {"retry", "open"}:
        parser.add_argument("task_id", nargs="?")
    if action == "tasks":
        parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    if action == "tasks":
        if args.limit < 0:
            parser.error("--limit must be nonnegative")
        tasks = task_store.list_task_records(root, limit=args.limit)
        if args.json:
            print(json.dumps(tasks, ensure_ascii=False))
        else:
            _print_tasks(tasks)
        return 0
    if action == "open":
        opened = PipelineRunner(root=root).open_task(args.task_id)
        if args.json:
            print(json.dumps(opened, ensure_ascii=False))
        else:
            print("\n".join(opened) if opened else "No library files are available for this task.")
        return 0 if opened else 1

    link = None
    if action == "run":
        if args.link and args.url or args.retry is not None and (args.link or args.url):
            parser.error("Choose one share link or one task to retry")
        link = args.link or args.url
        if args.retry is not None:
            action, args.task_id = "retry", args.retry or None
        elif not link and args.json:
            parser.error("--json requires a share link or --retry")
    interactive = action == "run" and not link
    output = redirect_stdout(sys.stderr) if args.json else nullcontext()
    with output, PipelineRunner(root=root, interactive=interactive, auto_open_folder=args.open_folder) as runner:
        if interactive:
            return run_interactive(runner, language=args.language)
        if action == "retry":
            task = runner.retry_task(args.task_id)
        else:
            task = runner.submit_url(link, language=args.language)
    print(json.dumps(task, ensure_ascii=False) if args.json else _display_summary(root, task))
    return 0 if task["status"] in task_store.COMPLETE else 1


if __name__ == "__main__":
    configure_environment()
    action = sys.argv[1] if len(sys.argv) > 1 else "run"
    if action not in {"run", "retry", "tasks", "open"}:
        raise SystemExit("Use run, retry, tasks or open")
    try:
        raise SystemExit(main(action, sys.argv[2:]))
    except task_store.ActiveInstanceError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)
