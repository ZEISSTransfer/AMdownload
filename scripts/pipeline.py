"""Submit one Apple Music link, then validate and import only its tracked files."""

from contextlib import nullcontext, redirect_stdout
from dataclasses import asdict, fields
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import backend
from catalog_metadata import (CatalogParser, build_source_info, default_language_for_regions, extract_edition_markers,
                              format_edition, normalize_regions, redact_message, report_safe, safe_metadata_text,
                              source_fields, validate_language_tag)
import library_index
from music_qa import catalog_fields, report_fields
from pipeline_source import (DownloadOutcome, ParsedURL, ResolvedTarget, SessionUnavailableError, TrackNotFoundError,
                             TrackSpec, UnsupportedLinkError, UpstreamSession, is_allowed_apple_redirect_url,
                             parse_apple_music_url, reference_url, submission_reference, submission_url)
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
        if not normalize_regions(status.get("regions")):
            raise SessionUnavailableError("No Apple Music account is available")

    def online_session(self):
        self._ensure_backend_ready()
        try:
            if self._session is None:
                self._session = (UpstreamSession(root=self.root, ffmpeg_bin=self.ffmpeg_bin)
                                 if self.session_factory is UpstreamSession else self.session_factory())
            regions = normalize_regions(self._session.get_account_regions())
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
        invalid_language = language is not None and validate_language_tag(language) is None
        task = task_store.create_task_record(self.root, reference=submission_reference(url), url_type=parsed.url_type if parsed else None,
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
            url, language = reference_url(task.get("reference")), task.get("requested_language")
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
                task.update(account_region=regions[0], account_regions=regions)
                if parsed:
                    language = language or default_language_for_regions(
                        regions, configured_language=getattr(session, "language", None), link_region=parsed.storefront)
                    task["requested_language"] = language
                    task_store.save_task_record(self.root, task)
                if isinstance(session, UpstreamSession):
                    session.requested_language = language
                target = session.resolve_url(url)
                task["requested_language"] = language or default_language_for_regions(
                    regions, configured_language=getattr(session, "language", None), link_region=target.storefront)
        except validation.ValidationErrorBase as error:
            task.update(stage="resolve_pending" if error.retryable else "complete",
                        task_error={"reason": error.reason, "retryable": error.retryable,
                                    "retry_hint": error.retry_hint, "error_type": type(error).__name__,
                                    **validation.lookup_failure_fields(error)})
            return

        task.update(reference=submission_reference(target.url), url_type=target.url_type, target_id=target.target_id,
                    link_region=target.storefront, catalog_region=target.storefront, stage="tracks_pending")
        task.pop("task_error", None)
        if not target.tracks:
            task["task_error"] = {"reason": "no_tracks", "retryable": False}
        for spec in target.tracks:
            track = asdict(spec)
            for key in ("title", "artist", "album", "release_date", "edition", "album_artist"):
                track[key] = safe_metadata_text(track[key])
            if playlist := track.get("playlist_info"):
                track["playlist_info"] = {"name": safe_metadata_text(playlist.get("name")),
                                          "curator": safe_metadata_text(playlist.get("curator")),
                                          "index": playlist["index"]}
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

    def _apply_quality(self, track, quality, *, cached=False):
        catalog = catalog_fields(quality)
        source = build_source_info(link_region=track["link_region"], account_regions=track["account_regions"],
                                   catalog_region=track["storefront"], requested_language=track["requested_language"],
                                   response_content_language=quality.get("response_content_language"), returned_labels=catalog)
        if cached and track.get("source"):
            source.update(source_fields(track["source"]))
        source.update(source_fields(quality))
        source["link_region"] = track["link_region"]
        if not cached and track.get("source") and track["source"] != source:
            track.setdefault("previous_sources", []).append(track["source"])
            for key in catalog_fields(track):
                track.pop(key, None)
        track.update(catalog, **source, source=source)
        track.pop("catalog_preview", None)
        track.pop("checked_regions", None)
        selected = quality["selected_alac"]
        track.update(codec_id=selected["codec_id"] if selected else None, expected=selected)
        return source

    @staticmethod
    def _check_staged_reference(track, quality):
        region = quality.get("catalog_region") or quality.get("storefront")
        requested = quality.get("requested_language")
        original = track.get("download_reference") or track
        if (quality.get("song_id") != track["song_id"]
                or region and str(region).lower() != track["storefront"]
                or requested and str(requested).lower() != str(track.get("requested_language")).lower()
                or original.get("codec_id") and original["codec_id"] != (quality.get("selected_alac") or {}).get("codec_id")
                or original.get("title") and original["title"] != quality.get("title")
                or original.get("title_sha256") != quality.get("title_sha256")):
            raise validation.QualityReferenceError("The reference does not match the staged download",
                                                   reason="quality_lookup_failed",
                                                   retry_hint="Restore this task's original source report and retry.")

    def _inspect_quality(self, task, track, online):
        try:
            session, regions = online or self.online_session()
            language = track.get("requested_language") or task.get("requested_language") or default_language_for_regions(
                regions, configured_language=getattr(session, "language", None), link_region=track["storefront"])
            track.update(account_regions=regions, account_region=regions[0], requested_language=language)
            task.update(account_regions=regions, account_region=regions[0])
            quality = session.inspect_track_quality(track["song_id"], track["storefront"], language, regions)
            validation.quality_spec(quality)
            if quality["song_id"] != track["song_id"]:
                raise ValueError("The reference gives a different song ID")
            quality = report_fields(quality)
            if track.get("staged_path"):
                self._check_staged_reference(track, quality)
        except TrackNotFoundError:
            raise
        except validation.QualityReferenceError as error:
            if error.reason in {"alac_excluded_by_limits", "quality_lookup_failed"}:
                raise
            raise validation.QualityReferenceError("The source evidence is incomplete or inconsistent",
                                                   reason="quality_lookup_failed", lookup_details=error.lookup_details) from None
        except SessionUnavailableError as error:
            raise validation.QualityReferenceError("The Apple Music session is unavailable for source verification",
                                                   reason="quality_lookup_failed", retry_hint=error.retry_hint) from None
        except Exception:
            raise validation.QualityReferenceError("The source lookup could not complete",
                                                   reason="quality_lookup_failed") from None
        path = self._quality_path(task, track)
        quality.update(self._apply_quality(track, quality), storefront=track["catalog_region"])
        library_index.atomic_write_json(path, quality)
        track["quality_report_path"] = str(path)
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
                    self._check_staged_reference(track, quality)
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
                self._use_existing_entry(track, entry)
                return
            validation.require_validation_tools(self.ffmpeg_bin)
            spec = TrackSpec(**{field.name: track[field.name] for field in fields(TrackSpec) if field.name in track})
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
                track["download_reference"] = {key: track.get(key) for key in ("title", "title_sha256", "codec_id", "source")}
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
            details = validation.lookup_failure_fields(error)
            if details:
                if track.get("source"):
                    track.setdefault("previous_sources", []).append(track["source"])
                track.pop("catalog_preview", None)
                for key in (*catalog_fields(track), "expected", "codec_id", "quality_report_path"):
                    track.pop(key, None)
                track.update(details.get("source", {}))
                track.update(details)
                if preview := details.get("catalog_preview"):
                    track.update(catalog_fields(preview))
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

    def _use_existing_entry(self, track, entry):
        metadata = {key: safe_metadata_text(entry["metadata"].get(key)) or "" for key in ("title", "artist", "album")}
        tags = assets = None
        try:
            # Sidecars can change independently of the verified audio digest.
            inspected = validation.inspect_library_artifact(Path(entry["file"]), root=self.root)
            tags, assets = inspected["tags"], inspected["assets"]
            metadata.update((key, tags[key]) for key in metadata if tags.get(key))
        except (OSError, RuntimeError, ValueError) as error:
            track["artifact_inspection_error"] = type(error).__name__
        existing_source = source_fields(entry.get("source") or {})
        edition = (tags or {}).get("edition") or (existing_source.get("returned_labels") or {}).get("edition")
        if not edition:
            edition = format_edition(extract_edition_markers(title=metadata["title"], album=metadata["album"]))
        self._set_outcome(track, "already_in_library")
        track.update(library_path=entry["file"], existing_library_path=entry["file"], sha256=entry["sha256"],
                     metadata=metadata, audio=entry["audio"],
                     validated_at_utc=entry["validated_at_utc"], indexed=True, tags=tags, assets=assets,
                     tag_warnings=entry.get("tag_warnings", []), existing_edition=edition, existing_source=existing_source or None)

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
                    "failed_checks", "file_unchanged_by_import", "recovered_index", "error_message",
                    "prior_index_entry", "tags", "assets", "tag_warnings", "tag_expectations"):
            if key in record:
                track[key] = record[key]
        if record.get("actual"):
            track["audio"] = record["actual"]
        if record.get("stage"):
            track["stage"] = record["stage"]
        if "retained_in_staging" in record:
            track["retained_in_staging"] = record["retained_in_staging"]
        task_store.save_task_record(self.root, task)

    def _save_validation(self, task, track, record):
        if track.get("source"):
            record["source"] = track["source"]
        self._apply_validation(task, track, record)
        directory = task_store.task_artifacts_dir(self.root, task["task_id"]) / "validation"
        attempt = task["attempt_count"]
        while True:
            path = scoped(directory / f"{track['song_id']}-attempt{attempt}.json", directory, root=self.root)
            if not path.exists():
                break
            attempt += 1
        library_index.atomic_write_json(path, report_safe({"song_id": track["song_id"], **record}))
        track["validation_report_path"] = str(path)
        track.setdefault("validation_reports", []).append(str(path))

    def _validate_and_import_track(self, task, track, path, quality):
        source = self._apply_quality(track, report_fields(quality), cached=True)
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
                                                       "pending_sidecars", "tags", "assets", "tag_warnings",
                                                       "tag_expectations")}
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
        return report_safe(task)

    def open_task(self, task_id=None):
        task = (task_store.load_task_record(self.root, task_id) if task_id is not None
                else task_store.find_latest_task(self.root))
        if task is None:
            return []
        files = task_store.destination_files(self.root, task)
        return self.folder_opener(files, root=self.root) if files else []


def _display_name(labels):
    return " - ".join(filter(None, (labels.get("artist"), labels.get("title"))))


def _release_details(track, tags):
    details = []
    for label, value in (("Album", track.get("album") or tags.get("album")),
                         ("Edition", track.get("edition") or tags.get("edition"))):
        if value:
            details.append(f"{label} {value}")
    for label, key in (("Disc", "disc"), ("Track", "track")):
        number = tags.get(f"{key}_number") or track.get(f"{key}_number")
        total = tags.get(f"{key}_count") if tags.get(f"{key}_number") else track.get(f"{key}_count")
        if number:
            details.append(f"{label} {number}/{total}" if total else f"{label} {number}")
    if date := track.get("release_date"):
        details.append(f"Release date {date}")
    if (album_date := track.get("album_release_date") or tags.get("album_release_date")) and album_date != date:
        details.append(f"Album date {album_date}")
    return details


def _asset_status(asset):
    embedded = asset.get("embedded")
    parts = []
    if isinstance(embedded, list) and embedded:
        formats = ", ".join(dict.fromkeys(item["format"].upper() for item in embedded))
        parts.append(f"embedded ({formats})")
    elif isinstance(embedded, dict) and embedded.get("present"):
        parts.append("embedded")
    if formats := ", ".join(dict.fromkeys(item["format"].upper() for item in asset.get("sidecars", []) if item["bytes"])):
        parts.append(f"sidecar ({formats})")
    return " + ".join(parts) or "missing"


def _source_lines(source, *, show_lookup=False):
    lines = []
    if source.get("link_region"):
        regions = ", ".join(source.get("account_regions") or []).upper()
        parts = [f"Link region {source['link_region'].upper()}", f"Account regions {regions or 'unavailable'}"]
        if region := source.get("catalog_region"):
            parts.append(f"Catalog region {region.upper()}")
        if region := source.get("availability_region"):
            parts.append(f"Availability region {region.upper()}")
        lines.append(" | ".join(parts))
    if source.get("requested_language") or source.get("returned_language"):
        requested = source.get("requested_language") or "default"
        returned = source.get("returned_language") or "unknown"
        basis = {"content_language": "Content-Language header",
                 "catalog_default_inferred": "inferred catalog default"}.get(source.get("returned_language_basis"))
        details = [basis] if basis else []
        if source.get("catalog_language_supported") is False:
            details.append("exact tag not listed")
        if source.get("language_fallback"):
            details.append("fallback")
        suffix = f" ({', '.join(details)})" if details else ""
        lines.append(f"Language {requested} → {returned}{suffix}")
    if show_lookup and (stage := source.get("lookup_stage")):
        lines.append(f"Lookup stage {stage}")
        if checks := source.get("lookup_checks"):
            lines.append("Region checks " + ", ".join(f"{region.upper()} {status}" for region, status in checks.items()))
    return lines


def format_task_summary(task: dict, *, other_staged_count: int = 0) -> str:
    lines = [f"[{task['status']}] {task['task_id']}", task["task_record_path"]]
    if task_error := task.get("task_error"):
        lines.append(task_error["reason"])
        lines.extend(_source_lines(task_error.get("source") or task_error, show_lookup=True))
        if task_error.get("retry_hint"):
            lines.append(task_error["retry_hint"])
    if not task["tracks"] and not (task.get("task_error") or {}).get("source"):
        lines.extend(_source_lines(task))
    if task["status"] == "partial":
        completed = sum(track["status"] in task_store.COMPLETE for track in task["tracks"])
        total = sum(track["status"] != "skipped" for track in task["tracks"])
        lines.append(f"Completed {completed}/{total} audio tracks")
    for track in task["tracks"]:
        source = track.get("source") or track
        labels = source.get("returned_labels") or {}
        catalog = {**track, **labels}
        name = _display_name(track) or _display_name(catalog) or track["song_id"]
        format_info = track.get("audio") or track.get("expected") or {}
        details = [name]
        if type(format_info.get("sample_rate")) is int and format_info.get("sample_rate") and format_info.get("bit_depth"):
            codec = (format_info.get("codec") or ("unknown" if track.get("audio") else "alac")).upper()
            basis = "measured" if track.get("audio") else "source"
            details.append(f"{codec} {format_info['bit_depth']}-bit / {format_info['sample_rate'] / 1000:g} kHz ({basis})")
        elif track.get("audio") and format_info.get("codec"):
            details.append(f"{format_info['codec'].upper()} (measured)")
        details.append(f"[{track['status']}]")
        if track.get("reason"):
            details.append(track["reason"])
        lines.append("  " + " · ".join(details))
        tags = track.get("tags") or {}
        existing_hit = track["status"] == "already_in_library"
        details = _release_details(catalog, {} if existing_hit else tags)
        if labels:
            details.insert(0, "Catalog returned labels")
            if (returned_name := _display_name(labels)) and returned_name != name:
                details.insert(1, returned_name)
            if catalog.get("album_artist") and catalog.get("album_artist") != tags.get("album_artist"):
                details.append(f"Album artist {catalog['album_artist']}")
        if details == ["Catalog returned labels"]:
            lines[-1] += " · Catalog returned labels"
        elif details:
            lines.append("    " + " · ".join(details))
        if existing_hit:
            existing = track.get("metadata") or {}
            details = [_display_name(existing), *_release_details(
                {**existing, "edition": track.get("existing_edition"), "release_date": tags.get("purchase_date")}, tags)]
            lines.append("    Existing library labels · " + " · ".join(filter(None, details)))
            if region := (track.get("existing_source") or {}).get("catalog_region"):
                lines.append(f"    Existing library catalog region {region.upper()}")
        if assets := track.get("assets"):
            lines.append(f"    Cover {_asset_status(assets.get('cover') or {})} | Lyrics {_asset_status(assets.get('lyrics') or {})}")
        if error_type := track.get("artifact_inspection_error"):
            lines.append(f"    Existing file tags and assets could not be read ({error_type}).")
        tag_values = tags or track
        key_tags = [f"{label} {tag_values[key]}" for key, label in (
            ("album_artist", "Album artist"), ("isrc", "ISRC"), ("upc", "UPC"), ("record_label", "Record label"),
            ("content_rating", "Content rating"), ("composer", "Composer"), ("copyright", "Copyright"),
            ("song_id", "Song ID"), ("album_id", "Album ID"), ("artist_id", "Artist ID"))
                    if tag_values.get(key) and not (key == "album_artist" and labels and not tags)]
        if genres := tag_values.get("genre_names"):
            key_tags.append("Genres " + ", ".join(genres))
        if key_tags:
            lines.append("    " + ("File tags" if tags else "Catalog tags") + " · " + " · ".join(key_tags))
        if warnings := track.get("tag_warnings"):
            prefix = "Tag warnings at import" if existing_hit else "Tag warnings"
            lines.append(f"    {prefix} · " + " · ".join(warnings))
        lookup_failed = track["status"] == "not_found" or track.get("reason") in {
            "quality_lookup_failed", "alac_excluded_by_limits"}
        lines.extend("    " + line for line in _source_lines(
            source, show_lookup=lookup_failed))
        path = track.get("library_path") or track.get("quarantine_path") or track.get("staged_path")
        existing_path = track.get("existing_library_path")
        if path and path != existing_path:
            lines.append(f"    {path}")
        if existing_path:
            lines.append(f"    Existing library file {existing_path}")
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
    return redact_message("\n".join(lines))


def _display_summary(root: Path, task: dict) -> str:
    excluded = {Path(t["staged_path"]) for t in task["tracks"] if t.get("staged_path")}
    try:
        count = task_store.count_staged_audio(root, exclude_paths=excluded)
    except (OSError, ValueError, RuntimeError):
        return format_task_summary(task) + "\nOther staged files could not be counted."
    return format_task_summary(task, other_staged_count=count)


def _print_tasks(tasks):
    for task in tasks:
        target = (f"{task['url_type']} {task['target_id']}" if task.get("target_id") else "Unresolved link")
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
    parser = CatalogParser(prog=f"launch.py {action}")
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
        if args.retry is not None and args.language is not None:
            parser.error("Retries use the saved task language")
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
