"""Initialize the pinned downloader and constrain its local media operations."""
import argparse
from contextlib import contextmanager
import os
import asyncio
from pathlib import Path
import sys
from uuid import uuid4

from mutagen.mp4 import MP4Cover

from catalog_metadata import is_valid_cover_bytes
from library_index import check_media_path
from project_paths import APP, FFMPEG_BIN, ROOT, configure_environment, scoped
from validate_audio import FileDefectError, ToolUnavailableError, _probe_audio, _run_media_tool, catalog_id, redact_message

configure_environment()
sys.dont_write_bytecode = True
os.chdir(APP)
sys.path.insert(0, str(APP))

# Use upstream's registration order; importing main does not launch its UI.
import main as upstream
from creart import it
from src.api import WebAPI
from src.config import Config
from src import rip, save, utils
from src.wrapper import WrapperClient


@contextmanager
def app_directory():
    previous = Path.cwd()
    os.chdir(APP)
    try:
        yield
    finally:
        os.chdir(previous)


@contextmanager
def scoped_media(root=ROOT, *, staging=None, ffmpeg_bin=FFMPEG_BIN, on_prepared=None, protected_paths=()):
    """Route the pinned ripper's FFmpeg calls and validate output before upstream opens it."""
    staging = staging or root / "staging"
    from src.mv import MVRipper
    from src.logger import GlobalLogger
    from src.metadata import SongMetadata

    to_mutagen_tags = SongMetadata.to_mutagen_tags

    def png_cover_tags(metadata, embed_metadata):
        tags = to_mutagen_tags(metadata, embed_metadata)
        if covers := tags.get("covr"):
            tags["covr"] = tuple(MP4Cover(bytes(item), imageformat=MP4Cover.FORMAT_PNG)
                                 if is_valid_cover_bytes(item, "png") else item for item in covers)
        return tags

    async def reject_video(self, url, *args, **kwargs):
        from src.tui.task_tree import NodeStatus, TaskTree

        it(GlobalLogger).logger.warning("Music video downloads are disabled in the diagnostic UI.")
        it(TaskTree).update_mv_status(url.id, NodeStatus.FAILED)
        raise RuntimeError("Music video output is outside the supported audio workflow")

    def paths(codec, metadata, playlist=None, *, create=True):
        name, folder = utils.get_song_name_and_dir_path(codec.upper(), metadata, playlist)
        folder = scoped(folder, staging, root=root)
        config = it(Config).download
        final = scoped(folder / (name + utils.get_suffix(codec, config.atmosConventToM4a)), staging, root=root)
        part = scoped(folder / (name + ".part"), staging, root=root)
        progressive = scoped(final.with_stem(final.stem + "_prog"), staging, root=root)
        if final in protected_paths or progressive in protected_paths:
            raise FileExistsError("A sibling track owns this staged path")
        if redact_message(final) != str(final):
            raise ValueError("Sensitive staged path")
        for output in (final, part, progressive, folder / f"cover.{config.coverFormat}",
                       final.with_suffix(".lrc"), final.with_suffix(".ttml")):
            check_media_path(output, staging, root)
        if create:
            folder.mkdir(parents=True, exist_ok=True)
            if on_prepared:
                on_prepared(final)
        return final, part

    def song_exists(metadata, codec, playlist=None):
        final, _ = paths(codec, metadata, playlist, create=False)
        if not final.is_file():
            return False
        if codec.lower() == "alac":
            # rip_song calls once before selecting the manifest and again with the tier set.
            # SongMetadata has no channel count. Strict ALAC selection is stereo.
            if not (metadata.song_id and metadata.bit_depth and metadata.sample_rate):
                return False
            try:
                actual = _probe_audio(final, ffmpeg_bin)
                if (actual["codec"] != "alac" or actual["sample_rate"] != int(metadata.sample_rate)
                        or actual["bit_depth"] != int(metadata.bit_depth) or actual["channels"] != 2
                        or catalog_id(final) != str(metadata.song_id)
                        or not decode(final)):
                    return False
            except (FileDefectError, ValueError, TypeError):
                return False
        if on_prepared:
            on_prepared(final)
        return True

    def decode(path):
        path = scoped(Path(path), staging, root=root)
        proc = _run_media_tool("ffmpeg.exe", ["-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
                               "-i", str(path), "-map", "0:a:0", "-f", "null", "-"],
                               ffmpeg_bin=ffmpeg_bin, timeout=300)
        return proc.returncode == 0 and not proc.stderr.strip()

    def remux(path):
        path = scoped(path, staging, root=root)
        temporary = scoped(path.with_name(f".{path.name}.{uuid4().hex}.m4a"), staging, root=root)
        try:
            proc = _run_media_tool("ffmpeg.exe", ["-nostdin", "-v", "error", "-i", str(path), "-fflags",
                                   "+bitexact", "-map_metadata", "0", "-c", "copy", str(temporary)],
                                   ffmpeg_bin=ffmpeg_bin, timeout=120)
            if proc.returncode or proc.stderr.strip():
                return False
            if not temporary.is_file():
                raise ToolUnavailableError("ffmpeg did not produce a remuxed file")
            os.replace(temporary, path)
            return True
        except OSError:
            raise ToolUnavailableError("Could not access the remux output") from None
        finally:
            temporary.unlink(missing_ok=True)

    async def finish_local_write(function, *args):
        work = asyncio.ensure_future(utils.run_sync(function, *args))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            # Executor work can still be writing. Wait before restoring the task's output paths.
            await asyncio.gather(work, return_exceptions=True)
            raise

    original = (rip.prepare_paths, rip.check_song_exists, rip._decode_verify_alac, save.ffmpeg_reencapsulate,
                rip.run_sync, MVRipper.rip)
    MVRipper.rip = reject_video
    rip.prepare_paths = paths
    rip.check_song_exists = song_exists
    rip._decode_verify_alac = decode
    save.ffmpeg_reencapsulate = remux
    rip.run_sync = finish_local_write
    SongMetadata.to_mutagen_tags = png_cover_tags
    try:
        yield paths
    finally:
        (rip.prepare_paths, rip.check_song_exists, rip._decode_verify_alac,
         save.ffmpeg_reencapsulate, rip.run_sync, MVRipper.rip) = original
        SongMetadata.to_mutagen_tags = to_mutagen_tags


async def close_clients():
    api = it(WebAPI)
    await api.client.aclose()
    if api.download_client is not None:
        await api.download_client.aclose()
    await it(WrapperClient).close()


def run(coroutine):
    with scoped_media():
        try:
            return upstream.loop.run_until_complete(coroutine)
        finally:
            close_loop(upstream.loop, close_clients())


def close_loop(loop, close_clients_coro):
    try:
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            async def drain():
                await asyncio.gather(*pending, return_exceptions=True)

            loop.run_until_complete(drain())
        loop.run_until_complete(close_clients_coro)
    finally:
        loop.close()


def install_safe_logger():
    from src import logger as upstream_logger

    def sanitize(record):
        record["message"] = redact_message(record["message"])
        record["exception"] = None
        record["extra"] = {}
        return True

    logger = it(upstream_logger.GlobalLogger).logger
    logger.remove()
    # Both LegacyConsole.install and log_sink.install replace _safe_print.
    # Resolve it at emission time, retaining Loguru's level for TUI alerts.
    logger.add(lambda message: upstream_logger._safe_print(message), filter=sanitize,
               format="{level} - {message}", level="INFO", diagnose=False, backtrace=False)


def run_ui(legacy: bool) -> None:
    install_safe_logger()
    from pipeline_source import guard_web_requests
    from src.tui import history, settings
    from src.tui.app import DecryptTUI
    from src.tui.task_tree import TreeNode

    # The interactive downloader can receive account commands and raw share URLs.
    history.load = lambda: []
    history.save = lambda items: False

    def settings_path():
        path = scoped(ROOT / "state" / settings.SETTINGS_FILENAME, ROOT / "state", root=ROOT)
        scoped(path.with_name(path.name + ".tmp"), ROOT / "state", root=ROOT)
        return path

    settings.settings_path = settings_path
    # Upstream exports logs into APP, and the sidebar reads Task.error directly.
    DecryptTUI.action_save_log = lambda app: app.notify("Log export is disabled in diagnostic mode.")
    TreeNode.error = property(lambda node: type(node.task.error).__name__ if node.task and node.task.error else None)
    upstream.loop.set_exception_handler(lambda loop, context: None)
    it(Config).download.afterDownloaded = ""
    asyncio.set_event_loop(upstream.loop)
    guard_web_requests(it(WebAPI), check_status=False)
    with scoped_media():
        try:
            shell = upstream.InteractiveShell(upstream.loop, legacy_ui=legacy)
            upstream.loop.run_until_complete(shell.start())
        finally:
            close_loop(upstream.loop, close_clients())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the upstream diagnostic UI")
    parser.add_argument("--legacy-ui", action="store_true")
    try:
        run_ui(parser.parse_args().legacy_ui)
    except KeyboardInterrupt:
        raise SystemExit(130)
    except SystemExit as error:
        if isinstance(error.code, str):
            raise SystemExit(redact_message(error.code)) from None
        raise
    except Exception as error:
        print(f"The diagnostic UI could not complete ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1)
