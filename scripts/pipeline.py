"""Submit one Apple Music link, then validate and import only its tracked files."""

from contextlib import nullcontext, redirect_stdout
from dataclasses import asdict, fields
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

import backend
from cli_commands import parse as parse_command
from catalog_metadata import (CatalogParser, build_source_info, cover_acquisition_fields, cover_source_fields,
                              default_language_for_regions,
                              normalize_regions, redact_message, report_safe, safe_metadata_text,
                              source_fields, validate_language_tag)
import library_index
from music_qa import catalog_fields, report_fields
from pipeline_source import (DownloadOutcome, ParsedURL, ResolvedTarget, SessionUnavailableError, TrackNotFoundError,
                             TrackSpec, UnsupportedLinkError, UpstreamSession, is_allowed_apple_redirect_url,
                             parse_apple_music_url, reference_url, submission_reference, submission_url)
from project_paths import FFMPEG_BIN, ROOT, configure_environment, scoped, scoped_files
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
                 interactive=False, auto_open_folder=False, observer=None):
        self.observer = observer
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

    def _notify(self, task, phase, track=None, received=0, total=0):
        if self.observer is not None:
            try:
                self.observer(task, phase, track, received, total)
            except Exception:
                pass  # Display failures cannot change a task checkpoint.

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
        self._notify(task, "Resolving")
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
        self._notify(task, "Loading tracks")
        for track in task["tracks"]:
            if track["status"] == "retryable":
                self._process_track(task, track, online=online)

    def retry_task(self, task_id: str | None = None, *, open_folder: bool | None = None,
                   staged_path: Path | None = None, fetch_quality=True) -> dict:
        self._acquire_lock()
        if task_id is not None:
            task = task_store.load_task_record(self.root, task_id)
        else:
            # A crash after the last audio import leaves zero retryable tracks.
            task = next((record for record in task_store.list_task_records(self.root, limit=None)
                         if record["summary"]["retryable"] or record.get("cover_finalization_error")
                         or record.get("_pending_cover_finalization") or record.get("stage") == "tracks_pending"
                         or any(t.get("_pending_cover_copy") for t in record["tracks"])), None)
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
            self._notify(task, "Loading tracks")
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
        except (TrackNotFoundError, validation.ToolUnavailableError):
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
        self._notify(task, "Checking source", track)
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
            for key in ("staged_path", "retained_in_staging", "cover_acquisition", "cover_source", "cover_targets_before",
                        "covers_copied", "covers_preserved", "_pending_cover_copy"):
                track.pop(key, None)
            quality, (session, _) = self._inspect_quality(task, track, online)
            selected = quality["selected_alac"]
            if selected is None:
                raise validation.NoAlacReferenceError("There is no accepted ALAC source")
            validation.require_validation_tools(self.ffmpeg_bin)
            index = library_index.load_index(validation._index_path(self.root))
            match = validation.inspect_existing_library_match(index, track["song_id"], selected, root=self.root,
                                                              ffmpeg_bin=self.ffmpeg_bin,
                                                              source_duration=quality["selected_media_duration_seconds"])
            if entry := match["match"]:
                track["index_key"] = match["index_key"]
                self._use_existing_entry(track, entry)
                return
            spec = TrackSpec(**{field.name: track[field.name] for field in fields(TrackSpec) if field.name in track})
            try:
                options = {}
                if isinstance(session, UpstreamSession):
                    if self.observer is not None:
                        options["progress"] = lambda phase, done, total: self._notify(task, phase, track, done, total)
                        options["artwork"] = getattr(self.observer, "artwork", None)
                    options["protected_paths"] = {self._staged_path(task, Path(t["staged_path"])) for t in task["tracks"]
                                                  if t is not track and t.get("staged_path")
                                                  and t["status"] in {"needs_review", "retryable"}}
                self._notify(task, "Preparing transfer", track)
                outcome = session.download_track(spec, language=track["requested_language"], quality=quality, **options)
            except validation.ValidationErrorBase:
                raise
            except Exception as error:
                outcome = DownloadOutcome(False, status="retryable", reason="download_transient_failed",
                                          error_type=type(error).__name__)
            if outcome.staged_path:
                staged = self._staged_path(task, outcome.staged_path)
                track.update(staged_path=str(staged), stage="staged_pending_validation")
                if acquisition := cover_acquisition_fields(outcome.cover_acquisition):
                    track["cover_acquisition"] = acquisition
                else:
                    track.pop("cover_acquisition", None)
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
            elif outcome.reason == "tool_unavailable":
                raise validation.ToolUnavailableError("The downloader's media tool was unavailable")
            else:
                self._set_outcome(track, "retryable" if outcome.ok else outcome.status,
                                  reason=outcome.reason or "download_output_missing", error_type=outcome.error_type,
                                  retry_hint="Check the Apple Music connection and retry.")
        except validation.ValidationErrorBase as error:
            details = validation.lookup_failure_fields(error)
            if details:
                if source := track.get("source"):
                    track.setdefault("previous_sources", []).append(source)
                    if source.get("returned_labels"):
                        for key in catalog_fields(track):
                            track.pop(key, None)
                track.pop("catalog_preview", None)
                for key in ("expected", "codec_id", "quality_report_path"):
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
            self._notify(task, "Result", track)

    def _use_existing_entry(self, track, entry):
        fields = validation.existing_artifact_fields(entry, root=self.root)
        self._set_outcome(track, "already_in_library")
        track.update(fields)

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
        if not record.get("audio_moved"):
            for key in ("duplicate_verified", "duplicate_cleaned", "duplicate_cleanup_files", "pcm_verified",
                        "pcm_match", "pcm_sha256", "existing_pcm_sha256", "existing_library_path", "conflict_detail",
                        "failed_checks", "replaced_missing_library_path", "coexisting_library_tiers"):
                track.pop(key, None)
        self._set_outcome(track, record["status"], reason=record.get("reason"), error_type=record.get("error_type"),
                          retry_hint=record.get("retry_hint"))
        for key in ("destination", "library_path", "existing_library_path", "quarantine_path", "sha256", "metadata",
                    "audio", "validated_at_utc", "indexed", "imported", "audio_moved", "sidecar_errors", "pending_sidecars",
                    "failed_checks", "file_unchanged_by_import", "recovered_index", "error_message",
                    "prior_index_entry", "tags", "assets", "tag_warnings", "tag_expectations", "index_key",
                    "duplicate_verified", "duplicate_cleaned", "duplicate_cleanup_files", "pcm_verified", "pcm_match",
                    "pcm_sha256", "existing_pcm_sha256", "conflict_detail", "replaced_missing_library_path",
                    "coexisting_library_tiers", "existing_edition", "existing_source", "passed", "staged_sha256",
                    "cover_targets_before", "covers_copied", "covers_preserved"):
            if key in record:
                track[key] = record[key]
        if "cover_acquisition" in record:
            if acquisition := cover_acquisition_fields(record["cover_acquisition"]):
                track["cover_acquisition"] = acquisition
            else:
                track.pop("cover_acquisition", None)
        if binding := cover_source_fields(record.get("cover_source")):
            track["cover_source"] = binding
        else:
            track.pop("cover_source", None)
        if "audio" not in record and record.get("actual"):
            track["audio"] = record["actual"]
        if record.get("stage"):
            track["stage"] = record["stage"]
        if "retained_in_staging" in record:
            track["retained_in_staging"] = record["retained_in_staging"]
        task_store.save_task_record(self.root, task)

    def _save_validation(self, task, track, record):
        if track.get("source"):
            record["source"] = track["source"]
            record.update(source_fields(track["source"]))
        if acquisition := cover_acquisition_fields(record.get("cover_acquisition", track.get("cover_acquisition"))):
            record["cover_acquisition"] = acquisition
        else:
            record.pop("cover_acquisition", None)
            track.pop("cover_acquisition", None)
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
        self._apply_validation(task, track, record)

    def _validate_and_import_track(self, task, track, path, quality):
        source = self._apply_quality(track, report_fields(quality), cached=True)
        self._notify(task, "Verifying and importing", track)
        record = validation.validate_staged_file(path, quality_data=quality, root=self.root, ffmpeg_bin=self.ffmpeg_bin,
                                                 task_id=task["task_id"], source_info=source, index_writer=self.index_writer,
                                                 cover_acquisition=track.get("cover_acquisition"),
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
            pending = {key: track.get(key) for key in ("song_id", "index_key", "staged_path", "library_path", "sha256",
                                                       "metadata", "audio", "validated_at_utc", "task_id", "codec_id",
                                                       "source", "pending_sidecars", "tags", "assets", "tag_warnings",
                                                       "tag_expectations")}
            pending.update(destination=str(destination), index_written=track.get("indexed", False))
            pending.update((key, track[key]) for key in ("prior_index_entry", "replaced_missing_library_path",
                                                         "coexisting_library_tiers", "cover_acquisition", "cover_source",
                                                         "cover_targets_before", "covers_copied", "covers_preserved")
                           if key in track)
        if pending is None:
            return False
        record = validation.recover_pending_import(pending, root=self.root, index_writer=self.index_writer,
                                                   sidecar_transfer=self.sidecar_transfer,
                                                   checkpoint=lambda record: self._apply_validation(task, track, record))
        self._save_validation(task, track, record)
        return True

    def _finalize_task_covers(self, task):
        resume = None
        try:
            staging = task_store.task_staging_dir(self.root, task["task_id"])
            if checkpoint := task.get("_pending_cover_finalization"):
                resume = scoped(Path(checkpoint["file"]), staging, root=self.root)
                if (str(resume) != checkpoint["file"] or resume.stem.lower() != "cover"
                        or resume.suffix.lower() not in validation._COVER_EXTENSIONS
                        or checkpoint["action"] not in ("archived_to_library", "kept_existing_library_cover",
                                                        "cleaned_after_duplicate")):
                    raise ValueError("Invalid cover finalization checkpoint")
                try:
                    resume.lstat()
                except FileNotFoundError:
                    self._acknowledge_cover_finalization(task)
                    resume = None
            if (task.get("stage") == "resolve_pending" or (task.get("task_error") or {}).get("retryable")
                    or any(t["status"] == "retryable" for t in task["tracks"])):
                return
            task.pop("cover_finalization_error", None)
            folders = {path.parent for path in scoped_files(staging, "cover.*", root=self.root)}
            unfinished = {self._staged_path(task, Path(t["staged_path"])).parent for t in task["tracks"]
                          if t.get("_pending_cover_copy")}
            folders.update(unfinished)
            if not folders:
                return
            pending_folders = set()
            for entry in library_index.load_pending_index(self.root).values():
                paths = [entry["staged_path"], *(item["source"] for item in entry.get("pending_sidecars") or [])]
                pending_folders.update(scoped(Path(p), self.root / "staging", root=self.root).parent for p in paths)
            tracks_by_folder = {}
            for track in task["tracks"]:
                if track.get("staged_path"):
                    folder = self._staged_path(task, Path(track["staged_path"])).parent
                    if folder in folders and folder not in pending_folders:
                        tracks_by_folder.setdefault(folder, []).append(track)
        except (KeyError, OSError, TypeError, ValueError, RuntimeError) as error:
            task["cover_finalization_error"] = type(error).__name__
            return

        resume_folder = resume.parent if resume is not None else None
        for folder, tracks in sorted(tracks_by_folder.items(), key=lambda item: (item[0] != resume_folder, item[0])):
            try:
                if task.get("_pending_cover_finalization") and folder != resume_folder:
                    break
                if (any(t["status"] == "needs_review" or t.get("pending_sidecars") or t.get("retained_in_staging")
                        or t.get("stage") != "complete" for t in tracks)
                        or folder.exists() and any(p.suffix.lower() == ".m4a"
                                                   for p in scoped(folder, staging, root=self.root).iterdir())):
                    continue
                self._finalize_covers_in_folder(task, folder, tracks)
            except (KeyError, TypeError, OSError, ValueError, RuntimeError) as error:
                task["cover_finalization_error"] = type(error).__name__
                if task.get("_pending_cover_finalization"):
                    break

    def _finalize_covers_in_folder(self, task, folder, tracks):
        staging = task_store.task_staging_dir(self.root, task["task_id"])
        folder = scoped(folder, staging, root=self.root)
        library = self.root / "library"
        imports = [t for t in tracks if t["status"] == "imported"]
        if not imports and not any(t["status"] == "already_in_library" and t.get("duplicate_cleaned") for t in tracks):
            return
        covers = [scoped(cover, folder, root=self.root) for cover in validation._covers(folder, self.root)]
        covers = [cover for cover in covers if cover.is_file()]
        for track in imports:
            if intent := track.get("_pending_cover_copy"):
                target = scoped(Path(intent["file"]), library, root=self.root)
                if (target.parent != Path(track["library_path"]).parent or target.stem.lower() != "cover"
                        or target.suffix.lower() not in validation._COVER_EXTENSIONS):
                    raise ValueError("Invalid cover copy checkpoint")
                source = scoped(folder / target.name, staging, root=self.root)
                if source not in covers:
                    if not target.is_file():
                        raise ValueError("Interrupted cover copy lost both files")
                    covers.append(source)
        if not covers:
            return
        for cover in covers:
            library_index.check_media_path(cover, staging, self.root)
            if any(Path(item["file"]) == cover for item in task.get("cover_finalization", ())):
                raise ValueError("A new file appeared at a finalized cover path")
        identities = {cover: self._cover_identity(cover) for cover in covers}
        if checkpoint := task.get("_pending_cover_finalization"):
            covers.sort(key=lambda cover: str(cover) != checkpoint["file"])
            if str(covers[0]) != checkpoint["file"]:
                raise ValueError("Cover finalization checkpoint has a different owner")
            if task.get("_pending_cover_identity", identities[covers[0]]) != identities[covers[0]]:
                raise ValueError("Staged cover changed since the unlink checkpoint")
        # A sibling can supply artwork on a later attempt. Check ownership before
        # copying, then refresh even if a prior attempt copied but failed to commit.
        index_path = validation._index_path(self.root)
        index = library_index.load_index(index_path) if imports else {}
        artifacts = []
        for track in imports:
            path = scoped(Path(track["library_path"]), library, root=self.root)
            library_index.check_media_path(path, library, self.root)
            key = track.get("index_key") or track["song_id"]
            entry = index.get(key)
            if (library_index.parse_index_key(key)[0] != track["song_id"]
                    or not library_index.valid_entry(entry) or entry.get("task_id") != task["task_id"]
                    or scoped(Path(entry["file"]), library, root=self.root) != path
                    or entry["sha256"] != track["sha256"] or validation.digest(path) != track["sha256"]):
                raise ValueError("Imported album track changed before cover finalization")
            artifacts.append((track, path, entry))
        directories = {path.parent for _, path, _ in artifacts}
        if len(directories) > 1:
            raise ValueError("Staged covers do not have a unique library directory")

        actions = {}
        if directories:
            directory, = directories
            for cover in covers:
                target = scoped(directory / cover.name, library, root=self.root)
                for track in imports:
                    intent = track.get("_pending_cover_copy")
                    if intent and intent["file"] == str(target):
                        if target.is_file():
                            data = library_index.read_cover_bytes(target, library, self.root)
                            if hashlib.sha256(data).hexdigest() == intent["sha256"]:
                                self._record_cover_copy(track, target)
                        track.pop("_pending_cover_copy")
                        task_store.save_task_record(self.root, task)
                if not target.is_file():
                    owner, data = self._cover_copy_owner(cover, artifacts)
                    owner["_pending_cover_copy"] = {"file": str(target), "sha256": hashlib.sha256(data).hexdigest()}
                    task_store.save_task_record(self.root, task)
                    try:
                        validation._copy_no_replace(cover, target, library, self.root, data=data)
                    except FileExistsError:
                        if scoped(target, library, root=self.root) != target or not target.is_file():
                            raise
                    else:
                        self._record_cover_copy(owner, target)
                    owner.pop("_pending_cover_copy")
                    task_store.save_task_record(self.root, task)
                if not target.is_file():
                    raise OSError("Missing library cover")
                written = any(target == Path(file) for track in imports for file in track.get("covers_copied") or ())
                actions[cover] = "archived_to_library" if written else "kept_existing_library_cover"
            self._refresh_finalized_covers(task, artifacts, index_path, index)

        for cover in covers:
            task["_pending_cover_finalization"] = {"file": str(cover),
                                                    "action": actions.get(cover, "cleaned_after_duplicate")}
            task["_pending_cover_identity"] = identities[cover]
            task_store.save_task_record(self.root, task)
            library_index.check_media_path(cover, staging, self.root)
            if self._cover_identity(cover) != identities[cover]:
                raise ValueError("Staged cover changed before cleanup")
            scoped(cover, folder, root=self.root).unlink(missing_ok=True)
            self._acknowledge_cover_finalization(task)

    @staticmethod
    def _cover_identity(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]

    @staticmethod
    def _record_cover_copy(track, target):
        previous = {Path(file) for file in track.get("covers_copied") or ()}
        track["covers_copied"] = sorted(map(str, previous | {target}))
        track["covers_preserved"] = [file for file in track.get("covers_preserved") or () if Path(file) != target]

    def _cover_copy_owner(self, cover, artifacts):
        """Never choose an arbitrary sibling when several embedded images differ."""
        data = library_index.read_cover_bytes(cover, self.root / "staging", self.root)
        digest = hashlib.sha256(data).hexdigest()
        candidates = {}
        has_acquisition = False
        for track, path, _ in artifacts:
            acquisition = cover_acquisition_fields(track.get("cover_acquisition"))
            if not acquisition:
                continue
            has_acquisition = True
            if cover.name.lower() != f"cover.{acquisition['format']}":
                continue
            candidates.setdefault(acquisition["sha256"], (track, path, acquisition))
        if not candidates:
            # Legacy shared artwork and single-track auxiliary formats have
            # no source binding. Do not guess between multiple modern owners.
            if has_acquisition and len(artifacts) > 1:
                raise ValueError("Unclaimed shared cover format")
            return artifacts[0][0], data
        if digest not in candidates and len(candidates) != 1:
            raise ValueError("Ambiguous shared artwork")
        track, path, acquisition = candidates.get(digest, next(iter(candidates.values())))
        embedded = validation._matching_cover_atom(validation._mp4_tags(path), acquisition)
        if embedded is None:
            raise ValueError("Missing matching embedded artwork")
        return track, embedded

    def _refresh_finalized_covers(self, task, artifacts, index_path, index):
        updates = []
        index_changed = False
        for track, path, entry in artifacts:
            values = validation._refresh_artifact(track, path, self.root)
            acquisition = cover_acquisition_fields(track.get("cover_acquisition"))
            binding = (validation.resolve_trusted_cover_source(path, validation._mp4_tags(path), acquisition, root=self.root)
                       if acquisition is not None else None)
            updated_entry = {**entry, **values}
            updated_track = {**track, **values}
            for item in (updated_entry, updated_track):
                if binding is None:
                    item.pop("cover_source", None)
                else:
                    item["cover_source"] = binding
            entry_changed = entry != updated_entry
            if entry_changed:
                entry.clear()
                entry.update(updated_entry)
                index_changed = True
            changed = entry_changed or track != updated_track
            if report_path := track.get("validation_report_path"):
                directory = task_store.task_artifacts_dir(self.root, task["task_id"]) / "validation"
                receipt = scoped(Path(report_path), directory, root=self.root)
                if (receipt.parent != directory or not re.fullmatch(re.escape(track["song_id"]) + r"-attempt[0-9]+\.json", receipt.name)
                        or track.get("validation_reports", [report_path])[-1:] != [report_path]):
                    raise ValueError("Unexpected validation report path")
                library_index.check_media_path(receipt, directory, self.root)
                report = json.loads(receipt.read_text(encoding="utf-8"))
                if (report.get("song_id") != track["song_id"] or report.get("sha256") != track["sha256"]
                        or report.get("library_path") != str(path) or report.get("status") != "imported"):
                    raise ValueError("Validation report belongs to a different import")
                revised = {**report, "assets": values["assets"], "tag_warnings": values["tag_warnings"]}
                for key in ("covers_copied", "covers_preserved"):
                    if key in track:
                        revised[key] = track[key]
                        if isinstance(report.get("sidecars"), dict):
                            revised["sidecars"] = {**revised["sidecars"], key: track[key]}
                if binding:
                    revised["cover_source"] = binding
                else:
                    revised.pop("cover_source", None)
                if revised != report:
                    revised["assets_refreshed_after_import"] = True
                    library_index.atomic_write_json(receipt, report_safe(revised))
                    changed = True
            if changed:
                updates.append((track, updated_track))
        if index_changed:
            (self.index_writer or library_index.save_index)(index_path, index)
        for track, updated in updates:
            track.clear()
            track.update(updated, assets_refreshed_after_import=True)
        if updates:
            task_store.save_task_record(self.root, task)

    def _acknowledge_cover_finalization(self, task):
        checkpoint = task.pop("_pending_cover_finalization")
        task.pop("_pending_cover_identity", None)
        finalized = task.setdefault("cover_finalization", [])
        if not any(item["file"] == checkpoint["file"] for item in finalized):
            finalized.append(checkpoint)
        task_store.save_task_record(self.root, task)

    def _empty_staging_directories(self, staging):
        directories = [staging]
        try:
            for folder in directories:
                info = folder.lstat()
                if (not stat.S_ISDIR(info.st_mode)
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or scoped(folder, staging, root=self.root) != folder):
                    return None
                directories.extend(folder.iterdir())
        except (OSError, ValueError, RuntimeError):
            return None
        return directories

    def _can_prune_task_staging(self, task, staging, pending) -> bool:
        if (task.get("stage") != "complete" or task.get("cover_finalization_error")
                or (task.get("task_error") or {}).get("retryable") or "_pending_cover_finalization" in task):
            return False
        if staging != task_store.task_staging_dir(self.root, task["task_id"]):
            return False
        for track in task["tracks"]:
            if (track["status"] in {"retryable", "needs_review"} or track.get("stage") != "complete"
                    or track.get("retained_in_staging") or track.get("pending_sidecars") or track.get("_pending_cover_copy")):
                return False
            if track.get("staged_path"):
                path = self._staged_path(task, Path(track["staged_path"]))
                try:
                    path.lstat()
                except FileNotFoundError:
                    pass
                else:
                    return False
        for entry in pending.values():
            paths = [entry["staged_path"], *(item["source"] for item in entry.get("pending_sidecars") or [])]
            if entry.get("task_id") == task["task_id"] or any(
                    scoped(Path(path), self.root / "staging", root=self.root).is_relative_to(staging) for path in paths):
                return False
        return self._empty_staging_directories(staging) is not None

    def _prune_task_staging(self, staging):
        if staging.parent != self.root / "staging" / ".tasks":
            raise ValueError("Expected a per-task staging directory")
        for folder in reversed(self._empty_staging_directories(staging) or ()):
            folder = scoped(folder, staging, root=self.root)
            info = folder.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return
            folder.rmdir()

    def _finish_attempt(self, task, *, open_folder, previously_available=()):
        self._notify(task, "Saving artwork")
        if task["stage"] == "tracks_pending" and not any(t["status"] == "retryable" for t in task["tracks"]):
            task["stage"] = "complete"
        self._finalize_task_covers(task)
        # Release the empty per-task workspace on completion. Folder pruning
        # never ascends to the workspace itself or the shared .tasks parent.
        if task.get("stage") == "complete":
            try:
                staging = task_store.task_staging_dir(self.root, task["task_id"])
                if staging.is_dir() and self._can_prune_task_staging(task, staging, library_index.load_pending_index(self.root)):
                    self._prune_task_staging(staging)
            except (KeyError, OSError, TypeError, ValueError, RuntimeError) as error:
                task["cover_finalization_error"] = type(error).__name__
        task_store.save_task_record(self.root, task)
        self._notify(task, "Saving results")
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
        missing = task.get("missing_tracks")
        if missing is None:
            missing = task_store.missing_tracks(task["tracks"])
        retryable = [track for track in missing if track["retryable"]]
        other_missing = [track for track in missing if not track["retryable"]]
        lines.append(f"Completed {completed}/{total} audio tracks "
                     f"({len(other_missing)} non-retryable missing, {len(retryable)} retryable)")
        for heading, tracks in (("Missing tracks (not retryable):", other_missing), ("Retryable tracks:", retryable)):
            if not tracks:
                continue
            lines.append(heading)
            for track in tracks:
                order = [f"{label} {track[key]}" for key, label in (("disc_number", "Disc"), ("track_number", "Track"))
                         if track.get(key)]
                name = _display_name(track)
                name = f"{name} ({track['song_id']})" if name else track["song_id"]
                details = [f"[{track['status']}]", *order, name, track.get("reason")]
                if track["retryable"] and track.get("lookup_stage"):
                    details.append(f"Lookup stage {track['lookup_stage']}")
                lines.append("  " + " · ".join(filter(None, details)))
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
        if track.get("duplicate_cleaned"):
            lines.append("    Staged duplicate verified (PCM match) and cleaned")
        if track.get("pcm_match") is False:
            lines.append("    PCM mismatch")
        elif detail := track.get("conflict_detail"):
            lines.append(f"    Conflict detail {detail}")
        if missing_path := track.get("replaced_missing_library_path"):
            lines.append(f"    Replaced missing library file {missing_path}")
        if tiers := track.get("coexisting_library_tiers"):
            lines.append("    Coexisting library tiers " + " · ".join(f"{tier['codec_id']} {tier['file']}" for tier in tiers))
        if track.get("failed_checks"):
            lines.append(f"    Failed checks {', '.join(track['failed_checks'])}")
        for sidecar in track.get("sidecar_errors", []):
            lines.append(f"    Sidecar {sidecar['source']} → {sidecar['target']} ({sidecar['error_type']})")
        if track.get("retry_hint"):
            lines.append(f"    {track['retry_hint']}")
    if task.get("cover_finalization_error"):
        lines.append(f"Cover finalization incomplete ({task['cover_finalization_error']}). "
                     f"Check file access and retry {task['task_id']}.")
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
            command, argument = parse_command(line)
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
            if (os.getenv("AMDOWNLOAD_UI", "1") == "1" and sys.stdin.isatty() and sys.stdout.isatty()
                    and os.getenv("TERM") != "dumb"):
                try:
                    import cli_ui
                    cli_ui.activate(ROOT)
                    from cli_ui.app import Terminal, interact
                    terminal = Terminal(runner.root)
                except Exception:
                    pass  # Optional dependencies or console support unavailable.
                else:
                    try:
                        if interact(runner, args.language, _display_summary, terminal):
                            return 0
                    except KeyboardInterrupt:
                        return 0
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
