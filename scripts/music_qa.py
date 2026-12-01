"""Query the logged-in CN account, saving specifications without signed URLs."""
import argparse
import asyncio
import json
import time

import music_runtime as runtime
from creart import it
from src.api import WebAPI
from src.config import Config
from src.quality import get_available_audio_quality
from src.utils import find_best_codec
from src.wrapper import WrapperClient
import m3u8


async def inspect(song_id):
    wrapper, api = it(WrapperClient), it(WebAPI)
    status = await wrapper.status()
    if 'cn' not in status.get('regions', []):
        raise RuntimeError('A CN account session is required')
    raw = await api.get_song_info(song_id, 'cn', 'zh-Hans-CN')
    if raw is None:
        raise RuntimeError('Track is not available in the CN catalog')
    attr = raw.attributes
    manifest_url = await wrapper.m3u8(song_id)
    manifest_text = await api.download_m3u8(manifest_url)
    parsed = m3u8.loads(manifest_text, uri=manifest_url)
    # Share the upstream quality implementation, with its already fetched master.
    original = api.download_m3u8
    async def cached(url):
        return manifest_text if url == manifest_url else await original(url)
    api.download_m3u8 = cached
    try:
        qualities = [quality.model_dump() for quality in await get_available_audio_quality(manifest_url)]
    finally:
        api.download_m3u8 = original
    chosen = find_best_codec(parsed, 'alac')
    selected = None
    if chosen:
        extra = chosen.media[0].extras
        selected = {'codec_id': chosen.stream_info.audio, 'bit_depth': int(extra['bit_depth']),
                    'sample_rate': int(extra['sample_rate']), 'channels': chosen.media[0].channels,
                    'average_bitrate': chosen.stream_info.average_bandwidth}
    media_duration = None
    if chosen:
        media_text = await api.download_m3u8(chosen.absolute_uri)
        media = m3u8.loads(media_text, uri=chosen.absolute_uri)
        media_duration = round(sum(float(segment.duration or 0) for segment in media.segments),9)
    alac = [quality for quality in qualities if quality['codec'] == 'alac']
    nondominated = bool(selected) and not any(
        q['bit_depth'] >= selected['bit_depth'] and q['sample_rate'] >= selected['sample_rate']
        and (q['bit_depth'] > selected['bit_depth'] or q['sample_rate'] > selected['sample_rate'])
        for q in alac if q.get('bit_depth') and q.get('sample_rate'))
    result = {'song_id': song_id, 'storefront': 'cn', 'title': attr.name, 'artist': attr.artistName,
              'album': attr.albumName, 'duration_ms': attr.durationInMillis, 'isrc': attr.isrc,
              'audio_traits': attr.audioTraits, 'qualities': qualities, 'selected_alac': selected,
              'selected_media_duration_seconds': media_duration,
              'selected_not_dominated_by_another_alac': nondominated,
              'queried_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
              'signed_urls_saved': False}
    directory = runtime.ROOT/'reports'/'quality'
    directory.mkdir(exist_ok=True)
    (directory/f'{song_id}.json').write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding='utf-8')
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
    raise SystemExit(0 if runtime.run(main(args.song_ids)) else 1)
