"""Run the single-entry pipeline offline in an isolated workspace."""

import argparse
import asyncio
from contextlib import redirect_stdout
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
import zlib

from mutagen.mp4 import MP4, MP4Cover

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import backend
import catalog_metadata as metadata_helpers
from catalog_metadata import (build_source_info, default_language_for_regions, extract_edition_markers, normalize_regions,
                              resolve_catalog_language, storefront_languages, validate_language_tag)
import library_index
import pipeline as cli
from pipeline import DownloadOutcome, PipelineRunner, ResolvedTarget, TrackNotFoundError, TrackSpec, UpstreamSession
from pipeline import format_task_summary, open_destination_folders, parse_apple_music_url
from pipeline_source import UnsupportedLinkError, _redirect_response
from project_paths import FFMPEG_BIN, require_tools, scoped
from workspace_lock import LockBusyError, workspace_lock
from task_store import ActiveInstanceError, RunLock, create_task_record, load_task_record, task_record_path
import validate_audio as validation
from verify_synthetic_library import (HI_RES, STANDARD, STANDARD_ID, add_rich_tags, cleanup_work_dir, copy_scripts,
                                     create_work_dir, ffmpeg, library_snapshot, make_audio, read_json, require, require_accepted,
                                     require_backend_stopped, run, run_script, seed_legacy_index, sha256, write_quality)

SONG = "910000001"
ALBUM = "910000100"
STAGE1_INDEX_KEYS = {"file", "sha256", "metadata", "audio", "validated_at_utc", "codec_id", "task_id",
                     "source", "tags", "assets", "tag_warnings"}
COVER_TEMPLATE = "https://is1-ssl.mzstatic.com/image/fixture/{w}x{h}bb.jpg?variant=1"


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

    def __init__(self, root, *, regions=None):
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
        self.cover_acquisitions = {}
        self.extras = None
        self.regions = ["cn"] if regions is None else regions

    def fixture(self, song_id=SONG, *, seconds=2, codec="alac", truncated=False, spec=STANDARD, frequency=440,
                relative_path=None, title=None):
        media = self.root / "fixtures"
        media.mkdir(exist_ok=True)
        path = make_audio(media, song_id, seconds=seconds, codec=codec, spec=spec, frequency=frequency,
                          relative_path=relative_path, title=title)
        self.qualities[song_id] = write_quality(media, path, song_id, spec)
        if title is not None:
            self.qualities[song_id]["title"] = title
        self.fixtures[song_id] = path
        if truncated:
            with path.open("r+b") as stream:
                stream.truncate(path.stat().st_size * 3 // 4)
        return path

    def get_account_regions(self):
        return self.regions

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
        return {**deepcopy(quality), "storefront": storefront, "link_region": storefront, "catalog_region": storefront,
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
            return DownloadOutcome(False, path, "retryable", "download_transient_failed",
                                   cover_acquisition=self.cover_acquisitions.get(song_id))
        return DownloadOutcome(True, path, cover_acquisition=self.cover_acquisitions.get(song_id))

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


def storefront_language_and_edition_rules(root):
    absent = root / "assets" / "storefronts.json"
    require(storefront_languages("JP", storefronts_path=absent) == ("ja", ("ja", "en-US"))
            and storefront_languages("GB", storefronts_path=absent) == ("en-GB", ("en-GB",)),
            "An isolated deployment could not resolve default storefront languages.")
    supported = resolve_catalog_language("jp", "en-US", storefronts_path=absent)
    inferred = resolve_catalog_language("jp", "zh-Hans-CN", response_content_language="ja, en-US",
                                        storefronts_path=absent)
    header = resolve_catalog_language("jp", "zh-Hans-CN", response_content_language="en-US", storefronts_path=absent)
    require(supported["catalog_language_supported"] is True and supported["returned_language"] is None
            and inferred["response_content_language"] is None and inferred["returned_language"] == "ja"
            and inferred["returned_language_basis"] == "catalog_default_inferred"
            and inferred["language_fallback"] is True and header["returned_language"] == "en-US"
            and header["returned_language_basis"] == "content_language",
            "Language support, inference and evidence from the header were conflated.")
    require(normalize_regions(["JP", "jp", None, "xyz", "us"]) == ["jp", "us"]
            and validate_language_tag("zh-Hant-TW") and validate_language_tag("en-US-u-ca-gregory")
            and not validate_language_tag("ja;Bearer private") and not validate_language_tag("en-a-aa-a-bb")
            and default_language_for_regions(["jp"]) == "ja"
            and default_language_for_regions(["us"], configured_language="fr-FR", link_region="jp") == "fr-FR",
            "Locale or storefront normalization was inconsistent.")
    require(extract_edition_markers(title="サンプル曲 (with The Live Band)【リマスター】",
                                    album="Sample Track [Deluxe Edition] - EP", is_compilation=True)
            == ["リマスター", "Deluxe Edition", "EP", "Compilation"], "Edition markers included a featuring credit.")
    for cue in ("Remastered 2018", "2018 Remastered", "Single Version", "Deluxe Edition", "Live at Budokan",
                "重制版", "Radio Edit", "Extended Mix"):
        require(extract_edition_markers(title=f"サンプル曲 ({cue})", album="サンプル曲 - Single") == [cue, "Single"],
                f"Missing edition {cue}")
    for word in ("I Live Here", "Live and Let Live", "I Edit Movies", "Mix It Up", "Mix", "Edit",
                 "Every Single Day", "feat. The Mix", "with The Live Band"):
        require(not extract_edition_markers(title=f"{word} ({word})", album=word), "A title became an edition")
    regional = resolve_catalog_language("JP", "JA-jp", storefronts_path=absent)
    require(regional["catalog_language_supported"] is False and regional["returned_language"] is None
            and resolve_catalog_language("jp", "ja-JP", response_content_language="ja")["language_fallback"] is None
            and resolve_catalog_language("JP", "EN-us")["catalog_language_supported"] is True
            and resolve_catalog_language("zz", "en-US", storefronts_path=absent)["returned_language"] is None,
            "Language specificity was confused with confirmed fallback.")
    table = root / "storefronts.json"
    table.write_text(json.dumps({"data": [{"id": "JP", "attributes": {
        "defaultLanguageTag": "ja-JP", "supportedLanguageTags": ["ja-JP", "en-US"]}}]}), encoding="utf-8")
    require(storefront_languages("jp", storefronts_path=table)[0] == "ja-JP"
            and storefront_languages("us", storefronts_path=table) == (None, ()),
            "The fallback table overrode installed storefront data.")
    return {"header_evidence": True, "isolated_fallback": True, "verbatim_edition": True}


def non_cn_account_pipeline(root):
    session = FakeSession(root, regions=["JP", "jp"])
    session.language = None
    session.fixture()
    with runner(root, session, controller=FakeBackend(regions=["JP"])) as pipeline:
        task = pipeline.submit_url(f"https://music.apple.com/jp/song/{SONG}")
    track, = task["tracks"]
    require(task["status"] == "imported" and task["account_regions"] == ["jp"]
            and track["source"]["catalog_region"] == "jp" and track["source"]["requested_language"] == "ja"
            and track["source"]["cross_region"] is False, "Non-CN account did not use its storefront language.")
    return {"account_region": "jp", "requested_language": "ja"}


def cross_region_import_with_rich_metadata(root):
    session = FakeSession(root)
    fixture = session.fixture()
    metadata = {"title": "サンプル曲 (Remastered 2018)", "artist": "サンプル歌手", "album": "サンプル盤 - EP"}
    cover = add_rich_tags(root, fixture, **metadata)
    source = build_source_info(link_region="jp", account_regions=["cn"], availability_region="cn",
                               requested_language="zh-Hans-CN", response_content_language="ja", returned_labels=metadata,
                               lookup_stage="manifest", lookup_checks={"jp": 200, "cn": 200})
    source["returned_labels"].update(artwork_url="https://cdn.invalid/private-artwork?sig=secret")
    source["lookup_checks"]["https://cdn.invalid/private-check"] = 200
    quality = session.qualities[SONG]
    quality.update(metadata, album_id=ALBUM, album_artist="Album Artist", track_number=3, track_count=18,
                   disc_number=2, release_date="2018-11-06", album_release_date="2018-11-07",
                   edition="Remastered 2018 / EP", edition_markers=["Remastered 2018", "EP"],
                   genre_names=["J-Pop"], composer="作曲者", record_label="Fixture Records", copyright="© Fixture",
                   isrc="JPABC1800002", upc="0043210123456", content_rating="clean", is_single=False, is_compilation=False,
                   is_apple_digital_master=True, audio_locale="ja-JP", has_lyrics=True, has_time_synced_lyrics=True,
                   has_artwork=True, authorization="Bearer private-bearer", artwork={"url": "https://cdn.invalid/cover"},
                   **source)
    quality["selected_alac"]["media_url"] = "https://cdn.invalid/media.m3u8?sig=secret"

    def extras(staged):
        shutil.copy2(cover, staged.with_name(cover.name))
        shutil.copy2(fixture.with_suffix(".lrc"), staged.with_suffix(".lrc"))

    session.extras = extras
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(f"https://music.apple.com/jp/song/{SONG}?token=private-input")
    track, = task["tracks"]
    index = read_json(root / "reports" / "library-index.json")[SONG]
    quality_report = read_json(Path(track["quality_report_path"]))
    validation_report = read_json(Path(track["validation_report_path"]))
    persisted = load_task_record(root, task["task_id"])
    require(task["status"] == "imported" and persisted == task and validation_report["metadata"] == metadata
            and set(index) == STAGE1_INDEX_KEYS
            and index["metadata"] == metadata and len(validation_report["checks"]) == 14,
            "Cross-region labels did not validate or the rich index changed its Stage 0 fields.")
    for field in ("source", "tags", "assets", "tag_warnings"):
        require(track[field] == validation_report[field] == index[field], f"{field} was lost at import.")
    for field in ("album_id", "album_artist", "disc_number", "track_count", "release_date", "album_release_date",
                  "edition", "edition_markers", "genre_names", "composer", "record_label", "copyright", "upc",
                  "content_rating", "is_single", "is_compilation", "is_apple_digital_master", "audio_locale",
                  "has_lyrics", "has_time_synced_lyrics", "has_artwork"):
        require(track[field] == quality_report[field] == quality[field], f"Catalog field {field} was lost.")
    require(track["source"]["returned_labels"] == metadata and track["source"]["availability_region"] == "cn"
            and index["assets"]["lyrics"]["sidecars"][0]["file"] == str(Path(index["file"]).with_suffix(".lrc"))
            and track["tag_warnings"] == ["ISRC differs (file JPABC1800001, catalog JPABC1800002)"],
            "Incoming labels, verified availability or library asset state was lost.")
    summary = format_task_summary(task)
    for text in ("サンプル歌手 - サンプル曲", "ALAC 16-bit / 44.1 kHz (measured)", "Album サンプル盤 - EP",
                 "Edition Remastered 2018 / EP", "Disc 2/2", "Track 3/9", "Release date 2018-11-06",
                 "Cover embedded (PNG) + sidecar (PNG)", "Lyrics embedded + sidecar (LRC)", "Album artist Album Artist",
                 "ISRC JPABC1800001", "UPC 0043210123456", "Record label Fixture Records", "Content rating clean",
                 "Tag warnings", "Link region JP", "Account regions CN", "Catalog region JP", "Availability region CN",
                 "zh-Hans-CN → ja", "Content-Language header", "fallback", "Catalog returned labels", index["file"]):
        require(text in summary, f"Summary omitted {text}.")
    require(all(report["signed_urls_saved"] is False for report in (quality_report, validation_report, persisted))
            and not any(secret in json.dumps([quality_report, validation_report, persisted, index]) + summary
                        for secret in ("cdn.invalid", "sig=secret", "private-input", "private-bearer")),
            "A private field left the source lookup.")
    return {"catalog_region": "jp", "availability_region": "cn", "checks": 14, "rich_index": True}


def legacy_cross_region_already_in_library(root):
    legacy_metadata = {"title": "Sample Track (Remastered 2018)", "artist": "Sample Artist", "album": "Sample Album - EP"}
    path = make_audio(root, SONG, seconds=2)
    add_rich_tags(root, path, **legacy_metadata)
    reference = {**write_quality(root, path, SONG, STANDARD), **legacy_metadata}
    imported = validation.validate_staged_file(path, root=root, quality_data=reference)
    require(imported["imported"], "Failed to seed a Stage 0 entry.")
    entry = read_json(root / "reports" / "library-index.json")[SONG]
    require(len(entry) == 5, "The existing entry was not a Stage 0 index.")
    before = library_snapshot(root)

    session = FakeSession(root)
    incoming = {"title": "サンプル曲 (Remastered 2018)", "artist": "サンプル歌手", "album": "サンプル盤"}
    session.qualities[SONG] = {**reference, **incoming, "edition": "Remastered 2018", "track_number": 7, "disc_number": 1, **build_source_info(
        link_region="jp", account_regions=["cn"], availability_region="cn", requested_language="zh-Hans-CN",
        response_content_language="ja", returned_labels=incoming, lookup_stage="manifest",
        lookup_checks={"jp": 200, "cn": 200})}
    with (runner(root, session) as pipeline,
          patch.object(validation, "inspect_library_artifact", wraps=validation.inspect_library_artifact) as inspect):
        task = pipeline.submit_url(f"https://music.apple.com/jp/song/{SONG}")
        inspect.assert_called_once_with(Path(entry["file"]), root=root)
    track, = task["tracks"]
    summary = format_task_summary(task)
    require(task["status"] == "already_in_library" and not session.download_calls and library_snapshot(root) == before
            and track["library_path"] == entry["file"] and track["metadata"] == legacy_metadata,
            "The cross-region hit changed or redownloaded a verified legacy artifact.")
    require(track["existing_source"] is None and track["existing_edition"] == "Remastered 2018 / EP"
            and track["source"]["returned_labels"] == incoming and track["source"]["returned_language"] == "ja"
            and track["tags"]["album_artist"] == "Album Artist" and track["assets"]["lyrics"]["sidecars"],
            "Legacy inspection lost existing tags/assets or replaced incoming catalog provenance.")
    for text in ("Sample Artist - Sample Track", "サンプル歌手 - サンプル曲", "Remastered 2018 / EP",
                 "Catalog region JP", "Availability region CN", "Lyrics embedded + sidecar (LRC)"):
        require(text in summary, f"Cross-region library hit omitted {text}.")
    existing_line, = (line for line in summary.splitlines() if "Existing library labels" in line)
    incoming_line, = (line for line in summary.splitlines() if "Catalog returned labels" in line)
    require("Disc 2/2" in existing_line and "Track 3/9" in existing_line and "Cover embedded" in summary
            and "Disc 1" in incoming_line and "Track 7" in incoming_line and "3/9" not in incoming_line
            and summary.count(incoming["title"]) == 1, "The catalog and library releases were mixed.")
    index_path = root / "reports" / "library-index.json"
    library_index.save_index(index_path, {SONG: {**entry, "tags": track["tags"], "assets": track["assets"],
                                                   "source": {"catalog_region": "cn"}}})
    Path(entry["file"]).with_suffix(".lrc").unlink()
    before = library_snapshot(root)
    with runner(root, session) as pipeline:
        current = pipeline.submit_url(f"https://music.apple.com/jp/song/{SONG}")
    require("Existing library catalog region CN" in format_task_summary(current)
            and not current["tracks"][0]["assets"]["lyrics"]["sidecars"] and library_snapshot(root) == before,
            "An enriched hit showed stale sidecars or rewrote the index.")
    return {"legacy_index_unchanged": True, "independent_catalog_labels": True}


def cross_region_failure_keeps_catalog_preview(root):
    session = FakeSession(root)
    preview = {"title": "US Title [Deluxe]", "artist": "Catalog Artist", "album": "US Album", "edition": "Deluxe",
               "artwork_url": "https://cdn.invalid/private-artwork"}
    with runner(root, session) as pipeline:
        for status, error_type, reason, expected in (
                (404, TrackNotFoundError, "unavailable_in_account_region", "not_found"),
                (503, validation.QualityReferenceError, "missing_quality_reference", "retryable"),
                (429, validation.QualityReferenceError, "quality_lookup_failed", "retryable")):
            checks = {"us": 200, "cn": status}
            source = build_source_info(link_region="us", account_regions=["cn"], requested_language="zh-Hans-CN",
                                       response_content_language="en-US", returned_labels=preview,
                                       lookup_stage="account_catalog", lookup_checks=checks)
            session.qualities[SONG] = error_type("Bearer private-failure", reason=reason, lookup_details={
                "lookup_stage": "account_catalog", "checked_regions": checks, "source": source,
                "catalog_preview": {**preview, **source}})
            task = pipeline.submit_url(f"https://music.apple.com/us/song/{SONG}")
            track, = task["tracks"]
            summary = format_task_summary(task)
            require(track["status"] == expected
                    and track["reason"] == (reason if status == 404 else "quality_lookup_failed")
                    and track["lookup_stage"] == "account_catalog" and track["lookup_checks"] == checks
                    and track["catalog_preview"]["edition"] == "Deluxe" and track["title"] == preview["title"]
                    and track["source"] == source and "Catalog returned labels" in summary
                    and f"CN {status}" in summary and "Lookup stage account_catalog" in summary
                    and ("Retry this task" in summary) == (status != 404)
                    and not any(secret in summary + json.dumps(task) for secret in ("cdn.invalid", "private-failure")),
                    "Failed lookup lost its stage, catalog preview, retryability or privacy.")
    require(not session.download_calls, "Unverified availability reached the downloader.")
    return {"404": "not_found", "503": "retryable", "429": "retryable", "catalog_preview_preserved": True}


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
        session.qualities[SONG] = {**reference, "title": "Changed catalog label"}
        changed = pipeline.retry_task(first["task_id"])["tracks"][0]
        require(changed["status"] == "retryable" and changed["download_reference"]["title"] == reference["title"]
                and sha256(path) == original and not (root / "quarantine").exists(),
                "A changed reference was used to quarantine a previously staged file.")
        session.qualities[SONG] = reference
        recovered = pipeline.retry_task(first["task_id"])
    require(recovered["status"] == "imported" and recovered["attempt_count"] == 4
            and session.download_calls == [SONG] and not path.exists(), "Retry downloaded an already-staged file.")
    return {"attempts": 4, "downloads": 1, "imported_after_retry": True}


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
                and not (track.get("assets") or {}).get("cover", {}).get("sidecars")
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
    index_path = root / "reports" / "library-index.json"
    indexed = read_json(index_path)[SONG]
    pending = library_index.find_pending_index(root, staged_path=source)
    require(indexed == pending["prior_index_entry"] == track["prior_index_entry"]
            and indexed["assets"] == track["assets"]
            and [asset["format"] for asset in indexed["assets"]["lyrics"]["sidecars"]] == ["ttml"],
            "The sidecar checkpoint did not record the exact index entry and available assets.")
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
    refreshed = read_json(index_path)[SONG]
    require(refreshed["assets"] == restored["tracks"][0]["assets"]
            and [asset["format"] for asset in refreshed["assets"]["lyrics"]["sidecars"]] == ["lrc", "ttml"],
            "Sidecar recovery did not refresh the index with library assets.")
    return {"reported_library_path": True, "reported_sidecar_paths": True, "lyrics_recovered": True}


def sidecar_refresh_and_legacy_recovery(root):
    session = FakeSession(root)
    session.fixture()
    session.extras = lambda path: path.with_suffix(".lrc").write_text("Lyrics", encoding="utf-8")
    session.qualities[SONG]["has_lyrics"] = True
    move = validation._move_no_replace

    def locked(source, target):
        if source.suffix == ".lrc":
            raise PermissionError("Locked")
        move(source, target)

    with runner(root, session) as pipeline, patch.object(validation, "_move_no_replace", side_effect=locked):
        task = pipeline.submit_url(url())
    pending = library_index.find_pending_index(root, song_id=SONG)
    index_path = root / "reports" / "library-index.json"
    before = read_json(index_path)[SONG]
    staged = Path(pending["staged_path"]).with_suffix(".lrc")
    destination = Path(pending["destination"]).with_suffix(".lrc")
    library_index.save_index(index_path, {SONG: {**before, "validated_at_utc": "newer"}})
    conflict = validation.recover_pending_import(pending, root=root)
    require(conflict["reason"] == "index_conflict" and staged.is_file() and not destination.exists(),
            "Stale replay moved a sidecar before checking the index.")
    library_index.save_index(index_path, {SONG: before})
    with runner(root, index_writer=fail_index) as pipeline:
        failed, = pipeline.retry_task(task["task_id"])["tracks"]
    retry = library_index.find_pending_index(root, song_id=SONG)
    require(failed["stage"] == "index_pending" and failed["indexed"] and failed["reason"] == "index_refresh_failed"
            and before == retry["prior_index_entry"] == read_json(index_path)[SONG]
            and retry["tag_warnings"] == [] and retry["assets"]["lyrics"]["sidecars"]
            and destination.is_file() and not staged.exists(), "An asset refresh failure lost its committed baseline.")
    with runner(root) as pipeline:
        restored = pipeline.retry_task(task["task_id"])
    entry = read_json(index_path)[SONG]
    require(restored["status"] == "imported" and not entry["tag_warnings"] and entry["assets"] == retry["assets"]
            and not library_index.load_pending_index(root), "A failed asset update could not be retried.")
    legacy = {key: value for key, value in retry.items() if key not in
              ("tags", "assets", "tag_expectations", "tag_warnings", "prior_index_entry", "index_written")}
    library_index.save_index(index_path, {SONG: {k: v for k, v in entry.items() if k not in ("tags", "assets", "tag_warnings")}})
    upgraded = validation.recover_pending_import(legacy, root=root)
    require(upgraded["imported"] and upgraded["tags"] == entry["tags"] and upgraded["assets"] == entry["assets"]
            and validation.recover_pending_import(legacy, root=root, index_writer=fail_index)["imported"],
            "An old journal could not upgrade its own exact entry idempotently.")
    return {"refresh_retry": True, "legacy_replay": True, "stale_sidecars_untouched": True}


def interrupted_sidecar_index_acknowledgement(root):
    session = FakeSession(root)
    session.fixture()
    session.qualities[SONG]["has_lyrics"] = True
    session.extras = lambda path: path.with_suffix(".lrc").write_text("Synthetic lyrics", encoding="utf-8")
    move = validation._move_no_replace
    checkpoint = library_index.record_pending_index

    def fail_lyrics(source, destination):
        if source.suffix == ".lrc":
            raise PermissionError("Synthetic lyrics transfer failure")
        return move(source, destination)

    def interrupt_acknowledgement(root, entry):
        if entry["index_written"]:
            raise KeyboardInterrupt
        checkpoint(root, entry)

    with (runner(root, session) as pipeline, patch.object(validation, "_move_no_replace", side_effect=fail_lyrics),
          patch.object(library_index, "record_pending_index", side_effect=interrupt_acknowledgement)):
        try:
            pipeline.submit_url(url())
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("The test did not interrupt the index acknowledgement.")
    pending = library_index.find_pending_index(root, song_id=SONG)
    index_path = root / "reports" / "library-index.json"
    before = read_json(index_path)[SONG]
    require(pending["prior_index_entry"] is None and pending["index_written"] is False and not before["assets"]["lyrics"]["sidecars"]
            and before["tag_warnings"] == ["Lyrics missing (catalog lists lyrics)"],
            "The interrupted checkpoint did not leave a prepared entry with missing library lyrics.")
    with runner(root) as pipeline:
        recovered = pipeline.retry_task(pending["task_id"])
    entry = read_json(index_path)[SONG]
    require(recovered["status"] == "imported" and not library_index.load_pending_index(root)
            and entry["assets"]["lyrics"]["sidecars"] and entry["tag_warnings"] == recovered["tracks"][0]["tag_warnings"] == [],
            "Offline recovery did not recognize the exact index write or re-audit restored lyrics.")
    return {"interrupted_index_acknowledgement": True, "warnings_refreshed": True}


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
        require(task["status"] == "partial" and "Completed 1/3 audio tracks" in format_task_summary(task)
                and statuses == ["imported", "retryable", "no_alac", "skipped"],
                "The album did not preserve track order and distinct outcomes.")
        session.qualities[retry_id] = reference
        retried = pipeline.retry_task(task["task_id"])
    require([track["status"] for track in retried["tracks"]] == ["imported", "imported", "no_alac", "skipped"]
            and retried["status"] == "partial" and session.quality_calls == [SONG, retry_id, no_alac_id, retry_id]
            and session.download_calls == [SONG, retry_id] and len(session.resolve_calls) == 1,
            "The album retry reprocessed terminal tracks or resolved the album again.")
    return {"first_attempt": statuses, "retried_tracks": 1}


def dedupe_missing_file_reacquires_and_aac_never_hits_library(root):
    session = FakeSession(root)
    source = session.fixture()
    index_path = scoped(root / "reports" / "library-index.json", root / "reports", root=root)
    with runner(root, session) as pipeline:
        original, = pipeline.submit_url(url())["tracks"]
        before = library_snapshot(root)
        existing, = pipeline.submit_url(url())["tracks"]
        require(existing["status"] == "already_in_library" and existing["library_path"] == original["library_path"]
                and session.download_calls == [SONG] and library_snapshot(root) == before, "A verified hit downloaded again.")
    with runner(root, session, ffmpeg_bin=root / "tmp" / "missing-tools") as pipeline:
        blocked, = pipeline.submit_url(url())["tracks"]
    require(blocked["status"] == "retryable" and blocked["reason"] == "tool_unavailable"
            and session.download_calls == [SONG] and library_snapshot(root) == before,
            "A library hit skipped the validation tool requirement.")

    original_path = scoped(Path(original["library_path"]), root / "library", root=root)
    original_path.unlink()
    renamed = scoped(source.with_name("reacquired.m4a"), root / "fixtures", root=root)
    session.fixtures[SONG] = source.rename(renamed)
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(url())
    reacquired, = task["tracks"]
    index = read_json(index_path)
    require(reacquired["status"] == "imported" and reacquired["library_path"] != str(original_path)
            and reacquired["replaced_missing_library_path"] == str(original_path)
            and reacquired["sha256"] == original["sha256"] and session.download_calls == [SONG, SONG]
            and "Replaced missing library file" in format_task_summary(task)
            and set(index) == {SONG} and index[SONG]["file"] == reacquired["library_path"]
            and index_path.read_bytes() != before[1], "A missing indexed file was not reacquired and re-indexed.")

    aac_id = "910000002"
    relative = Path("Requested Album", "Same Name.m4a")
    staged_aac = make_audio(root, aac_id, seconds=2, codec="aac", relative_path=relative)
    library_aac = scoped(root / "library" / "Older Album" / staged_aac.name, root / "library", root=root)
    library_aac.parent.mkdir()
    shutil.copy2(staged_aac, library_aac)
    index[aac_id] = {**index[SONG], "file": str(library_aac), "sha256": sha256(library_aac)}
    library_index.save_index(index_path, index)
    session.fixture(aac_id, relative_path=relative)
    before = library_snapshot(root)
    with (runner(root, session) as pipeline,
          patch.object(validation, "_probe_audio", wraps=validation._probe_audio) as probe):
        conflict, = pipeline.submit_url(url(aac_id))["tracks"]
        require(sum(call.args[0] == library_aac for call in probe.call_args_list) == 2,
                "Both lookup and import needed to probe the actual indexed codec.")
    require(conflict["status"] == "needs_review" and conflict["reason"] == "existing_file_unverified"
            and conflict["conflict_detail"] == "codec_is_not_alac" and conflict["existing_library_path"] == str(library_aac)
            and conflict["audio"]["codec"] == "alac" and conflict["retained_in_staging"]
            and Path(conflict["staged_path"]).is_file() and session.download_calls == [SONG, SONG, aac_id]
            and library_snapshot(root) == before, "The AAC index entry bypassed validation or displaced the original.")
    require_accepted(read_json(Path(conflict["validation_report_path"])), aac_id)
    rejected = validation.validate_staged_file(staged_aac, root=root, quality_data=session.qualities[aac_id])
    require(rejected["status"] == "quarantined" and rejected["actual"]["codec"] == "aac"
            and rejected["checks"]["codec_is_alac"] is False and Path(rejected["quarantine_path"]).is_file()
            and not staged_aac.exists() and library_snapshot(root) == before, "Direct staging validation accepted AAC.")
    return {"verified_hit_skipped_download": True, "missing_reacquired": True, "indexed_aac": "needs_review",
            "staged_aac": "quarantined"}


def adversarial_index_and_staging(root):
    session = FakeSession(root)
    fixture = session.fixture()
    quality = session.qualities[SONG]
    tier = quality["selected_alac"]
    with runner(root, session) as pipeline:
        accepted, = pipeline.submit_url(url())["tracks"]
    path = scoped(Path(accepted["library_path"]), root / "library", root=root)
    index_path = scoped(root / "reports" / "library-index.json", root / "reports", root=root)
    original = read_json(index_path)[SONG]
    require(set(original) == STAGE1_INDEX_KEYS, "A Stage 1 entry without an acquisition changed shape.")
    codec = tier["codec_id"]
    composite = f"{SONG}::{codec}"
    wrong_codec = "audio-alac-stereo-96000-24"
    bad = {SONG: None, SONG + "0": original, SONG + "::": original, SONG + "::" + wrong_codec: original,
           composite: {**original, "codec_id": wrong_codec}, composite + "::extra": original}
    require(not library_index.matching_index_entries(bad, SONG)
            and not library_index.other_tier_entries(bad, SONG, tier)
            and not library_index.tier_matches({"audio": []}, None)
            and not validation.inspect_existing_library_match(bad, SONG, tier, root=root)["match"],
            "Malformed entries or prefix IDs matched a valid tier.")
    pending = {"song_id": SONG, "codec_id": codec}
    require(library_index.commit_pending_entry(index_path, pending, original) == (True, None),
            "A legacy bare-key journal was not idempotent.")
    for key in (SONG + "0", SONG + "::" + wrong_codec, composite + "::invalid"):
        require(not library_index.commit_pending_entry(index_path, {**pending, "index_key": key}, original)[0],
                "An inconsistent journal selected a foreign key.")
    library_index.save_index(index_path, {SONG: original, composite: original})
    require(library_index.commit_pending_entry(index_path, pending, original) == (False, str(path)),
            "An idempotent replay ignored a new duplicate tier.")
    library_index.save_index(index_path, {SONG: original})
    before = library_snapshot(root)
    for name, options in (("aac", {"codec": "aac"}), ("wrong-tier", {"spec": HI_RES}),
                          ("wrong-title", {"title": "Incorrect"}), ("truncated", {})):
        staged = make_audio(root, SONG, seconds=2, relative_path=Path(name, "candidate.m4a"), **options)
        if name == "truncated":
            with staged.open("r+b") as stream:
                stream.truncate(staged.stat().st_size // 2)
        original_hash = sha256(staged)
        dry = validation.validate_staged_file(staged, quality_data=quality, root=root, import_files=False)
        require(not dry["passed"] and sha256(staged) == original_hash, "Dry run changed or accepted a defect.")
        result = validation.validate_staged_file(staged, quality_data=quality, root=root)
        require(result["status"] == "quarantined" and not result.get("duplicate_cleaned")
                and library_snapshot(root) == before, "An indexed file masked a defective staged copy.")
        damaged = scoped(Path(result["quarantine_path"]), root / "quarantine", root=root)
        if name != "wrong-title":
            shutil.copy2(damaged, path)
            bogus = {SONG: {**original, "sha256": sha256(path)}}
            require(not validation.inspect_existing_library_match(bogus, SONG, tier, root=root)["match"]
                    and library_index.find_verified_library_entry(bogus, SONG, tier, library_root=root / "library",
                                                                  digest_fn=sha256) is None,
                    "A matching container hash bypassed media verification.")
            shutil.copy2(fixture, path)
    staged = make_audio(root, SONG, seconds=2)
    with patch.object(validation, "pcm_sha256", side_effect=validation.ToolUnavailableError("Synthetic timeout")):
        result = validation.validate_staged_file(staged, quality_data=quality, root=root)
        with runner(root, session) as pipeline:
            hit, = pipeline.submit_url(url())["tracks"]
    require(all(r["status"] == "retryable" and r["reason"] == "tool_unavailable" for r in (hit, result))
            and staged.is_file() and session.download_calls == [SONG], "Library decode outage lost a retry.")
    with path.open("ab") as stream:
        stream.write(b"changed")
    result = validation.validate_staged_file(staged, quality_data=quality, root=root)
    require(result["status"] == "needs_review" and result["passed"] and staged.is_file()
            and "sha256_mismatch" in result["conflict_detail"], "A modified library file was trusted.")
    path.unlink()
    staged.unlink()
    replacement = make_audio(root, SONG, seconds=2, spec=HI_RES)
    result = validation.validate_staged_file(replacement, root=root, quality_data=write_quality(root, replacement, SONG, HI_RES))
    require(result["status"] == "imported" and set(read_json(index_path)) == {SONG},
            "A missing bare tier was left as a phantom second recording.")
    return {"invalid_copies_quarantined": 4, "legacy_and_duplicate_replay": True, "tampered_library_guard": True}


def tag_fixture(session, path, song_id, labels, *, color="navy"):
    cover = add_rich_tags(session.root / "fixtures", path, **labels, cover_suffix=".jpg", color=color)
    session.qualities[song_id].update(labels)

    def copy_sidecars(staged):
        base = session.root / "staging"
        shutil.copy2(cover, scoped(staged.with_name(cover.name), base, root=session.root))
        shutil.copy2(path.with_suffix(".lrc"), scoped(staged.with_suffix(".lrc"), base, root=session.root))

    session.extras = copy_sidecars
    return cover


def submit_staged_task(root, session, link):
    with patch.object(session, "download_status", "retryable"), runner(root, session) as pipeline:
        task = pipeline.submit_url(link)
    track, = task["tracks"]
    require(track["status"] == "retryable" and track["stage"] == "staged_pending_validation"
            and Path(track["staged_path"]).is_file(), "The fixture did not leave an offline validation checkpoint.")
    return task


def staged_duplicate_pcm_verification_and_tier_coexistence(root):
    session = FakeSession(root)
    spec = (48000, 24)
    relative = Path("CN Album", "Sample Track.m4a")
    labels = {"title": "Sample Track", "artist": "CN Artist", "album": "CN Album"}
    staged_tasks = []
    for same_path in (False, True):
        variants = ((440, "maroon", "already_in_library", None),
                    (523, "green", "needs_review", "destination_exists" if same_path else "pcm_mismatch"))
        for frequency, color, status, reason in variants:
            alternate = relative if same_path else Path("JP Album", "サンプル曲.m4a")
            source = session.fixture(spec=spec, frequency=frequency, relative_path=alternate)
            cover = tag_fixture(session, source, SONG, {"title": "サンプル曲", "artist": "JP Artist", "album": "JP Album"},
                                color=color)
            task = submit_staged_task(root, session, f"https://music.apple.com/jp/song/{SONG}")
            staged_tasks.append((task, status, reason))
            source.unlink()
            cover.unlink()

    primary = session.fixture(spec=spec, relative_path=relative)
    tag_fixture(session, primary, SONG, labels)
    reference = session.qualities[SONG]
    with runner(root, session) as pipeline:
        original, = pipeline.submit_url(url())["tracks"]
    require(original["status"] == "imported", "Could not seed the first tier.")
    existing = Path(original["library_path"])
    before = library_snapshot(root)
    with runner(root) as pipeline:
        for task, status, reason in staged_tasks:
            path = Path(task["tracks"][0]["staged_path"])
            lyrics, cover = path.with_suffix(".lrc"), path.with_name("cover.jpg")
            staged_hash = sha256(path)
            require(staged_hash != original["sha256"] and sha256(cover) != sha256(existing.with_name("cover.jpg")),
                    "The staged duplicate must have different tags and artwork.")
            recovered = pipeline.retry_task(task["task_id"])
            track, = recovered["tracks"]
            report = read_json(Path(track["validation_report_path"]))
            require_accepted(report, SONG)
            require(track["status"] == status and track.get("reason") == reason
                    and track["existing_library_path"] == str(existing) and "existing_entry" not in report
                    and library_snapshot(root) == before, "Staged duplicate handling changed the original artifact or index.")
            if status == "already_in_library":
                require(track["metadata"] == labels and track["tags"] == original["tags"] and track["assets"] == original["assets"]
                        and track["source"]["returned_labels"]["title"] == "サンプル曲" and track["duplicate_verified"]
                        and track["duplicate_cleaned"] and track["pcm_verified"] and track["pcm_match"]
                        and track["pcm_sha256"] == track["existing_pcm_sha256"]
                        and set(track["duplicate_cleanup_files"]) == {str(path), str(lyrics)}
                        and not path.exists() and not lyrics.exists() and not cover.exists()
                        and recovered["cover_finalization"] == [{"file": str(cover), "action": "cleaned_after_duplicate"}]
                        and "Staged duplicate verified (PCM match) and cleaned" in format_task_summary(recovered),
                        "Matching PCM did not clean only the staged duplicate and its assets.")
            else:
                require(sha256(path) == staged_hash and lyrics.is_file() and cover.is_file() and track["retained_in_staging"]
                        and track["conflict_detail"] == "pcm_mismatch" and track["pcm_match"] is False
                        and track["pcm_sha256"] != track["existing_pcm_sha256"] and "PCM mismatch" in format_task_summary(recovered)
                        and "cover_finalization" not in recovered, "PCM conflict lost staged files or the review evidence.")

    session.extras = None
    session.fixture(spec=HI_RES, relative_path=Path("Hi-Res", relative.name), title=labels["title"])
    hi_res = session.qualities[SONG]
    key = f"{SONG}::{hi_res['selected_alac']['codec_id']}"
    with runner(root, session, index_writer=fail_index) as pipeline:
        half = pipeline.submit_url(url())
    track, = half["tracks"]
    pending = library_index.find_pending_index(root, song_id=SONG)
    require(track["status"] == "retryable" and track["index_key"] == pending["index_key"] == key
            and pending["prior_index_entry"] is None and Path(track["library_path"]).is_file()
            and library_snapshot(root)[1] == before[1], "The interrupted second-tier import targeted the wrong index entry.")
    concurrent_index = scoped(root / "reports" / "concurrent-index.json", root / "reports", root=root)
    prepared = validation._pending_entry(pending)
    library_index.save_index(concurrent_index, {SONG: prepared})
    require(library_index.commit_pending_entry(concurrent_index, pending, prepared) == (False, prepared["file"])
            and read_json(concurrent_index) == {SONG: prepared}, "The journal inserted a tier already indexed under another key.")
    with runner(root) as pipeline:
        restored = pipeline.retry_task(half["task_id"])
    high, = restored["tracks"]
    index = read_json(root / "reports" / "library-index.json")
    require(high["status"] == "imported" and high["recovered_index"] and not library_index.load_pending_index(root)
            and set(index) == {SONG, key} and index[SONG] == json.loads(before[1])[SONG]
            and index[key]["file"] == high["library_path"] and sha256(existing) == original["sha256"]
            and high["coexisting_library_tiers"][0]["file"] == str(existing)
            and "Coexisting library tiers" in format_task_summary(restored), "Recovery changed the first tier or lost coexistence.")

    before = library_snapshot(root)
    calls = len(session.download_calls)
    with runner(root, session) as pipeline:
        for quality, index_key in ((reference, SONG), (hi_res, key)):
            session.qualities[SONG] = quality
            found, = pipeline.submit_url(url())["tracks"]
            require(found["status"] == "already_in_library" and found["index_key"] == index_key
                    and found["library_path"] == index[index_key]["file"], "Dedupe reused the wrong ALAC tier.")
    require(len(session.download_calls) == calls and library_snapshot(root) == before, "Tier-specific hits redownloaded audio.")

    # A modified file on one tier must not break verified reuse of another intact tier.
    original_bytes = existing.read_bytes()
    with existing.open("ab") as stream:
        stream.write(b"changed-other-tier")
    try:
        session.qualities[SONG] = hi_res
        with runner(root, session) as pipeline:
            intact_hi_res, = pipeline.submit_url(url())["tracks"]
        require(intact_hi_res["status"] == "already_in_library" and intact_hi_res["index_key"] == key
                and intact_hi_res["library_path"] == index[key]["file"] and len(session.download_calls) == calls,
                "A modified unrelated tier broke verified reuse of an intact coexisting tier.")
    finally:
        existing.write_bytes(original_bytes)

    distinct_id, collision_id = "910000002", "910000003"
    session.fixture(distinct_id, title=labels["title"])
    primary.unlink()
    session.fixture(collision_id, relative_path=relative, title=labels["title"])
    with runner(root, session) as pipeline:
        distinct, = pipeline.submit_url(url(distinct_id))["tracks"]
        before = library_snapshot(root)
        conflict, = pipeline.submit_url(url(collision_id))["tracks"]
    require(distinct["status"] == "imported" and distinct["metadata"]["title"] == labels["title"]
            and conflict["status"] == "needs_review" and conflict["reason"] == "destination_exists"
            and conflict["conflict_detail"] == "different_song_path_conflict"
            and conflict["existing_library_path"] == str(existing) and conflict["retained_in_staging"]
            and library_snapshot(root) == before, "A same-title track collided by title or overwrote another song.")
    return {"pcm_matches_cleaned": 2, "pcm_conflicts_retained": 2, "tier_keys": [SONG, key],
            "second_tier_recovered": True, "same_title_distinct_id": True}


def album_shared_cover_finalization_and_partial_9_of_10(root):
    album_link = f"https://music.apple.com/cn/album/{ALBUM}"

    def album(name, track_count, *, truncated=False):
        folder = scoped(root / name, root, root=root)
        folder.mkdir()
        session = FakeSession(folder)
        session.target_tracks = []
        for number in range(1, track_count + 1):
            song_id = str(910000000 + number)
            title = f"Album Track {number}"
            session.fixture(song_id, seconds=1, relative_path=Path("Shared Album", f"{number}.m4a"), title=title,
                            truncated=truncated and number == 1)
            session.target_tracks.append(TrackSpec(song_id, "cn", title=title, artist="Album Artist",
                                                   album="Shared Album", disc_number=1, track_number=number))

        def cover(path):
            scoped(path.with_name("cover.jpg"), folder / "staging", root=folder).write_bytes(b"shared album cover")

        session.extras = cover
        return folder, session

    mixed_root, session = album("mixed", 3, truncated=True)
    first_id, second_id, third_id = (track.song_id for track in session.target_tracks)
    second_reference = session.qualities[second_id]
    session.qualities[second_id] = validation.QualityReferenceError("Synthetic HTTP 503", reason="quality_lookup_failed")
    with runner(mixed_root, session) as pipeline:
        task = pipeline.submit_url(album_link)
        bad, _, good = task["tracks"]
        outcomes = [(track["status"], track.get("reason"), track.get("error_type")) for track in task["tracks"]]
        require([track["status"] for track in task["tracks"]] == ["quarantined", "retryable", "imported"],
                f"Unexpected mixed album outcomes: {outcomes}")
        staging = mixed_root / "staging" / ".tasks" / task["task_id"]
        cover = Path(good["staged_path"]).with_name("cover.jpg")
        library_cover = Path(good["library_path"]).with_name("cover.jpg")
        require(cover.is_file() and sha256(cover) == sha256(library_cover) and "cover_finalization" not in task
                and not Path(bad["quarantine_path"]).with_name("cover.jpg").exists(),
                "Mixed outcomes lost a shared cover or finalized it before retry.")
        original_cover = sha256(library_cover)
        spare = scoped(staging / "Empty Disc" / "Empty Tracks", staging, root=mixed_root)
        spare.mkdir(parents=True)

        def different_cover(path):
            scoped(path.with_name("cover.jpg"), staging, root=mixed_root).write_bytes(b"later cover")

        session.qualities[second_id] = second_reference
        session.extras = different_cover
        finished = pipeline.retry_task(task["task_id"])
    require([track["status"] for track in finished["tracks"]] == ["quarantined", "imported", "imported"]
            and session.download_calls == [first_id, third_id, second_id] and finished["stage"] == "complete"
            and finished["cover_finalization"] == [{"file": str(cover), "action": "archived_to_library"}]
            and not staging.exists() and sha256(library_cover) == original_cover,
            "Finalizing a mixed album left staging behind or overwrote the library cover.")

    for retryable, status, reason in ((False, "no_alac", "no_alac_source"),
                                       (True, "retryable", "quality_lookup_failed")):
        album_root, session = album(status, 10)
        ids = [track.song_id for track in session.target_tracks]
        missing_id = ids[-1]
        reference = session.qualities[missing_id]
        if retryable:
            session.qualities[missing_id] = validation.QualityReferenceError(
                "Synthetic HTTP 503", reason=reason, lookup_details={"lookup_stage": "link_catalog",
                                                                    "checked_regions": {"cn": 503}})
        else:
            session.qualities[missing_id] = {**reference, "selected_alac": None, "selected_media_duration_seconds": None,
                                             "selected_not_dominated_by_another_alac": False,
                                             "qualities": [{"codec": "aac", "codec_id": "audio-stereo-256", "channels": "2"}]}
        with runner(album_root, session) as pipeline:
            task = pipeline.submit_url(album_link)
            summary = format_task_summary(task)
            missing, = task["missing_tracks"]
            heading = "Retryable tracks:" if retryable else "Missing tracks (not retryable):"
            missing_line = summary.splitlines()[summary.splitlines().index(heading) + 1]
            counts = task["summary"]
            require(task["status"] == "partial" and task["stage"] == ("tracks_pending" if retryable else "complete")
                    and counts["total"] == counts["audio_total"] == 10 and counts["completed"] == counts["imported"] == 9
                    and counts["missing"] == 1 and counts["retryable"] == int(retryable)
                    and ("retry_hint" in task) == retryable and session.download_calls == ids[:-1]
                    and missing["song_id"] == missing_id and missing["status"] == status and missing["reason"] == reason
                    and missing["retryable"] is retryable and missing["disc_number"] == 1 and missing["track_number"] == 10
                    and "Completed 9/10 audio tracks" in summary and all(value in missing_line for value in
                        (f"[{status}]", "Disc 1", "Track 10", missing["artist"], missing["title"], missing_id, reason)),
                    "The album did not report its missing tenth track and retryability.")
            staged_cover = Path(task["tracks"][0]["staged_path"]).with_name("cover.jpg")
            staging = album_root / "staging" / ".tasks" / task["task_id"]
            library_cover = Path(task["tracks"][0]["library_path"]).with_name("cover.jpg")
            archived = [{"file": str(staged_cover), "action": "archived_to_library"}]
            require(library_cover.is_file() and staged_cover.exists() == retryable
                    and ("cover_finalization" in task) != retryable, "The cover did not follow album completion.")
            if not retryable:
                require(task["cover_finalization"] == archived and not staging.exists() and "Retryable tracks:" not in summary,
                        "The AAC-only track prevented cover finalization or suggested a retry.")
                continue
            require(missing["lookup_stage"] == "link_catalog" and "Lookup stage link_catalog" in missing_line
                    and "Missing tracks (not retryable):" not in summary and "Retry this task" in summary,
                    "The temporary lookup failure omitted its stage or retry command.")
            before, _ = library_snapshot(album_root)
            session.qualities[missing_id] = reference
            finished = pipeline.retry_task(task["task_id"])
        files, _ = library_snapshot(album_root)
        require(finished["status"] == "imported" and finished["stage"] == "complete"
                and finished["summary"]["completed"] == finished["summary"]["audio_total"] == 10
                and not finished["summary"]["retryable"] and finished["missing_tracks"] == []
                and "retry_hint" not in finished and session.quality_calls == [*ids, missing_id]
                and session.download_calls == ids and len(session.resolve_calls) == 1
                and finished["cover_finalization"] == archived and not staging.exists()
                and all(files[path] == digest for path, digest in before.items()),
                "Selective retry touched completed tracks or failed to finalize the album.")
    return {"mixed_album_cover_finalized_after_retry": True, "aac_only_completed": "9/10",
            "lookup_failure_completed": "9/10", "completed_after_selective_retry": "10/10"}


def late_album_artwork_and_cleanup_guards(root):
    session = FakeSession(root)
    second = "910000002"
    for song_id in (SONG, second):
        session.fixture(song_id, seconds=1, relative_path=Path("Album", song_id + ".m4a"), truncated=song_id == second)
        session.qualities[song_id]["has_artwork"] = True
    session.target_tracks = [TrackSpec(song_id, "cn") for song_id in (SONG, second)]

    def leave_second_staged(path):
        if path.stem == second:
            session.download_status = "retryable"

    session.extras = leave_second_staged
    opened = []
    with runner(root, session, folder_opener=lambda files, **kw: opened.extend(files)) as pipeline:
        task = pipeline.submit_url(f"https://music.apple.com/cn/album/{ALBUM}", open_folder=True)
        first, pending = task["tracks"]
        pipeline.open_task(task["task_id"])
    require(task["status"] == "partial" and opened == [Path(first["library_path"])] * 2
            and pending["status"] == "retryable" and any("Cover missing" in w for w in first["tag_warnings"]),
            "Partial album did not open only completed audio or note missing artwork.")
    folder = scoped(Path(pending["staged_path"]), root / "staging", root=root).parent
    covers = [scoped(folder / name, folder, root=root) for name in ("cover.jpg", "cover.png")]
    for cover in covers:
        cover.write_bytes(cover.name.encode())
    # The last track is quarantined, so only task finalization can archive late artwork.
    other = scoped(folder / "untracked.M4A", folder, root=root)
    other.touch()
    run_script(root, "validate_audio.py", "--import", pending["staged_path"], expected_code=1)
    task = load_task_record(root, task["task_id"])
    require(task["tracks"][1]["status"] == "quarantined" and task["stage"] == "complete"
            and all(p.is_file() for p in covers) and not task.get("cover_finalization"),
            "A standalone retry lost track ownership or finalized over remaining audio.")
    other.unlink()
    with runner(root) as pipeline:
        review = deepcopy(task)
        review["tracks"][1]["status"] = "needs_review"
        pipeline._finalize_task_covers(review)
        require(all(p.is_file() for p in covers), "Review without staged audio lost artwork.")
        journal = {"staged_path": pending["staged_path"], "destination": first["library_path"]}
        library_index.record_pending_index(root, journal)
        pipeline._finalize_task_covers(task)
        require(all(p.is_file() for p in covers) and not task.get("cover_finalization_error"),
                "Pending index did not block cover cleanup.")
        library_index.clear_pending_index(root, first["library_path"])
        pipeline.index_writer = fail_index
        interrupted = pipeline.retry_task(task["task_id"])
        require(interrupted.get("cover_finalization_error") and all(p.is_file() for p in covers)
                and "Cover finalization incomplete" in format_task_summary(interrupted),
                "A failed late index refresh silently discarded staged artwork.")
        pipeline.index_writer = None
        finished = pipeline.retry_task(task["task_id"])
    updated = finished["tracks"][0]
    entry = read_json(root / "reports" / "library-index.json")[SONG]
    require(len(finished["cover_finalization"]) == 2 and not any(p.exists() for p in covers)
            and updated["assets_refreshed_after_import"] and updated["assets"] == entry["assets"]
            and len(updated["assets"]["cover"]["sidecars"]) == 2 and updated["tag_warnings"] == entry["tag_warnings"]
            and not any("Cover missing" in w for w in updated["tag_warnings"])
            and not finished.get("cover_finalization_error"), "A late cover left stale receipts or index warnings.")
    return {"late_covers": 2, "standalone_recovery": True, "partial_open": True}


def cross_region_three_case_regression(root):
    song_id, unavailable_id = "910000021", "910000009"
    session = FakeSession(root)
    references, staged = {}, {}
    languages = {"cn": "zh-Hans-CN", "jp": "ja", "us": "en-US"}
    labels = {"cn": {"title": "Sample Track (Remastered 2018)", "artist": "Sample Artist", "album": "Sample Album - EP"},
              "jp": {"title": "サンプル曲 (Remastered 2018)", "artist": "サンプル歌手", "album": "サンプル盤 - EP"},
              "us": {"title": "Sample Track (Remastered 2018)", "artist": "Sample Artist US", "album": "Sample Album (US)"}}

    def link(region):
        return f"https://music.apple.com/{region}/song/{song_id}"

    for region, color in (("jp", "maroon"), ("us", "green"), ("cn", "navy")):
        source = session.fixture(song_id, spec=HI_RES, relative_path=Path(region.upper(), labels[region]["title"] + ".m4a"))
        tag_fixture(session, source, song_id, labels[region], color=color)
        references[region] = session.qualities[song_id]
        references[region].update(build_source_info(
            link_region=region, account_regions=["cn"], availability_region="cn", requested_language=languages["cn"],
            response_content_language=languages[region], returned_labels=labels[region], lookup_stage="manifest",
            lookup_checks={region: 200, "cn": 200}))
        if region != "cn":
            staged[region] = submit_staged_task(root, session, link(region))

    opened = []

    def open_in_explorer(files, *, root):
        return open_destination_folders(files, root=root, runner=lambda command, **_: opened.append(command))

    with runner(root, session, folder_opener=open_in_explorer) as pipeline:
        original, = pipeline.submit_url(link("cn"))["tracks"]
        require(original["status"] == "imported" and original["index_key"] == song_id
                and original["codec_id"] == "audio-alac-stereo-96000-24", "The CN fixture did not import at the expected tier.")
        before = library_snapshot(root)
        calls = len(session.download_calls)
        jp_receipt = None
        for region in ("jp", "us"):
            session.qualities[song_id] = references[region]
            receipt = pipeline.submit_url(link(region), open_folder=True)
            track, = receipt["tracks"]
            require(receipt["status"] == "already_in_library" and track["library_path"] == original["library_path"]
                    and track["source"]["availability_region"] == "cn" and track["source"]["returned_language"] == languages[region]
                    and track["source"]["returned_labels"] == labels[region] and track["metadata"] == labels["cn"]
                    and opened[-1].endswith(f' /select,"{original["library_path"]}"')
                    and len(session.download_calls) == calls and library_snapshot(root) == before,
                    "A cross-region submission did not open the existing CN file without a download.")
            path = task_record_path(root, receipt["task_id"])
            if region == "jp":
                jp_receipt = path, path.read_bytes()
            else:
                require(path != jp_receipt[0] and jp_receipt[0].read_bytes() == jp_receipt[1],
                        "The US hit replaced the JP receipt.")
    require(len(opened) == 2, "Each cross-region hit should open the CN file once.")

    jp_receipt = None
    opened.clear()
    with runner(root, folder_opener=open_in_explorer) as pipeline:
        for region in ("jp", "us"):
            task = staged[region]
            path = Path(task["tracks"][0]["staged_path"])
            cover, lyrics = path.with_name("cover.jpg"), path.with_suffix(".lrc")
            require(sha256(path) != original["sha256"] and cover.is_file() and lyrics.is_file(),
                    "The cross-region duplicate needs a distinct container and staged assets.")
            receipt = pipeline.retry_task(task["task_id"], open_folder=True)
            track, = receipt["tracks"]
            report = read_json(Path(track["validation_report_path"]))
            require(len(opened) == 1 and opened.pop().endswith(f' /select,"{original["library_path"]}"')
                    and pipeline.open_task(task["task_id"]) == [original["library_path"]] and len(opened) == 1,
                    "Staged reuse did not open the original library file.")
            opened.clear()
            for item in (track, report):
                require("existing_entry" not in item and item["metadata"] == labels["cn"]
                        and item["source"]["returned_labels"] == item["returned_labels"] == labels[region]
                        and item["catalog_region"] == item["link_region"] == region and item["availability_region"] == "cn"
                        and item["existing_source"] == original["source"] and item["tags"] == original["tags"]
                        and item["assets"] == original["assets"] and item["existing_edition"]
                        and item["existing_library_path"] == item["library_path"] == original["library_path"],
                        "Duplicate receipt mixed the incoming source with the archived file.")
            require(receipt["status"] == "already_in_library" and track["duplicate_cleaned"] and track["pcm_match"]
                    and track["pcm_sha256"] == track["existing_pcm_sha256"]
                    and track["source"]["returned_labels"] == labels[region]
                    and track["existing_source"]["catalog_region"] == "cn" and track["library_path"] == original["library_path"]
                    and not any(item.exists() for item in (path, cover, lyrics)) and library_snapshot(root) == before
                    and receipt["cover_finalization"] == [{"file": str(cover), "action": "cleaned_after_duplicate"}],
                    "A staged cross-region duplicate changed the CN file or left shared assets behind.")
            path = task_record_path(root, receipt["task_id"])
            if region == "jp":
                jp_receipt = path, path.read_bytes()
            else:
                require(path != jp_receipt[0] and jp_receipt[0].read_bytes() == jp_receipt[1],
                        "Finishing the staged US duplicate rewrote the staged JP receipt.")

    preview = {"title": "示例缺曲", "artist": "Fixture Artist", "album": "Fixture Album",
               "artwork_url": "https://cdn.invalid/private-preview"}
    with runner(root, session) as pipeline:
        for checks, stage, reason, status in (
                ({"us": 200, "cn": 404}, "account_catalog", "unavailable_in_account_region", "not_found"),
                ({"us": 404}, "link_catalog", "not_found_in_link_catalog", "not_found"),
                ({"us": "empty"}, "link_catalog", "not_found_in_link_catalog", "not_found"),
                *[({"us": 200, "cn": code}, "account_catalog", "quality_lookup_failed", "retryable")
                  for code in (429, 503, "timeout")]):
            has_preview = checks["us"] == 200
            source = build_source_info(link_region="us", account_regions=["cn"], requested_language=languages["cn"],
                                       response_content_language="en-US", returned_labels=preview if has_preview else None,
                                       catalog_returned=has_preview, lookup_stage=stage, lookup_checks=checks)
            details = {"checked_regions": checks, "lookup_stage": stage, "source": source}
            if has_preview:
                details["catalog_preview"] = {**preview, **source}
            exception = TrackNotFoundError if status == "not_found" else validation.QualityReferenceError
            session.qualities[unavailable_id] = exception("Synthetic lookup failure", reason=reason, lookup_details=details)
            task = pipeline.submit_url(f"https://music.apple.com/us/song/{unavailable_id}")
            track, = task["tracks"]
            require(track["status"] == status and track["reason"] == reason and track["lookup_stage"] == stage
                    and track["lookup_checks"] == checks and ("retry_hint" in task) == (status == "retryable")
                    and ("catalog_preview" in track) == has_preview and len(session.download_calls) == calls
                    and all(secret not in format_task_summary(task) + json.dumps(task) for secret in ("https://", "private-preview")),
                    "The US lookup conflated absence and temporary failure or lost its safe evidence.")
            if has_preview:
                require(track["catalog_preview"]["title"] == preview["title"]
                        and track["catalog_preview"]["returned_language"] == "en-US",
                        "The failed account check omitted the available US catalog preview.")
    require(library_snapshot(root) == before, "The cross-region regression changed the seeded library.")
    return {"predownload_library_hits": 2, "staged_pcm_duplicates_cleaned": 2, "unavailable_lookup_outcomes": 6,
            "independent_receipts": True}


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
    session.wrapper = None  # These responses should all fail before the manifest lookup.
    session.manifests = {}
    session._run = lambda coro, timeout: asyncio.run(coro)

    def expect(error_type, storefront, regions, reason, stage, checks):
        try:
            session.inspect_track_quality(SONG, storefront, "zh-Hans-CN", regions)
        except error_type as error:
            require(error.reason == reason and error.lookup_details["lookup_stage"] == stage
                    and error.lookup_details["checked_regions"] == checks, "The lookup details lost the failed region.")
            return
        raise AssertionError(f"Expected {error_type.__name__}")

    session.api.reply = 404
    expect(TrackNotFoundError, "cn", ["cn"], "not_found_in_link_catalog", "link_catalog", {"cn": 404})
    for code in (429, 503):
        session.api.reply = code
        expect(validation.QualityReferenceError, "cn", ["cn"], "quality_lookup_failed", "link_catalog", {"cn": code})
    session.api.reply = 200
    session.api.empty = True
    expect(TrackNotFoundError, "cn", ["cn"], "not_found_in_link_catalog", "link_catalog", {"cn": "empty"})
    session.api.empty = False
    session.api.unavailable = {"cn": 404, "jp": 503}
    expect(validation.QualityReferenceError, "us", ["cn", "jp"], "quality_lookup_failed", "account_catalog",
           {"us": "found", "cn": 404, "jp": 503})
    session.api.unavailable["jp"] = 404
    expect(TrackNotFoundError, "us", ["cn", "jp"], "unavailable_in_account_region", "account_catalog",
           {"us": "found", "cn": 404, "jp": 404})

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


def standalone_quality_storefront_and_language(root):
    path = make_audio(root, SONG)
    cached = write_quality(root, path, SONG, STANDARD)
    session = FakeSession(root, regions=["jp"])
    session.language = None
    session.qualities[SONG] = cached
    args = argparse.Namespace(import_files=False, fetch_quality=True, storefront="gb", language="en-GB")
    with runner(root, session, controller=FakeBackend(regions=["jp"])) as pipeline:
        record = validation._standalone_record(path, args, pipeline)
    report = read_json(root / "reports" / "quality" / f"{SONG}.json")
    require(record["status"] == "validated" and session.quality_calls == [SONG]
            and report["catalog_region"] == "gb" and report["requested_language"] == "en-GB"
            and record["source"]["account_regions"] == ["jp"] and record["source"]["catalog_region"] == "gb",
            "The standalone flags did not replace a reference from another storefront.")
    return {"standalone_storefront": "gb", "requested_language": "en-GB"}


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
    fixture = scoped(tools / "fixture.exe", tools, root=root)
    cases = [(0xC0000135, "Invalid data found"), (0xC0000005, ""), (0xC0000142, "loader"),
             (1, ""), (1, "Permission denied"), (1, "No such file or directory"), (1, "Sharing violation")]
    for tool in ("ffprobe.exe", "ffmpeg.exe"):
        # Windows may still hold an image mapping after process exit.
        directory = scoped(tools / Path(tool).stem, tools, root=root)
        directory.mkdir()
        for name in ("ffprobe.exe", "ffmpeg.exe"):
            shutil.copy2(FFMPEG_BIN / name if name == "ffprobe.exe" and tool == "ffmpeg.exe" else fixture,
                         scoped(directory / name, tools, root=root))
        for number, (code, diagnostic) in enumerate(cases):
            marker = scoped(directory / f"started-{number}", directory, root=root)
            with patch.dict(os.environ, TEST_AUDIO=str(path), TEST_MARKER=str(marker),
                            TEST_EXIT=str(code), TEST_DIAGNOSTIC=diagnostic):
                record = validation.validate_staged_file(path, root=root, ffmpeg_bin=directory, quality_data=quality)
            require(marker.is_file() and record["status"] == "retryable" and record["reason"] == "tool_unavailable"
                    and f"exit {code}" in record["error_message"] and sha256(path) == original
                    and not (root / "quarantine").exists(),
                    f"{tool} failure {code}, started={marker.is_file()}, {record.get('reason')}, {record.get('error_message')}")
    import playback_check
    entry = seed_legacy_index(root)
    with (patch.object(playback_check, "ROOT", root),
          patch.object(validation.subprocess, "run", side_effect=subprocess.TimeoutExpired("ffplay", 20)) as play):
        result = playback_check.check_entry(STANDARD_ID, entry)
        require(result.get("reason") == "tool_unavailable" and result["status"] == "retryable"
                and play.call_args.args[0][1:3] == ["-protocol_whitelist", "file,pipe"],
                "Playback timeout did not retain a retryable tool diagnosis.")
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
    for mode, regions, expected in (("tui", ["cn"], 0), ("login", ["jp"], 0), ("login", [], 1)):
        controller = FakeBackend(running=False, regions=regions)
        controller.login = lambda: 0
        acquire = controller.acquire_backend

        def restart():
            result = acquire()
            controller.owner = replacement
            return result

        with (patch.object(launch, "ROOT", root), patch.object(launch, "backend", controller),
              patch.object(controller, "acquire_backend", restart), patch.object(launch.subprocess, "call", return_value=0),
              redirect_stdout(io.StringIO()) as output):
            require(launch.main([mode]) == expected and controller.running and "stop" not in controller.calls,
                    f"{mode} stopped the wrong supervisor")
            if mode == "login":
                expected_message = "ready for jp" if regions else "No signed-in Apple Music regions"
                require(expected_message in output.getvalue(), "Login did not report the actual session regions.")
    return {"serialized": True, "replacement_preserved": True}


def redirected_unicode_cli(root):
    session = FakeSession(root)
    session.fixture()
    session.download_status = "retryable"
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(url())
    title = "♪ · → 試聴 サンプル"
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


def privacy_retry_and_cli(root):
    from pipeline_source import reference_url, submission_reference
    from music_qa import report_fields
    from task_store import missing_tracks

    pending = missing_tracks([{"song_id": SONG, "title": "https://music.apple.com/jp/private",
                               "artist": "sig=private", "status": "retryable", "reason": "Bearer private"}])
    require("private" not in json.dumps(pending) and pending[0]["retryable"], "Missing-track summary leaked private data.")
    scratch = root / "reports" / "privacy-index.json"
    library_index.save_index(scratch, {SONG: {"source": {"accessToken": "private", "media-user-token": "private",
                                                         "client_secret": "private", "title": "sig=private"}}})
    require("private" not in scratch.read_text(encoding="utf-8"), "Unsafe nested fields survived index serialization.")

    controller = FakeBackend(running=True, regions=[])
    session = FakeSession(root)
    session.fixture()
    quality = session.qualities[SONG]
    quality.update(composer="Bearer private", copyright="account_id=private", record_label="//cdn.invalid/private",
                   genre_names=["eyJfixture.test.private", "user@example.invalid"], audio_locale="https://api.invalid/private")
    require("private" not in json.dumps(report_fields(quality)), "A catalog field leaked private data.")
    for link in ("https://apple.co/fixture", "https://itunes.apple.com/jp/album/123?i=456"):
        require(reference_url(submission_reference(link)) == link, "A short-link retry lost its routing information.")
    with runner(root, session, controller=controller) as pipeline:
        task = pipeline.submit_url(f"https://music.apple.com/jp/album/{ALBUM}?i={SONG}&token=private", language="ja-JP")
        require(task["stage"] == "resolve_pending" and task["requested_language"] == "ja-JP", "Lost initial language.")
        controller.regions = ["cn"]
        session.qualities[SONG] = validation.QualityReferenceError("Bearer private", reason="quality_lookup_failed")
        pending = pipeline.retry_task(task["task_id"])
        require(pending["tracks"][0]["stage"] == "download_pending", "Missing download retry checkpoint.")
        session.qualities[SONG] = quality
        session.download_status = "retryable"
        staged = pipeline.retry_task(task["task_id"])
        source = staged["tracks"][0]["source"]
        require(staged["tracks"][0]["stage"] == "staged_pending_validation" and source["requested_language"] == "ja-JP"
                and source["catalog_region"] == "jp" and source["account_regions"] == ["cn"], "Lost retry provenance.")
    with runner(root) as pipeline:
        result = pipeline.retry_task(task["task_id"])
    require(result["status"] == "imported" and result["tracks"][0]["source"] == source, "Offline retry changed source.")
    output = run_script(root, "launch.py", "tasks") + run_script(root, "launch.py", "tasks", "--json")
    reports = "".join(path.read_text(encoding="utf-8") for path in (root / "reports").rglob("*.json"))
    require(not any(token in reports + output for token in ("://", "private", "Bearer", "example.invalid", "eyJfixture")),
            "Task, validation, index or CLI output exposed private data.")
    for script in ("music_qa.py", "validate_audio.py", "pipeline.py"):
        args = [SONG] if script == "music_qa.py" else ["run"] if script == "pipeline.py" else []
        for flag, value in (("--language", "ja_JP"), ("--storefront", "jpn")):
            if script == "pipeline.py" and flag == "--storefront":
                continue
            run_script(root, script, *args, flag, value, expected_code=2)
    run_script(root, "validate_audio.py", "--language", "ja", expected_code=2)
    return {"url_free": True, "retry_stages": 3, "cli_validation": True}


def summary_statuses(root):
    for status in ("imported", "already_in_library", "retryable", "not_found", "no_alac", "needs_review",
                   "quarantined", "failed"):
        track = {"status": status, "song_id": SONG, "artist": "サンプル歌手", "title": "サンプル曲", "album": None,
                 "metadata": {"title": "Sample Track", "artist": "Sample Artist"}, "tag_warnings": [], "source": {
                     "link_region": "jp", "account_regions": ["jp"], "availability_region": "jp",
                     "returned_labels": {"title": "サンプル曲", "artist": "サンプル歌手"}, "requested_language": "ja"}}
        if status not in ("not_found", "no_alac"):
            track["expected"] = {"sample_rate": 96000, "bit_depth": 24}
        if status in ("imported", "already_in_library"):
            track["audio"] = {"sample_rate": 44100, "bit_depth": 16, "codec": "alac"}
        if status == "quarantined":
            track["audio"] = {"sample_rate": 44100, "bit_depth": 0, "codec": "aac"}
        task = {"status": status, "task_id": "test", "task_record_path": "test.json", "tracks": [track]}
        text = format_task_summary(task)
        require("None" not in text and text.count("サンプル歌手 - サンプル曲") == 1 and "Availability region JP" in text
                and ("(measured)" in text) == ("audio" in track)
                and ("(source)" in text) == ("expected" in track and "audio" not in track)
                and (status != "quarantined" or "AAC (measured)" in text), f"Misleading summary for {status}")
    return {"statuses": 8}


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


def cover_key_and_image_structure(root):
    key = metadata_helpers.cover_source_key
    resolve = metadata_helpers.resolve_cover_target
    size = "5000x5000"
    expected = hashlib.sha256(json.dumps(
        ["amdownload-cover-v1", "https", "is-ssl.mzstatic.com", None, "/image/fixture/5000x5000bb.jpg",
         "variant=1", "jpg", size], separators=(",", ":")).encode()).hexdigest()
    variants = (
        ("K01", COVER_TEMPLATE.upper().replace("/IMAGE/FIXTURE/", "/image/fixture/")
         .replace("{W}X{H}BB.JPG?VARIANT", "{w}x{h}bb.jpg?variant"), "JPG", "5000X5000", True),
        ("K02", COVER_TEMPLATE.replace("is1-", "is203-"), "jpg", size, True),
        ("K03", COVER_TEMPLATE.replace("is1-ssl.", "is23."), "jpg", size, False),
        ("K04", COVER_TEMPLATE.replace("is1-ssl.", "a1."), "jpg", size, False),
        ("K05", COVER_TEMPLATE.replace("mzstatic.com", "mzstatic.com.invalid"), "jpg", size, False),
        ("K06", COVER_TEMPLATE.replace(".com/", ".com:443/") + "#fragment", "jpg", size, True),
        ("K07", COVER_TEMPLATE.replace(".com/", ".com:8443/"), "jpg", size, False),
        ("K08", COVER_TEMPLATE.replace("/fixture/", "/different/"), "jpg", size, False),
        ("K09", COVER_TEMPLATE.replace("variant=1", "variant=2"), "jpg", size, False),
        ("K10", COVER_TEMPLATE, "png", size, False),
        ("K11", COVER_TEMPLATE, "jpg", "1x20000", False),
    )
    for label, address, cover_format, dimensions, equivalent in variants:
        actual = key(address, cover_format, dimensions)
        require(actual is not None and (actual == expected) == equivalent, f"{label} derived the wrong key.")
    query = COVER_TEMPLATE.replace("variant=1", "a=%2F&b=2&a=1")
    require(key(query, "jpg", size) != key(query.replace("a=%2F&b=2", "b=2&a=%2F"), "jpg", size)
            and resolve(query + "#anchor", "jpg", size)["query"] == "a=%2F&b=2&a=1"
            and "#" not in resolve(query + "#anchor", "jpg", size)["target_url"], "K12 rewrote the target query.")
    require(key(COVER_TEMPLATE.replace("is1-ssl", "is1"), "jpg", size)
            == key(COVER_TEMPLATE.replace("is1-ssl", "is99"), "jpg", size), "K13 missed plain CDN shards.")
    for addr in (None, True, "", " " + COVER_TEMPLATE, COVER_TEMPLATE + " ", COVER_TEMPLATE + "\n",
                 COVER_TEMPLATE.replace("https:", "http:"), "https:///fixture", "https://user:pass@host.invalid/a",
                 "https://@host.invalid/a", "https://bad_host.invalid/a", "https://-bad.invalid/a",
                 "https://host.invalid:/a", "https://host.invalid:65536/a", "https://host.invalid:0/a",
                 "https://[2001:db8::1]extra/a", COVER_TEMPLATE.replace("/fixture/", "\\fixture/"),
                 COVER_TEMPLATE.replace("bb.jpg", "bbZjpg"), COVER_TEMPLATE.replace("{w}", "{width}")):
        require(key(addr, "jpg", size) is None, "K14 accepted an ambiguous or invalid cover address.")
    for cover_format in (None, True, [], {}, ".jpg", "", "webp", "heic", "avif"):
        require(metadata_helpers.normalize_cover_format(cover_format) is None, "K15 accepted an invalid extension.")
    for dimensions in (None, True, [], {}, "", "0001x1", "0x1", "1x20001", "20001x1", "1x1\n",
                       "１x1", "1x١", "1×1", "1 x1"):
        require(key(COVER_TEMPLATE, "jpg", dimensions) is None, "K15 accepted invalid cover dimensions.")

    mixed = COVER_TEMPLATE.replace("{w}x{h}bb.jpg", "{W}X{H}BB.JPG")
    require(key(mixed, "JPG", size) == expected and key(COVER_TEMPLATE.replace("is1-", "is-"), "jpg", size) != expected
            and resolve(mixed + "&ref=bb.jpg", "png", size)["target_url"].endswith("5000x5000bb.png?variant=1&ref=bb.jpg")
            and not key(COVER_TEMPLATE.replace("{w}", "%7Bw%7D"), "jpg", size), "K16 confused paths, queries or host families.")
    jpg = cover_fixture_bytes(root, "navy")
    png = cover_fixture_bytes(root, "red", "png")
    valid = metadata_helpers.is_valid_cover_bytes
    forged_jpeg = b"\xff\xd8\xffjunk\xff\xd9"
    png_signature, png_iend = metadata_helpers.PNG_SIGNATURE, metadata_helpers.PNG_IEND

    def chunk(name, body):
        return struct.pack(">I", len(body)) + name + body + struct.pack(">I", zlib.crc32(name + body))

    def header(width, height):
        return chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))

    idat = chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00"))
    for label, body, fmt, strict, is_valid in (
            ("I01", jpg, "JPG", True, True), ("I02", bytearray(jpg), "jpeg", True, True),
            ("I03", png, "PNG", True, True), ("I04", "<html>", "jpg", False, False),
            ("I05", b"", "jpg", True, False), ("I06", jpg[:-2], "jpg", True, False),
            ("I07", jpg + b"x", "jpg", True, False), ("I08", png, "jpg", False, False),
            ("I09", forged_jpeg, "jpg", True, False), ("I09 relaxed", forged_jpeg, "jpg", False, True),
            ("I15", b"\xff\xd8\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00\xff\xd9", "jpg", True, False),
            ("I16", png_signature + header(1, 1) + chunk(b"IDAT", b"") + png_iend, "png", False, False),
            ("I10", b"\xff\xd8\xff\xe0\x00\xffjunk\xff\xd9", "jpg", True, False),
            ("I11", png[:-1], "png", False, False), ("I11 trailing", png + b"x", "png", False, False),
            ("I12", png_signature + header(1, 1) + idat[:-1] + bytes([idat[-1] ^ 1]) + png_iend, "png", False, False),
            ("I12 boundary", png_signature + header(1, 1) + b"\x7f\xff\xff\xff" + idat[4:] + png_iend, "png", False, False),
            ("I13", png_signature + header(1, 1) + png_iend, "png", False, False),
            ("I13 order", png_signature + idat + header(1, 1) + png_iend, "png", False, False),
            ("I14", png_signature + header(0, 1) + idat + png_iend, "png", False, False),
            ("I14 area", png_signature + header(20000, 20000) + idat + png_iend, "png", False, False)):
        require(valid(body, fmt, strict_structure=strict) is is_valid, f"{label} misclassified image bytes.")
    with patch.object(metadata_helpers, "MAX_COVER_BYTES", len(jpg) - 1):
        require(not valid(jpg, "jpg", strict_structure=True), "I05 accepted an over-limit image.")
    return {"key_cases": 16, "image_cases": 16}


def cover_fixture_bytes(root, color, suffix="jpg"):
    path = root / "tmp" / f"image-{color}.{suffix}"
    ffmpeg(root, "-f", "lavfi", "-i", f"color=c={color}:s=32x32", "-frames:v", "1", "-update", "1", str(path))
    return path.read_bytes()


def cover_acquisition(data, cover_format="jpg", template=COVER_TEMPLATE):
    return {"origin": "network", "source_key_sha256": metadata_helpers.cover_source_key(template, cover_format, "5000x5000"),
            "format": cover_format, "size": "5000x5000", "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}


def embed_cover(path, data, cover_format="jpg"):
    media = MP4(path)
    image_format = MP4Cover.FORMAT_PNG if cover_format == "png" else MP4Cover.FORMAT_JPEG
    media["covr"] = [MP4Cover(data, imageformat=image_format)]
    media.save()


def cover_whitelists_and_reports(root):
    source_fields = metadata_helpers.cover_source_fields
    acquisition_fields = metadata_helpers.cover_acquisition_fields
    data = cover_fixture_bytes(root, "navy")
    acquisition = cover_acquisition(data)
    source = source_fields({**acquisition, "file": "cover.jpg"})
    private = {"coverUrl": COVER_TEMPLATE, "artwork_url": COVER_TEMPLATE, "source-url": COVER_TEMPLATE,
               "targetURL": COVER_TEMPLATE, "artworkURLTemplate": COVER_TEMPLATE}
    require(set(source) == {"file", "format", "size", "source_key_sha256", "sha256", "bytes"}
            and source_fields({**source, **private, "format": "JPG", "size": "5000X5000"}) == source,
            "S01 failed to whitelist or normalize a binding.")
    require(acquisition_fields({**acquisition, **private, "file": "cover.jpg"}) == acquisition,
            "S02 failed to whitelist an acquisition.")
    for field in ("source_key_sha256", "format", "size", "sha256", "bytes"):
        require(source_fields({k: v for k, v in source.items() if k != field}) is None
                and acquisition_fields({k: v for k, v in acquisition.items() if k != field}) is None,
                "S03 accepted a missing field.")
    for field, value in (("source_key_sha256", "F" * 64), ("sha256", "0" * 63), ("bytes", True),
                         ("bytes", 0), ("bytes", 1.0), ("bytes", metadata_helpers.MAX_COVER_BYTES + 1),
                         ("format", "gif"), ("size", "01x1")):
        require(source_fields({**source, field: value}) is None and acquisition_fields({**acquisition, field: value}) is None,
                "S04 accepted a malformed field.")
    for file in (None, [], "cover.jpeg", "cover.JPG", "cover.jpg:stream", "../cover.jpg", r"folder\cover.jpg"):
        require(source_fields({**source, "file": file}) is None, "S05 accepted an invalid cover filename.")
    require(acquisition_fields({**acquisition, "origin": ["network"]}) is None
            and acquisition_fields({k: v for k, v in acquisition.items() if k != "origin"}) is None,
            "S06 accepted an invalid acquisition origin.")
    for path in ("X:cover.jpg", r"\\server\cover.jpg", "/cover.jpg", r"\cover.jpg", "folder/../cover.jpg",
                 "1", "Artist/cover.png", "./cover.jpg", "Album/cover.jpg?private",
                 "http://private.invalid/cover.jpg", "token=secret/cover.jpg", "user@example.org/cover.jpg", "x\ncover.jpg"):
        require(acquisition_fields({**acquisition, "reused_from": path}) == acquisition,
                "S07 retained an unsafe source path.")
    relative = "Artist/Album/cover.jpg"
    require(acquisition_fields({**acquisition, "reused_from": relative})["reused_from"] == relative,
            "S08 rejected a safe source path.")
    path_keys = {r"X:\fixture\url-dir\artwork_url": False, "X:/fixture/url-dir/cover.jpg": True}
    safe = metadata_helpers.report_safe({"nested": [{**private, "exception": "public ://hidden.invalid/cover"}],
                                        "expected": path_keys, "input_url": COVER_TEMPLATE,
                                        "resolved_url": COVER_TEMPLATE, "url_type": "song", "signed_urls_saved": True})
    require(safe == {"nested": [{"exception": "public [redacted]"}], "expected": path_keys,
                     "input_url": "[redacted]", "resolved_url": "[redacted]", "url_type": "song",
                     "signed_urls_saved": False}, "S09 stripped schema or kept a URL field.")

    session = FakeSession(root)
    fixture = session.fixture()
    embed_cover(fixture, data)
    session.extras = lambda staged: staged.with_name("cover.jpg").write_bytes(data)
    session.cover_acquisitions[SONG] = {**acquisition, **private, "reused_from": COVER_TEMPLATE}
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(url())
    track, = task["tracks"]
    index = read_json(root / "reports" / "library-index.json")[SONG]
    report = read_json(Path(track["validation_report_path"]))
    require(task["status"] == "imported" and set(index) == STAGE1_INDEX_KEYS | {"cover_source"}
            and source == index["cover_source"] == track["cover_source"] == report["cover_source"]
            and track["cover_acquisition"] == report["cover_acquisition"] == acquisition
            and set(library_index.build_index_entry(index["file"], index["sha256"], index["metadata"],
                                                   index["audio"], index["validated_at_utc"], cover_source=source))
            == {"file", "sha256", "metadata", "audio", "validated_at_utc"}, "S10 changed the public index shape.")
    for persisted in (Path(track["validation_report_path"]), task_record_path(root, task["task_id"]),
                      root / "reports" / "library-index.json"):
        content = persisted.read_text(encoding="utf-8")
        require("://" not in content and not any(f'"{name}"' in content for name in private),
                "S10 wrote sensitive cover provenance.")
    safe = metadata_helpers.report_safe({"cover_acquisition": {**acquisition, "path": "private", "input_url": "secret"},
                                        "cover_source": {**source, "url_type": "secret"}, "art/coverUrl": "secret"})
    require(safe == {"cover_source": source, "cover_acquisition": acquisition}, "S11 leaked nested cover fields.")
    return {"privacy_cases": 11, "stage0_index_fields": 5, "stage1_bound_index_fields": 12}


def cover_import_journal_recovery(root):
    jpg = cover_fixture_bytes(root, "navy")
    acquired = cover_acquisition(jpg)
    copy = validation._copy_no_replace
    move = validation._move_no_replace

    def interrupted_copy(*args, **kwargs):
        copy(*args, **kwargs)
        raise KeyboardInterrupt

    def locked_lyrics(source, target):
        if source.suffix == ".lrc":
            raise PermissionError("Synthetic lyrics lock")
        move(source, target)

    for scenario in ("index-write", "sidecar-write", "copy-window", "index-acknowledgement", "missing-both"):
        case = root / scenario
        case.mkdir()
        session = FakeSession(case)
        fixture = session.fixture(seconds=1)
        embed_cover(fixture, jpg)
        session.cover_acquisitions[SONG] = acquired

        def extras(staged):
            staged.with_name("cover.jpg").write_bytes(jpg)
            if scenario == "sidecar-write":
                staged.with_suffix(".lrc").write_text("Synthetic lyrics", encoding="utf-8")

        session.extras = extras
        with runner(case, session, index_writer=fail_index if scenario == "index-write" else None) as pipeline:
            if scenario == "sidecar-write":
                with patch.object(validation, "_move_no_replace", side_effect=locked_lyrics):
                    task = pipeline.submit_url(url())
                require(task["tracks"][0]["stage"] == "sidecar_pending", "R01 did not journal the sidecar retry.")
            elif scenario == "index-write":
                task = pipeline.submit_url(url())
                require(task["tracks"][0]["stage"] == "index_pending", "R02 did not journal the index retry.")
            else:
                failure = (patch.object(validation, "_copy_no_replace", side_effect=interrupted_copy)
                           if scenario in ("copy-window", "missing-both") else
                           patch.object(library_index, "clear_pending_index", side_effect=KeyboardInterrupt))
                with failure:
                    try:
                        pipeline.submit_url(url())
                    except KeyboardInterrupt:
                        pass
                    else:
                        raise AssertionError("R03 did not interrupt the requested journal window.")
        pending = library_index.find_pending_index(case, song_id=SONG)
        path = Path(pending["destination"])
        cover = path.with_name("cover.jpg")
        staged = Path(pending["staged_path"]).with_name("cover.jpg")
        require(pending["cover_targets_before"] == {str(cover): False} and pending["cover_acquisition"] == acquired
                and cover.read_bytes() == jpg and staged.is_file(), "R04 lost the original acquisition or target snapshot.")
        saved = load_task_record(case, pending["task_id"])
        if scenario in ("copy-window", "missing-both"):
            require(pending["covers_copied"] == [] and "cover_source" not in pending,
                    "R05 failed to interrupt before the first cover journal write.")
            require(saved["tracks"][0]["cover_targets_before"] == pending["cover_targets_before"]
                    and saved["tracks"][0]["stage"] == "index_pending", "R24 missed the task copy checkpoint.")
            if scenario == "copy-window":
                library_index.clear_pending_index(case, path)
        else:
            require(pending["covers_copied"] == [str(cover)] and pending["covers_preserved"] == []
                    and pending["cover_source"]["sha256"] == acquired["sha256"],
                    "R06 lost the prepared binding or copied paths.")
        if scenario == "index-write":
            # Exercise the task checkpoint as a second recovery source.
            library_index.clear_pending_index(case, path)
            cover.unlink()
            staged.write_bytes(b"Another track replaced the shared cover before retry")
        if scenario == "index-acknowledgement":
            cover.write_bytes(b"User cover at time of the retry")
        if scenario == "missing-both":
            staged.unlink()
            cover.unlink()
        original_cover = (cover.read_bytes(), cover.stat().st_mtime_ns) if cover.exists() else None
        with runner(case) as pipeline:
            complete = pipeline.retry_task(saved["task_id"])
            again = pipeline.retry_task(saved["task_id"])
        track, = complete["tracks"]
        entry = read_json(case / "reports" / "library-index.json")[SONG]
        report = read_json(Path(track["validation_report_path"]))
        if scenario == "missing-both":
            require(track["status"] == "imported" and track["covers_copied"] == [str(cover)]
                    and cover.read_bytes() == jpg and track["cover_source"] == report["cover_source"] == entry["cover_source"]
                    and not library_index.load_pending_index(case) and not again.get("cover_finalization"),
                    "R22 did not restore a missing journaled cover from the matching atom.")
            continue
        require(track["status"] == "imported" and track["covers_copied"] == [str(cover)]
                and track["covers_preserved"] == [] and report["covers_copied"] == track["covers_copied"]
                and complete["cover_finalization"] == again["cover_finalization"]
                == [{"file": str(staged), "action": "archived_to_library"}]
                and (cover.read_bytes() == jpg if original_cover is None else
                     original_cover == (cover.read_bytes(), cover.stat().st_mtime_ns))
                and not library_index.load_pending_index(case), "R07 lost cumulative copy history or replayed a write.")
        require(all(("cover_source" in item) == (scenario != "index-acknowledgement")
                    for item in (track, entry, report)), "R08 kept an obsolete binding after index acknowledgement.")
    return {"journal_paths": 5, "recovery_cases": 10}


def cover_recovery_after_shared_staging(root):
    jpg_a, jpg_b = (cover_fixture_bytes(root, color) for color in ("navy", "red"))
    second = "910000002"
    session = FakeSession(root)
    for song_id, data in ((SONG, jpg_a), (second, jpg_b)):
        fixture = session.fixture(song_id, seconds=1, relative_path=Path("Shared Album", song_id + ".m4a"))
        embed_cover(fixture, data)
        session.cover_acquisitions[song_id] = cover_acquisition(data, template=COVER_TEMPLATE.replace("fixture", song_id))
    session.target_tracks = [TrackSpec(song_id, "cn") for song_id in (SONG, second)]
    session.download_status = "retryable"

    def leave_staged(path):
        path.with_name("cover.jpg").write_bytes(jpg_a if path.stem == SONG else jpg_b)

    session.extras = leave_staged
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(f"https://music.apple.com/cn/album/{ALBUM}")
    first, last = task["tracks"]
    staged_cover = Path(first["staged_path"]).with_name("cover.jpg")
    require(staged_cover.read_bytes() == jpg_b and first["stage"] == last["stage"] == "staged_pending_validation"
            and first["cover_acquisition"] == session.cover_acquisitions[SONG],
            "R09 did not preserve a checkpoint for the track with replaced staging artwork.")
    with runner(root) as pipeline:
        restored = pipeline.retry_task(task["task_id"])
    first, last = restored["tracks"]
    target = Path(first["library_path"]).with_name("cover.jpg")
    entries = read_json(root / "reports" / "library-index.json")
    require(restored["status"] == "imported" and target.read_bytes() == jpg_a
            and first["covers_copied"] == last["covers_preserved"] == [str(target)]
            and entries[SONG]["cover_source"]["sha256"] == first["cover_acquisition"]["sha256"]
            and "cover_source" not in entries[second] and "cover_source" not in last
            and bytes(MP4(last["library_path"])["covr"][0]) == jpg_b,
            "R10 archived the sibling's artwork or gave it the wrong binding.")
    untouched = root / "library" / "Separate" / "cover.jpg"
    untouched.parent.mkdir()
    staged_cover.parent.mkdir(parents=True)
    staged_cover.write_bytes(jpg_b)
    result = validation._transfer_plan([{"source": str(staged_cover), "target": str(untouched), "action": "copy"}],
                                       root / "library", root, cover_acquisition=first["cover_acquisition"],
                                       embedded_tags={"covr": [jpg_b]})
    require(result["pending_sidecars"] and not untouched.exists(), "R11 archived a mismatched sidecar without a matching atom.")

    def concurrent_copy(source, target, base, root, **kwargs):
        target.write_bytes(b"Existing library artwork from another writer")
        raise FileExistsError

    with patch.object(validation, "_copy_no_replace", side_effect=concurrent_copy):
        result = validation._transfer_plan([{"source": str(staged_cover), "target": str(untouched), "action": "copy"}],
                                           root / "library", root)
    require(result["covers_preserved"] == [str(untouched)] and result["covers_copied"] == [] and not result["errors"],
            "R11 marked a concurrent cover creation as its own copy.")

    lost = root / "lost-stage"
    lost.mkdir()
    session = FakeSession(lost)
    session.fixture(seconds=1)
    session.cover_acquisitions[SONG] = cover_acquisition(jpg_a)
    session.download_status = "retryable"
    with runner(lost, session) as pipeline:
        task = pipeline.submit_url(url())
        track, = task["tracks"]
        Path(track["staged_path"]).unlink()
        track.update(cover_source={**track["cover_acquisition"], "file": "cover.jpg"},
                     covers_copied=[str(untouched)], covers_preserved=[str(untouched)])
        cli.task_store.save_task_record(lost, task)
        session.qualities[SONG] = validation.QualityReferenceError("Synthetic retry lookup failure")
        task = pipeline.retry_task(task["task_id"])
    track, = task["tracks"]
    require(track["stage"] == "download_pending" and not {"cover_acquisition", "cover_source",
            "covers_copied", "covers_preserved"} & track.keys(), "R11 retained cover state for a lost staged audio file.")
    return {"recovery_cases": 3}


def delayed_cover_refresh_and_finalization_journal(root):
    jpg = cover_fixture_bytes(root, "navy")
    png = cover_fixture_bytes(root, "red", "png")
    session = FakeSession(root)
    second = "910000002"
    relative = Path("Shared Album")
    for song_id in (SONG, second):
        fixture = session.fixture(song_id, seconds=1, relative_path=relative / (song_id + ".m4a"),
                                  truncated=song_id == second)
        if song_id == SONG:
            embed_cover(fixture, jpg)
    session.cover_acquisitions[SONG] = cover_acquisition(jpg)
    session.target_tracks = [TrackSpec(song_id, "cn") for song_id in (SONG, second)]
    lib_jpg = root / "library" / relative / "cover.jpg"
    lib_jpg.parent.mkdir(parents=True)
    lib_jpg.write_bytes(jpg)

    def extras(staged):
        staged.with_name("cover.jpg").write_bytes(jpg)
        if staged.stem == second:
            session.download_status = "retryable"

    session.extras = extras
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(f"https://music.apple.com/cn/album/{ALBUM}")
    first, last = task["tracks"]
    receipt_path = Path(first["validation_report_path"])
    original = read_json(receipt_path)
    require(first["covers_preserved"] == [str(lib_jpg)] and original["cover_source"]["sha256"] == sha256(lib_jpg),
            "R12 did not bind the matching pre-existing cover.")
    lib_jpg.write_bytes(b"User-replaced artwork")
    stage_jpg = Path(last["staged_path"]).with_name("cover.jpg")
    stage_png = stage_jpg.with_suffix(".png")
    stage_png.write_bytes(png)
    with runner(root, index_writer=fail_index) as pipeline:
        failure = pipeline.retry_task(task["task_id"])
    lib_png = lib_jpg.with_suffix(".png")
    require(failure["cover_finalization_error"] == "PermissionError" and stage_jpg.exists() and stage_png.exists()
            and failure["tracks"][0]["covers_copied"] == [str(lib_png)] and lib_png.read_bytes() == png,
            "R13 lost the deferred copy when the late index refresh failed.")

    unlink = Path.unlink

    def interrupt_unlink(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path == stage_jpg:
            raise KeyboardInterrupt

    with runner(root) as pipeline, patch.object(Path, "unlink", interrupt_unlink):
        try:
            pipeline.retry_task(task["task_id"])
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("R14 did not interrupt after unlink.")
    task = load_task_record(root, task["task_id"])
    require(task["_pending_cover_finalization"] == {"file": str(stage_jpg), "action": "kept_existing_library_cover"}
            and not stage_jpg.exists() and stage_png.exists(), "R14 did not durably prepare the unlink.")
    with runner(root) as pipeline:
        finished = pipeline.retry_task(task["task_id"])
        replayed = pipeline.retry_task(task["task_id"])
    first = finished["tracks"][0]
    report = read_json(receipt_path)
    entry = read_json(root / "reports" / "library-index.json")[SONG]
    require("_pending_cover_finalization" not in finished and finished["cover_finalization"] == replayed["cover_finalization"]
            == [{"file": str(stage_jpg), "action": "kept_existing_library_cover"},
                {"file": str(stage_png), "action": "archived_to_library"}]
            and not stage_png.exists() and lib_jpg.read_bytes() == b"User-replaced artwork",
            "R15 did not finish each cover exactly once with its own action.")
    require(report["checks"] == original["checks"] and report["assets_refreshed_after_import"] and
            report["assets"] == entry["assets"] == first["assets"] and report["tag_warnings"] == entry["tag_warnings"]
            and all("cover_source" not in item for item in (report, entry, first)),
            "R16 left a stale binding or lost the original validation checks.")

    stage_png.parent.mkdir(parents=True)
    stage_png.write_bytes(png)
    foreign = root / "library" / "Other Album" / "other.m4a"
    foreign.parent.mkdir()
    shutil.copy2(first["library_path"], foreign)
    index = {SONG: entry, second: {**entry, "file": str(foreign)}}
    library_index.save_index(root / "reports" / "library-index.json", index)
    ambiguous = [first, {**first, "song_id": second, "index_key": second, "library_path": str(foreign)}]
    with runner(root) as pipeline:
        try:
            pipeline._finalize_covers_in_folder({**finished, "cover_finalization": []}, stage_png.parent, ambiguous)
        except ValueError as error:
            require("unique library directory" in str(error), "R17 failed before checking the conflicting directories.")
        else:
            raise AssertionError("R17 accepted ambiguous library ownership.")
    require(stage_png.is_file() and not foreign.with_name("cover.png").exists(), "R17 copied across library directories.")
    return {"recovery_cases": 6}


def cover_multiformat_copy_replay(root):
    images = [cover_fixture_bytes(root, "navy"), cover_fixture_bytes(root, "red"),
              cover_fixture_bytes(root, "green", "png")]
    session = FakeSession(root)
    ids = (SONG, "910000002", "910000003")
    session.target_tracks = [TrackSpec(song, "cn") for song in ids]
    for song, data, fmt in zip(ids, images, ("jpg", "jpg", "png")):
        audio = session.fixture(song, seconds=1, relative_path=Path("Url Album", song + ".m4a"))
        embed_cover(audio, data, fmt)
        session.cover_acquisitions[song] = cover_acquisition(data, fmt, COVER_TEMPLATE.replace("fixture", song))

    def defer_transfer(staged, destination, base, *, root):
        # Old callback signature and response schema. Artwork arrives after validation.
        return {"lyrics_moved": [], "covers_copied": [], "pending_sidecars": [], "errors": []}

    def stage(path):
        path.with_name("cover.jpg").write_bytes(images[1])
        path.with_name("cover.png").write_bytes(images[2])

    session.extras = stage
    copy = validation._copy_no_replace

    def stop_after_rename(*args, **kwargs):
        copy(*args, **kwargs)
        raise KeyboardInterrupt

    with runner(root, session, sidecar_transfer=defer_transfer) as pipeline:
        with patch.object(validation, "_copy_no_replace", side_effect=stop_after_rename):
            try:
                pipeline.submit_url(f"https://music.apple.com/cn/album/{ALBUM}")
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError("R18 missed the deferred copy window.")
    staged = session.staged[SONG]
    task_id = staged.parents[1].name
    task = load_task_record(root, task_id)
    first, second, third = task["tracks"]
    jpg = Path(first["library_path"]).with_name("cover.jpg")
    png = jpg.with_suffix(".png")
    require(second["_pending_cover_copy"]["file"] == str(jpg) and jpg.read_bytes() == images[1]
            and not png.exists() and first["cover_targets_before"] == {str(jpg): False}
            and third["cover_targets_before"] == {str(png): False}, "R18 persisted the wrong owner or target.")
    staged.with_name("cover.jpg").unlink()
    with runner(root) as pipeline:
        done = pipeline.retry_task()
        again = pipeline.retry_task(task_id)
    first, second, third = done["tracks"]
    require(first["covers_copied"] == [] and "cover_source" not in first and second["covers_copied"] == [str(jpg)]
            and third["covers_copied"] == [str(png)] and png.read_bytes() == images[2]
            and len(done["cover_finalization"]) == 2 and done["cover_finalization"] == again["cover_finalization"]
            and all(item["action"] == "archived_to_library" for item in done["cover_finalization"]),
            "R19 lost attribution after a late copy or claimed the wrong format.")
    for track in done["tracks"]:
        report = read_json(Path(track["validation_report_path"]))
        require(report["covers_copied"] == report["sidecars"]["covers_copied"] == track["covers_copied"]
                and report.get("cover_source") == track.get("cover_source") and "_pending_cover_copy" not in track,
                "R20 failed to refresh the receipt history.")
    staged.parent.mkdir(parents=True)
    staged.with_name("cover.jpg").write_bytes(images[2])
    jpg.unlink()
    with runner(root) as pipeline:
        replaced = pipeline.retry_task(task_id)
        require(replaced.get("cover_finalization_error") and staged.with_name("cover.jpg").is_file(),
                "R23 removed a new file at a previously finalized path.")
        done.pop("cover_finalization")
        cli.task_store.save_task_record(root, done)
        ambiguous = pipeline.retry_task(task_id)
    require(ambiguous.get("cover_finalization_error") and not jpg.exists() and staged.with_name("cover.jpg").is_file(),
            "R21 silently archived unidentifiable artwork.")
    return {"recovery_cases": 5}


def empty_task_staging_pruning(root):
    session = FakeSession(root)
    session.fixture(seconds=1, relative_path=Path("Disc 1", "Album", "test.m4a"))
    with runner(root, session) as pipeline:
        task = pipeline.submit_url(url())
    tasks_root = root / "staging" / ".tasks"
    require(task["status"] == "imported" and tasks_root.is_dir() and not (tasks_root / task["task_id"]).exists(),
            "E01 kept an empty no-cover task workspace.")

    for label, status in (("E02", "not_found"), ("E03", "no_alac"), ("E04", "already_in_library"),
                          ("E05", "failed"), ("E06", "needs_review"), ("E07", "imported"),
                          ("E08", "imported"), ("E09", "imported")):
        task = create_task_record(root)
        task.update(stage="complete", tracks=[{"song_id": SONG, "status": status, "stage": "complete"}])
        staging = tasks_root / task["task_id"]
        nested = staging / "Empty Disc" / "Tracks"
        nested.mkdir(parents=True)
        outside = root / "outside"
        if label == "E07":
            for name in (".hidden", "last.part", "copy.tmp", "unknown.file"):
                (nested / name).touch()
        if label == "E08":
            library_index.record_pending_index(root, {"staged_path": str(nested / "pending.m4a"),
                                                      "destination": str(root / "library" / "pending.m4a")})
        if label == "E09":
            outside.mkdir()
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(outside), str(nested / "junction"))
            else:
                (nested / "junction").symlink_to(outside, target_is_directory=True)
        with runner(root) as pipeline:
            pipeline._finish_attempt(task, open_folder=False)
        require(staging.exists() == (label in {"E06", "E07", "E08", "E09"}) and tasks_root.is_dir(),
                f"{label} pruned the wrong staging tree.")
        if label == "E07":
            require(len(list(nested.iterdir())) == 4, "E07 removed unrecognized files.")
        if label == "E08":
            library_index.clear_pending_index(root, root / "library" / "pending.m4a")
        if label == "E09":
            require(outside.is_dir(), "E09 followed the reparse point.")
            if os.name == "nt":
                (nested / "junction").rmdir()
            else:
                (nested / "junction").unlink()
    for flag in ("pending_sidecars", "retained_in_staging", "_pending_cover_copy", "retryable"):
        task = create_task_record(root)
        track = {"song_id": SONG, "status": "imported", "stage": "complete"}
        if flag == "retryable":
            track["status"] = flag
        else:
            track[flag] = True
        task.update(stage="complete", tracks=[track])
        nested = tasks_root / task["task_id"] / "Disc" / "Album"
        nested.mkdir(parents=True)
        with runner(root) as pipeline:
            pipeline._finish_attempt(task, open_folder=False)
        require(nested.is_dir(), f"E10 pruned a task with {flag}.")
    return {"staging_cases": 10}


CASES = (single_track_full_flow_and_open_folder, task_b_does_not_scan_leftover_task_a,
         repeated_submission_independent_records, storefront_language_and_edition_rules, non_cn_account_pipeline,
         cross_region_import_with_rich_metadata, legacy_cross_region_already_in_library,
         cross_region_failure_keeps_catalog_preview, quality_lookup_failure_retains_and_retries,
         missing_tool_retains_and_retries, corrupt_and_aac_files_quarantined,
         half_import_index_failure_and_offline_retry, sidecar_failure_reports_location_and_retries,
         interrupted_sidecar_index_acknowledgement, sidecar_refresh_and_legacy_recovery, privacy_retry_and_cli, summary_statuses,
         album_mixed_outcomes_and_selective_retry, dedupe_missing_file_reacquires_and_aac_never_hits_library,
         adversarial_index_and_staging, staged_duplicate_pcm_verification_and_tier_coexistence,
         album_shared_cover_finalization_and_partial_9_of_10, late_album_artwork_and_cleanup_guards,
         cross_region_three_case_regression, backend_ownership_and_run_lock, legacy_playback_still_works,
         launch_cli_smoke, resolve_and_not_found_outcomes, pending_recovery_rejects_changed_audio,
         interrupted_rename_recovers_offline, atomic_index_write_keeps_old_bytes,
         upstream_catalog_errors_are_classified, media_timeout_retains_staged_file, redirect_and_folder_boundaries,
         replay_requires_unchanged_index, standalone_task_ownership, standalone_quality_storefront_and_language,
         abnormal_media_exits, invalid_quality_is_retryable,
         unexpected_adapter_error_is_per_track, cross_process_lock_and_crash, supervisor_identity_guard,
         redirected_unicode_cli, cover_key_and_image_structure, cover_whitelists_and_reports,
         cover_import_journal_recovery, cover_recovery_after_shared_staging, delayed_cover_refresh_and_finalization_journal,
         cover_multiformat_copy_replay, empty_task_staging_pruning)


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
                detail = metadata_helpers.redact_message(error)
                report["cases"][case.__name__] = {"passed": False, "error": f"{type(error).__name__}: {detail}"}
        require_backend_stopped(work_dir)
        require("music_runtime" not in sys.modules and "src.api" not in sys.modules, "An offline run loaded upstream.")
        require(not any(name == "src" or name.startswith("src.") for name in sys.modules),
                "An orchestration test loaded an upstream module.")
        adapter = Path(__file__).with_name("verify_adapter.py").resolve()
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", str(adapter)],
                                capture_output=True, encoding="utf-8", timeout=180)
        boundary = json.loads(result.stdout)
        report["cases"]["pinned_adapter"] = {"passed": result.returncode == 0 and boundary["all_passed"]
                                                      and boundary["temp_removed"], "cases": boundary["cases"]}
        report["all_passed"] = all(case["passed"] for case in report["cases"].values())
    except (Exception, KeyboardInterrupt) as error:
        report["error"] = f"{type(error).__name__}: {metadata_helpers.redact_message(error)}"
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
    parser.add_argument("--work-dir", type=Path,
                        help="Isolated empty directory on the project drive (default: project tmp).")
    parser.add_argument("--keep-temp", action="store_true", help="Keep the isolated fixture directory.")
    raise SystemExit(main(parser.parse_args()))
