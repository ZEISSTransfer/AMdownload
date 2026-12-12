"""Exercise the installed pinned adapter offline, in a process separate from orchestration tests."""

import asyncio
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sys
from unittest.mock import patch

import httpx

sys.dont_write_bytecode = True

from pipeline import PipelineRunner, format_task_summary
from pipeline_source import (TrackNotFoundError, UnsupportedLinkError, UpstreamSession, guard_web_requests,
                             inspect_catalog_track)
from project_paths import FFMPEG_BIN, scoped
from task_store import task_record_path
from validate_audio import QualityReferenceError, ToolUnavailableError, _probe_audio, validate_staged_file
from verify_synthetic_library import (HI_RES, STANDARD, cleanup_work_dir, create_work_dir, ffmpeg, library_snapshot, make_audio,
                                     read_json, require, require_accepted, require_backend_stopped, write_quality)

SONG = "910000001"
HIKARI = "1444573374"
UNAVAILABLE = "910000009"
MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-alac-stereo-44100-16",NAME="ALAC",CHANNELS="2",SAMPLE-RATE=44100,BIT-DEPTH=16
#EXT-X-STREAM-INF:BANDWIDTH=980000,AVERAGE-BANDWIDTH=900000,AUDIO="audio-alac-stereo-44100-16"
media.m3u8
"""
MEDIA = """#EXTM3U
#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://fixture/c23",KEYFORMAT="com.apple.streamingkeydelivery"
#EXTINF:2,
audio.m4a
#EXT-X-ENDLIST
"""
HI_RES_MASTER = MASTER.replace("44100-16", "96000-24").replace("SAMPLE-RATE=44100,BIT-DEPTH=16",
                                                               "SAMPLE-RATE=96000,BIT-DEPTH=24")


class OfflineBackend:
    @staticmethod
    def acquire_backend():
        return False, None, {"running": True, "ready": True, "regions": ["cn"]}


class Catalog:
    mode = "ok"
    cover = b"fixture cover"

    def __init__(self):
        self.public = []
        self.regions = ["cn"]
        self.song_checks = []
        self.statuses = {}
        self.headers = {"jp": "ja", "us": "en-US"}
        self.manifest_status = 200
        self.master = MASTER

    def respond(self, request):
        host, path = request.url.host, request.url.path
        if path == "/":
            return httpx.Response(200, text="/assets/index~test.js")
        if path == "/assets/index~test.js":
            return httpx.Response(200, text="eyJfixture.test.token")
        if host in {"apple.co", "itunes.apple.com", "music.apple.com"}:
            self.public.append((host, "authorization" in request.headers))
            if host == "music.apple.com":
                return httpx.Response(200)
            dest = "https://itunes.apple.com/demo" if host == "apple.co" else f"https://music.apple.com/cn/song/{SONG}"
            if self.mode == "unsafe" and host == "itunes.apple.com":
                dest = "https://outside.invalid/path"
            return httpx.Response(302, headers={"Location": dest})
        if path == "/status":
            return httpx.Response(200, json={"code": 0, "data": {"regions": self.regions}})
        if path == "/m3u8":
            return httpx.Response(200, json={"code": 0, "data": {"m3u8": "https://cdn.invalid/master.m3u8"}})
        if path == "/master.m3u8":
            return httpx.Response(self.manifest_status, text=self.master)
        if path == "/media.m3u8":
            return httpx.Response(200, text=MEDIA)
        if path == "/cover.jpg":
            return httpx.Response(200, content=self.cover)
        if path == "/lyrics":
            return httpx.Response(200, json={"code": 0, "data": {"lyrics": "<tt><body>Fixture</body></tt>"}})
        if path == "/error":
            return httpx.Response(403)
        if path.endswith("/tracks"):
            return httpx.Response(404 if self.mode == "page_missing" else 503)
        identifier = path.split("/")[-1]
        attr = {"name": "Fixture", "artistName": "Test", "albumName": "Album", "trackNumber": 1,
                "discNumber": 1, "durationInMillis": 2000, "artwork": {"url": "https://cdn.invalid/cover.jpg"}}
        if "/songs/" in path:
            region = path.split("/")[3]
            self.song_checks.append((request.method, region, request.url.params.get("l")))
            if self.mode == "regional":
                status = self.statuses.get((request.method, region), 200)
                if status == "timeout":
                    raise TimeoutError("Synthetic availability timeout")
                if status == "empty":
                    return httpx.Response(200, json={"data": []})
                if status == "missing_relationships":
                    return httpx.Response(200, json={"data": [{"id": identifier, "attributes": attr, "relationships": None}]},
                                          headers={"Content-Language": "en-US"})
                if request.method == "HEAD" or status != 200:
                    return httpx.Response(status)
                title, artist, album_name = (("光 (Remastered 2018)", "宇多田 ヒカル", "初恋 - EP") if region == "jp"
                                             else ("Hikari (Remastered 2018)", "Hikaru Utada", "First Love - EP"))
                if identifier == UNAVAILABLE:
                    title, artist, album_name = "赤黑断龙", "Fixture Artist", "Fixture Album"
                attr.update(name=title, artistName=artist, albumName=album_name, genreNames=["J-Pop"], trackNumber=3,
                            releaseDate="2018-11-06", isrc="JPABC1800001", isAppleDigitalMaster=True, audioLocale="ja",
                            composerName="作曲者", contentRating="clean", hasLyrics=True, hasTimeSyncedLyrics=True,
                            extendedAssetUrls={"enhancedHls": "https://cdn.invalid/media.m3u8?sig=private"})
                album = {"artistName": artist, "releaseDate": "2018-11-07", "trackCount": 9, "isSingle": False,
                         "isCompilation": True, "recordLabel": "Fixture Records", "upc": "0043210123456",
                         "copyright": "© Fixture"}
                links = {"albums": {"data": [{"id": "100", "attributes": album}]}, "artists": {"data": [{"id": "123"}]}}
                headers = {"Content-Language": self.headers[region]} if region in self.headers else {}
                return httpx.Response(200, json={"data": [{"id": identifier, "attributes": attr, "relationships": links}]},
                                      headers=headers)
            attr["hasLyrics"] = identifier == "910000003"
            album = "999" if self.mode == "mixed" and identifier == SONG else "100"
            links = {"albums": {"data": [{"id": album, "attributes": {"artistName": "Test"}}]},
                     "artists": {"data": [{"id": "123"}]}}
            return httpx.Response(200, json={"data": [{"id": identifier, "attributes": attr, "relationships": links}]})
        if "/albums/" in path or "/playlists/" in path:
            if self.mode == "missing":
                return httpx.Response(404)
            if self.mode == "empty":
                return httpx.Response(200, json={"data": []})
            ids = [] if identifier == "999" else [SONG, "910000002"]
            if self.mode == "mixed" and identifier == "100":
                ids.append("910000003")
            tracks = {"data": [{"id": value, "type": "songs", "attributes": attr} for value in ids]}
            if self.mode.startswith("page_"):
                tracks["next"] = "/tracks?offset=1"
            item = {"attributes": {"name": "Collection", "curatorName": "Curator"},
                    "relationships": {"tracks": tracks, "record-labels": {}}}
            return httpx.Response(200, json={"data": [item]})
        raise AssertionError("Unexpected HTTP request")


def expect(exception, operation):
    try:
        operation()
    except exception as error:
        return error
    raise AssertionError(f"Expected {exception.__name__}")


def sessions_and_catalog(root, catalog):
    first = UpstreamSession(root=root)
    from creart import _created, it
    from src.decrypt import Decryptor
    from src.measurer import Measurer
    from src.tui.task_tree import TaskTree

    old = it(Decryptor)
    tree, meter = it(TaskTree), it(Measurer)
    require(old._wrapper is first.wrapper and first.get_account_regions() == ["cn"], "First wrapper was not used")
    with patch.object(old, "close", wraps=old.close) as closed:
        first.close()
        closed.assert_called_once()
    require(first.wrapper._client.is_closed and "src.decrypt:Decryptor" not in _created, "Client survived close")
    second = UpstreamSession(root=root)
    try:
        require(it(Decryptor) is not old and it(Decryptor)._wrapper is second.wrapper
                and it(TaskTree) is not tree and it(Measurer) is not meter and second.get_account_regions() == ["cn"],
                "A singleton survived its owning loop")
        for kind in ("album/100", "playlist/pl.fixture"):
            link = "https://music.apple.com/cn/" + kind
            for mode in ("missing", "empty", "page_missing", "page_unavailable"):
                catalog.mode = mode
                expect(TrackNotFoundError if mode in {"missing", "empty"} else QualityReferenceError,
                       lambda: second.resolve_url(link))
            catalog.mode = "ok"
            require(len(second.resolve_url(link).tracks) == 2, "Collection resolution failed")
            with patch.object(second, "_target_tracks", side_effect=IndexError):
                expect(QualityReferenceError, lambda: second.resolve_url(link))
        require(second.resolve_url("https://apple.co/demo").target_id == SONG, "Share resolution failed")
        catalog.mode = "unsafe"
        expect(UnsupportedLinkError, lambda: second.resolve_url("https://apple.co/demo"))
        require(catalog.public == [(host, False) for host in ("apple.co", "itunes.apple.com", "music.apple.com",
                                                              "apple.co", "itunes.apple.com")],
                "Share resolution sent credentials or requested an unsafe host")
        with patch.object(second.config.download, "maxSampleRate", 32000):
            try:
                second.inspect_track_quality(SONG, "cn", "en-US", ["cn"])
            except QualityReferenceError as error:
                require(error.reason == "alac_excluded_by_limits", "Limits produced misleading source evidence")
            else:
                raise AssertionError("Selection limits were ignored")
    finally:
        second.close()


def regional_catalog_provenance(root, catalog):
    catalog.mode = "regional"
    session = UpstreamSession(root=root)
    try:
        regions = session.get_account_regions()
        result = session.inspect_track_quality(SONG, "jp", "zh-Hans-CN", regions)
        cached = session.ripper._song_info_cache[SONG, "jp", "zh-Hans-CN"]
        require(session._run(session.ripper._get_song_info_cached(SONG, "jp", "zh-Hans-CN"), 5) is cached,
                "The ripper did not use the exact inspected song object.")
        require(result["catalog_region"] == "jp" and result["availability_region"] == "cn" and result["cross_region"]
                and result["lookup_checks"] == {"jp": 200, "cn": 200}
                and catalog.song_checks[-2:] == [("GET", "jp", "zh-Hans-CN"), ("HEAD", "cn", None)],
                "The real adapter did not verify availability against the account catalog.")
        require(result["requested_language"] == "zh-Hans-CN" and result["catalog_default_language"] == "ja"
                and result["catalog_language_supported"] is False and result["response_content_language"] == "ja"
                and result["returned_language"] == "ja" and result["returned_language_basis"] == "content_language"
                and result["language_fallback"] is True and session.api._catalog_content_languages[("jp", SONG)] == "ja",
                "The catalog response language was not recorded as header evidence.")
        require(result["returned_labels"]["title"] == "光 (Remastered 2018)" and result["album_artist"] == "宇多田 ヒカル"
                and result["album_id"] == "100" and result["album_release_date"] == "2018-11-07"
                and result["track_number"] == 3 and result["track_count"] == 9
                and result["edition_markers"] == ["Remastered 2018", "EP", "Compilation"]
                and result["has_artwork"] and result["has_time_synced_lyrics"] and result["is_apple_digital_master"]
                and result["upc"] == "0043210123456" and result["signed_urls_saved"] is False
                and "https://" not in json.dumps(result), "Rich catalog data was lost or leaked a URL.")

        catalog.headers["jp"] = "ja, en-US"
        unknown = session.inspect_track_quality(SONG, "jp", "en-US", regions)
        require(("jp", SONG) not in session.api._catalog_content_languages and unknown["returned_language"] is None
                and unknown["catalog_language_supported"] is True, "An invalid header reused previous language evidence.")
        catalog.headers["jp"] = "ja"

        for status, error_type, reason in ((404, TrackNotFoundError, "unavailable_in_account_region"),
                                            (429, QualityReferenceError, "quality_lookup_failed"),
                                            (503, QualityReferenceError, "quality_lookup_failed")):
            catalog.statuses[("HEAD", "cn")] = status
            error = expect(error_type, lambda: session.inspect_track_quality(SONG, "us", "zh-Hans-CN", regions))
            details = error.lookup_details
            require(error.reason == reason and details["lookup_stage"] == "account_catalog"
                    and details["checked_regions"] == {"us": 200, "cn": status}
                    and details["catalog_preview"]["title"] == "Hikari (Remastered 2018)"
                    and details["catalog_preview"]["returned_language"] == "en-US"
                    and "https://" not in json.dumps(details), "A failed account check lost its safe catalog preview.")
        catalog.statuses[("GET", "us")] = 404
        error = expect(TrackNotFoundError, lambda: session.inspect_track_quality(SONG, "us", "en-US", regions))
        require(error.reason == "not_found_in_link_catalog" and error.lookup_details["lookup_stage"] == "link_catalog"
                and error.lookup_details["checked_regions"] == {"us": 404}
                and error.lookup_details["source"]["returned_language"] is None
                and "catalog_preview" not in error.lookup_details, "Link absence reused old catalog evidence.")
        catalog.statuses[("GET", "us")] = "empty"
        error = expect(TrackNotFoundError, lambda: session.inspect_track_quality(SONG, "us", "en-US", regions))
        require(error.lookup_details["lookup_checks"] == {"us": "empty"} and not error.lookup_details["source"]["returned_labels"],
                "An empty HTTP 200 response became a successful lookup.")
        catalog.statuses[("GET", "us")] = "missing_relationships"
        error = expect(QualityReferenceError, lambda: session.inspect_track_quality(SONG, "us", "en-US", regions))
        require(error.lookup_details["lookup_checks"] == {"us": 200}
                and error.lookup_details["catalog_preview"]["title"] == "Fixture",
                "Pinned parser rejection lost the original HTTP status or safe preview.")
        catalog.statuses.clear()
        catalog.manifest_status = 503
        error = expect(QualityReferenceError, lambda: session.inspect_track_quality(SONG, "jp", "ja", regions))
        require(error.reason == "quality_lookup_failed" and error.lookup_details["lookup_stage"] == "manifest"
                and error.lookup_details["source"]["availability_region"] == "cn"
                and error.lookup_details["catalog_preview"]["title"] == "光 (Remastered 2018)",
                "The manifest failure lost the verified catalog and account evidence.")
    finally:
        session.close()
        catalog.statuses.clear()
        catalog.manifest_status = 200


def concurrent_catalog_evidence(root, catalog):
    from types import SimpleNamespace

    async def exercise():
        first = asyncio.Event()
        second = asyncio.Event()
        endpoint = f"https://amp-api.music.apple.com/v1/catalog/jp/songs/{SONG}"

        async def request(method, url, *, lang):
            if lang == "timeout":
                raise httpx.ReadTimeout("fixture")
            return httpx.Response(429 if lang == "error" else 200, request=httpx.Request(method, url),
                                  headers={"Content-Language": lang})

        async def song(identifier, region, lang):
            await api._request("GET", endpoint, lang=lang)
            if lang == "ja":
                first.set()
                await second.wait()
            else:
                second.set()
            return {"attributes": {"name": lang, "artistName": "Artist", "durationInMillis": 2000},
                    "relationships": None if lang == "ja" else {"albums": {"data": []}}}

        async def unavailable(identifier):
            raise OSError("no manifest")

        async def inspect(lang):
            if lang != "ja":
                await first.wait()
            try:
                await inspect_catalog_track(api, wrapper, SONG, "JP", lang, ["JP"], None)
            except QualityReferenceError as error:
                return error.lookup_details["catalog_preview"]

        api = SimpleNamespace(_request=request, get_song_info=song)
        wrapper = SimpleNamespace(m3u8=unavailable)
        guard_web_requests(api)
        guard_web_requests(api)
        previews = await asyncio.gather(inspect("ja"), inspect("en-US"))
        require([(p["title"], p["response_content_language"]) for p in previews] == [("ja", "ja"), ("en-US", "en-US")],
                "Concurrent queries shared a header or failed to read dictionary metadata.")
        try:
            await api._request("GET", endpoint, lang="error")
        except httpx.HTTPStatusError as error:
            require(error.response.status_code == 429 and not api._catalog_content_languages
                    and not api._catalog_song_statuses, "A rejected query retained stale evidence.")
        else:
            raise AssertionError("HTTP rejection was swallowed")
        try:
            await inspect_catalog_track(api, wrapper, SONG, "jp", "timeout", ["jp"], None)
        except QualityReferenceError as error:
            require(error.lookup_details["lookup_checks"] == {"jp": "timeout"} and "catalog_preview" not in error.lookup_details,
                    "Network failure retained stale labels or became not-found.")
        else:
            raise AssertionError("Transport timeout was swallowed")

    asyncio.run(exercise())


def standalone_music_qa_storefronts(root, catalog):
    from music_qa import inspect

    catalog.mode = "regional"
    catalog.regions = ["jp"]
    session = UpstreamSession(root=root)
    try:
        require(session.get_account_regions() == ["jp"], "The adapter discarded a non-CN wrapper session.")
        with redirect_stdout(io.StringIO()) as output:
            local = session._run(inspect(SONG, root=root), timeout=15)
            require(local["storefront"] == local["availability_region"] == "jp" and local["account_regions"] == ["jp"]
                    and local["cross_region"] is False and local["lookup_checks"] == {"jp": 200},
                    "Standalone QA did not default to the first account storefront.")
            cross = session._run(inspect(SONG, storefront="US", language="en-US", root=root), timeout=15)
        require(cross["cross_region"] is True and cross["storefront"] == "us" and cross["availability_region"] == "jp"
                and cross["lookup_checks"] == {"us": 200, "jp": 200} and cross["returned_language"] == "en-US"
                and catalog.song_checks[-2:] == [("GET", "us", "en-US"), ("HEAD", "jp", None)],
                "Standalone QA ignored an explicit storefront or skipped its account verification.")
        report = root / "reports" / "quality" / f"{SONG}.json"
        require(json.loads(report.read_text(encoding="utf-8")) == cross and json.loads(output.getvalue().splitlines()[1]) == cross
                and local["signed_urls_saved"] is cross["signed_urls_saved"] is False
                and not any(secret in output.getvalue() for secret in ("https://", "Bearer", "eyJfixture")),
                "The standalone QA output and report differed or exposed a private field.")
    finally:
        session.close()
        catalog.regions = ["cn"]


def album_boundary(root, catalog):
    from src import rip
    from src.config import Config
    from creart import it

    catalog.mode = "mixed"
    source = make_audio(root / "fixture", "910000002", seconds=2)
    session = UpstreamSession(root=root)
    config = it(Config).download
    original_write, original_text = Path.write_bytes, Path.write_text
    written = []

    def fail_cover(path, data):
        if path.name == "cover.jpg" and not written:
            written.append(path)
            raise PermissionError(13, "Synthetic cover failure", str(path))
        return original_write(path, data)

    def fail_lyrics(path, data, **kwargs):
        if path.suffix == ".ttml":
            written.append(path)
            raise PermissionError(13, "Synthetic lyrics failure", str(path))
        return original_text(path, data, **kwargs)

    async def synthetic_stream(task, timeout_sec):
        # Replace only the media stream with a clear synthetic ALAC fixture.
        # Use the real ripper's path hook, finalize, metadata and error handling.
        final, part = rip.prepare_paths("alac", task.metadata, task.playlist)
        shutil.copy2(source, part)
        await rip.run_sync(rip.finalize_and_verify, str(part), str(final), task.metadata, "alac", task.logger)

    directory = str(root / "staging" / "{album_artist}" / "{album}")
    catalog.song_checks.clear()
    with (PipelineRunner(root=root, session_factory=lambda: session, backend_controller=OfflineBackend()) as runner,
          patch.multiple(config, dirPathFormat=directory, playlistDirPathFormat=directory, saveCover=True,
                         coverFormat="jpg", streamDecrypt=True, saveLyrics=True, lyricsFormat="ttml"),
          patch.object(session.ripper, "_rip_song_stream", synthetic_stream), patch.object(Path, "write_bytes", fail_cover),
          patch.object(Path, "write_text", fail_lyrics)):
        task = runner.submit_url("https://music.apple.com/cn/album/100")
        require(catalog.song_checks == [("GET", "cn", task["requested_language"])] * 3,
                "Download did not reuse the inspected song cache entries.")
        require(config.dirPathFormat == directory, "The adapter leaked its temporary directory")
    first, second, third = task["tracks"]
    require(first.get("reason") == "download_metadata_failed" and first["status"] == "retryable"
            and "staged_path" not in first, f"Incomplete metadata was mishandled ({first.get('reason')})")
    require([p.suffix for p in written] == [".jpg", ".ttml"], "Expected two post-rename failures")
    for track, target in zip((second, third), written):
        require(track.get("reason") == "download_sidecar_error" and track["status"] == "needs_review"
                and [item["target"] for item in track["sidecar_errors"]] == [str(target)],
                f"Finalization error was lost ({track.get('reason')}, {track.get('error_type')})")
        path = scoped(Path(track["staged_path"]), root / "staging" / ".tasks" / task["task_id"], root=root)
        require(path.is_file() and not (root / "library").exists(), "Failed finalization lost or imported the audio")


def staged_aac_not_treated_as_existing_alac(root, catalog):
    from src import rip
    from src.task import Status

    catalog.mode = "ok"
    catalog.master = HI_RES_MASTER
    cover = scoped(root / "tmp" / "adapter-cover.jpg", root / "tmp", root=root)
    ffmpeg(root, "-f", "lavfi", "-i", "color=c=navy:s=32x32", "-frames:v", "1", "-update", "1", str(cover))
    old_cover, catalog.cover = catalog.cover, cover.read_bytes()
    try:
        for name, codec in (("aac", "aac"), ("wrong-tier", "alac"), ("probe-unavailable", "alac")):
            case_root = scoped(root / name, root, root=root)
            case_root.mkdir()
            bad = make_audio(case_root, SONG, seconds=2, spec=STANDARD, codec=codec, title="Fixture")
            good = make_audio(case_root, SONG, seconds=2, spec=HI_RES, title="Fixture",
                              relative_path=Path("Clear Fixture", "Selected ALAC.m4a"))
            actual = _probe_audio(bad, FFMPEG_BIN)
            require(actual["codec"] == codec and actual["sample_rate"] == STANDARD[0]
                    and (codec == "aac" or actual["bit_depth"] == STANDARD[1]), "Invalid staged guard fixture.")

            session = UpstreamSession(root=case_root)
            media_scope = session.runtime.scoped_media
            checked, planted, downloads = [], [], []

            @contextmanager
            def plant_stale(*args, **kwargs):
                with media_scope(*args, **kwargs) as paths:
                    check_exists = rip.check_song_exists

                    def check_stale(metadata, codec, playlist=None):
                        final, _ = paths(codec, metadata, playlist, create=False)
                        if not planted:
                            final.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(bad, final)
                            planted.append(final)
                        exists = check_exists(metadata, codec, playlist)
                        checked.append(exists)
                        return exists

                    with patch.object(rip, "check_song_exists", check_stale):
                        yield paths

            async def synthetic_stream(task, timeout_sec):
                # Supply clear ALAC bytes at the real ripper's streaming boundary.
                final, part = rip.prepare_paths("alac", task.metadata, task.playlist)
                require([final] == planted and (task.metadata.sample_rate, task.metadata.bit_depth) == HI_RES,
                        "The stale fixture did not occupy the exact selected ALAC path.")
                downloads.append(final)
                shutil.copy2(good, part)
                require(await rip.run_sync(rip.finalize_and_verify, str(part), str(final), task.metadata, "alac", task.logger),
                        "The real ripper could not finalize the ALAC fixture.")
                task.update_status(Status.DONE)

            directory = str(case_root / "staging" / "{album_artist}" / "{album}")
            probe_error = ToolUnavailableError("Synthetic probe failure") if name == "probe-unavailable" else None
            with (PipelineRunner(root=case_root, session_factory=lambda: session, backend_controller=OfflineBackend()) as runner,
                  patch.multiple(session.config.download, dirPathFormat=directory, playlistDirPathFormat=directory,
                                 songNameFormat="{title}", streamDecrypt=True),
                  patch.object(session.runtime, "scoped_media", plant_stale),
                  patch.object(session.runtime, "_probe_audio", wraps=_probe_audio, side_effect=probe_error) as probe,
                  patch.object(session.ripper, "_rip_song_stream", synthetic_stream)):
                task = runner.submit_url(f"https://music.apple.com/cn/song/{SONG}")
            track, = task["tracks"]
            final, = planted
            probe.assert_called_once_with(final, session.ffmpeg_bin)
            require(final == Path(track.get("staged_path", final))
                    and final.is_relative_to(case_root / "staging" / ".tasks" / task["task_id"]),
                    "The real ripper used a path outside the task's staging directory.")
            if probe_error:
                require(track["status"] == "retryable" and track["reason"] == "tool_unavailable" and "FFmpeg" in track["retry_hint"]
                        and "staged_path" not in track and not downloads and final.is_file()
                        and not (case_root / "library").exists() and not (case_root / "quarantine").exists(),
                        "An unavailable probe with no prepared path did not retain the staged file for retry.")
                continue
            require(checked == [False, False] and downloads == [final], f"The {name} guard did not download the selected tier.")
            require(track["status"] == "imported",
                    f"The {name} replacement returned {track['status']} ({track.get('reason')}, {track.get('error_type')}).")
            require(track["audio"]["codec"] == "alac" and (track["audio"]["sample_rate"], track["audio"]["bit_depth"]) == HI_RES
                    and not final.exists() and Path(track["library_path"]).is_file(),
                    "The staged AAC or wrong-tier ALAC was treated as a finished download.")
            require_accepted(read_json(Path(track["validation_report_path"])), SONG)
    finally:
        catalog.master = MASTER
        catalog.cover = old_cover


def cross_region_three_case_adapter(root, catalog):
    case_root = scoped(root / "cross-region", root, root=root)
    case_root.mkdir()
    title = "Hikari (Remastered 2018)"
    path = make_audio(case_root, HIKARI, seconds=2, spec=HI_RES, title=title,
                      relative_path=Path("CN", title + ".m4a"))
    quality = write_quality(case_root, path, HIKARI, HI_RES)
    seeded = validate_staged_file(path, root=case_root, quality_data={**quality, "title": title})
    require_accepted(seeded, HIKARI)
    require(seeded["status"] == "imported", "The CN fixture failed to import.")
    before = library_snapshot(case_root)
    catalog.mode = "regional"
    catalog.master = HI_RES_MASTER
    catalog.song_checks.clear()
    session = UpstreamSession(root=case_root)
    try:
        with (PipelineRunner(root=case_root, session_factory=lambda: session, backend_controller=OfflineBackend()) as runner,
              patch.object(session, "download_track", side_effect=AssertionError("Unexpected download")) as download):
            jp = runner.submit_url(f"https://music.apple.com/jp/song/{HIKARI}", language="zh-Hans-CN")
            jp_path = task_record_path(case_root, jp["task_id"])
            jp_before = jp_path.read_bytes()
            us = runner.submit_url(f"https://music.apple.com/us/song/{HIKARI}", language="zh-Hans-CN")
            for region, receipt, returned in (("jp", jp, "光 (Remastered 2018)"), ("us", us, title)):
                track, = receipt["tracks"]
                require(receipt["status"] == "already_in_library" and track["library_path"] == seeded["library_path"]
                        and track["audio"]["sample_rate"] == HI_RES[0] and track["audio"]["bit_depth"] == HI_RES[1]
                        and track["source"]["returned_labels"]["title"] == returned and track["metadata"]["title"] == title
                        and track["source"]["lookup_checks"] == {region: 200, "cn": 200}
                        and track["source"]["availability_region"] == "cn" and track["index_key"] == HIKARI,
                        "The real adapter missed the CN library tier or lost the regional provenance.")
            us_path = task_record_path(case_root, us["task_id"])
            require(jp_path != us_path and jp_path.read_bytes() == jp_before and read_json(jp_path) == jp and read_json(us_path) == us
                    and catalog.song_checks == [("GET", "jp", "zh-Hans-CN"), ("HEAD", "cn", None),
                                                ("GET", "us", "zh-Hans-CN"), ("HEAD", "cn", None)],
                    "The regional receipts or actual catalog requests were not independent.")
            us_before = us_path.read_bytes()

            for method, region, code, status, reason in (
                    ("HEAD", "cn", 404, "not_found", "unavailable_in_account_region"),
                    ("GET", "us", 404, "not_found", "not_found_in_link_catalog"),
                    ("GET", "us", "empty", "not_found", "not_found_in_link_catalog"),
                    ("HEAD", "cn", 429, "retryable", "quality_lookup_failed"),
                    ("HEAD", "cn", 503, "retryable", "quality_lookup_failed"),
                    ("HEAD", "cn", "timeout", "retryable", "quality_lookup_failed")):
                catalog.statuses.clear()
                catalog.statuses[method, region] = code
                receipt = runner.submit_url(f"https://music.apple.com/us/song/{UNAVAILABLE}")
                track, = receipt["tracks"]
                account_check = region == "cn"
                require(track["status"] == status and track["reason"] == reason
                        and track["lookup_stage"] == ("account_catalog" if account_check else "link_catalog")
                        and track["lookup_checks"] == ({"us": 200, "cn": code} if account_check else {"us": code})
                        and ("catalog_preview" in track) == account_check
                        and ("retry_hint" in receipt) == (status == "retryable")
                        and not any(secret in format_task_summary(receipt) + json.dumps(receipt)
                                    for secret in ("https://", "sig=private", "eyJfixture")),
                        "The real adapter lost availability distinctions, retry guidance or privacy.")
                if account_check:
                    require(track["catalog_preview"]["title"] == "赤黑断龙"
                            and track["catalog_preview"]["returned_language"] == "en-US", "The US preview was lost.")
            download.assert_not_called()
            require(jp_path.read_bytes() == jp_before and us_path.read_bytes() == us_before and library_snapshot(case_root) == before,
                    "The cross-region checks changed an existing receipt or library file.")
    finally:
        catalog.statuses.clear()
        catalog.master = MASTER


def ripper_staged_guard(root, catalog):
    from types import SimpleNamespace
    from src import rip, save
    from src.metadata import SongMetadata
    from src.task import Status

    case = scoped(root / "ripper-guard", root, root=root)
    case.mkdir()
    staging = case / "staging"
    final = make_audio(case, SONG, seconds=2, relative_path=Path("guard.m4a"))
    metadata = SongMetadata(song_id=SONG)
    session = UpstreamSession(root=case)
    runtime = session.runtime
    prepared = []
    try:
        with (runtime.scoped_media(case, on_prepared=prepared.append),
              patch.object(runtime.utils, "get_song_name_and_dir_path", return_value=("guard", staging))):
            require(not rip.check_song_exists(metadata, "alac"), "Ripper reused audio before selecting a tier.")
            metadata.set_bit_depth_and_sample_rate(STANDARD[1], STANDARD[0])
            for wrong in (None, "910000999"):
                metadata.song_id = wrong
                require(not rip.check_song_exists(metadata, "alac"), "Ripper reused a missing or incorrect song ID.")
            metadata.song_id = SONG
            failure = ToolUnavailableError("Synthetic decoder failure")
            with patch.object(runtime, "_run_media_tool", side_effect=failure):
                expect(ToolUnavailableError, lambda: rip.check_song_exists(metadata, "alac"))
                expect(ToolUnavailableError, lambda: save.ffmpeg_reencapsulate(final))
            for candidate in (None, final):
                outcome = session._download_outcome(SimpleNamespace(error=failure), candidate, Status, KeyError, ValueError)
                require(outcome.reason == "tool_unavailable" and outcome.status == "retryable" and not outcome.ok
                        and outcome.staged_path == candidate, "A media tool failure was misclassified.")
            require(not prepared and rip.check_song_exists(metadata, "alac") and prepared == [final],
                    "Verified ALAC was not the sole prepared path.")
            with final.open("r+b") as stream:
                stream.truncate(final.stat().st_size * 3 // 4)
            require(not rip.check_song_exists(metadata, "alac") and prepared == [final],
                    "The pinned adapter reused corrupt ALAC.")
        with (runtime.scoped_media(case, protected_paths={final}),
              patch.object(runtime.utils, "get_song_name_and_dir_path", return_value=("guard", staging))):
            expect(FileExistsError, lambda: rip.prepare_paths("alac", metadata))
        if os.name == "nt":
            import _winapi
            alias = staging / "alias"
            _winapi.CreateJunction(str(case), str(alias))
            with (runtime.scoped_media(case), patch.object(runtime.utils, "get_song_name_and_dir_path",
                                                            return_value=("guard", alias))):
                expect(ValueError, lambda: rip.check_song_exists(metadata, "alac"))
    finally:
        session.close()


def diagnostic_ui(root, legacy):
    import music_runtime as runtime
    from src.logger import RipLogger
    from src.mv import MVRipper
    from src.tui import log_sink
    from src.tui.legacy import LegacyConsole
    from src.url import MusicVideo
    from src.metadata import SongMetadata

    runtime.upstream.loop = asyncio.new_event_loop()
    output = io.StringIO()
    log_sink.clear()
    original_rip = MVRipper.rip
    config = runtime.it(runtime.Config)
    outside = root / "outside"

    async def simulate(shell):
        require(shell.legacy_ui == legacy, "Wrong UI mode")
        sink = LegacyConsole() if legacy else log_sink
        sink.install()
        try:
            logger = RipLogger("song", SONG).logger
            try:
                async for _ in runtime.it(runtime.WebAPI).stream_song("https://cdn.invalid/error?sig=private"):
                    pass
            except httpx.HTTPStatusError as error:
                logger.exception(f"CDN failure {error}")
            logger.error("skd://private Bearer private eyJprivate.fake.fake user@example.org password=private")
            mv = MusicVideo(url="", type="music-video", storefront="cn", id=SONG)
            with patch.object(MVRipper, "_fetch_manifest") as fetch:
                await shell.ripper.rip_music_video(mv)
                await shell.ripper.rip_track(mv, "alac")
                fetch.assert_not_called()
            metadata = SongMetadata(title="Test", disk=1, disk_total=1, track_total={1: 1}, tracknum=1)
            expect(ValueError, lambda: runtime.rip.prepare_paths("alac", metadata))
        finally:
            sink.uninstall()

    with (redirect_stdout(output), redirect_stderr(output), runtime.app_directory(),
          patch.object(runtime.upstream.InteractiveShell, "start", simulate),
          patch.object(config.download, "dirPathFormat", str(outside)), patch.object(config.mv, "saveDir", str(outside))):
        runtime.run_ui(legacy)
    lines = output.getvalue() + "\n".join(log_sink.get_lines())
    require("CDN failure" in lines and "[redacted]" in lines and "disabled" in lines,
            "Diagnostic sinks did not receive redacted errors")
    require(not any(item in lines for item in ("https://", "skd://", "private", "@example", "Traceback")),
            "Diagnostic output exposed a private field")
    require(not outside.exists() and MVRipper.rip is original_rip, "Media scope escaped or was not restored")
    if not legacy:
        require(any(level == "ERROR" and "CDN failure" in text for _, text, level in log_sink.since(0)),
                "The TUI lost its redacted ERROR alert")
    # run_ui normally runs once per process. Drop the closed UI clients for the second mode.
    from creart import _created
    for key in ("src.api:WebAPI", "src.wrapper:WrapperClient", "asyncio.events:AbstractEventLoop"):
        _created.pop(key, None)


def main():
    root = create_work_dir(None)
    previous = Path.cwd()
    report = {"all_passed": False, "cases": {}, "temp_removed": False}
    catalog = Catalog()
    transport = httpx.MockTransport(catalog.respond)
    connect = socket.socket.connect

    def local_socketpair(sock, address):
        # Windows asyncio builds its self-pipe with an ephemeral loopback pair.
        if address[0] != "127.0.0.1" or address[1] == 12340:
            raise AssertionError("Network access blocked")
        return connect(sock, address)
    try:
        (root / "tmp").mkdir()
        require_backend_stopped(root)
        with (patch.object(httpx.Client, "_init_transport", return_value=transport),
              patch.object(httpx.AsyncClient, "_init_transport", return_value=transport),
              patch.object(httpx.Client, "_transport_for_url", return_value=transport),
              patch.object(httpx.AsyncClient, "_transport_for_url", return_value=transport),
              patch.object(socket.socket, "connect", local_socketpair)):
            for name, check, arg in (("sessions_catalog_and_limits", sessions_and_catalog, catalog),
                                     ("regional_catalog_provenance", regional_catalog_provenance, catalog),
                                     ("concurrent_catalog_evidence", concurrent_catalog_evidence, catalog),
                                     ("standalone_music_qa_storefronts", standalone_music_qa_storefronts, catalog),
                                     ("album_metadata_and_sidecar", album_boundary, catalog),
                                     ("staged_aac_not_treated_as_existing_alac", staged_aac_not_treated_as_existing_alac, catalog),
                                     ("cross_region_three_case_adapter", cross_region_three_case_adapter, catalog),
                                     ("ripper_staged_guard", ripper_staged_guard, catalog),
                                     ("legacy_logging_and_scope", diagnostic_ui, True),
                                     ("tui_logging_and_scope", diagnostic_ui, False)):
                try:
                    check(root, arg)
                    report["cases"][name] = {"passed": True}
                except Exception as error:
                    from validate_audio import redact_message
                    report["cases"][name] = {"passed": False, "error": type(error).__name__,
                                             "detail": redact_message(error)[:200]}
        require_backend_stopped(root)
        report["all_passed"] = all(case["passed"] for case in report["cases"].values())
    finally:
        os.chdir(previous)
        cleanup_work_dir(root)
        report["temp_removed"] = True
    print(json.dumps(report, indent=2))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
