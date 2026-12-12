"""Inspect song metadata and source audio specifications for the signed-in account."""
import asyncio
import hashlib
import json
import re
import time

from catalog_metadata import (CatalogParser, build_source_info, default_language_for_regions, extract_edition_markers, format_edition,
                              normalize_region, normalize_regions, safe_metadata_text, source_fields, validate_language_tag)
from library_index import atomic_write_json
from project_paths import ROOT, configure_environment, scoped


def catalog_fields(data):
    """Project known catalog metadata, leaving private fields and nested resources out."""
    text_fields = ("title", "artist", "album", "album_artist", "album_id", "release_date", "album_release_date",
                   "edition", "composer", "record_label", "copyright", "upc", "isrc", "content_rating", "audio_locale")
    int_fields = ("track_number", "track_count", "disc_number")
    flags = ("is_single", "is_compilation", "is_apple_digital_master", "has_lyrics", "has_time_synced_lyrics", "has_artwork")
    result = {key: value for key in text_fields if (value := safe_metadata_text(data.get(key))) is not None}
    # Keep the strict comparison possible without writing the private original.
    if "title" in result and result["title"] != data["title"]:
        result["title_sha256"] = hashlib.sha256(data["title"].encode("utf-8")).hexdigest()
    elif re.fullmatch("[0-9a-f]{64}", str(data.get("title_sha256"))):
        result["title_sha256"] = data["title_sha256"]
    result.update((key, data[key]) for key in int_fields if type(data.get(key)) is int and data[key] > 0)
    if type(duration := data.get("duration_ms")) in (int, float) and duration > 0:
        result["duration_ms"] = duration
    result.update((key, data[key]) for key in flags if type(data.get(key)) is bool)
    for key in ("edition_markers", "genre_names", "audio_traits"):
        if isinstance(data.get(key), (list, tuple)):
            result[key] = [value for item in data[key] if (value := safe_metadata_text(item))]
    return result


def catalog_track_fields(raw):
    def field(item, name):
        return item.get(name) if isinstance(item, dict) else getattr(item, name, None)

    attr = field(raw, "attributes")
    if attr is None:
        return {}
    albums = field(field(raw, "relationships"), "albums")
    rows = field(albums, "data")
    album = rows[0] if isinstance(rows, (tuple, list)) and rows else None
    album_attr = field(album, "attributes")
    song_keys = {"title": "name", "artist": "artistName", "album": "albumName", "duration_ms": "durationInMillis",
                 "track_number": "trackNumber", "disc_number": "discNumber", "release_date": "releaseDate",
                 "genre_names": "genreNames", "composer": "composerName", "content_rating": "contentRating",
                 "isrc": "isrc", "audio_traits": "audioTraits", "audio_locale": "audioLocale",
                 "is_apple_digital_master": "isAppleDigitalMaster", "has_lyrics": "hasLyrics",
                 "has_time_synced_lyrics": "hasTimeSyncedLyrics"}
    album_keys = {"album_artist": "artistName", "album_release_date": "releaseDate", "track_count": "trackCount",
                  "record_label": "recordLabel", "copyright": "copyright", "upc": "upc",
                  "is_single": "isSingle", "is_compilation": "isCompilation"}
    data = {key: field(attr, name) for key, name in song_keys.items()}
    data.update((key, field(album_attr, name)) for key, name in album_keys.items())
    data["album_id"] = field(album, "id")
    data["album"] = data["album"] or field(album_attr, "name")
    data["has_artwork"] = any(field(field(item, "artwork"), "url") for item in (attr, album_attr))
    markers = extract_edition_markers(title=data["title"], album=data["album"], is_single=data["is_single"],
                                      is_compilation=data["is_compilation"])
    return catalog_fields({**data, "edition_markers": markers, "edition": format_edition(markers)})


def audio_fields(item):
    keys = ("codec_id", "codec", "bitrate", "average_bitrate", "channels", "sample_rate", "bit_depth")
    return {key: safe_metadata_text(item[key]) if isinstance(item[key], str) else item[key]
            for key in keys if type(item.get(key)) in (str, int, float, type(None)) and key in item}


def report_fields(source):
    """Project source data onto the quality report schema."""
    fields = ("selected_media_duration_seconds", "selected_not_dominated_by_another_alac")
    result = {key: source[key] for key in fields if type(source.get(key)) in (int, float, bool)
              or key in source and source[key] is None}
    for key in ("song_id", "queried_at_utc"):
        if value := safe_metadata_text(source.get(key)):
            result[key] = value
    selected = source.get("selected_alac")
    return {**result, **catalog_fields(source), **source_fields(source),
            "storefront": normalize_region(source.get("storefront")),
            "qualities": [audio_fields(item) for item in (source.get("qualities") or ()) if isinstance(item, dict)],
            "selected_alac": audio_fields(selected) if isinstance(selected, dict) else None, "signed_urls_saved": False}


async def inspect_source(song_id, raw, manifest_url, fetch_manifest, *, storefront, language, account_regions,
                         source_info=None):
    """Use the same ALAC selection as the ripper and retain only catalog fields and format data."""
    import m3u8
    from validate_audio import QualityReferenceError, quality_spec
    from src.quality import AudioQuality
    from src.utils import find_best_codec, get_codec_from_codec_id

    manifest_text = await fetch_manifest(manifest_url)
    parsed = m3u8.loads(manifest_text, uri=manifest_url)
    qualities = []
    for playlist in parsed.playlists:
        stream = playlist.stream_info
        if stream.audio and (codec := get_codec_from_codec_id(stream.audio)):
            media = playlist.media[0]
            qualities.append(AudioQuality(codec_id=stream.audio, codec=codec, bitrate=stream.bandwidth,
                                          average_bitrate=stream.average_bandwidth, channels=media.channels,
                                          sample_rate=media.extras.get('sample_rate'),
                                          bit_depth=media.extras.get('bit_depth')).model_dump())
    if not qualities:
        raise QualityReferenceError("The source master playlist has no readable audio variants")
    chosen = find_best_codec(parsed, 'alac')
    selected = None
    media_duration = None
    if chosen:
        extra = chosen.media[0].extras
        selected = {'codec_id': chosen.stream_info.audio, 'bit_depth': int(extra['bit_depth']),
                    'sample_rate': int(extra['sample_rate']), 'channels': chosen.media[0].channels,
                    'average_bitrate': chosen.stream_info.average_bandwidth}
        media_text = await fetch_manifest(chosen.absolute_uri)
        media = m3u8.loads(media_text, uri=chosen.absolute_uri)
        media_duration = round(sum(float(segment.duration or 0) for segment in media.segments),9)
        if not media_duration:
            raise ValueError('The selected media playlist has no measured duration')
    alac = [quality for quality in qualities if quality['codec'] == 'alac']
    if alac and selected is None:
        raise QualityReferenceError("ALAC variants exceed the configured selection limits",
                                    reason="alac_excluded_by_limits",
                                    retry_hint="Check maxSampleRate and maxBitDepth and retry.")
    nondominated = bool(selected) and not any(
        q['bit_depth'] >= selected['bit_depth'] and q['sample_rate'] >= selected['sample_rate']
        and (q['bit_depth'] > selected['bit_depth'] or q['sample_rate'] > selected['sample_rate'])
        for q in alac if q.get('bit_depth') and q.get('sample_rate'))
    catalog = catalog_track_fields(raw)
    source = source_info or build_source_info(link_region=storefront, account_regions=account_regions,
                                              requested_language=language, returned_labels=catalog)
    result = {"song_id": song_id, "storefront": storefront, **catalog, **source, "qualities": qualities,
              "selected_alac": selected, "selected_media_duration_seconds": media_duration,
              "selected_not_dominated_by_another_alac": nondominated,
              "queried_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    quality_spec(result)
    return report_fields(result)


async def inspect(song_id, *, storefront=None, language=None, root=ROOT):
    if not isinstance(song_id, str) or not song_id.isascii() or not song_id.isdecimal():
        raise ValueError("Only numeric song IDs are supported")
    if storefront is not None and normalize_region(storefront) is None:
        raise ValueError("Invalid storefront")
    if language is not None and validate_language_tag(language) is None:
        raise ValueError("Invalid language tag")
    from music_runtime import Config, WebAPI, WrapperClient, it
    from pipeline_source import SessionUnavailableError, guard_web_requests, inspect_catalog_track

    wrapper, api = it(WrapperClient), it(WebAPI)
    regions = normalize_regions((await wrapper.status()).get("regions"))
    if not regions:
        raise SessionUnavailableError("No Apple Music account is available")
    storefront = normalize_region(storefront) or regions[0]
    language = language or default_language_for_regions(regions, configured_language=it(Config).region.language,
                                                        link_region=storefront)
    if not hasattr(api, "_catalog_content_languages"):
        guard_web_requests(api)
    result, _, _ = await inspect_catalog_track(api, wrapper, song_id, storefront, language, regions, api.download_m3u8)
    report = scoped(root / "reports" / "quality" / f"{song_id}.json", root / "reports", root=root)
    atomic_write_json(report, result)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return result


async def main(ids, *, storefront=None, language=None):
    from validate_audio import ValidationErrorBase, lookup_failure_fields

    success = True
    for song_id in ids:
        try:
            await asyncio.wait_for(inspect(song_id, storefront=storefront, language=language), timeout=85)
        except Exception as error:
            success = False
            result = {"song_id": song_id, "quality_query_failed": type(error).__name__, "signed_urls_saved": False}
            if isinstance(error, ValidationErrorBase):
                result.update(reason=error.reason, **lookup_failure_fields(error))
            print(json.dumps(result, ensure_ascii=False), flush=True)
    return success


if __name__ == '__main__':
    configure_environment()
    parser = CatalogParser()
    parser.add_argument('song_ids', nargs='+')
    parser.add_catalog_options()
    args = parser.parse_args()
    if any(not value.isascii() or not value.isdecimal() for value in args.song_ids):
        raise SystemExit('Only numeric song IDs are supported')
    try:
        import music_runtime as runtime

        runtime.install_safe_logger()
        runtime.upstream.loop.set_exception_handler(lambda loop, context: None)
        raise SystemExit(0 if runtime.run(main(args.song_ids, storefront=args.storefront, language=args.language)) else 1)
    except Exception as error:
        print(json.dumps({'quality_query_failed': type(error).__name__, 'signed_urls_saved': False}), flush=True)
        raise SystemExit(1)
