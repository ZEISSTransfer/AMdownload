"""Run the Stage 1 pipeline offline in an isolated D-drive directory."""

import argparse
import asyncio
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True

import backend
import library_index
import pipeline as cli
from pipeline import DownloadOutcome, PipelineRunner, ResolvedTarget, TrackNotFoundError, TrackSpec, UpstreamSession
from pipeline import format_task_summary, open_destination_folders, parse_apple_music_url
from pipeline_source import UnsupportedLinkError, _redirect_response
from project_paths import FFMPEG_BIN, require_tools, scoped
from workspace_lock import LockBusyError, workspace_lock
from task_store import ActiveInstanceError, RunLock, load_task_record, task_record_path
import validate_audio as validation
from verify_synthetic_library import (STANDARD, STANDARD_ID, cleanup_work_dir, copy_scripts, create_work_dir,
                                     make_audio, read_json, require, require_backend_stopped, run, run_script,
                                     seed_legacy_index, sha256, write_quality)

SONG = "910000001"
ALBUM = "910000100"


def url(song_id=SONG):
    return f"https://music.apple.com/cn/song/{song_id}"


class FakeBackend:
    def __init__(self, *, running=True, regions=None, offline=False):
        self.running = running
        self.regions = ["cn"] if regions is None else regions
        self.offline = offline
        self.calls = []
        self.owner = {"created": 1}

    def _record(self, operation):
        self.calls.append(operation)
        require(not self.offline, f"Unexpected offline backend operation {operation}")

    def start(self):
        self._record("start")
        self.running = True

    def stop(self):
        self._record("stop")
        self.running = False

    def status(self):
        self._record("status")
        return {"running": self.running, "ready": self.running, "regions": self.regions if self.running else []}

    def acquire_backend(self):
        if self.running:
            return False, None, self.status()
        self.start()
        return True, self.owner, self.status()

    def stop_if_owner(self, expected):
        if self.owner == expected:
            self.stop()
            return True
        return False


class FakeSession:
    language = "zh-Hans-CN"

    def __init__(self, root):
        self.root = root
        self.fixtures = {}
        self.qualities = {}
        self.staged = {}
        self.quality_calls = []
        self.download_calls = []
        self.resolve_calls = []
        self.closed = False
        self.target_tracks = None
        self.download_status = "done"
        self.extras = None

    def fixture(self, song_id=SONG, *, seconds=2, codec="alac", truncated=False):
        media = self.root / "fixtures"
        media.mkdir(exist_ok=True)
        path = make_audio(media, song_id, seconds=seconds, codec=codec)
        self.qualities[song_id] = write_quality(media, path, song_id, STANDARD)
        self.fixtures[song_id] = path
        if truncated:
            with path.open("r+b") as stream:
                stream.truncate(path.stat().st_size * 3 // 4)
        return path

    def get_account_regions(self):
        return ["cn"]

    def resolve_url(self, raw_url):
        self.resolve_calls.append(raw_url)
        parsed = parse_apple_music_url(raw_url)
        tracks = self.target_tracks or [TrackSpec(parsed.target_id, parsed.storefront)]
        return ResolvedTarget(parsed.url, parsed.url_type, parsed.target_id, parsed.storefront, tracks)

    def inspect_track_quality(self, song_id, storefront, language, account_regions):
        self.quality_calls.append(song_id)
        quality = self.qualities[song_id]
        if isinstance(quality, Exception):
            raise quality
        return {**deepcopy(quality), "link_region": storefront, "catalog_region": storefront,
                "account_regions": account_regions, "account_region": account_regions[0], "requested_language": language}

    def download_track(self, track, *, language, quality):
        song_id = track.song_id
        self.download_calls.append(song_id)
        source = self.fixtures[song_id]
        base = self.root / "staging" / ".tasks" / track.task_id
        path = scoped(base / source.relative_to(self.root / "fixtures" / "staging"), base, root=self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, path)
        self.staged[song_id] = path
        if self.extras:
            self.extras(path)
        if self.download_status == "retryable":
            return DownloadOutcome(False, path, "retryable", "download_transient_failed")
        return DownloadOutcome(True, path)

    def close(self):
        self.closed = True


def runner(root, session=None, *, controller=None, **options):
    def session_factory():
        require(session is not None, "An offline retry tried to construct the upstream session")
        return session

    return PipelineRunner(root=root, backend_controller=controller or FakeBackend(offline=session is None),
                          session_factory=session_factory, **options)


def single_track_full_flow_and_open_folder(root):
    session = FakeSession(root)
    fixture = session.fixture()
    session.qualities[SONG]["manifest_url"] = "https://cdn.invalid/master.m3u8?signature=secret"
    session.qualities[SONG]["selected_alac"]["media_url"] = "https://cdn.invalid/movie.m3u8?signature=secret"
    opened = []

    def opener(files, *, root):
        opened.extend(scoped(path, root / "library", root=root) for path in files)

    with runner(root, session, folder_opener=opener) as pipeline:
        task = pipeline.submit_url(f' "https://beta.music.apple.com/cn/album/n/{ALBUM}?i={SONG}&token=prevent-persist" ',
                                   open_folder=True, language="zh-Hans-CN")
    track, = task["tracks"]
    destination, = opened
    report = read_json(Path(track["validation_report_path"]))
    quality = read_json(Path(track["quality_report_path"]))
    require(task["status"] == track["status"] == "imported" and track["library_path"] == str(destination)
            and sha256(destination) == sha256(fixture), "The exact staged file was not imported and opened.")
    require(destination.relative_to(root / "library") == fixture.relative_to(root / "fixtures" / "staging"),
            "The task staging prefix changed the library layout.")
    require(load_task_record(root, task["task_id"]) == task and session.closed, "The task or session did not close cleanly.")
    for name, path in (("quality", track["quality_report_path"]), ("validation", track["validation_report_path"])):
        require(Path(path).parent == Path(task["artifacts_dir"]) / name, "The report is outside the task's artifacts.")
    require(len(report["checks"]) == 14 and all(report["checks"].values()) and report["network_protocols_allowed"] == ["file", "pipe"]
            and quality["signed_urls_saved"] is False and "signature=secret" not in json.dumps(quality)
            and "prevent-persist" not in json.dumps(task),
            "Full decode evidence or URL privacy is missing.")
    return {"validation_checks": 14, "exact_folder_target": True}


def task_b_does_not_scan_leftover_task_a(root):
    session = FakeSession(root)
    session.fixture()
    other_id = "910000002"
    session.fixture(other_id)
    session.download_status = "retryable"
    with runner(root, session) as pipeline:
        first = pipeline.submit_url(url())
        staged = Path(first["tracks"][0]["staged_path"])
        first_bytes = Path(first["task_record_path"]).read_bytes()
        original = sha256(staged)
        session.download_status = "done"
        open_file = Path.open

        def checked_open(path, *args, **kwargs):
            require(path != staged, "Task B opened Task A's staged audio")
            return open_file(path, *args, **kwargs)

        with (patch.object(Path, "rglob", side_effect=AssertionError("Task B scanned staging")),
              patch.object(Path, "open", checked_open)):
            second = pipeline.submit_url(url(other_id))
        output = io.StringIO()
        with redirect_stdout(output), patch("builtins.input", side_effect=[url(other_id), "exit"]):
            cli.run_interactive(pipeline)
        require("Other tasks have 1 staged audio" in output.getvalue()
                and "Other tasks" not in cli._display_summary(root, first), "The post-run count included this task.")
    require(second["status"] == "imported" and [t["song_id"] for t in second["tracks"]] == [other_id]
            and sha256(staged) == original and Path(first["task_record_path"]).read_bytes() == first_bytes
            and first["task_record_path"] != second["task_record_path"], "Task B changed Task A or its file.")
    return {"task_a_unchanged": True, "task_b_tracks": 1}


def repeated_submission_independent_records(root):
    session = FakeSession(root)
    session.fixture()
    with runner(root, session) as pipeline:
        first = pipeline.submit_url(url())
        before = Path(first["task_record_path"]).read_bytes()
        original_quality = Path(first["tracks"][0]["quality_report_path"]).read_bytes()
        second = pipeline.submit_url(url())
    require(second["status"] == "already_in_library" and session.download_calls == [SONG]
            and second["tracks"][0]["library_path"] == first["tracks"][0]["library_path"]
            and first["task_id"] != second["task_id"] and Path(first["task_record_path"]).read_bytes() == before
            and second["tracks"][0]["quality_report_path"] != first["tracks"][0]["quality_report_path"]
            and Path(first["tracks"][0]["quality_report_path"]).read_bytes() == original_quality,
            "Repeated submission did not preserve independent records or skipped the wrong work.")
    return {"records": 2, "downloads": 1}


def quality_lookup_failure_retains_and_retries(root):
    session = FakeSession(root)
    session.fixture()
    reference = session.qualities[SONG]
    session.download_status = "retryable"
    with runner(root, session) as pipeline:
        first = pipeline.submit_url(url())
        track, = first["tracks"]
        path = Path(track["staged_path"])
        original = sha256(path)
        Path(track["quality_report_path"]).write_text("invalid JSON", encoding="utf-8")
        session.qualities[SONG] = RuntimeError("429 https://cdn.example/private?signature=secret")
        failed = pipeline.retry_task(first["task_id"])
        track, = failed["tracks"]
        require(track["reason"] == "quality_lookup_failed" and track["status"] == "retryable"
                and track["retained_in_staging"] and sha256(path) == original
                and failed["task_id"] in failed["retry_hint"] and "signature=secret" not in json.dumps(failed),
                "The transient lookup lost the staged file, retry command or privacy.")
        session.qualities[SONG] = reference
        recovered = pipeline.retry_task(first["task_id"])
    require(recovered["status"] == "imported" and recovered["attempt_count"] == 3
            and session.download_calls == [SONG] and not path.exists(), "Retry downloaded an already-staged file.")
    return {"attempts": 3, "downloads": 1, "imported_after_retry": True}


def missing_tool_retains_and_retries(root):
    session = FakeSession(root)
    session.fixture()
    tools = root / "broken-tools"
    tools.mkdir()
    for name in ("ffmpeg.exe", "ffprobe.exe"):
        (tools / name).write_text("This fixture cannot execute", encoding="utf-8")
    with runner(root, session, ffmpeg_bin=tools) as pipeline:
        task = pipeline.submit_url(url())
    track, = task["tracks"]
    path = Path(track["staged_path"])
    require(task["status"] == "retryable" and track["reason"] == "tool_unavailable"
            and path.is_file() and not (root / "quarantine").exists(), "Tool failure falsely quarantined audio.")
    offline = FakeBackend(offline=True)
    with runner(root, controller=offline) as pipeline:
        restored = pipeline.retry_task(task["task_id"])
    require(restored["status"] == "imported" and not offline.calls and session.download_calls == [SONG],
            "Retry used the network or downloaded again with a valid saved quality report.")
    return {"reason": track["reason"], "offline_retry": True}


def corrupt_and_aac_files_quarantined(root):
    session = FakeSession(root)
    aac, truncated = SONG, "910000002"
    before = {aac: sha256(session.fixture(aac, codec="aac")), truncated: sha256(session.fixture(truncated, truncated=True))}
    session.target_tracks = [TrackSpec(song_id, "cn") for song_id in before]

    def cover(path):
        path.with_name("cover.jpg").write_bytes(b"synthetic shared cover")

    session.extras = cover
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(f"https://music.apple.com/cn/album/{ALBUM}")
    for track in task["tracks"]:
        path = Path(track["staged_path"])
        report = read_json(Path(track["validation_report_path"]))
        require(track["status"] == "quarantined" and not path.exists() and path.with_name("cover.jpg").is_file()
                and sha256(Path(track["quarantine_path"])) == before[track["song_id"]], "A defective file was not safely isolated.")
        if track["song_id"] == aac:
            require(report["checks"]["codec_is_alac"] is False and len(report["checks"]) == 14,
                    "AAC was not rejected by the real FFmpeg checks.")
        else:
            require(report["decoder_error_output_present"] or report["decoder_exit_code"] != 0,
                    "FFmpeg did not catch the truncated ALAC.")
    require(not (root / "library").exists() and not (root / "reports" / "library-index.json").exists(),
            "Quarantine changed the library or index.")
    return {"quarantined": 2, "shared_covers_retained": True}


def fail_index(*_):
    raise PermissionError("Synthetic index writer failure")


def half_import_index_failure_and_offline_retry(root):
    legacy = seed_legacy_index(root)
    index_path = root / "reports" / "library-index.json"
    before = index_path.read_bytes()
    session = FakeSession(root)
    original = sha256(session.fixture())

    def fail_after_checkpoint(path, index):
        entry = index[SONG]
        record = load_task_record(root, entry["task_id"])
        track, = record["tracks"]
        pending = library_index.find_pending_index(root, destination=Path(entry["file"]))
        require(path == index_path and track["stage"] == "index_pending" and track["status"] == "retryable"
                and track["library_path"] == entry["file"] and sha256(Path(entry["file"])) == original,
                "The durable task checkpoint did not precede the index write.")
        for key in ("sha256", "metadata", "audio", "validated_at_utc"):
            require(track[key] == pending[key] == entry[key], f"The recovery checkpoint omitted {key}.")
        fail_index()

    with runner(root, session, index_writer=fail_after_checkpoint) as pipeline:
        task = pipeline.submit_url(url())
    track, = task["tracks"]
    report = read_json(Path(track["validation_report_path"]))
    require(task["status"] == "retryable" and track["stage"] == "index_pending"
            and report["error_type"] == "PermissionError" and index_path.read_bytes() == before,
            "The index write failure changed the old index or missed the checkpoint.")
    offline = FakeBackend(offline=True)
    with runner(root, controller=offline) as pipeline:
        recovered = pipeline.retry_task(task["task_id"])
    index = read_json(index_path)
    require(recovered["status"] == "imported" and recovered["tracks"][0]["recovered_index"]
            and not offline.calls and len(index) == 2 and index[STANDARD_ID] == legacy
            and sha256(Path(index[SONG]["file"])) == index[SONG]["sha256"] == original
            and not library_index.load_pending_index(root), "Offline retry did not recover an intact index.")
    return {"checkpoint_before_write": True, "legacy_entry_preserved": True, "offline_retry": True}


def sidecar_failure_reports_location_and_retries(root):
    session = FakeSession(root)
    session.fixture()

    def extras(path):
        path.with_suffix(".lrc").write_bytes(b"synthetic lyrics")
        path.with_suffix(".ttml").write_bytes(b"synthetic timed lyrics")
        path.with_name("cover.png").write_bytes(b"synthetic cover")

    session.extras = extras
    move = validation._move_no_replace

    def fail_lyrics(source, destination):
        if source.suffix == ".lrc":
            raise PermissionError("Synthetic lyrics transfer failure")
        return move(source, destination)

    def transfer(staged, destination, base, *, root):
        with patch.object(validation, "_move_no_replace", side_effect=fail_lyrics):
            return validation.transfer_sidecars(staged, destination, base, root=root)

    with runner(root, session, sidecar_transfer=transfer) as pipeline:
        task = pipeline.submit_url(url())
    track, = task["tracks"]
    source, destination = Path(track["staged_path"]), Path(track["library_path"])
    error, = track["sidecar_errors"]
    require(track["stage"] == "sidecar_pending" and track["indexed"] and destination.is_file()
            and error["source"] == str(source.with_suffix(".lrc")) and error["target"] == str(destination.with_suffix(".lrc"))
            and destination.with_suffix(".ttml").is_file() and source.with_name("cover.png").is_file()
            and error["target"] in format_task_summary(task), "Sidecar failure hid audio or lost a shared cover.")
    source.with_suffix(".lrc").unlink()
    opened = []
    with runner(root, folder_opener=lambda paths, **kwargs: opened.extend(paths)) as pipeline:
        failed = pipeline.retry_task(task["task_id"], open_folder=True)["tracks"][0]
        require(failed["reason"] == "sidecar_missing" and failed["sidecar_errors"]
                and library_index.load_pending_index(root) and not opened, "A missing obligation was discarded.")
        source.with_suffix(".lrc").write_text("restored", encoding="utf-8")
        restored = pipeline.retry_task(task["task_id"], open_folder=True)
        pipeline.retry_task(task["task_id"], open_folder=True)
        require(opened == [destination], "A completed sidecar retry should open the audio exactly once.")
    require(restored["status"] == "imported" and not restored["tracks"][0]["sidecar_errors"]
            and not source.with_suffix(".lrc").exists() and destination.with_suffix(".lrc").is_file()
            and not library_index.load_pending_index(root), "Retry did not move the remaining lyrics.")
    return {"reported_library_path": True, "reported_sidecar_paths": True, "lyrics_recovered": True}


def album_mixed_outcomes_and_selective_retry(root):
    session = FakeSession(root)
    retry_id, no_alac_id, video_id = "910000002", "910000003", "910000004"
    session.fixture()
    session.fixture(retry_id)
    reference = session.qualities[retry_id]
    session.qualities[retry_id] = validation.QualityReferenceError("Synthetic 503", reason="quality_lookup_failed")
    session.qualities[no_alac_id] = {**reference, "song_id": no_alac_id,
                                     "qualities": [{"codec": "aac", "codec_id": "audio-stereo-256", "channels": "2"}],
                                     "selected_alac": None, "selected_not_dominated_by_another_alac": False,
                                     "selected_media_duration_seconds": None}
    session.target_tracks = [TrackSpec(value, "cn") for value in (SONG, retry_id, no_alac_id)]
    session.target_tracks.append(TrackSpec(video_id, "cn", "music-video"))
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(f"https://music.apple.com/cn/album/{ALBUM}")
        statuses = [track["status"] for track in task["tracks"]]
        require(task["status"] == "partial" and statuses == ["imported", "retryable", "no_alac", "skipped"],
                "The album did not preserve track order and distinct outcomes.")
        session.qualities[retry_id] = reference
        retried = pipeline.retry_task(task["task_id"])
    require([track["status"] for track in retried["tracks"]] == ["imported", "imported", "no_alac", "skipped"]
            and retried["status"] == "partial" and session.quality_calls == [SONG, retry_id, no_alac_id, retry_id]
            and session.download_calls == [SONG, retry_id] and len(session.resolve_calls) == 1,
            "The album retry reprocessed terminal tracks or resolved the album again.")
    return {"first_attempt": statuses, "retried_tracks": 1}


def backend_ownership_and_run_lock(root):
    import launch

    session = FakeSession(root)
    session.fixture()
    reused = FakeBackend()
    with runner(root, session, controller=reused) as pipeline:
        pipeline.submit_url(url())
        contender = FakeBackend()
        try:
            runner(root, session, controller=contender).submit_url(url())
        except ActiveInstanceError:
            pass
        else:
            raise AssertionError("A second runner acquired the live lock")
        output = run_script(root, "launch.py", "client", url(), expected_code=2)
        require(not output and not contender.calls, "The second window touched the active backend.")
    require("start" not in reused.calls and "stop" not in reused.calls and reused.running,
            "The runner stopped a backend it reused.")
    owned = FakeBackend(running=False)
    with runner(root, session, controller=owned) as pipeline:
        pipeline.submit_url(url())
    require(owned.calls.count("start") == owned.calls.count("stop") == 1 and not owned.running,
            "The runner did not stop its own backend.")
    lockfile = root / "state" / "pipeline-run.lock"
    stale = backend.identity(os.getpid())
    stale["created"] -= 1
    library_index.atomic_write_json(lockfile, {"pid": os.getpid(), "identity": stale})
    with RunLock(root):
        require(read_json(lockfile)["identity"] != stale, "The lock did not recognize PID reuse.")
    require(not lockfile.exists(), "An active-instance lock leaked.")
    for was_running in (True, False):
        controller = FakeBackend(running=was_running)
        with (patch.object(launch, "ROOT", root), patch.object(launch, "backend", controller),
              patch.object(launch.subprocess, "call", return_value=0) as start_ui):
            require(launch.main(["tui", "--legacy-ui"]) == 0, "The diagnostic UI launcher failed.")
            command = start_ui.call_args.args[0]
            require(command[-1] == "--legacy-ui" and start_ui.call_args.kwargs["cwd"] == launch.APP,
                    "The diagnostic UI did not receive its flag or working directory.")
        require(controller.calls.count("stop") == int(not was_running), "The UI violated backend ownership.")
    return {"existing_backend_preserved": True, "owned_backend_stopped": True, "second_window_exit": 2,
            "stale_lock_replaced": True, "diagnostic_ui_ownership": True}


def legacy_playback_still_works(root):
    session = FakeSession(root)
    session.fixture(seconds=35)
    with runner(root, session, controller=FakeBackend(running=False)) as pipeline:
        require(pipeline.submit_url(url())["status"] == "imported", "Playback fixture import failed.")
    run_script(root, "playback_check.py")
    report = read_json(root / "reports" / "independent-playback.json")
    require(report["all_passed"] and report["checks"][0]["song_id"] == SONG
            and report["checks"][0]["wrapper_running"] is False, "Legacy playback failed with the pipeline index.")
    return {"ffplay_checks": len(report["checks"]), "offline": True}


def launch_cli_smoke(root):
    session = FakeSession(root)
    session.fixture()
    with runner(root, session, index_writer=fail_index) as pipeline:
        task = pipeline.submit_url(url())
    listed, = json.loads(run_script(root, "launch.py", "tasks", "--json"))
    require(listed["task_id"] == task["task_id"] and listed["tracks"][0]["stage"] == "index_pending",
            "The launcher did not route tasks --json.")
    retried = json.loads(run_script(root, "launch.py", "retry", "--json"))
    require(retried["task_id"] == task["task_id"] and retried["status"] == "imported"
            and retried["tracks"][0]["recovered_index"], "The launcher did not route an offline retry --json.")
    return {"tasks_exit": 0, "retry_exit": 0}


def resolve_and_not_found_outcomes(root):
    controller = FakeBackend(running=True, regions=[])
    session = FakeSession(root)
    session.qualities[SONG] = TrackNotFoundError("The catalog confirmed an absent song")
    with runner(root, session, controller=controller) as pipeline:
        bad = pipeline.submit_url("https://user:password@music.apple.com/cn/song/123")
        require(bad["status"] == "failed" and bad["input_url"] is None and not controller.calls,
                "Preflight persisted credentials or queried the backend for an invalid URL.")
        task = pipeline.submit_url(url())
        require(task["status"] == "retryable" and task["stage"] == "resolve_pending"
                and task["task_error"]["reason"] == "session_unavailable", "The missing session was not retryable.")
        controller.regions = ["cn"]
        confirmed = pipeline.retry_task(task["task_id"])
    require(confirmed["task_id"] == task["task_id"] and confirmed["tracks"][0]["status"] == "not_found"
            and not session.download_calls, "Confirmed not-found was treated as a transient failure or downloaded.")
    return {"invalid_link_rejected_offline": True, "same_task_resolved_on_retry": True, "track_not_found": True}


def pending_recovery_rejects_changed_audio(root):
    session = FakeSession(root)
    session.fixture()
    with runner(root, session, index_writer=fail_index) as pipeline:
        task = pipeline.submit_url(url())
    path = Path(task["tracks"][0]["library_path"])
    with path.open("ab") as stream:
        stream.write(b"synthetic change")
    with runner(root) as pipeline:
        recovered = pipeline.retry_task(task["task_id"])
    track, = recovered["tracks"]
    require(track["status"] == "needs_review" and track["reason"] == "post_move_hash_mismatch" and path.is_file()
            and not (root / "reports" / "library-index.json").exists(), "Recovery indexed a file with the wrong digest.")
    return {"hash_mismatch_protected": True}


def interrupted_rename_recovers_offline(root):
    session = FakeSession(root)
    session.fixture()
    with runner(root, session) as pipeline:
        try:
            with patch.object(validation, "_finish_import", side_effect=KeyboardInterrupt):
                pipeline.submit_url(url())
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("The test did not interrupt the import")
    staged = session.staged[SONG]
    pending = library_index.find_pending_index(root, staged_path=staged)
    require(not staged.exists() and sha256(Path(pending["destination"])) == pending["sha256"],
            "A crash before the task checkpoint lost the moved file's location.")
    with runner(root) as pipeline:
        recovered = pipeline.retry_task(pending["task_id"])
    require(recovered["status"] == "imported" and recovered["tracks"][0]["recovered_index"],
            "The exact import intent was not recovered after interruption.")
    return {"recovered_from_write_ahead_record": True}


def atomic_index_write_keeps_old_bytes(root):
    path = root / "reports" / "library-index.json"
    library_index.save_index(path, {"legacy": {"original": True}})
    before = path.read_bytes()
    with patch.object(library_index.os, "replace", side_effect=PermissionError("Synthetic replacement error")):
        try:
            library_index.save_index(path, {"new": {"original": False}})
        except PermissionError:
            pass
        else:
            raise AssertionError("The replacement failure was swallowed")
    require(path.read_bytes() == before and list(path.parent.iterdir()) == [path],
            "The failed atomic write changed the old index or left a temporary file.")
    return {"original_bytes_preserved": True, "temp_removed": True}


def upstream_catalog_errors_are_classified(root):
    import httpx

    class Catalog:
        reply = 200
        empty = False
        unavailable = {}

        @staticmethod
        def error(status):
            request = httpx.Request("GET", "https://amp-api.music.apple.com/v1/catalog/xx/songs/123")
            return httpx.HTTPStatusError("Synthetic response", request=request, response=httpx.Response(status))

        async def get_song_info(self, *_):
            if self.reply != 200:
                raise self.error(self.reply)
            return None if self.empty else {}

        async def _request(self, method, endpoint):
            require(method == "HEAD", "Playable-region check did not inspect catalog availability")
            region = endpoint.split("/")[-3]
            raise self.error(self.unavailable[region])

    session = UpstreamSession.__new__(UpstreamSession)
    session.api = Catalog()
    session.manifests = {}
    session._run = lambda coro, timeout: asyncio.run(coro)

    def expect(error_type, storefront, regions):
        try:
            session.inspect_track_quality(SONG, storefront, "zh-Hans-CN", regions)
        except error_type:
            return
        raise AssertionError(f"Expected {error_type.__name__}")

    session.api.reply = 404
    expect(TrackNotFoundError, "cn", ["cn"])
    for code in (429, 503):
        session.api.reply = code
        expect(validation.QualityReferenceError, "cn", ["cn"])
    session.api.reply = 200
    session.api.empty = True
    expect(TrackNotFoundError, "cn", ["cn"])
    session.api.empty = False
    session.api.unavailable = {"cn": 404, "jp": 503}
    expect(validation.QualityReferenceError, "us", ["cn", "jp"])
    session.api.unavailable["jp"] = 404
    expect(TrackNotFoundError, "us", ["cn", "jp"])

    attributes = SimpleNamespace(name="Playlist", curatorName="Curator")
    values = [SimpleNamespace(id=identifier, type=kind, attributes=SimpleNamespace(name=identifier))
              for identifier, kind in ((SONG, "songs"), ("910000002", "music-videos"), ("910000003", "songs"))]
    info = SimpleNamespace(data=[SimpleNamespace(attributes=attributes,
                           relationships=SimpleNamespace(tracks=SimpleNamespace(data=values)))])
    parsed = parse_apple_music_url("https://music.apple.com/cn/playlist/collection/pl.fixture")
    tracks = session._target_tracks(info, parsed)
    require([track.track_type for track in tracks] == ["song", "music-video", "song"]
            and [track.playlist_info["index"] for track in tracks] == [1, 2, 3], "Playlist order or track kinds changed.")
    return {"catalog_404_confirmed": True, "http_429_and_503_retryable": True, "playlist_order_preserved": True}


def media_timeout_retains_staged_file(root):
    path = make_audio(root, SONG)
    quality = write_quality(root, path, SONG, STANDARD)

    def timed_out(command, **kwargs):
        require(command[1:3] == ["-protocol_whitelist", "file,pipe"], "A tool invocation lacked its protocol whitelist.")
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    with patch.object(validation.subprocess, "run", side_effect=timed_out):
        record = validation.validate_staged_file(path, root=root, quality_data=quality)
    require(record["reason"] == "tool_unavailable" and path.is_file() and not (root / "quarantine").exists(),
            "A subprocess timeout quarantined valid audio.")
    return {"subprocess_timeout_retryable": True, "protocol_whitelist": True}


def replay_requires_unchanged_index(root):
    session = FakeSession(root)
    session.fixture()
    index = root / "reports" / "library-index.json"
    prior = {"file": str(root / "library" / "obsolete.m4a"), "sha256": "old"}
    library_index.save_index(index, {SONG: prior})
    with runner(root, session, index_writer=fail_index) as pipeline:
        first = pipeline.submit_url(url())
    pending = library_index.find_pending_index(root, song_id=SONG)
    require(pending["prior_index_entry"] == prior and first["tracks"][0]["prior_index_entry"] == prior,
            "The journal and task did not snapshot the previous entry")
    source = session.fixtures[SONG]
    session.fixtures[SONG] = source.rename(source.with_name("new.m4a"))
    with runner(root, session) as pipeline:
        newer = pipeline.submit_url(url())["tracks"][0]
    before = index.read_bytes()
    with runner(root) as pipeline:
        conflict = pipeline.retry_task(first["task_id"])["tracks"][0]
    require(conflict["status"] == "needs_review" and conflict["reason"] == "index_conflict"
            and conflict["existing_library_path"] == newer["library_path"]
            and conflict["library_path"] == pending["destination"] and Path(conflict["library_path"]).is_file()
            and index.read_bytes() == before, "An old replay replaced the newer library entry")
    legacy = dict(pending)
    legacy.pop("prior_index_entry")
    require(validation.recover_pending_import(legacy, root=root)["reason"] == "index_conflict"
            and index.read_bytes() == before, "A legacy journal overwrote another file")
    library_index.save_index(index, {SONG: prior})
    require(validation.recover_pending_import(pending, root=root)["imported"], "An unchanged prior entry blocked recovery")
    require(validation.recover_pending_import(legacy, root=root, index_writer=fail_index)["imported"],
            "Identical entry replay attempted a rewrite")
    return {"stale_replay_refused": True, "legacy_protected": True, "idempotent": True}


def standalone_task_ownership(root):
    session = FakeSession(root)
    session.fixture()
    session.download_status = "retryable"
    session.target_tracks = [TrackSpec(SONG, "jp"), TrackSpec("910000002", "jp")]
    session.qualities["910000002"] = RuntimeError("Retry another time")
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(f"https://music.apple.com/jp/album/{ALBUM}", language="ja-JP")
    staged = session.staged[SONG]
    global_reference = root / "reports" / "quality" / f"{SONG}.json"
    library_index.atomic_write_json(global_reference, {**session.qualities[SONG], "title": "Wrong CN title"})
    read_only = json.loads(run_script(root, "validate_audio.py", str(staged)))
    require(read_only["passed"] and staged.is_file() and load_task_record(root, task["task_id"]) == task,
            "A dry run used global QA or changed the checkpoint")
    result = json.loads(run_script(root, "validate_audio.py", "--import", "--fetch-quality", str(staged)))
    imported, unrelated = load_task_record(root, task["task_id"])["tracks"]
    require(imported["status"] == result["status"] == "imported" and imported["source"]["catalog_region"] == "jp"
            and imported["source"]["requested_language"] == "ja-JP" and unrelated == task["tracks"][1]
            and not (root / "quarantine").exists(), "Standalone import lost task ownership or retried another track")
    # A completed download can precede its path checkpoint by one filesystem write.
    orphan_id = "910000004"
    session.fixture(orphan_id)
    session.target_tracks = None
    with runner(root, session) as pipeline:
        orphan = pipeline.submit_url(f"https://music.apple.com/jp/song/{orphan_id}", language="ja-JP")
    orphan["tracks"][0].pop("staged_path")
    library_index.atomic_write_json(Path(orphan["task_record_path"]), orphan)
    summary = json.loads(run_script(root, "validate_audio.py", "--import", "--fetch-quality"))
    require(summary["status"] == "imported" and summary["task_id"] == orphan["task_id"],
            "No-argument discovery lost a download before its checkpoint")
    other = "910000003"
    session.fixture(other)
    session.target_tracks = None
    session.download_status = "done"
    with runner(root, session, index_writer=fail_index) as pipeline:
        pending_task = pipeline.submit_url(url(other))
    result = json.loads(run_script(root, "validate_audio.py", "--import", "--fetch-quality"))
    restored = load_task_record(root, pending_task["task_id"])
    require(result["recovered_index"] and restored["status"] == "imported" and restored["attempt_count"] == 2
            and not library_index.load_pending_index(root), "The no-argument importer ignored a task journal")
    return {"task_qa_used": True, "unrelated_track_unchanged": True, "journal_recovered": True}


def abnormal_media_exits(root):
    path = make_audio(root, SONG)
    original = sha256(path)
    quality = write_quality(root, path, SONG, STANDARD)
    tools = root / "tools"
    tools.mkdir()
    # A real Windows child confirms the whitelist and file argument, then
    # returns a loader code or exits silently. No actual crash or WER prompt.
    source = tools / "fixture.cs"
    source.write_text("""
using System;
using System.IO;
class Fixture {
    static int Main(string[] args) {
        if (args[0] != "-protocol_whitelist" || args[1] != "file,pipe" ||
            Array.IndexOf(args, Environment.GetEnvironmentVariable("TEST_AUDIO")) < 0) return 13;
        File.WriteAllText(Environment.GetEnvironmentVariable("TEST_MARKER"), "started");
        Console.Error.Write(Environment.GetEnvironmentVariable("TEST_DIAGNOSTIC"));
        return unchecked((int)UInt32.Parse(Environment.GetEnvironmentVariable("TEST_EXIT")));
    }
}
""", encoding="utf-8")
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    run(root, [str(compiler), "/nologo", "/out:" + str(tools / "fixture.exe"), str(source)])
    for name in ("ffprobe.exe", "ffmpeg.exe"):
        shutil.copy2(tools / "fixture.exe", tools / name)
    cases = [(0xC0000135, "Invalid data found"), (0xC0000005, ""), (0xC0000142, "loader"),
             (1, ""), (1, "Permission denied"), (1, "No such file or directory"), (1, "Sharing violation")]
    for tool in ("ffprobe.exe", "ffmpeg.exe"):
        for code, diagnostic in cases:
            marker = tools / "started"
            marker.unlink(missing_ok=True)
            with patch.dict(os.environ, TEST_AUDIO=str(path), TEST_MARKER=str(marker),
                            TEST_EXIT=str(code), TEST_DIAGNOSTIC=diagnostic):
                record = validation.validate_staged_file(path, root=root, ffmpeg_bin=tools, quality_data=quality)
            require(marker.is_file() and record["status"] == "retryable" and record["reason"] == "tool_unavailable"
                    and f"exit {code}" in record["error_message"] and sha256(path) == original
                    and not (root / "quarantine").exists(),
                    f"{tool} failure {code}, started={marker.is_file()}, {record.get('reason')}, {record.get('error_message')}")
        if tool == "ffprobe.exe":
            shutil.copy2(FFMPEG_BIN / tool, tools / tool)
    require(validation.validate_staged_file(path, root=root)["imported"], "Media tool recovery failed")
    return {"started_children": 2 * len(cases), "restored": True}


def invalid_quality_is_retryable(root):
    path = make_audio(root, SONG)
    quality = write_quality(root, path, SONG, STANDARD)
    bad = [{"qualities": items, "selected_alac": None, "selected_not_dominated_by_another_alac": False,
            "selected_media_duration_seconds": None} for items in ([], [None], [{}], [{"codec": "unknown"}],
                                                                   quality["qualities"])]
    bad.extend({"selected_not_dominated_by_another_alac": flag} for flag in (False, 1, "true", None))
    bad.extend([{"duration_ms": quality["duration_ms"] + 251}, {"selected_media_duration_seconds": float("nan")},
                {"qualities": [{**quality["qualities"][0], "sample_rate": 96000}]}])
    for changes in bad:
        record = validation.validate_staged_file(path, root=root, quality_data={**quality, **changes})
        require(record["status"] == "retryable" and record["error_type"] == "QualityReferenceError"
                and path.is_file(), "Unreliable QA became a terminal verdict")
    require(validation.quality_spec({**quality, "duration_ms": quality["duration_ms"] + 250}) is not None,
            "The documented 250ms duration tolerance was rejected")
    session = FakeSession(root)
    session.qualities[SONG] = {**quality, **bad[4]}
    with runner(root, session) as pipeline:
        first = pipeline.submit_url(url())["tracks"][0]
        require(first["status"] == "retryable" and first["reason"] == "quality_lookup_failed"
                and not session.download_calls, "Contradictory QA was treated as no ALAC")
    return {"malformed_references_retained": len(bad)}


def unexpected_adapter_error_is_per_track(root):
    session = FakeSession(root)
    session.fixture()
    session.fixture("910000002")
    session.target_tracks = [TrackSpec(value, "cn") for value in session.fixtures]
    download = session.download_track

    def incomplete(spec, **kwargs):
        if spec.song_id == SONG:
            raise TypeError("Synthetic incomplete metadata")
        return download(spec, **kwargs)

    with runner(root, session) as pipeline, patch.object(session, "download_track", incomplete):
        task = pipeline.submit_url(f"https://music.apple.com/cn/album/{ALBUM}")
    require([t["status"] for t in task["tracks"]] == ["retryable", "imported"],
            "An adapter error aborted subsequent album tracks")
    return {"remaining_tracks_imported": True}


def cross_process_lock_and_crash(root):
    marker = root / "state" / "pipeline-run.lock"
    child = ("import os,sys;sys.path.insert(0,'scripts');from task_store import RunLock;"
             "lock=RunLock();lock.__enter__();os._exit(17)")
    with RunLock(root):
        marker.unlink()  # Prove that exclusion does not depend on PID visibility.
        run_script(root, "launch.py", "run", "invalid", expected_code=2)
        require(not marker.exists(), "A second process acquired the lock without PID metadata")
    run(root, [sys.executable, "-B", "-c", child], expected_code=17)
    require(read_json(marker)["pid"] != os.getpid(), "Crash did not leave a diagnostic marker")
    with RunLock(root):
        require(read_json(marker)["pid"] == os.getpid(), "OS did not release the crashed process lock")
    return {"kernel_lock": True, "crash_recovered": True}


def supervisor_identity_guard(root):
    import launch

    def locked():
        try:
            with workspace_lock(root, "backend-lifecycle.lock"):
                raise AssertionError("Backend transition was not serialized")
        except LockBusyError:
            pass

    supervisor = {"path": "test", "created": 1}
    replacement = {"path": "test", "created": 2}
    control = root / "state" / "backend-control.json"
    (root / "logs").mkdir()
    child = SimpleNamespace(pid=123, poll=lambda: None)

    def spawn(*args, **kwargs):
        locked()
        backend.save_json(control, {"supervisor_pid": child.pid, "supervisor_identity": supervisor})
        return child

    def status():
        locked()
        running = control.exists()
        return {"running": running, "ready": running, "regions": ["cn"] if running else []}

    with (patch.multiple(backend, ROOT=root, CONTROL=control, _status=status),
          patch.object(backend, "identity", return_value=supervisor) as identity,
          patch.object(backend.subprocess, "Popen", side_effect=spawn) as popen,
          patch.object(backend.socket, "socket"), patch.object(backend, "_stop", side_effect=lambda ctl: locked()) as stop):
        started, owner, _ = backend.acquire_backend()
        require(started and owner == supervisor and backend.acquire_backend()[:2] == (False, None)
                and popen.call_count == 1, "Acquisition claimed a shared supervisor")
        identity.return_value = None
        require(not backend.stop_if_owner(owner), "A dead supervisor was accepted")
        backend.save_json(control, {"supervisor_pid": 124, "supervisor_identity": replacement})
        identity.return_value = replacement
        require(not backend.stop_if_owner(owner) and not stop.called, "A replacement supervisor was stopped")
        require(backend.stop_if_owner(replacement) and stop.call_count == 1, "Owned supervisor was not stopped")
        backend.status()

    controller = FakeBackend(running=False)
    with runner(root, FakeSession(root), controller=controller) as pipeline:
        pipeline.online_session()
        controller.owner = replacement
    require(controller.running and "stop" not in controller.calls, "Runner stopped a restarted backend")
    for mode in ("tui", "login"):
        controller = FakeBackend(running=False, regions=["cn"] if mode == "tui" else ["jp"])
        controller.login = lambda: 0
        acquire = controller.acquire_backend

        def restart():
            result = acquire()
            controller.owner = replacement
            return result

        with (patch.object(launch, "ROOT", root), patch.object(launch, "backend", controller),
              patch.object(controller, "acquire_backend", restart), patch.object(launch.subprocess, "call", return_value=0),
              redirect_stdout(io.StringIO())):
            require(launch.main([mode]) == int(mode == "login") and controller.running and "stop" not in controller.calls,
                    f"{mode} stopped the wrong supervisor")
    return {"serialized": True, "replacement_preserved": True}


def redirected_unicode_cli(root):
    session = FakeSession(root)
    session.fixture()
    session.download_status = "retryable"
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(url())
    title = "♪ · → 光 ヒカリ"
    task["tracks"][0].update(title=title, status="needs_review")
    library_index.atomic_write_json(Path(task["task_record_path"]), task)
    (root / "staging" / "other.m4a").touch()
    env = {"PYTHONUTF8": "0", "PYTHONIOENCODING": "gbk:strict"}
    listed = run_script(root, "launch.py", "tasks", "--json", extra_env=env)
    require(title in listed and json.loads(listed)[0]["tracks"][0]["title"] == title, "GBK corrupted JSON")
    for script in ("launch.py", "pipeline.py"):
        summary = run_script(root, script, "retry", task["task_id"], extra_env=env, expected_code=1)
        require(title in summary and "Other tasks have 1 staged audio" in summary,
                "Redirected summary lost Unicode or included the current task's file")
    return {"utf8_json": True, "utf8_summary": True, "other_staged_count": 1}


def redirect_and_folder_boundaries(root):
    import httpx

    requests = []

    def respond(request):
        requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://outside.invalid/path"})

    async def check_redirect():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            try:
                await _redirect_response(client, "https://apple.co/demo")
            except UnsupportedLinkError:
                return
            raise AssertionError("A cross-domain redirect was allowed")

    asyncio.run(check_redirect())
    require(requests == ["https://apple.co/demo"], "A redirect requested the disallowed host.")
    for invalid_id in ("../foreign", "NUL"):
        try:
            task_record_path(root, invalid_id)
        except ValueError:
            pass
        else:
            raise AssertionError("An unsafe task ID was accepted")
    album = root / "library" / "album"
    album.mkdir(parents=True)
    invocations = []

    def record(command, *, shell):
        require(shell is False, "Explorer used a shell")
        invocations.append(command)

    explorer = Path(os.environ["SystemRoot"]) / "explorer.exe"
    for name in ("track.m4a", "Hello,World.m4a", "01 Hello, World (Remastered).m4a"):
        path = album / name
        path.touch()
        open_destination_folders([path, path], root=root, runner=record)
        require(invocations[-1] == f'"{explorer}" /select,"{path}"', "Explorer received an unquoted path.")
    for invalid in (root / "outside", album / 'bad"name', album / "bad\nname"):
        try:
            open_destination_folders([path, invalid], root=root, runner=record)
        except ValueError:
            pass
        else:
            raise AssertionError("Explorer accepted an unsafe path")
    require(len(invocations) == 3, "Explorer opened something before validating all paths.")
    return {"rejected_redirect_before_request": True, "task_id_scoped": True, "explorer_paths_scoped": True}


CASES = (single_track_full_flow_and_open_folder, task_b_does_not_scan_leftover_task_a,
         repeated_submission_independent_records, quality_lookup_failure_retains_and_retries,
         missing_tool_retains_and_retries, corrupt_and_aac_files_quarantined,
         half_import_index_failure_and_offline_retry, sidecar_failure_reports_location_and_retries,
         album_mixed_outcomes_and_selective_retry, backend_ownership_and_run_lock, legacy_playback_still_works,
         launch_cli_smoke, resolve_and_not_found_outcomes, pending_recovery_rejects_changed_audio,
         interrupted_rename_recovers_offline, atomic_index_write_keeps_old_bytes,
         upstream_catalog_errors_are_classified, media_timeout_retains_staged_file, redirect_and_folder_boundaries,
         replay_requires_unchanged_index, standalone_task_ownership, abnormal_media_exits, invalid_quality_is_retryable,
         unexpected_adapter_error_is_per_track, cross_process_lock_and_crash, supervisor_identity_guard,
         redirected_unicode_cli)


def main(args):
    work_dir = None
    report = {"all_passed": False, "work_dir": None, "temp_removed": False, "cases": {}}
    try:
        work_dir = create_work_dir(args.work_dir)
        report["work_dir"] = str(work_dir)
        require_tools("ffmpeg.exe", "ffprobe.exe", "ffplay.exe")
        (work_dir / "tmp").mkdir()
        require_backend_stopped(work_dir)
        for case in CASES:
            root = work_dir / case.__name__
            copy_scripts(root)
            try:
                report["cases"][case.__name__] = {"passed": True, **case(root)}
            except Exception as error:
                report["cases"][case.__name__] = {"passed": False, "error": f"{type(error).__name__}: {error}"}
        require_backend_stopped(work_dir)
        require("music_runtime" not in sys.modules and "src.api" not in sys.modules, "An offline run loaded upstream.")
        adapter = Path(__file__).with_name("verify_stage1_adapter.py").resolve()
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", str(adapter)],
                                capture_output=True, encoding="utf-8", timeout=180)
        boundary = json.loads(result.stdout)
        report["cases"]["pinned_adapter"] = {"passed": result.returncode == 0 and boundary["all_passed"]
                                                      and boundary["temp_removed"], "cases": boundary["cases"]}
        report["all_passed"] = all(case["passed"] for case in report["cases"].values())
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
    parser.add_argument("--keep-temp", action="store_true", help="Keep the isolated fixture directory.")
    raise SystemExit(main(parser.parse_args()))
