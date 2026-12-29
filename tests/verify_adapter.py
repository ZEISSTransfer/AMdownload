"""Exercise the installed pinned adapter offline, in a process separate from orchestration tests."""

import asyncio
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from contextvars import Context
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from mutagen.mp4 import MP4, MP4Cover

sys.dont_write_bytecode = True

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import library_index
import pipeline_source
import validate_audio as validation
from catalog_metadata import cover_source_key, is_valid_cover_bytes
from pipeline import PipelineRunner, TrackSpec, format_task_summary
from pipeline_source import (CoverContext, TrackNotFoundError, UnsupportedLinkError, UpstreamSession, guard_web_requests,
                             inspect_catalog_track)
from project_paths import APP, FFMPEG_BIN, ROOT, scoped
from task_store import load_task_record, task_record_path
from validate_audio import QualityReferenceError, ToolUnavailableError, _probe_audio, validate_staged_file
from verify_synthetic_library import (HI_RES, STANDARD, cleanup_work_dir, create_work_dir, ffmpeg, library_snapshot, make_audio,
                                     read_json, require, require_accepted, require_backend_stopped, write_quality)

SONG = "910000001"
CROSS_REGION_SONG = "910000021"
UNAVAILABLE = "910000009"
COVER_TRACKS = tuple(str(910000000 + i) for i in range(1, 11))
COVER_SIZE = "5000x5000"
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

    def __init__(self, cover):
        self.cover = cover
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
                title, artist, album_name = (("サンプル曲 (Remastered 2018)", "サンプル歌手", "サンプル盤 - EP") if region == "jp"
                                             else ("Sample Track (Remastered 2018)", "Sample Artist", "Sample Album - EP"))
                if identifier == UNAVAILABLE:
                    title, artist, album_name = "示例缺曲", "Fixture Artist", "Fixture Album"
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


def artwork_url(host="is1-ssl.mzstatic.com", image="album"):
    return f"https://{host}/art/{image}/{{w}}x{{h}}bb.jpg?fixture=private"


class CoverCatalog(Catalog):
    def __init__(self, cover):
        super().__init__(cover)
        self.artwork_enabled = False
        self.image_requests = []
        self.image_responses = {}
        self.artwork = {}
        self.albums = {}
        self.playlist = ()

    def setup(self, song_ids, *, other_album=()):
        self.artwork_enabled = True
        self.image_requests.clear()
        self.image_responses.clear()
        self.artwork.clear()
        self.statuses.clear()
        self.albums = {"100": tuple(song_ids), "200": tuple(other_album)}
        self.playlist = (*song_ids, *other_album)

    def _catalog_attributes(self, song_id, region):
        album = next(key for key, ids in self.albums.items() if song_id in ids)
        return {"name": "Fixture " + song_id, "artistName": "Test", "albumName": "Album " + album,
                "trackNumber": self.albums[album].index(song_id) + 1, "discNumber": 1, "durationInMillis": 2000,
                "artwork": {"url": self.artwork.get((region, song_id), artwork_url())}}, album

    def respond(self, request):
        path = request.url.path
        if path.startswith("/art/") or path == "/cover.jpg":
            self.image_requests.append((request.method, request.url.host, "authorization" in request.headers,
                                        "cookie" in request.headers))
            response = self.image_responses.get(path, self.cover)
            if callable(response):
                return response(request)
            return httpx.Response(200, content=response) if isinstance(response, bytes) else response
        if not self.artwork_enabled:
            return super().respond(request)
        for kind in ("songs", "albums", "playlists"):
            if f"/{kind}/" in path:
                break
        else:
            return super().respond(request)
        region, identifier = path.split("/")[3], path.rsplit("/", 1)[-1]
        if kind == "songs":
            self.song_checks.append((request.method, region, request.url.params.get("l")))
            status = self.statuses.get((request.method, region, identifier), 200)
            if request.method == "HEAD" or status != 200:
                return httpx.Response(status)
            attrs, album = self._catalog_attributes(identifier, region)
            links = {"albums": {"data": [{"id": album, "attributes": {"artistName": "Test"}}]},
                     "artists": {"data": [{"id": "123"}]}}
            return httpx.Response(200, json={"data": [{"id": identifier, "attributes": attrs, "relationships": links}]})
        ids = self.albums.get(identifier, ()) if kind == "albums" else self.playlist
        tracks = {"data": [{"id": song_id, "type": "songs", "attributes": self._catalog_attributes(song_id, region)[0]}
                           for song_id in ids]}
        item = {"attributes": {"name": "Fixture Collection", "curatorName": "Fixture Curator", "artistName": "Test"},
                "relationships": {"tracks": tracks, "record-labels": {}}}
        return httpx.Response(200, json={"data": [item]})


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
        require(result["returned_labels"]["title"] == "サンプル曲 (Remastered 2018)" and result["album_artist"] == "サンプル歌手"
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
                    and details["catalog_preview"]["title"] == "Sample Track (Remastered 2018)"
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
                and error.lookup_details["catalog_preview"]["title"] == "サンプル曲 (Remastered 2018)",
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
                         coverFormat="jpg", songNameFormat="{song_id} {title}", streamDecrypt=True,
                         saveLyrics=True, lyricsFormat="ttml"),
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
        require(track["cover_acquisition"]["sha256"] == hashlib.sha256(catalog.cover).hexdigest()
                and read_json(Path(track["validation_report_path"]))["cover_acquisition"] == track["cover_acquisition"],
                "A post-rename sidecar failure lost its actual embedded acquisition.")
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
    title = "Sample Track (Remastered 2018)"
    path = make_audio(case_root, CROSS_REGION_SONG, seconds=2, spec=HI_RES, title=title,
                      relative_path=Path("CN", title + ".m4a"))
    quality = write_quality(case_root, path, CROSS_REGION_SONG, HI_RES)
    seeded = validate_staged_file(path, root=case_root, quality_data={**quality, "title": title})
    require_accepted(seeded, CROSS_REGION_SONG)
    require(seeded["status"] == "imported", "The CN fixture failed to import.")
    before = library_snapshot(case_root)
    catalog.mode = "regional"
    catalog.master = HI_RES_MASTER
    catalog.song_checks.clear()
    session = UpstreamSession(root=case_root)
    try:
        with (PipelineRunner(root=case_root, session_factory=lambda: session, backend_controller=OfflineBackend()) as runner,
              patch.object(session, "download_track", side_effect=AssertionError("Unexpected download")) as download):
            jp = runner.submit_url(f"https://music.apple.com/jp/song/{CROSS_REGION_SONG}", language="zh-Hans-CN")
            jp_path = task_record_path(case_root, jp["task_id"])
            jp_before = jp_path.read_bytes()
            us = runner.submit_url(f"https://music.apple.com/us/song/{CROSS_REGION_SONG}", language="zh-Hans-CN")
            for region, receipt, returned in (("jp", jp, "サンプル曲 (Remastered 2018)"), ("us", us, title)):
                track, = receipt["tracks"]
                require(receipt["status"] == "already_in_library" and track["library_path"] == seeded["library_path"]
                        and track["audio"]["sample_rate"] == HI_RES[0] and track["audio"]["bit_depth"] == HI_RES[1]
                        and track["source"]["returned_labels"]["title"] == returned and track["metadata"]["title"] == title
                        and track["source"]["lookup_checks"] == {region: 200, "cn": 200}
                        and track["source"]["availability_region"] == "cn" and track["index_key"] == CROSS_REGION_SONG,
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
                    require(track["catalog_preview"]["title"] == "示例缺曲"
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


def image_path(name, cover_format="jpg"):
    return f"/art/{name}/{COVER_SIZE}bb.{cover_format}"


def _clear_audio(case):
    fixture = case / "fixture" / "staging" / "clear.m4a"
    if not fixture.is_file():
        return make_audio(case / "fixture", SONG, seconds=2, relative_path=Path("clear.m4a"))
    return fixture


@contextmanager
def artwork_pipeline(case, *, cover_format="jpg"):
    source = _clear_audio(case)
    session = UpstreamSession(root=case)
    from src import rip
    from src.task import Status

    async def synthetic_stream(task, timeout_sec):
        final, part = rip.prepare_paths("alac", task.metadata, task.playlist)
        if runner.observer:
            task.update_status(Status.DOWNLOADING)
            task.downloaded_bytes, task.total_bytes = 128, 512
            await asyncio.sleep(.35)
        shutil.copy2(source, part)
        require(await rip.run_sync(rip.finalize_and_verify, str(part), str(final), task.metadata, "alac", task.logger),
                "The real ripper could not finalize the offline artwork fixture.")
        task.update_status(Status.DONE)

    album = str(case / "staging" / "{album_artist}" / "{album}")
    playlist = str(case / "staging" / "Playlists" / "{playlistName}")
    try:
        with (PipelineRunner(root=case, session_factory=lambda: session, backend_controller=OfflineBackend()) as runner,
              patch.multiple(session.config.download, dirPathFormat=album, playlistDirPathFormat=playlist,
                             songNameFormat="{song_id}", saveCover=True, coverFormat=cover_format, coverSize=COVER_SIZE,
                             streamDecrypt=True, saveLyrics=False),
              patch.object(session.ripper, "_rip_song_stream", synthetic_stream)):
            yield runner, session
    finally:
        if not session.loop.is_closed():
            session.close()


def song_link(song_id, region="cn"):
    return f"https://music.apple.com/{region}/song/{song_id}"


def verify_cover_record(case, task, song_id, data, *, origin, action=None, bound=True, cover_format="jpg"):
    track, = [item for item in task["tracks"] if item["song_id"] == song_id]
    require(track["status"] == "imported", f"Artwork fixture track failed ({track.get('reason')}, {track.get('error_type')}).")
    path = Path(track["library_path"])
    cover, = MP4(path)["covr"]
    digest = hashlib.sha256(data).hexdigest()
    acquisition = track["cover_acquisition"]
    disk = path.with_name(f"cover.{cover_format}")
    index_file = case / "reports" / "library-index.json"
    entry = read_json(index_file)[song_id]
    validation_path = Path(track["validation_report_path"])
    report = read_json(validation_path)
    require(bytes(cover) == data and cover.imageformat == (MP4Cover.FORMAT_PNG if cover_format == "png" else MP4Cover.FORMAT_JPEG)
            and acquisition["sha256"] == digest and acquisition["bytes"] == len(data) and acquisition["origin"] == origin
            and acquisition == report["cover_acquisition"], "The adapter lost the embedded bytes, format or acquisition.")
    require(all(("cover_source" in item) == bound for item in (track, entry, report)),
            "A library cover was bound without matching disk and embedded bytes.")
    if bound:
        binding = entry["cover_source"]
        require(binding == track["cover_source"] == report["cover_source"] and binding["sha256"] == digest
                and disk.read_bytes() == data and binding["source_key_sha256"] == acquisition["source_key_sha256"],
                "The binding did not describe the embedded and archived cover.")
    if action is not None:
        require(task["cover_finalization"] == [{"file": str(Path(track["staged_path"]).with_name(disk.name)), "action": action}],
                "The adapter did not accurately record the cover finalization.")
    for artifact in (task_record_path(case, task["task_id"]), validation_path, index_file):
        contents = artifact.read_text(encoding="utf-8")
        require(all(value not in contents for value in ("://", "coverUrl", "target_url", "fixture=private")),
                "Cover transport details escaped into persistent records.")
    return disk


class GateImage(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        self.started.set()
        await self.release.wait()
        yield self.data

    async def aclose(self):
        self.closed = True


def cover_transport_and_concurrency(root, catalog):
    case = root / "cover-transport"
    case.mkdir()
    catalog.setup(COVER_TRACKS[:2])
    session = UpstreamSession(root=case)

    async def get(image="album", host="is1-ssl.mzstatic.com", *, cover_format="jpg"):
        context = CoverContext(SONG)
        token = pipeline_source._cover_context.set(context)
        try:
            data = await session.api.get_cover(artwork_url(host, image), cover_format, COVER_SIZE)
            return data, context.acquisition
        finally:
            pipeline_source._cover_context.reset(token)

    async def exercise():
        for host, origin in (("is1-ssl.mzstatic.com", "network"), ("is1-ssl.mzstatic.com", "memory_cache"),
                             ("is2-ssl.mzstatic.com", "memory_cache"), ("is1.mzstatic.com", "network"),
                             ("is8.mzstatic.com", "memory_cache"), ("a1.mzstatic.com", "network")):
            data, acquisition = await get(host=host)
            require(data == catalog.cover and acquisition["origin"] == origin, "C01–C04 merged the wrong CDN artwork.")
        require(len(catalog.image_requests) == 3, "Equivalent artwork required more than one GET per host family.")

        gate = GateImage(catalog.cover)
        catalog.image_responses[image_path("gate")] = lambda _: httpx.Response(200, stream=gate)
        leader = asyncio.create_task(get("gate"))
        await gate.started.wait()
        cancelled = asyncio.create_task(get("gate", "is2-ssl.mzstatic.com"))
        waiter = asyncio.create_task(get("gate"))
        await asyncio.sleep(0)
        cancelled.cancel()
        require(isinstance((await asyncio.gather(cancelled, return_exceptions=True))[0], asyncio.CancelledError),
                "C05 did not cancel the waiting caller.")
        gate.release.set()
        fetched, reused = await asyncio.gather(leader, waiter)
        require(fetched[1]["origin"] == "network" and reused[1]["origin"] == "memory_cache" and gate.closed
                and len(catalog.image_requests) == 4 and not session._cover_inflight, "C06 did not shield shared cover I/O.")

        gate = GateImage(catalog.cover)
        catalog.image_responses[image_path("cancel-leader")] = lambda _: httpx.Response(200, stream=gate)
        leader = asyncio.create_task(get("cancel-leader"))
        await gate.started.wait()
        waiter = asyncio.create_task(get("cancel-leader"))
        await asyncio.sleep(0)
        leader.cancel()
        errors = await asyncio.gather(leader, waiter, return_exceptions=True)
        require(all(isinstance(error, asyncio.CancelledError) for error in errors) and gate.closed
                and not session._cover_inflight, "C07 stranded a future after cancelling the leader.")

        catalog.image_responses[image_path("redirect")] = lambda _: httpx.Response(
            302, headers={"Location": image_path("hop"), "Set-Cookie": "fixture=secret"})
        catalog.image_responses[image_path("hop")] = lambda _: httpx.Response(
            307, headers={"Location": "https://cdn.invalid" + image_path("finish")})
        previous = len(catalog.image_requests)
        require((await get("redirect"))[1]["origin"] == "network"
                and len(catalog.image_requests) == previous + 3
                and all(method == "GET" and not authorization and not cookie
                        for method, _, authorization, cookie in catalog.image_requests),
                "C08 did not enforce anonymous transport at each redirect hop.")
        for location in ("http://cdn.invalid" + image_path("finish"), "https://user@cdn.invalid" + image_path("finish"),
                         "\t" + image_path("finish"), "https:///bad", "https://cdn.invalid:444" + image_path("finish")):
            catalog.image_responses[image_path("unsafe")] = lambda _, location=location: httpx.Response(
                302, headers={"Location": location})
            previous = len(catalog.image_requests)
            failure, = await asyncio.gather(get("unsafe"), return_exceptions=True)
            require(isinstance(failure, (httpx.HTTPStatusError, ValueError)) and len(catalog.image_requests) == previous + 1,
                    "C09 followed a forbidden redirect.")
        previous = len(catalog.image_requests)
        catalog.image_responses[image_path("loop")] = lambda _: httpx.Response(302, headers={"Location": image_path("loop")})
        failure, = await asyncio.gather(get("loop"), return_exceptions=True)
        require(isinstance(failure, httpx.HTTPStatusError) and len(catalog.image_requests) == previous + 6,
                "C10 did not enforce the five-hop redirect limit.")

        catalog.image_responses[image_path("bad-status")] = lambda _: httpx.Response(403)
        failure, = await asyncio.gather(get("bad-status"), return_exceptions=True)
        require(isinstance(failure, httpx.HTTPStatusError), "C11 accepted a non-success HTTP response.")
        catalog.image_responses[image_path("too-large")] = lambda _: httpx.Response(
            200, headers={"Content-Length": str(pipeline_source.MAX_COVER_BYTES + 1)}, content=b"")
        failure, = await asyncio.gather(get("too-large"), return_exceptions=True)
        require(isinstance(failure, ValueError), "C11 did not enforce the advertised size bound.")
        gate = GateImage(catalog.cover + b"excess")
        gate.release.set()
        catalog.image_responses[image_path("unbounded")] = lambda _: httpx.Response(200, stream=gate)
        with patch.object(pipeline_source, "MAX_COVER_BYTES", len(catalog.cover)):
            failure, = await asyncio.gather(get("unbounded"), return_exceptions=True)
        require(isinstance(failure, ValueError) and gate.closed, "C11 did not bound a body without a length header.")

        previous = len(catalog.image_requests)
        for _ in range(2):
            data, acquisition = await get("unsupported", cover_format="webp")
            require(data == catalog.cover and acquisition is None, "C12 recorded unsupported fallback provenance.")
        require(len(catalog.image_requests) == previous + 2 and not session.api._cover_cache,
                "C12 cached the URL fallback upstream.")
        with patch.object(session, "fetch_cover", return_value=catalog.cover):
            data, acquisition = await get("upstream-seed")
        require(data == catalog.cover and acquisition["origin"] == "memory_cache"
                and len(catalog.image_requests) == previous + 2
                and cover_source_key(artwork_url(image="upstream-seed"), "jpg", COVER_SIZE) not in session._cover_cache,
                "C12 cached or mislabeled a fetch without HTTP.")
        for invalid in ("https://127.0.0.1/art/x", "https://[::1]/art/x", "https://localhost/art/x",
                        "https://2130706433/art/x", artwork_url().replace("{w}", "{unknown}")):
            failure, = await asyncio.gather(session.api.get_cover(invalid, "jpg", COVER_SIZE), return_exceptions=True)
            require(isinstance(failure, ValueError), "C16 allowed an invalid or local destination.")
        require(len(catalog.image_requests) == previous + 2, "C16 issued a rejected request.")
        with patch.object(pipeline_source, "_COVER_CACHE_LIMIT", 2):
            await get("evict-1")
            await get("evict-2")
            await get("evict-3")
            require(len(session._cover_cache) == 2 and (await get("evict-1"))[1]["origin"] == "network",
                    "C17 retained an evicted response.")
        with patch.object(pipeline_source, "_COVER_CACHE_BYTES", len(catalog.cover) - 1):
            await get("evict-byte-limit")
            require(not session._cover_cache, "C17 ignored the memory limit.")
        outer = pipeline_source._CoverHTTPContext()
        token = pipeline_source._cover_http_context.set(outer)
        try:
            gate = GateImage(catalog.cover)
            gate.release.set()
            catalog.image_responses[image_path("short-read")] = lambda _: httpx.Response(
                200, stream=gate, headers={"Content-Length": str(len(catalog.cover) + 1)})
            failure, = await asyncio.gather(get("short-read"), return_exceptions=True)
            require(isinstance(failure, ValueError) and gate.closed and not outer.contacted
                    and pipeline_source._cover_http_context.get() is outer and not session._cover_inflight,
                    "C18 leaked a failed stream or its request context.")
        finally:
            pipeline_source._cover_http_context.reset(token)

    try:
        session._run(exercise(), timeout=15)
    finally:
        session.close()
    require(not session._cover_cache and not session._cover_inflight, "Closing the session retained its cover state.")


def cover_ripper_early_exit_and_invalid_payloads(root, catalog):
    from src import rip
    from src.exceptions import CodecNotFoundException

    case = root / "cover-early-exits"
    case.mkdir()
    catalog.setup(COVER_TRACKS[:2])
    with artwork_pipeline(case) as (_, session):
        original_extract = rip.extract_media
        for number, expected in enumerate(("missing", "codec", "already")):
            unrelated = []
            image = f"early-{number}"
            catalog.artwork["cn", SONG] = artwork_url(image=image)
            gate = GateImage(catalog.cover)
            catalog.image_responses[image_path(image)] = lambda _: httpx.Response(200, stream=gate)
            quality = session.inspect_track_quality(SONG, "cn", "en-US", ["cn"])
            track = TrackSpec(SONG, "cn", task_id=f"early-{number}")

            async def missing_manifest(*_):
                await gate.started.wait()
                unrelated.append(asyncio.create_task(asyncio.sleep(60), context=Context()))
                return None

            async def extract(*args):
                await gate.started.wait()
                if expected == "codec":
                    raise CodecNotFoundException("Synthetic unavailable codec")
                return await original_extract(*args)

            if expected == "already":
                existing = case / "staging" / ".tasks" / track.task_id / "Test" / "Album 100" / f"{SONG}.m4a"
                existing.parent.mkdir(parents=True)
                shutil.copy2(_clear_audio(case), existing)
            operation = (patch.object(session.ripper, "_get_m3u8_url", missing_manifest) if expected == "missing"
                         else patch.object(rip, "extract_media", extract))
            with operation:
                outcome = session.download_track(track, language="en-US", quality=quality)
            if unrelated:
                require(not unrelated[0].done(), "C19 interrupted an unrelated task on the same loop.")
                unrelated[0].cancel()
                session.loop.run_until_complete(asyncio.gather(*unrelated, return_exceptions=True))
            require(outcome.cover_acquisition is None and gate.closed and not session._cover_inflight
                    and not asyncio.all_tasks(session.loop), "C13–C15 did not retire an unconsumed cover task.")
            if expected == "already":
                require(outcome.ok and outcome.staged_path == existing and not existing.with_name("cover.jpg").exists(),
                        "C15 attributed an existing staged file to an unused cover.")
            else:
                require(outcome.status == "no_alac" and not outcome.staged_path, "C13–C14 changed the early track outcome.")
        catalog.artwork["cn", SONG] = artwork_url(image="timeout")
        gate = GateImage(catalog.cover)
        catalog.image_responses[image_path("timeout")] = lambda _: httpx.Response(200, stream=gate)
        quality = session.inspect_track_quality(SONG, "cn", "en-US", ["cn"])
        run = session._run
        with patch.object(session, "_run", side_effect=lambda operation, timeout: run(operation, 1)):
            outcome = session.download_track(TrackSpec(SONG, "cn", task_id="timeout"), language="en-US", quality=quality)
        require(gate.started.is_set() and gate.closed and not session._cover_inflight and not asyncio.all_tasks(session.loop)
                and not outcome.cover_acquisition and not outcome.staged_path, "C20 leaked a timed-out fetch.")
        catalog.artwork["cn", SONG] = artwork_url(image="not-embedded")
        quality = session.inspect_track_quality(SONG, "cn", "en-US", ["cn"])
        from src.metadata import SongMetadata
        original = SongMetadata.to_mutagen_tags
        with patch.object(session.config.metadata, "embedMetadata",
                          [key for key in session.config.metadata.embedMetadata if key != "cover"]):
            outcome = session.download_track(TrackSpec(SONG, "cn", task_id="no-embed"), language="en-US", quality=quality)
        require(outcome.ok and outcome.staged_path and not MP4(outcome.staged_path).get("covr")
                and outcome.cover_acquisition is None and SongMetadata.to_mutagen_tags is original,
                "C21 attributed a sidecar to an untagged audio file or leaked the tag hook.")

    bad_case = root / "cover-invalid-network"
    bad_case.mkdir()
    catalog.setup(COVER_TRACKS[:2])
    with artwork_pipeline(bad_case) as (runner, session):
        for song_id, body in zip(COVER_TRACKS[:2], (b"<html>Access denied</html>", catalog.cover[:-2])):
            catalog.artwork["cn", song_id] = artwork_url(image=song_id)
            path = image_path(song_id)
            catalog.image_responses[path] = body
            before = len(catalog.image_requests)
            bad = runner.submit_url(song_link(song_id))
            track, = bad["tracks"]
            require(track["status"] == "retryable" and "cover_acquisition" not in track and not track.get("staged_path")
                    and len(catalog.image_requests) == before + 1 and not session.api._cover_cache,
                    "Invalid network artwork entered staging or the upstream cache.")
            catalog.image_responses[path] = catalog.cover
            recovered = runner.retry_task(bad["task_id"])
            verify_cover_record(bad_case, recovered, song_id, catalog.cover, origin="network")
            require(len(catalog.image_requests) == before + 2, "An invalid response poisoned the next retry.")
    catalog.artwork_enabled = False


def cover_album_playlist_and_shared_staging(root, catalog):
    first, second = COVER_TRACKS[:2]
    different = image_fixture(root, "red")
    for mode in ("same-album", "track-artwork", "playlist-artwork"):
        case = root / mode
        case.mkdir()
        if mode == "playlist-artwork":
            catalog.setup((first,), other_album=(second,))
        else:
            catalog.setup((first, second))
        catalog.artwork["cn", second] = (artwork_url("is2-ssl.mzstatic.com") if mode == "same-album"
                                         else artwork_url(image="other"))
        catalog.image_responses[image_path("other")] = different
        link = "https://music.apple.com/cn/" + ("playlist/pl.fixture" if mode == "playlist-artwork" else "album/100")

        def defer_audio(path, **kwargs):
            return {"file": str(path), "status": "retryable", "stage": "staged_pending_validation",
                    "retained_in_staging": True, "passed": False, "reason": "synthetic_deferred_validation"}

        with artwork_pipeline(case) as (runner, _):
            if mode == "same-album":
                from cli_ui.model import Observer
                events, covers = [], []
                runner.observer = Observer(events.append, covers.append)
            if mode == "track-artwork":
                with patch.object(validation, "validate_staged_file", side_effect=defer_audio):
                    partial = runner.submit_url(link)
                a, b = partial["tracks"]
                staged = Path(a["staged_path"])
                require(staged.parent == Path(b["staged_path"]).parent and staged.with_name("cover.jpg").read_bytes() == different
                        and bytes(MP4(staged)["covr"][0]) == catalog.cover,
                        "L01 did not exercise different track artwork in shared staging.")
                task = runner.retry_task(partial["task_id"])
            else:
                task = runner.submit_url(link)
        same = mode == "same-album"
        if same:
            samples = {e.index for e in events if e.phase == "Downloading" and (e.received, e.total) == (128, 512)}
            require(samples == {0, 1} and covers == [catalog.cover, catalog.cover]
                    and [e.phase for e in events].count("Verifying and importing") == 2
                    and events[-1].phase == "Saving results", "Missing offline UI observations.")
        library_cover = verify_cover_record(case, task, first, catalog.cover, origin="network")
        other_cover = verify_cover_record(case, task, second, catalog.cover if same else different,
                                          origin="memory_cache" if same else "network", bound=same)
        require(library_cover == other_cover and library_cover.read_bytes() == catalog.cover
                and len(catalog.image_requests) == (1 if same else 2),
                "L02 copied a sibling track or playlist album over the existing artwork.")
        if mode == "playlist-artwork":
            require(library_cover.parent.parent.name == "Playlists", "L02 did not exercise a shared playlist directory.")
    catalog.artwork_enabled = False


def _restart_cover_process(case, *, retry_task_id=None):
    command = [sys.executable, "-X", "utf8", "-B", str(Path(__file__).resolve()), "--cover-restart-fixture", str(case)]
    if retry_task_id is not None:
        command.append(retry_task_id)
    result = subprocess.run(command, cwd=ROOT, text=True, encoding="utf-8", capture_output=True, timeout=60)
    detail = validation.redact_message(result.stderr.strip().splitlines()[-1]) if result.stderr.strip() else ""
    require(result.returncode == 0, f"The offline restart process exited with code {result.returncode}. {detail}")
    observation = json.loads(result.stdout)
    return load_task_record(case, observation["task_id"]), observation["image_gets"]


def _restart_cover_child(case, retry_task_id=None):
    path = scoped(case, ROOT / "tmp", root=ROOT)
    require(path == case and case.parent.name.startswith("synthetic-library-")
            and case.name in {"cover-restart", "cover-partial-retry"} and case.is_dir(),
            "The restart fixture is outside the isolated test directory.")
    catalog = CoverCatalog((case / "fixture" / "artwork.jpg").read_bytes())
    first, second = COVER_TRACKS[:2]
    catalog.setup(COVER_TRACKS if retry_task_id is not None else (first, second))
    catalog.artwork["cn", second] = artwork_url("is2-ssl.mzstatic.com")
    with offline_adapter_environment(case, catalog), artwork_pipeline(case) as (runner, _):
        task = runner.retry_task(retry_task_id) if retry_task_id is not None else runner.submit_url(song_link(second))
    print(json.dumps({"task_id": task["task_id"], "image_gets": len(catalog.image_requests)}))
    return 0


def cover_reuse_across_processes(root, catalog):
    first, second = COVER_TRACKS[:2]
    for name in ("cover-restart", "cover-partial-retry"):
        case = root / name
        case.mkdir()
        is_album = name == "cover-partial-retry"
        catalog.setup(COVER_TRACKS if is_album else (first, second))
        if is_album:
            catalog.statuses["GET", "cn", COVER_TRACKS[-1]] = 503
        with artwork_pipeline(case) as (runner, _):
            seed = runner.submit_url("https://music.apple.com/cn/album/100" if is_album else song_link(first))
        cover = verify_cover_record(case, seed, first, catalog.cover, origin="network")
        require(len(catalog.image_requests) == 1 and seed["summary"]["completed"] == (9 if is_album else 1)
                and seed["status"] == ("partial" if is_album else "imported"),
                "L03 did not seed the restart fixture from real adapter output.")
        (case / "fixture" / "artwork.jpg").write_bytes(catalog.cover)
        files = list((case / "library").rglob("*.m4a")) + [cover]
        prior = {path: (validation.digest(path), path.stat().st_mtime_ns) for path in files}
        task, gets = _restart_cover_process(case, retry_task_id=seed["task_id"] if is_album else None)
        appended = COVER_TRACKS[-1] if is_album else second
        verify_cover_record(case, task, appended, catalog.cover, origin="library_reused",
                            action="archived_to_library" if is_album else "kept_existing_library_cover")
        track, = [item for item in task["tracks"] if item["song_id"] == appended]
        require(gets == 0 and task["summary"]["completed"] == (10 if is_album else 1)
                and track["cover_acquisition"]["reused_from"] == cover.relative_to(case / "library").as_posix()
                and all((validation.digest(path), path.stat().st_mtime_ns) == state for path, state in prior.items()),
                "L04–L05 fetched artwork after restart or changed an existing library file.")
    catalog.artwork_enabled = False


def cover_reuse_across_regions_and_local_damage(root, catalog):
    first, second, third, last = COVER_TRACKS[:4]
    different = image_fixture(root, "red")
    case = root / "cover-regions"
    case.mkdir()
    catalog.setup((first, second, third, last))
    catalog.artwork["jp", second] = artwork_url("is2-ssl.mzstatic.com")
    catalog.artwork["us", third] = artwork_url(image="other")
    catalog.image_responses[image_path("other")] = different
    with artwork_pipeline(case) as (runner, _):
        seed = runner.submit_url(song_link(first))
    cover = verify_cover_record(case, seed, first, catalog.cover, origin="network")
    original = (validation.digest(cover), cover.stat().st_mtime_ns)
    catalog.image_requests.clear()
    with artwork_pipeline(case) as (runner, session):
        reused = runner.submit_url(song_link(second, "jp"))
        verify_cover_record(case, reused, second, catalog.cover, origin="library_reused", action="kept_existing_library_cover")
        require(not catalog.image_requests and reused["tracks"][0]["source"]["catalog_region"] == "jp",
                "L06 fetched equivalent artwork in the second storefront.")
        distinct = runner.submit_url(song_link(third, "us"))
        verify_cover_record(case, distinct, third, different, origin="network", bound=False, action="kept_existing_library_cover")
        require(len(catalog.image_requests) == 1 and (validation.digest(cover), cover.stat().st_mtime_ns) == original,
                "L07 overwrote the regional cover or reused a different cover source.")
        cover.write_bytes(different)
        session.api._cover_cache[artwork_url().replace("{w}x{h}", COVER_SIZE)] = different
        restored = session._run(session.api.get_cover(artwork_url(), "jpg", COVER_SIZE), timeout=10)
        require(restored == catalog.cover and len(catalog.image_requests) == 2,
                "L19 reused a tampered disk image or the stale upstream URL cache.")
        # Exercise removal independently from a fresh verified disk hit.
        cover.write_bytes(catalog.cover)
        session._cover_cache.clear()
        local = session._run(session.api.get_cover(artwork_url(), "jpg", COVER_SIZE), timeout=10)
        require(local == catalog.cover and len(catalog.image_requests) == 2 and not session._cover_cache,
                "L19 failed to revalidate a restored disk image.")
        cover.unlink()
        repaired = runner.submit_url(song_link(last))
        verify_cover_record(case, repaired, last, catalog.cover, origin="network", action="archived_to_library")
        require(len(catalog.image_requests) == 3, "L08 served a per-session library hit after the disk cover was removed.")

    png = image_fixture(root, "green", "png")
    changed = bytearray(catalog.cover)
    # Alter quantization values, keeping all segment lengths and markers intact.
    start = changed.index(b"\xff\xdb") + 5
    for offset in range(start, start + 25):
        changed[offset] = changed[offset] % 255 + 1
    require(is_valid_cover_bytes(changed, "jpg")
            and sum(a != b for a, b in zip(changed, catalog.cover)) == 25, "Invalid exact-difference fixture.")
    for name, damaged, good, cover_format in (
            ("user-cover", different, catalog.cover, "jpg"),
            ("25-byte-difference", bytes(changed), catalog.cover, "jpg"),
            ("jpeg-truncation", catalog.cover[:-2], catalog.cover, "jpg"),
            ("jpeg-trailing-data", catalog.cover + b"unrelated trailing data", catalog.cover, "jpg"),
            ("png-truncation", png[:-1], png, "png"),
            ("png-with-jpeg-extension", png, catalog.cover, "jpg")):
        case = root / name
        case.mkdir()
        catalog.setup((first, second))
        catalog.image_responses[image_path("album", cover_format)] = good
        with artwork_pipeline(case, cover_format=cover_format) as (runner, _):
            seed = runner.submit_url(song_link(first))
        cover = verify_cover_record(case, seed, first, good, origin="network", cover_format=cover_format)
        cover.write_bytes(damaged)
        mtime = cover.stat().st_mtime_ns
        catalog.image_requests.clear()
        with artwork_pipeline(case, cover_format=cover_format) as (runner, _):
            task = runner.submit_url(song_link(second))
        verify_cover_record(case, task, second, good, origin="network", cover_format=cover_format, bound=False,
                            action="kept_existing_library_cover")
        require(len(catalog.image_requests) == 1 and cover.read_bytes() == damaged and cover.stat().st_mtime_ns == mtime,
                f"L09–L14 overwrote the existing {name} cover or used its bytes in new audio.")
    catalog.artwork_enabled = False


def cover_legacy_index_and_file_boundaries(root, catalog):
    first, second = COVER_TRACKS[:2]
    for legacy in ("stage0", "stage1"):
        case = root / ("cover-legacy-" + legacy)
        case.mkdir()
        catalog.setup((first, second))
        with artwork_pipeline(case) as (runner, _):
            seed = runner.submit_url(song_link(first))
        cover = verify_cover_record(case, seed, first, catalog.cover, origin="network")
        index_path = case / "reports" / "library-index.json"
        index = library_index.load_index(index_path)
        entry = index[first]
        entry.pop("cover_source")
        if legacy == "stage0":
            index[first] = {key: entry[key] for key in ("file", "sha256", "metadata", "audio", "validated_at_utc")}
        library_index.save_index(index_path, index)
        before = cover.stat().st_mtime_ns
        catalog.image_requests.clear()
        with artwork_pipeline(case) as (runner, _):
            task = runner.submit_url(song_link(second))
        verify_cover_record(case, task, second, catalog.cover, origin="network", action="kept_existing_library_cover")
        require(len(catalog.image_requests) == 1 and library_index.load_index(index_path)[first] == index[first]
                and cover.stat().st_mtime_ns == before, "L15 treated a legacy index entry as a trusted binding.")

    case = root / "cover-scope"
    library = case / "library"
    cover = library / "Safe Album" / "cover.jpg"
    cover.parent.mkdir(parents=True)
    cover.write_bytes(catalog.cover)
    source = {"source_key_sha256": cover_source_key(artwork_url(), "jpg", COVER_SIZE), "format": "jpg",
              "size": COVER_SIZE, "sha256": validation.digest(cover), "bytes": len(catalog.cover), "file": "cover.jpg"}

    def candidate(album, song_id=None):
        path = album / "track.m4a"
        if song_id:
            fixture = make_audio(case, song_id, seconds=1)
            media = MP4(fixture)
            media["covr"] = [MP4Cover(catalog.cover)]
            media.save()
            shutil.copy2(fixture, path)
        return {"file": str(album / "track.m4a"), "metadata": {"title": "Fixture", "artist": "Test", "album": "Album"},
                "validated_at_utc": "2000-01-01T00:00:00Z", "sha256": validation.digest(path) if song_id else "0" * 64,
                "cover_source": source}

    outside = case / "outside"
    outside.mkdir()
    (outside / "cover.jpg").write_bytes(catalog.cover)
    hardlink = library / "Hardlink" / "cover.jpg"
    hardlink.parent.mkdir()
    os.link(outside / "cover.jpg", hardlink)
    alias = library / "Junction"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(alias))
    else:
        alias.symlink_to(outside, target_is_directory=True)
    symlink = library / "Symlink" / "cover.jpg"
    symlink.parent.mkdir()
    try:
        symlink.symlink_to(cover)
        symlink_supported = True
    except OSError as error:
        if getattr(error, "winerror", None) not in (5, 1314):
            raise
        symlink_supported = False
    options = {"root": case, "expected_format": "jpg", "expected_sha256": source["sha256"], "expected_bytes": source["bytes"]}
    try:
        entries = {"1": candidate(library / "Missing"), "2": candidate(outside), "3": candidate(alias),
                   "4": candidate(hardlink.parent, "4"), "5": candidate(symlink.parent, "5"), "6": candidate(cover.parent, "6"),
                   "invalid": candidate(cover.parent), 0: candidate(cover.parent)}
        verified = library_index.find_verified_cover(entries, source["source_key_sha256"], "JPG", COVER_SIZE,
                                                      library_root=library)
        require(verified[0] == catalog.cover and verified[1]["reused_from"] == "Safe Album/cover.jpg",
                "L16 stopped on an unsafe first candidate or used artwork outside the library.")
        library_index.save_index(case / "reports" / "library-index.json", entries)
        catalog.image_requests.clear()
        session = UpstreamSession(root=case)
        try:
            context = CoverContext(SONG)
            token = pipeline_source._cover_context.set(context)
            try:
                data = session._run(session.api.get_cover(artwork_url(), "jpg", COVER_SIZE), timeout=10)
            finally:
                pipeline_source._cover_context.reset(token)
            require(data == catalog.cover and context.acquisition["reused_from"] == "Safe Album/cover.jpg"
                    and not catalog.image_requests, "L16 did not reuse the later verified candidate in the adapter.")
        finally:
            session.close()
        for path in (hardlink, alias / "cover.jpg", Path(str(cover) + ":fixture"), cover.with_name("CON.jpg")):
            require(library_index.read_verified_cover_bytes(path, library, **options) is None,
                    "L16 read through a hard link, junction, ADS or device name.")
        if symlink_supported:
            require(library_index.read_verified_cover_bytes(symlink, library, **options) is None,
                    "L16 read through a symbolic link.")
        else:
            import stat
            link = SimpleNamespace(st_mode=stat.S_IFLNK, st_nlink=1)
            with patch.object(library_index, "scoped", return_value=symlink), patch.object(os, "lstat", return_value=link):
                require(library_index.read_verified_cover_bytes(symlink, library, **options) is None,
                        "L16 did not reject the symlink type reported by lstat.")
        checked = cover.stat()
        replacement = SimpleNamespace(st_mode=checked.st_mode, st_dev=checked.st_dev, st_ino=checked.st_ino + 1, st_nlink=1)
        with patch.object(os, "fstat", return_value=replacement):
            require(library_index.read_verified_cover_bytes(cover, library, **options) is None,
                    "L16 accepted a file with a different opened identity.")
        sensitive = library / "Vol..2" / "cover.jpg"
        sensitive.parent.mkdir()
        sensitive.write_bytes(catalog.cover)
        entry = candidate(sensitive.parent, "1")
        verified = library_index.find_verified_cover({"1": entry}, source["source_key_sha256"],
                                                      "jpg", COVER_SIZE, library_root=library)
        require(verified[0] == catalog.cover and "reused_from" not in verified[1], "L16 invented a source path.")
        verified = library_index.find_verified_cover({"1::audio-alac-stereo-44100-16": entry},
                                                      source["source_key_sha256"], "jpg", COVER_SIZE, library_root=library)
        require(verified[0] == catalog.cover and "reused_from" not in verified[1],
                "L16 exposed an unsafe composite key as a source path.")
        for key, bad in (("1", {**entry, "sha256": "0" * 64}), ("2", entry),
                         ("1", {**entry, "file": str(sensitive.parent / "absent.m4a")})):
            require(library_index.find_verified_cover({key: bad}, source["source_key_sha256"], "jpg", COVER_SIZE,
                                                      library_root=library) is None, "L17 trusted invalid audio evidence.")
        fake = b"\xff\xd8\xffjunk\xff\xd9"
        sensitive.write_bytes(fake)
        require(library_index.read_verified_cover_bytes(sensitive, library, root=case, expected_format="jpg",
                expected_sha256=hashlib.sha256(fake).hexdigest()) is None, "L18 trusted a forged JPEG with a matching hash.")
    finally:
        if os.name == "nt":
            alias.rmdir()
        else:
            alias.unlink()
        if symlink_supported:
            symlink.unlink()
    catalog.artwork_enabled = False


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


def image_fixture(root, color, suffix="jpg"):
    path = root / "tmp" / f"image-{color}.{suffix}"
    ffmpeg(root, "-y", "-f", "lavfi", "-i", f"color=c={color}:s=32x32", "-frames:v", "1", "-update", "1", str(path))
    return path.read_bytes()


@contextmanager
def offline_adapter_environment(root, catalog):
    transport = httpx.MockTransport(catalog.respond)
    connect = socket.socket.connect

    def local_socketpair(sock, address):
        # Windows asyncio builds its self-pipe with an ephemeral loopback pair.
        if address[0] != "127.0.0.1" or address[1] == 12340:
            raise AssertionError("Network access blocked")
        return connect(sock, address)

    sys.path.insert(0, str(APP))
    from src.config import Config

    config = Config(region={}, instance={}, localInstance={}, metadata={},
                    download={"codecPriority": ["alac"], "codecAlternative": False, "alacFix": False,
                              "failedSongNotPassIntegrityCheck": True,
                              "dirPathFormat": str(root / "staging" / "{album_artist}" / "{album}"),
                              "playlistDirPathFormat": str(root / "staging" / "Playlists" / "{playlistName}")})
    with (patch.object(Config, "load_from_config", return_value=config),
          patch.object(httpx.Client, "_init_transport", return_value=transport),
          patch.object(httpx.AsyncClient, "_init_transport", return_value=transport),
          patch.object(httpx.Client, "_transport_for_url", return_value=transport),
          patch.object(httpx.AsyncClient, "_transport_for_url", return_value=transport),
          patch.object(socket.socket, "connect", local_socketpair)):
        yield


def main():
    root = create_work_dir(None)
    previous = Path.cwd()
    report = {"all_passed": False, "cases": {}, "temp_removed": False}
    try:
        (root / "tmp").mkdir()
        require_backend_stopped(root)
        catalog = CoverCatalog(image_fixture(root, "navy"))
        with offline_adapter_environment(root, catalog):
            for name, check, arg in (("sessions_catalog_and_limits", sessions_and_catalog, catalog),
                                     ("regional_catalog_provenance", regional_catalog_provenance, catalog),
                                     ("concurrent_catalog_evidence", concurrent_catalog_evidence, catalog),
                                     ("standalone_music_qa_storefronts", standalone_music_qa_storefronts, catalog),
                                     ("album_metadata_and_sidecar", album_boundary, catalog),
                                     ("staged_aac_not_treated_as_existing_alac", staged_aac_not_treated_as_existing_alac, catalog),
                                     ("cross_region_three_case_adapter", cross_region_three_case_adapter, catalog),
                                     ("ripper_staged_guard", ripper_staged_guard, catalog),
                                     ("cover_transport_and_concurrency", cover_transport_and_concurrency, catalog),
                                     ("cover_ripper_early_exit_and_invalid_payloads", cover_ripper_early_exit_and_invalid_payloads, catalog),
                                     ("cover_album_playlist_and_shared_staging", cover_album_playlist_and_shared_staging, catalog),
                                     ("cover_reuse_across_processes", cover_reuse_across_processes, catalog),
                                     ("cover_reuse_across_regions_and_local_damage", cover_reuse_across_regions_and_local_damage, catalog),
                                     ("cover_legacy_index_and_file_boundaries", cover_legacy_index_and_file_boundaries, catalog),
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
    if sys.argv[1:2] == ["--cover-restart-fixture"]:
        raise SystemExit(_restart_cover_child(Path(sys.argv[2]), *sys.argv[3:]))
    raise SystemExit(main())
