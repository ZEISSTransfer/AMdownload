"""Query the logged-in CN account, saving specifications without signed URLs."""
import argparse
import asyncio
import json
import time

from library_index import atomic_write_json
from project_paths import ROOT, scoped


def report_fields(source):
    """Project source data onto the report schema. Manifest and account data stay in memory."""
    fields = ("song_id", "storefront", "link_region", "catalog_region", "account_regions", "account_region",
              "requested_language", "title", "artist", "album", "duration_ms", "isrc", "audio_traits",
              "selected_media_duration_seconds", "selected_not_dominated_by_another_alac", "queried_at_utc")
    audio_fields = ("codec_id", "codec", "bitrate", "average_bitrate", "channels", "sample_rate", "bit_depth")

    def audio(item):
        return {key: item[key] for key in audio_fields if key in item}

    selected = source["selected_alac"]
    return {**{key: source[key] for key in fields if key in source},
            "qualities": [audio(item) for item in source.get("qualities") or []],
            "selected_alac": audio(selected) if selected is not None else None, "signed_urls_saved": False}


async def inspect_source(song_id, raw, manifest_url, fetch_manifest, *, storefront, language, account_regions):
    """Use the same ALAC selection as the ripper and retain only catalog fields and format data."""
    import m3u8
    from validate_audio import QualityReferenceError, quality_spec
    from src.quality import AudioQuality
    from src.utils import find_best_codec, get_codec_from_codec_id

    attr = raw.attributes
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
    result = {'song_id': song_id, 'storefront': storefront, 'link_region': storefront,
            'catalog_region': storefront, 'account_regions': list(account_regions),
            'account_region': account_regions[0] if account_regions else None, 'requested_language': language,
            'title': attr.name, 'artist': attr.artistName, 'album': attr.albumName,
            'duration_ms': attr.durationInMillis, 'isrc': attr.isrc, 'audio_traits': attr.audioTraits,
            'qualities': qualities, 'selected_alac': selected, 'selected_media_duration_seconds': media_duration,
            'selected_not_dominated_by_another_alac': nondominated,
            'queried_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'signed_urls_saved': False}
    quality_spec(result)
    return result


async def inspect(song_id):
    from music_runtime import Config, WebAPI, WrapperClient, it

    wrapper, api = it(WrapperClient), it(WebAPI)
    regions = (await wrapper.status()).get('regions', [])
    if 'cn' not in regions:
        raise RuntimeError('A CN account session is required')
    language = it(Config).region.language
    raw = await api.get_song_info(song_id, 'cn', language)
    if raw is None:
        raise RuntimeError('Track is not available in the CN catalog')
    manifest_url = await wrapper.m3u8(song_id)
    result = await inspect_source(song_id, raw, manifest_url, api.download_m3u8,
                                  storefront='cn', language=language, account_regions=regions)
    report = scoped(ROOT / 'reports' / 'quality' / f'{song_id}.json', ROOT / 'reports', root=ROOT)
    atomic_write_json(report, report_fields(result))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return result


async def main(ids):
    success = True
    for song_id in ids:
        try:
            await asyncio.wait_for(inspect(song_id), timeout=75)
        except Exception as error:
            success = False
            print(json.dumps({'song_id':song_id,'quality_query_failed':type(error).__name__}), flush=True)
    return success


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('song_ids', nargs='+')
    args = parser.parse_args()
    if any(not value.isdecimal() for value in args.song_ids):
        raise SystemExit('Only numeric song IDs are supported')
    try:
        import music_runtime as runtime
        from pipeline_source import guard_web_requests

        guard_web_requests(runtime.it(runtime.WebAPI))
        raise SystemExit(0 if runtime.run(main(args.song_ids)) else 1)
    except Exception as error:
        print(json.dumps({'quality_query_failed': type(error).__name__, 'signed_urls_saved': False}), flush=True)
        raise SystemExit(1)
