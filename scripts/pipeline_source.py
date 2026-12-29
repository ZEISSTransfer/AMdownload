"""Apple Music link parsing and the pipeline's lazy adapter for the pinned downloader."""

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, replace
import hashlib
from ipaddress import ip_address
import os
from pathlib import Path
import re
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from catalog_metadata import (MAX_COVER_BYTES, build_source_info, cover_acquisition_fields, cover_https_url,
                              cover_request_url, cover_source_key, default_language_for_regions, extract_edition_markers, format_edition,
                              is_valid_cover_bytes, normalize_region, normalize_regions, redact_message,
                              resolve_cover_target, safe_metadata_text, validate_language_tag)
import library_index
from project_paths import FFMPEG_BIN, ROOT, scoped
from task_store import task_staging_dir
from validate_audio import QualityReferenceError, ToolUnavailableError, ValidationErrorBase, _matching_cover_atom, _mp4_tags

MUSIC_HOSTS = {"music.apple.com", "beta.music.apple.com"}
REDIRECT_HOSTS = MUSIC_HOSTS | {"itunes.apple.com", "apple.co"}
CATALOG_SONG = re.compile(r"https://amp-api\.music\.apple\.com/v1/catalog/([a-z]{2})/songs/([0-9]+)")
_song_evidence = ContextVar("song_evidence", default=None)
_cover_context = ContextVar("cover_context", default=None)
_cover_http_context = ContextVar("cover_http_context", default=None)
_COVER_CACHE_LIMIT = 64
_COVER_CACHE_BYTES = 128 * 1024 * 1024


@dataclass
class CoverContext:
    song_id: str
    active: bool = True
    acquisition: dict | None = None
    artwork: object = None


def _sample_progress(task, progress):
    try:
        phase = {"DOWNLOADING": "Downloading", "PARSING": "Reading media", "DECRYPTING": "Decrypting",
                 "SAVING": "Staging", "WAITING": "Queued", "DONE": "Transfer complete",
                 "FAILED": "Transfer failed", "ALREADY_EXIST": "Checking existing file"}.get(str(task.status), "Processing")
        progress(phase, max(0, int(task.downloaded_bytes or 0)), max(0, int(task.total_bytes or 0)))
    except Exception:
        pass


@dataclass
class _CoverHTTPContext:
    contacted: bool = False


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
    release_date: str | None = None
    edition: str | None = None
    album_artist: str | None = None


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
    cover_acquisition: dict | None = None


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
    if len(parts) < 3 or not (storefront := normalize_region(parts[0])):
        return None
    url_type = parts[1]
    target_id = parts[-1]
    if url_type == "playlist":
        if not re.fullmatch(r"pl\.[A-Za-z0-9._-]+", target_id) or redact_message(target_id) != target_id:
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
    if (not re.fullmatch(r"/[A-Za-z0-9._%/-]{1,1024}", url.path)
            or redact_message(unquote(url.path)) != unquote(url.path)
            or any(part in {".", "..", ""} for part in unquote(url.path).strip("/").split("/"))):
        return None
    track = parse_qs(url.query).get("i", [""])[0]
    query = f"?i={track}" if re.fullmatch(r"[0-9]+", track) else ""
    return f"https://{url.hostname}{url.path}{query}"


def submission_reference(url):
    """Persist just enough to reconstruct an unresolved submission offline."""
    if not url:
        return None
    if parsed := parse_apple_music_url(url):
        return {"kind": parsed.url_type, "id": parsed.target_id, "region": parsed.storefront}
    if canonical := submission_url(url):
        parts = urlsplit(canonical)
        return {"kind": "short" if parts.hostname == "apple.co" else "itunes",
                "path": parts.path, "selection": parse_qs(parts.query).get("i", [None])[0]}
    return None


def reference_url(reference):
    if not reference:
        return None
    kind = reference["kind"]
    if kind in ("short", "itunes"):
        host = "apple.co" if kind == "short" else "itunes.apple.com"
        query = f"?i={reference['selection']}" if reference.get("selection") else ""
        return submission_url(f"https://{host}{reference['path']}{query}")
    return submission_url(f"https://music.apple.com/{reference['region']}/{kind}/{reference['id']}")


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


def _public_cover_address(url):
    split = cover_https_url(url)
    if split is None or split.port not in (None, 443) or re.search(r"[{}]|%7[bd]", url, re.I):
        return False
    host = split.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    try:
        address = ip_address(host)
        return address.is_global and not address.is_multicast
    except ValueError:
        # Also reject abbreviated, integer, octal and hex IPv4 spellings.
        return ("." in host and not host.endswith((".localhost", ".local", ".internal"))
                and not re.fullmatch(r"(?:0x[a-f0-9]+|[0-9]+)(?:\.(?:0x[a-f0-9]+|[0-9]+))*", host))


def _cover_redirect(url, location):
    if not location or any(ch.isspace() or ord(ch) < 32 or 127 <= ord(ch) <= 159 or ch == "\\"
                           for ch in location):
        return None
    try:
        if urlsplit(location).scheme or location.startswith("//"):
            if cover_https_url("https:" + location if location.startswith("//") else location) is None:
                return None
        target = urljoin(url, location)
        if _public_cover_address(target):
            return target
    except ValueError:
        pass
    return None


async def _cover_response(url, evidence):
    import httpx

    async def check_response(response):
        nonlocal redirect
        # HTTPX parses Location even when automatic redirects are disabled.
        if hop < 5 and response.has_redirect_location:
            redirect = _cover_redirect(url, response.headers["location"])
            if redirect is not None:
                return
        response.raise_for_status()

    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
        client.event_hooks["response"].append(check_response)
        for hop in range(6):
            redirect = None
            if not _public_cover_address(url):
                raise ValueError("Invalid cover request address")
            client.cookies.clear()
            evidence.contacted = True
            async with client.stream("GET", url, follow_redirects=False, headers={"Accept-Encoding": "identity"}) as response:
                if redirect is not None:
                    url = redirect
                    continue
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ValueError("Invalid cover content encoding")
                length = response.headers.get("Content-Length")
                if length is not None and (not re.fullmatch("[0-9]+", length) or int(length) > MAX_COVER_BYTES):
                    raise ValueError("Cover payload exceeds the size limit")
                data = bytearray()
                chunks = response.aiter_bytes() if response.is_stream_consumed else response.aiter_raw()
                async for chunk in chunks:
                    if len(data) + len(chunk) > MAX_COVER_BYTES:
                        raise ValueError("Cover payload exceeds the size limit")
                    data.extend(chunk)
                if length is not None and len(data) != int(length):
                    raise ValueError("Incomplete cover payload")
                return bytes(data)


async def _anonymous_cover(url, cover_format, cover_size):
    target = cover_request_url(url, cover_format, cover_size)
    if not _public_cover_address(target):
        raise ValueError("Invalid artwork address")
    return await _cover_response(target, _cover_http_context.get() or _CoverHTTPContext())


def guard_web_requests(api, *, check_status=True):
    import httpx

    request = getattr(api, "_unguarded_request", api._request)
    api._unguarded_request = request
    api._catalog_content_languages = {}
    api._catalog_song_statuses = {}

    async def checked(method, url, **kwargs):
        if kwargs.get("follow_redirects"):
            # The upstream share-link helper follows redirects. Inspect each hop and use a
            # client without the catalog Authorization header for public share links.
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                return await _redirect_response(client, url)
        song = CATALOG_SONG.fullmatch(url) if method == "GET" else None
        if song:
            key = song.groups()
            api._catalog_content_languages.pop(key, None)
            api._catalog_song_statuses.pop(key, None)
        try:
            response = await request(method, url, **kwargs)
        finally:
            if song:
                # Another request for this song may have completed during the await.
                api._catalog_content_languages.pop(key, None)
                api._catalog_song_statuses.pop(key, None)
        if song and response.is_success:
            value = response.headers.get("Content-Language")
            language = validate_language_tag(value.strip(" \t")) if isinstance(value, str) else None
            api._catalog_song_statuses[key] = response.status_code
            if language:
                api._catalog_content_languages[key] = language
            # The public maps are last-response diagnostics only. A lookup may
            # yield again during parsing, so keep its evidence request-local.
            if (evidence := _song_evidence.get()) is not None:
                # The pinned model requires album/artist relationships. Retain
                # a safe preview even if its parser rejects the response.
                from music_qa import catalog_track_fields

                preview = None
                try:
                    rows = response.json().get("data")
                    if isinstance(rows, list):
                        for row in rows:
                            if isinstance(row, dict) and row.get("id") == key[1]:
                                preview = catalog_track_fields(row)
                                break
                except (ValueError, AttributeError):
                    pass
                evidence[key] = (response.status_code, language, preview)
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
    if not check_status and hasattr(api, "get_cover"):
        api.get_cover = _anonymous_cover


def _consume_cover_failure(future):
    if not future.cancelled():
        future.exception()


def _http_status(error: Exception) -> int | None:
    return getattr(getattr(error, "response", None), "status_code", None)


def _request_failure(error):
    if hasattr(error, "last_attempt"):  # Tenacity wraps exhausted transport retries.
        error = error.last_attempt.exception() or error
    timeout = isinstance(error, TimeoutError) or type(error).__name__.endswith("Timeout")
    return _http_status(error) or ("timeout" if timeout else "request_failed")


async def _playable(api, song_id, storefront, account_regions, checked_regions):
    if storefront in account_regions:
        return storefront  # The song GET already confirmed this catalog.
    for region in account_regions:
        try:
            response = await api._request("HEAD", f"https://amp-api.music.apple.com/v1/catalog/{region}/songs/{song_id}")
            checked_regions[region] = response.status_code
            if response.status_code == 200:
                return region
        except asyncio.CancelledError:
            checked_regions[region] = "timeout"
            raise
        except Exception as error:
            checked_regions[region] = _request_failure(error)
    if account_regions and all(checked_regions[region] == 404 for region in account_regions):
        raise TrackNotFoundError("The track is unavailable in the signed-in Apple Music catalogs",
                                 reason="unavailable_in_account_region")
    raise QualityReferenceError("Account storefront availability could not be verified", reason="quality_lookup_failed")


async def inspect_catalog_track(api, wrapper, song_id, storefront, language, account_regions, fetch_manifest):
    """Share the link-catalog, availability and manifest checks with standalone QA."""
    from music_qa import catalog_track_fields, inspect_source

    storefront = normalize_region(storefront)
    account_regions = normalize_regions(account_regions)
    if not storefront or language is not None and not validate_language_tag(language):
        raise QualityReferenceError("Invalid catalog region or language", reason="quality_lookup_failed")
    checked_regions = {}
    stage = "link_catalog"
    catalog = header = availability = None

    def source():
        return build_source_info(link_region=storefront, account_regions=account_regions, catalog_region=storefront,
                                 availability_region=availability, requested_language=language,
                                 response_content_language=header, returned_labels=catalog, lookup_stage=stage,
                                 lookup_checks=checked_regions, catalog_returned=catalog is not None)

    try:
        async with asyncio.timeout(75):
            evidence = {}
            key = (storefront, song_id)
            token = _song_evidence.set(evidence)
            try:
                raw = await api.get_song_info(song_id, storefront, language)
            except Exception:
                if key in evidence:
                    checked_regions[storefront], header, catalog = evidence[key]
                raise
            finally:
                _song_evidence.reset(token)
            if isinstance(raw, dict) and isinstance(raw.get("data"), list):
                raw = next((row for row in raw["data"] if isinstance(row, dict) and row.get("id") == song_id), None)
            if raw is None:
                checked_regions[storefront] = "empty"
                raise TrackNotFoundError("The track was not found in the link catalog", reason="not_found_in_link_catalog")
            checked_regions[storefront], header, _ = evidence.get(key, ("found", None, None))
            catalog = catalog_track_fields(raw)
            stage = "account_catalog"
            availability = await _playable(api, song_id, storefront, account_regions, checked_regions)
            stage = "manifest"
            master_url = await wrapper.m3u8(song_id)
            result = await inspect_source(song_id, raw, master_url, fetch_manifest, storefront=storefront,
                                          language=language, account_regions=account_regions, source_info=source())
            return result, raw, master_url
    except Exception as error:
        if stage == "link_catalog":
            checked_regions.setdefault(storefront, _request_failure(error))
            if checked_regions[storefront] == 404:
                error = TrackNotFoundError("The track was not found in the link catalog",
                                           reason="not_found_in_link_catalog")
        if not (isinstance(error, TrackNotFoundError)
                or isinstance(error, QualityReferenceError) and error.reason in
                {"quality_lookup_failed", "alac_excluded_by_limits"}):
            error = QualityReferenceError("The source quality lookup could not complete", reason="quality_lookup_failed")
        provenance = source()
        error.lookup_details = {"lookup_stage": stage, "checked_regions": checked_regions,
                                "lookup_checks": provenance["lookup_checks"], "source": provenance}
        if catalog is not None:
            error.lookup_details["catalog_preview"] = {**catalog, **provenance}
        raise error from None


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
        self._cover_cache: dict[str, tuple[bytes, dict]] = {}
        self._cover_inflight: dict[str, asyncio.Future] = {}
        self.requested_language = None
        self.account_regions = []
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
                self.fetch_cover = _anonymous_cover
                self.api.get_cover = self._get_cover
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

    async def _fetch_public_cover(self, url, cover_format, cover_size):
        # The pinned URL cache and pending futures can leak state across requests.
        # Fetch directly on an anonymous transport, including unindexed formats.
        evidence = _CoverHTTPContext()
        token = _cover_http_context.set(evidence)
        try:
            data = await self.fetch_cover(url, cover_format, cover_size)
            return data, evidence.contacted
        finally:
            _cover_http_context.reset(token)

    @staticmethod
    def _remember_cover(meta, origin):
        context = _cover_context.get()
        if context is not None and context.active:
            context.acquisition = cover_acquisition_fields({**meta, "origin": origin})

    async def _get_cover(self, url, cover_format, cover_size) -> bytes:
        data = await self._cover_bytes(url, cover_format, cover_size)
        context = _cover_context.get()
        if context and context.active and context.artwork:
            try:
                context.artwork(data)
            except Exception:
                pass
        return data

    async def _cover_bytes(self, url, cover_format, cover_size) -> bytes:
        context = _cover_context.get()
        if context is not None and context.active:
            context.acquisition = None
        target = resolve_cover_target(url, cover_format, cover_size)
        request_url = target["target_url"] if target else cover_request_url(url, cover_format, cover_size)
        if not _public_cover_address(request_url):
            raise ValueError("Invalid artwork address")
        source_key = cover_source_key(url, cover_format, cover_size) if target is not None else None
        if source_key is None:
            data, _ = await self._fetch_public_cover(url, cover_format, cover_size)
            return data

        if (cached := self._cover_cache.get(source_key)) is not None:
            data, meta = cached
            self._remember_cover(meta, "memory_cache")
            return data

        cover_format, cover_size = target["format"], target["size"]
        try:
            index = library_index.load_index(self.root / "reports" / "library-index.json")
        except (OSError, ValueError, RuntimeError):
            index = {}
        reused = library_index.find_verified_cover(index, source_key, cover_format, cover_size,
                                                   library_root=self.root / "library", root=self.root)
        if reused is not None:
            data, meta = reused
            self._remember_cover(meta, "library_reused")
            return data

        if (future := self._cover_inflight.get(source_key)) is not None:
            data, meta = await asyncio.shield(future)
            self._remember_cover(meta, "memory_cache")
            return data

        future = asyncio.get_running_loop().create_future()
        self._cover_inflight[source_key] = future
        try:
            data, contacted = await self._fetch_public_cover(url, cover_format, cover_size)
            if not is_valid_cover_bytes(data, cover_format, strict_structure=True):
                raise ValueError("Invalid cover payload")
            data = bytes(data)
            meta = {"source_key_sha256": source_key, "format": cover_format, "size": cover_size,
                    "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
            if contacted:
                self._cover_cache[source_key] = data, meta
            while (len(self._cover_cache) > _COVER_CACHE_LIMIT
                   or sum(len(value[0]) for value in self._cover_cache.values()) > _COVER_CACHE_BYTES):
                self._cover_cache.pop(next(iter(self._cover_cache)))
            future.set_result((data, meta))
            self._remember_cover(meta, "network" if contacted else "memory_cache")
            return data
        except BaseException as error:
            if not future.done():
                if isinstance(error, asyncio.CancelledError):
                    future.cancel()
                else:
                    future.set_exception(error)
                    _consume_cover_failure(future)
            raise
        finally:
            self._cover_inflight.pop(source_key, None)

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

        try:
            if not self.loop.is_closed():
                try:
                    for future in self._cover_inflight.values():
                        future.cancel()
                    with self.runtime.app_directory():
                        self.runtime.close_loop(self.loop, close_clients())
                finally:
                    # Release singletons tied to this session's transports or event loop.
                    for key in ("src.api:WebAPI", "src.wrapper:WrapperClient", "asyncio.events:AbstractEventLoop",
                                "src.tui.task_tree:TaskTree", "src.measurer:Measurer"):
                        _created.pop(key, None)
                    self.manifests.clear()
        finally:
            self._cover_inflight.clear()
            self._cover_cache.clear()

    def get_account_regions(self) -> list[str]:
        async def regions():
            self.wrapper.status.cache_invalidate()
            return (await self.wrapper.status())["regions"]

        try:
            self.account_regions = normalize_regions(self._run(regions(), timeout=45))
            return self.account_regions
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
            language = self.requested_language or default_language_for_regions(
                self.account_regions, configured_language=self.language, link_region=parsed.storefront)
            args = (parsed.target_id, parsed.storefront, language)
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
        album_attr = item.attributes if parsed.url_type == "album" else None
        tracks = []
        for index, raw in enumerate(item.relationships.tracks.data or [], 1):
            attr = raw.attributes
            kind = {"songs": "song", "music-videos": "music-video"}.get(raw.type, "unsupported")
            playlist = None
            if parsed.url_type == "playlist":
                playlist = {"name": item.attributes.name, "curator": item.attributes.curatorName, "index": index}
            title = safe_metadata_text(getattr(attr, "name", None))
            album = safe_metadata_text(getattr(attr, "albumName", None) or getattr(album_attr, "name", None))
            markers = extract_edition_markers(title=title, album=album, is_single=getattr(album_attr, "isSingle", None),
                                              is_compilation=getattr(album_attr, "isCompilation", None))
            tracks.append(TrackSpec(str(raw.id), parsed.storefront, kind, title,
                                    safe_metadata_text(getattr(attr, "artistName", None)), album,
                                    getattr(attr, "discNumber", None), getattr(attr, "trackNumber", None), playlist,
                                    release_date=safe_metadata_text(getattr(attr, "releaseDate", None)),
                                    edition=format_edition(markers),
                                    album_artist=safe_metadata_text(getattr(album_attr, "artistName", None)
                                                                    or getattr(attr, "albumArtist", None))))
        return tracks

    def inspect_track_quality(self, song_id: str, storefront: str, language: str | None, account_regions: list[str]) -> dict:
        storefront = normalize_region(storefront)

        async def inspect():
            self.manifests.clear()
            result, raw, master_url = await inspect_catalog_track(
                self.api, self.wrapper, song_id, storefront, language, account_regions, self._manifest)
            self.ripper._song_info_cache[(song_id, storefront, language)] = raw
            self.ripper._m3u8_cache.clear()
            self.ripper._m3u8_cache[song_id] = master_url
            return result

        try:
            return self._run(inspect(), timeout=80)
        except (TrackNotFoundError, QualityReferenceError):
            raise
        except Exception:
            raise QualityReferenceError("The source quality lookup could not complete",
                                        reason="quality_lookup_failed") from None

    def download_track(self, track_spec: TrackSpec, *, language: str, quality: dict, protected_paths=(),
                       progress=None, artwork=None) -> DownloadOutcome:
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
        cover_context = None
        manager = self.ripper.download_manager
        register = manager.register_task
        timer = None

        def sample(task):
            nonlocal timer
            if cover_context.active:
                _sample_progress(task, progress)
                timer = asyncio.get_running_loop().call_later(.25, sample, task)

        async def capture(task):
            tasks.append(task)
            await register(task)
            if progress and timer is None:
                sample(task)

        async def rip_song():
            nonlocal cover_context
            song = Song(id=track_spec.song_id, storefront=normalize_region(track_spec.storefront), url="", type=URLType.Song)
            # Catalog QA already established the track's availability in an account region.
            from src import rip
            original = rip.check_song_existence

            async def verified(song_id, storefront):
                return (song_id, storefront) == (track_spec.song_id, song.storefront)

            cover_context = CoverContext(song_id=track_spec.song_id, artwork=artwork)
            token = _cover_context.set(cover_context)
            loop = asyncio.get_running_loop()
            factory = loop.get_task_factory()
            children = set()

            def track_child(loop, coro, **kwargs):
                child = (factory(loop, coro, **kwargs) if factory else asyncio.Task(coro, loop=loop, **kwargs))
                context = kwargs.get("context")
                owner = context.get(_cover_context) if context is not None else _cover_context.get()
                if owner is cover_context:
                    children.add(child)
                    child.add_done_callback(children.discard)
                    child.add_done_callback(_consume_cover_failure)
                return child

            loop.set_task_factory(track_child)
            rip.check_song_existence = verified
            try:
                await self.ripper.rip_song(song, "alac", Flags(language=language), playlist=playlist, timeout_sec=300)
            finally:
                cover_context.active = False
                cover_context.artwork = None
                if timer is not None:
                    timer.cancel()
                    _sample_progress(tasks[0], progress)
                try:
                    loop.set_task_factory(factory)
                    leftovers = tuple(children)
                    for leftover in leftovers:
                        leftover.cancel()
                    if leftovers:
                        await asyncio.gather(*leftovers, return_exceptions=True)
                finally:
                    rip.check_song_existence = original
                    _cover_context.reset(token)

        try:
            manager.register_task = capture
            download.dirPathFormat, download.playlistDirPathFormat = str(album_scope), str(playlist_scope)
            download.afterDownloaded = ""
            with self.runtime.scoped_media(self.root, staging=staging, ffmpeg_bin=self.ffmpeg_bin,
                                           on_prepared=prepared.append, protected_paths=protected_paths):
                try:
                    self._run(rip_song(), timeout=360)
                except TimeoutError:
                    pass  # Inspect any exact output the ripper finished before timing out.
                if not tasks:
                    return DownloadOutcome(False, status="retryable", reason="download_transient_failed")
                task, final = tasks[-1], prepared[-1] if prepared else None
                outcome = self._download_outcome(task, final, Status, CodecNotFoundException, SongNotPassIntegrityCheckException)
                if (task.status != Status.ALREADY_EXIST and task.metadata is not None
                        and isinstance(task.metadata.cover, (bytes, bytearray)) and cover_context.acquisition is not None
                        and hashlib.sha256(task.metadata.cover).hexdigest() == cover_context.acquisition["sha256"]
                        and outcome.staged_path is not None):
                    try:
                        tags = _mp4_tags(outcome.staged_path)
                        if _matching_cover_atom(tags, cover_context.acquisition) is not None:
                            return replace(outcome, cover_acquisition=cover_acquisition_fields(cover_context.acquisition))
                    except (OSError, ValueError, ValidationErrorBase):
                        pass  # Staged validation owns any container or access error.
                return outcome
        except ToolUnavailableError as error:
            return DownloadOutcome(False, status="retryable", reason=error.reason, error_type=type(error).__name__)
        except Exception as error:
            return DownloadOutcome(False, status="retryable", reason="download_adapter_failed",
                                   error_type=type(error).__name__)
        finally:
            manager.register_task = register
            download.dirPathFormat, download.playlistDirPathFormat, download.afterDownloaded = directory, playlist_dir, after
            self.manifests.clear()

    def _download_outcome(self, task, final, status, codec_error, integrity_error) -> DownloadOutcome:
        error = task.error
        if final is not None:
            final = scoped(final, self.root / "staging", root=self.root)
        if isinstance(error, ToolUnavailableError):
            return DownloadOutcome(False, final if final and final.is_file() else None, "retryable",
                                   error.reason, type(error).__name__)
        if final is None and isinstance(error, FileExistsError):
            return DownloadOutcome(False, status="needs_review", reason="staged_path_conflict",
                                   error_type=type(error).__name__)
        if isinstance(error, codec_error) or str(error) == "Lossless audio does not exist":
            return DownloadOutcome(False, status="no_alac", reason="no_alac_source")
        if str(error) == "Song not found on Apple Music":
            return DownloadOutcome(False, status="not_found", reason="not_found")
        if final is not None and final.is_file():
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
