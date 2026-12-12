"""Apple Music link parsing and the pipeline's lazy adapter for the pinned downloader."""

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import re
from urllib.parse import parse_qs, urljoin, urlsplit

from project_paths import FFMPEG_BIN, ROOT, scoped
from task_store import task_staging_dir
from validate_audio import QualityReferenceError, ToolUnavailableError, ValidationErrorBase, quality_spec

MUSIC_HOSTS = {"music.apple.com", "beta.music.apple.com"}
REDIRECT_HOSTS = MUSIC_HOSTS | {"itunes.apple.com", "apple.co"}


@dataclass(frozen=True)
class ParsedURL:
    url: str
    url_type: str
    target_id: str
    storefront: str
    album_id: str | None = None


@dataclass(frozen=True)
class TrackSpec:
    song_id: str
    storefront: str
    track_type: str = "song"
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    disc_number: int | None = None
    track_number: int | None = None
    playlist_info: dict | None = None
    task_id: str | None = None


@dataclass(frozen=True)
class ResolvedTarget:
    url: str
    url_type: str
    target_id: str
    storefront: str
    tracks: list[TrackSpec]


@dataclass(frozen=True)
class DownloadOutcome:
    ok: bool
    staged_path: Path | None = None
    status: str = "failed"
    reason: str | None = None
    error_type: str | None = None
    sidecar_errors: list[dict] | None = None


class UnsupportedLinkError(ValidationErrorBase):
    outcome = "failed"
    reason = "unsupported_url"
    retry_hint = None


class TrackNotFoundError(ValidationErrorBase):
    outcome = "not_found"
    reason = "not_found"
    retry_hint = None


class SessionUnavailableError(ValidationErrorBase):
    reason = "session_unavailable"
    retry_hint = "Run Login-AMdownload.cmd locally to restore the Apple Music session, then retry."


def _apple_url(raw_url: str):
    value = raw_url.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    if not value or any(ord(ch) <= 32 or ch == "\\" or ch == "\x7f" for ch in value):
        return None
    try:
        split = urlsplit(value)
        if (split.scheme == "https" and split.netloc.lower() in REDIRECT_HOSTS):
            return split
    except ValueError:
        pass
    return None


def is_allowed_apple_redirect_url(raw_url: str) -> bool:
    return _apple_url(raw_url) is not None


def parse_apple_music_url(raw_url: str) -> ParsedURL | None:
    url = _apple_url(raw_url)
    if url is None or url.hostname not in MUSIC_HOSTS:
        return None
    parts = url.path.strip("/").split("/")
    if len(parts) < 3 or not re.fullmatch(r"[A-Za-z]{2}", parts[0]):
        return None
    storefront, url_type = parts[0].lower(), parts[1]
    target_id = parts[-1]
    if url_type == "playlist":
        if not re.fullmatch(r"pl\.[A-Za-z0-9._-]+", target_id):
            return None
    elif url_type not in {"song", "album", "artist", "music-video"} or not re.fullmatch(r"[0-9]+", target_id):
        return None

    canonical = f"https://{url.hostname}/{storefront}/{url_type}/{target_id}"
    if url_type == "album":
        selection = parse_qs(url.query, keep_blank_values=True).get("i")
        if selection is not None:
            if len(selection) != 1 or not re.fullmatch(r"[0-9]+", selection[0]):
                return None
            return ParsedURL(f"{canonical}?i={selection[0]}", "song", selection[0], storefront, target_id)
    return ParsedURL(canonical, url_type, target_id, storefront)


def submission_url(raw_url: str) -> str | None:
    """Keep the public share identifier and the numeric album track selector."""
    if parsed := parse_apple_music_url(raw_url):
        return parsed.url
    url = _apple_url(raw_url)
    if url is None or url.hostname not in {"apple.co", "itunes.apple.com"}:
        return None
    if not re.fullmatch(r"/[A-Za-z0-9._%/-]{1,1024}", url.path) or any(
            part in {".", ".."} for part in url.path.split("/")):
        return None
    track = parse_qs(url.query).get("i", [""])[0]
    query = f"?i={track}" if re.fullmatch(r"[0-9]+", track) else ""
    return f"https://{url.hostname}{url.path}{query}"


async def _redirect_response(client, url):
    for _ in range(10):
        if not is_allowed_apple_redirect_url(url):
            raise UnsupportedLinkError("The share link redirected outside Apple Music")
        response = await client.get(url, follow_redirects=False)
        if response.is_redirect and "location" in response.headers:
            url = urljoin(str(response.url), response.headers["location"])
        else:
            response.raise_for_status()
            return response
    raise UnsupportedLinkError("The share link exceeded the redirect limit")


def guard_web_requests(api, *, check_status=True):
    import httpx

    request = api._request

    async def checked(method, url, **kwargs):
        if kwargs.get("follow_redirects"):
            # The upstream share-link helper follows redirects. Inspect each hop and use a
            # client without the catalog Authorization header for public share links.
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                return await _redirect_response(client, url)
        response = await request(method, url, **kwargs)
        if check_status:
            # The pinned API indexes data[0] before fetching continuation pages.
            # Only the initial catalog response can establish resource absence.
            if method == "GET" and re.fullmatch(
                    r"https://amp-api\.music\.apple\.com/v1/catalog/[a-z]{2}/(?:albums|playlists)/[^/?]+", url):
                if response.status_code == 404 or (response.is_success and response.json().get("data") == []):
                    raise TrackNotFoundError("The Apple Music target was not found")
            response.raise_for_status()
        return response

    api._request = checked


def _http_status(error: Exception) -> int | None:
    return getattr(getattr(error, "response", None), "status_code", None)


class UpstreamSession:
    """Reuse one upstream loop, wrapper session and source cache through an invocation."""

    def __init__(self, *, root=ROOT, ffmpeg_bin=FFMPEG_BIN):
        previous = Path.cwd()
        try:
            import music_runtime as runtime
        finally:
            os.chdir(previous)

        self.root, self.ffmpeg_bin = root, ffmpeg_bin
        self.runtime = runtime
        if runtime.upstream.loop.is_closed():
            runtime.upstream.loop = asyncio.new_event_loop()
        self.loop = runtime.upstream.loop
        self.api = self.wrapper = None
        self.manifests = {}
        self.requested_language = None
        try:
            with runtime.app_directory():
                from src.logger import GlobalLogger
                from src.rip import Ripper

                runtime.it(GlobalLogger).logger.remove()
                self.loop.set_exception_handler(lambda loop, context: None)
                self.config = runtime.it(runtime.Config)
                download = self.config.download
                if (download.codecAlternative or download.alacFix or not download.failedSongNotPassIntegrityCheck
                        or download.codecPriority != ["alac"]):
                    raise SessionUnavailableError("Strict ALAC settings are required", reason="invalid_alac_config")
                self.language = self.config.region.language
                self.api = runtime.it(runtime.WebAPI)
                self.wrapper = runtime.it(runtime.WrapperClient)
                self.ripper = Ripper()
                guard_web_requests(self.api)
                self.fetch_manifest = self.api.download_m3u8
                self.api.download_m3u8 = self._manifest
        except BaseException:
            self.close()
            raise

    def _run(self, operation, timeout):
        async def timed():
            return await asyncio.wait_for(operation, timeout=timeout)

        with self.runtime.app_directory():
            task = self.loop.create_task(timed())
            try:
                return self.loop.run_until_complete(task)
            except BaseException:
                if not task.done():
                    task.cancel()
                    self.loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
                raise

    async def _manifest(self, url):
        if url not in self.manifests:
            self.manifests[url] = await self.fetch_manifest(url)
        return self.manifests[url]

    def close(self):
        from creart import _created

        async def close_clients():
            decryptor = _created.pop("src.decrypt:Decryptor", None)
            if decryptor is not None:
                decryptor.close()
            clients = [self.api.client, self.api.download_client] if self.api is not None else []
            closing = [client.aclose() for client in clients if client is not None]
            if self.wrapper is not None:
                self.wrapper.status.cache_invalidate()
                closing.append(self.wrapper.close())
            await asyncio.gather(*closing)

        if not self.loop.is_closed():
            try:
                with self.runtime.app_directory():
                    self.runtime.close_loop(self.loop, close_clients())
            finally:
                # Release only singletons tied to this session's HTTP transports or event loop.
                for key in ("src.api:WebAPI", "src.wrapper:WrapperClient", "asyncio.events:AbstractEventLoop",
                            "src.tui.task_tree:TaskTree", "src.measurer:Measurer"):
                    _created.pop(key, None)
                self.manifests.clear()

    def get_account_regions(self) -> list[str]:
        async def regions():
            self.wrapper.status.cache_invalidate()
            return (await self.wrapper.status())["regions"]

        try:
            return self._run(regions(), timeout=45)
        except Exception:
            raise SessionUnavailableError("The wrapper session could not be verified") from None

    def resolve_url(self, raw_url: str) -> ResolvedTarget:
        async def resolve():
            validated = submission_url(raw_url)
            if validated is None:
                raise UnsupportedLinkError("Paste a supported Apple Music share link")
            parsed = parse_apple_music_url(validated)
            if parsed is None:
                resolved = await self.api.get_real_url(validated)
                parsed = parse_apple_music_url(resolved)
            if parsed is None or parsed.url_type == "artist":
                raise UnsupportedLinkError("Use a song, album, or playlist link")
            args = (parsed.target_id, parsed.storefront, self.requested_language or self.language)
            if parsed.url_type in {"song", "music-video"}:
                tracks = [TrackSpec(parsed.target_id, parsed.storefront, parsed.url_type)]
            else:
                if parsed.url_type == "album":
                    info = await self.api.get_album_info(*args)
                else:
                    info = await self.api.get_playlist_info_and_tracks(*args)
                tracks = self._target_tracks(info, parsed)
            return ResolvedTarget(parsed.url, parsed.url_type, parsed.target_id, parsed.storefront, tracks)

        try:
            return self._run(resolve(), timeout=75)
        except ValidationErrorBase:
            raise
        except Exception:
            raise QualityReferenceError("The Apple Music target could not be resolved",
                                        reason="quality_lookup_failed") from None

    @staticmethod
    def _target_tracks(info, parsed: ParsedURL) -> list[TrackSpec]:
        item = info.data[0]
        tracks = []
        for index, raw in enumerate(item.relationships.tracks.data or [], 1):
            attr = raw.attributes
            kind = {"songs": "song", "music-videos": "music-video"}.get(raw.type, "unsupported")
            playlist = None
            if parsed.url_type == "playlist":
                playlist = {"name": item.attributes.name, "curator": item.attributes.curatorName, "index": index}
            tracks.append(TrackSpec(str(raw.id), parsed.storefront, kind, attr.name,
                                    getattr(attr, "artistName", None), getattr(attr, "albumName", None),
                                    getattr(attr, "discNumber", None), getattr(attr, "trackNumber", None), playlist))
        return tracks

    async def _playable(self, song_id, storefront, account_regions):
        if storefront in account_regions:
            return
        transient_error = None
        for region in account_regions:
            try:
                await self.api._request("HEAD", f"https://amp-api.music.apple.com/v1/catalog/{region}/songs/{song_id}")
                return
            except Exception as error:
                if _http_status(error) != 404:
                    transient_error = error
        if transient_error is not None:
            raise transient_error
        raise TrackNotFoundError("The track is unavailable in the signed-in Apple Music catalogs")

    def inspect_track_quality(self, song_id: str, storefront: str, language: str, account_regions: list[str]) -> dict:
        from music_qa import inspect_source

        async def inspect():
            self.manifests.clear()
            try:
                raw = await self.api.get_song_info(song_id, storefront, language)
            except Exception as error:
                if _http_status(error) == 404:
                    raise TrackNotFoundError("The track was not found in the link catalog") from None
                raise
            if raw is None:
                raise TrackNotFoundError("The track was not found in the link catalog")
            await self._playable(song_id, storefront, account_regions)
            master_url = await self.wrapper.m3u8(song_id)
            result = await inspect_source(song_id, raw, master_url, self._manifest, storefront=storefront,
                                          language=language, account_regions=account_regions)
            quality_spec(result)
            self.ripper._song_info_cache[(song_id, storefront, language)] = raw
            self.ripper._m3u8_cache.clear()
            self.ripper._m3u8_cache[song_id] = master_url
            return result

        try:
            return self._run(inspect(), timeout=75)
        except (TrackNotFoundError, QualityReferenceError):
            raise
        except Exception:
            raise QualityReferenceError("The source quality lookup could not complete",
                                        reason="quality_lookup_failed") from None

    def download_track(self, track_spec: TrackSpec, *, language: str, quality: dict) -> DownloadOutcome:
        from src.exceptions import CodecNotFoundException, SongNotPassIntegrityCheckException
        from src.flags import Flags
        from src.models import PlaylistInfo
        from src.task import Status
        from src.url import Song, URLType

        base = self.root / "staging"
        staging = task_staging_dir(self.root, track_spec.task_id)
        download = self.config.download
        directory, playlist_dir, after = download.dirPathFormat, download.playlistDirPathFormat, download.afterDownloaded
        album_scope = staging / Path(directory).relative_to(base)
        playlist_scope = staging / Path(playlist_dir).relative_to(base)

        playlist = None
        if info := track_spec.playlist_info:
            # The ripper uses the playlist name, curator and position for its paths.
            playlist = PlaylistInfo.model_validate({"data": [{"attributes": {"name": info["name"],
                         "curatorName": info["curator"]}, "relationships": {"tracks": {}}}],
                         "songIdIndexMapping": {track_spec.song_id: info["index"]}})
        tasks = []
        prepared = []
        manager = self.ripper.download_manager
        register = manager.register_task

        async def capture(task):
            tasks.append(task)
            await register(task)

        async def rip_song():
            song = Song(id=track_spec.song_id, storefront=track_spec.storefront, url="", type=URLType.Song)
            # Catalog QA already established the track's availability in an account region.
            from src import rip
            original = rip.check_song_existence

            async def verified(song_id, storefront):
                return (song_id, storefront) == (track_spec.song_id, track_spec.storefront)

            rip.check_song_existence = verified
            try:
                await self.ripper.rip_song(song, "alac", Flags(language=language), playlist=playlist, timeout_sec=300)
            finally:
                rip.check_song_existence = original

        try:
            manager.register_task = capture
            download.dirPathFormat, download.playlistDirPathFormat = str(album_scope), str(playlist_scope)
            download.afterDownloaded = ""
            with self.runtime.scoped_media(self.root, staging=staging, ffmpeg_bin=self.ffmpeg_bin,
                                           on_prepared=prepared.append):
                try:
                    self._run(rip_song(), timeout=360)
                except TimeoutError:
                    pass  # Inspect any exact output the ripper finished before timing out.
                if not tasks:
                    return DownloadOutcome(False, status="retryable", reason="download_transient_failed")
                return self._download_outcome(tasks[-1], prepared[-1] if prepared else None, Status, CodecNotFoundException,
                                              SongNotPassIntegrityCheckException)
        except Exception as error:
            return DownloadOutcome(False, status="retryable", reason="download_adapter_failed",
                                   error_type=type(error).__name__)
        finally:
            manager.register_task = register
            download.dirPathFormat, download.playlistDirPathFormat, download.afterDownloaded = directory, playlist_dir, after
            self.manifests.clear()

    def _download_outcome(self, task, final, status, codec_error, integrity_error) -> DownloadOutcome:
        error = task.error
        if isinstance(error, codec_error) or str(error) == "Lossless audio does not exist":
            return DownloadOutcome(False, status="no_alac", reason="no_alac_source")
        if str(error) == "Song not found on Apple Music":
            return DownloadOutcome(False, status="not_found", reason="not_found")
        if final is not None and final.is_file():
            if isinstance(error, ToolUnavailableError):
                return DownloadOutcome(False, final, "retryable", error.reason, type(error).__name__)
            if task.status == status.FAILED and not isinstance(error, integrity_error):
                # finalize() renames the audio before writing tags, cover and lyrics.
                # Keep it for review with the failed (or potentially skipped) outputs.
                config = self.config.download
                targets = []
                failed_path = getattr(error, "filename", None)
                if config.saveCover and task.metadata.cover and (not failed_path or Path(failed_path).name.startswith("cover.")):
                    targets.append(final.with_name(f"cover.{config.coverFormat}"))
                if config.saveLyrics and task.metadata.lyrics:
                    targets.append(final.with_suffix(".ttml" if config.lyricsFormat == "ttml" else ".lrc"))
                errors = [{"source": str(final), "target": str(scoped(path, final.parent, root=self.root)),
                           "error_type": type(error).__name__} for path in targets]
                return DownloadOutcome(False, final, "needs_review",
                                       "download_sidecar_error" if errors else "download_finalize_failed",
                                       type(error).__name__, errors)
            if task.status in {status.DONE, status.ALREADY_EXIST} or isinstance(error, integrity_error):
                return DownloadOutcome(True, final)
        if isinstance(error, integrity_error):
            return DownloadOutcome(False, status="failed", reason="download_integrity_failed",
                                   error_type=type(error).__name__)
        reason = "download_metadata_failed" if final is None and task.metadata is not None else "download_transient_failed"
        return DownloadOutcome(False, status="retryable", reason=reason,
                               error_type=type(error).__name__ if error else None)
