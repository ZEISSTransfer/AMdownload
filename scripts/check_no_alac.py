"""A labelled controlled negative case, derived from a real CN master playlist."""
import asyncio
import json
import time

import music_runtime as runtime
from creart import it
from src.api import WebAPI
from src.config import Config
from src.flags import Flags
from src.logger import GlobalLogger
from src.rip import Ripper
from src.url import Song, URLType
from src.utils import get_codec_from_codec_id
from src.wrapper import WrapperClient
import m3u8


async def main():
    config, api, wrapper = it(Config), it(WebAPI), it(WrapperClient)
    if config.download.codecAlternative:
        raise RuntimeError('Codec alternatives must be disabled')
    source_id = '1507198415'
    master_url = await wrapper.m3u8(source_id)
    master_text = await api.download_m3u8(master_url)
    parsed = m3u8.loads(master_text, uri=master_url)
    original_count = len(parsed.playlists)
    parsed.playlists[:] = [playlist for playlist in parsed.playlists
                          if get_codec_from_codec_id(playlist.stream_info.audio) != 'alac']
    removed = original_count - len(parsed.playlists)
    if not removed or not parsed.playlists:
        raise RuntimeError('The negative fixture is not meaningful')
    fixture = parsed.dumps()
    fixture_url = 'https://fixture.invalid/no-alac-master.m3u8'
    attempts = []
    async def fixture_download(url):
        if url != fixture_url:
            attempts.append('unexpected_media_request')
            raise AssertionError('No audio or media-playlist request is allowed in the negative test')
        attempts.append('master_only')
        return fixture
    api.download_m3u8 = fixture_download
    # Keep this process-only fixture separate from real output and quality reports.
    output = runtime.ROOT/'tmp'/'no-alac-controlled-output'
    config.download.dirPathFormat = output.as_posix()+'/{album_artist}/{album}'
    config.download.saveCover = False
    config.download.saveLyrics = False
    logger = it(GlobalLogger).logger
    logger.remove()
    logger.add(lambda message: print(message.record['level'].name+': '+message.record['message'],flush=True),
               diagnose=False,backtrace=False)
    ripper = Ripper()
    async def fixture_master(task,codec,metadata):
        return fixture_url
    ripper._get_m3u8_url = fixture_master
    captured=[]
    register=ripper.download_manager.register_task
    async def capture(task):
        captured.append(task)
        await register(task)
    ripper.download_manager.register_task=capture
    await ripper.rip_song(Song(id=source_id,storefront='cn',url='',type=URLType.Song),'alac',
                          Flags(force_save=True,language='zh-Hans-CN'),timeout_sec=60)
    task=captured[-1]
    files=list(output.rglob('*')) if output.exists() else []
    result={'controlled_fixture':True,'real_catalog_negative':False,'source_song_id':source_id,
            'alac_variants_removed':removed,'retained_codecs':[get_codec_from_codec_id(p.stream_info.audio) for p in parsed.playlists],
            'status':str(task.status),'error_type':type(task.error).__name__ if task.error else None,
            'playlist_requests':attempts,'audio_files_created':sum(p.is_file() for p in files),
            'codec_alternatives_enabled':config.download.codecAlternative,
            'checked_at_utc':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())}
    result['passed']=(result['status']=='FAILED' and result['error_type']=='CodecNotFoundException'
                      and attempts==['master_only'] and result['audio_files_created']==0)
    (runtime.ROOT/'reports'/'strict-no-alac-controlled.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps(result,indent=2))
    return result['passed']


if __name__=='__main__':
    raise SystemExit(0 if runtime.run(main()) else 1)
