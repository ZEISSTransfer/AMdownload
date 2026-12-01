"""Download at most three explicitly selected CN tracks into staging."""
import argparse
import asyncio
import json
import re
import time

import music_runtime as runtime
from creart import it
from src.config import Config
from src.flags import Flags
from src.logger import GlobalLogger
from src.rip import Ripper
from src.save import prepare_paths
from src.url import Song, URLType
from src.wrapper import WrapperClient

logger = it(GlobalLogger).logger
logger.remove()
def safe_log(message):
    record = message.record
    text = record['message']
    text = re.sub(r'https?://\S+|skd://\S+', '[URL removed]', text)
    text = re.sub(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', '[token removed]', text)
    text = re.sub(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', '[account removed]', text)
    print(f"{record['level'].name}: {text}", flush=True)
logger.add(safe_log, diagnose=False, backtrace=False, level='INFO')


async def main(ids):
    config = it(Config)
    if config.download.codecAlternative or config.download.alacFix or not config.download.failedSongNotPassIntegrityCheck:
        raise RuntimeError('Strict ALAC integrity settings are required')
    if 'cn' not in (await it(WrapperClient).status()).get('regions', []):
        raise RuntimeError('A CN account session is required')
    ripper = Ripper()
    tasks = []
    register = ripper.download_manager.register_task
    async def capture(task):
        tasks.append(task)
        await register(task)
    ripper.download_manager.register_task = capture
    directory = runtime.ROOT/'reports'/'downloads'
    directory.mkdir(exist_ok=True)
    all_passed = True
    for song_id in ids:
        quality_path = runtime.ROOT/'reports'/'quality'/f'{song_id}.json'
        quality = json.loads(quality_path.read_text(encoding='utf-8'))
        if quality['selected_alac'] and not quality['selected_not_dominated_by_another_alac']:
            raise RuntimeError('Selected ALAC is below another available specification')
        began = time.monotonic()
        print(json.dumps({'song_id':song_id,'stage':'download_requested','codec':'alac'}), flush=True)
        song = Song(id=song_id, storefront='cn', url='', type=URLType.Song)
        await asyncio.wait_for(ripper.rip_song(song,'alac',Flags(language='zh-Hans-CN'),timeout_sec=300),timeout=360)
        task = next(task for task in reversed(tasks) if task.adamId == song_id)
        result = {'song_id':song_id,'storefront':'cn','status':str(task.status),
                  'error_type':type(task.error).__name__ if task.error else None,
                  'elapsed_seconds':round(time.monotonic()-began,2),
                  'expected_alac':quality['selected_alac'],
                  'checked_at_utc':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),
                  'downloaded_bytes':task.downloaded_bytes,'automatic_alac_repair':False}
        if task.m3u8Info:
            result['selected_codec_id']=task.m3u8Info.codec_id
            result['selected_bit_depth']=task.m3u8Info.bit_depth
            result['selected_sample_rate']=task.m3u8Info.sample_rate
        if str(task.status) == 'DONE' and task.metadata:
            final,_ = prepare_paths('alac',task.metadata)
            if not final.resolve().is_relative_to((runtime.ROOT/'staging').resolve()):
                raise RuntimeError('Output escaped staging')
            result['file']=str(final)
            result['bytes']=final.stat().st_size
        result['expected_rejection']=not quality['selected_alac']
        result['expected_behavior_observed']=(str(task.status)=='FAILED' and not quality['selected_alac']) or (
            str(task.status)=='DONE' and bool(quality['selected_alac']) and result.get('selected_codec_id')==quality['selected_alac']['codec_id'])
        all_passed &= result['expected_behavior_observed']
        (directory/f'{song_id}.json').write_text(json.dumps(result,indent=2,ensure_ascii=False),encoding='utf-8')
        print(json.dumps(result,ensure_ascii=False),flush=True)
    return all_passed


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('song_ids',nargs='+')
    args=parser.parse_args()
    if len(args.song_ids)>3 or any(not value.isdecimal() for value in args.song_ids):
        raise SystemExit('Provide one to three numeric test-song IDs')
    raise SystemExit(0 if runtime.run(main(args.song_ids)) else 1)
