"""Exercise the installed pinned adapter offline, in a process separate from orchestration tests."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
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

from pipeline import PipelineRunner
from pipeline_source import TrackNotFoundError, UnsupportedLinkError, UpstreamSession
from project_paths import scoped
from validate_audio import QualityReferenceError
from verify_synthetic_library import cleanup_work_dir, create_work_dir, make_audio, require

SONG = "910000001"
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


class Catalog:
    mode = "ok"

    def __init__(self):
        self.public = []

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
            return httpx.Response(200, json={"code": 0, "data": {"regions": ["cn"]}})
        if path == "/m3u8":
            return httpx.Response(200, json={"code": 0, "data": {"m3u8": "https://cdn.invalid/master.m3u8"}})
        if path == "/master.m3u8":
            return httpx.Response(200, text=MASTER)
        if path == "/media.m3u8":
            return httpx.Response(200, text=MEDIA)
        if path == "/cover.jpg":
            return httpx.Response(200, content=b"fixture cover")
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
    except exception:
        return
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


def album_boundary(root, catalog):
    from src import rip
    from src.config import Config
    from creart import it

    class OfflineBackend:
        @staticmethod
        def acquire_backend():
            return False, None, {"running": True, "ready": True, "regions": ["cn"]}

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
    with (PipelineRunner(root=root, session_factory=lambda: session, backend_controller=OfflineBackend()) as runner,
          patch.multiple(config, dirPathFormat=directory, playlistDirPathFormat=directory, saveCover=True,
                         coverFormat="jpg", streamDecrypt=True, saveLyrics=True, lyricsFormat="ttml"),
          patch.object(session.ripper, "_rip_song_stream", synthetic_stream), patch.object(Path, "write_bytes", fail_cover),
          patch.object(Path, "write_text", fail_lyrics)):
        task = runner.submit_url("https://music.apple.com/cn/album/100")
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
        with (patch.object(httpx.Client, "_init_transport", return_value=transport),
              patch.object(httpx.AsyncClient, "_init_transport", return_value=transport),
              patch.object(httpx.Client, "_transport_for_url", return_value=transport),
              patch.object(httpx.AsyncClient, "_transport_for_url", return_value=transport),
              patch.object(socket.socket, "connect", local_socketpair)):
            for name, check, arg in (("sessions_catalog_and_limits", sessions_and_catalog, catalog),
                                     ("album_metadata_and_sidecar", album_boundary, catalog),
                                     ("legacy_logging_and_scope", diagnostic_ui, True),
                                     ("tui_logging_and_scope", diagnostic_ui, False)):
                try:
                    check(root, arg)
                    report["cases"][name] = {"passed": True}
                except Exception as error:
                    from validate_audio import redact_message
                    report["cases"][name] = {"passed": False, "error": type(error).__name__,
                                             "detail": redact_message(error)[:200]}
        report["all_passed"] = all(case["passed"] for case in report["cases"].values())
    finally:
        os.chdir(previous)
        cleanup_work_dir(root)
        report["temp_removed"] = True
    print(json.dumps(report, indent=2))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
