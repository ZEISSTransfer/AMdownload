"""Open each validated ALAC in ffplay with the wrapper stopped; muted test."""
import hashlib
import json
from pathlib import Path
import subprocess
import time

from launch import ROOT, FFMPEG_BIN
import backend

if backend.status()['running']:
    raise SystemExit('Stop the wrapper before the independent playback check')
index=json.loads((ROOT/'reports'/'library-index.json').read_text(encoding='utf-8'))
results=[]
for song_id,entry in index.items():
    if backend.status()['running']:
        raise RuntimeError('The wrapper must remain stopped throughout independent playback')
    path=Path(entry['file']).resolve()
    if not path.is_relative_to((ROOT/'library').resolve()):
        raise RuntimeError('Playback path escaped the library')
    process=subprocess.run([str(FFMPEG_BIN/'ffplay.exe'),'-hide_banner','-loglevel','error','-nostats',
                            '-nodisp','-autoexit','-ss','30','-t','3','-volume','0',
                            '-protocol_whitelist','file,pipe',str(path)],
                           capture_output=True,timeout=20,creationflags=subprocess.CREATE_NO_WINDOW)
    digest=hashlib.sha256(path.read_bytes()).hexdigest()
    if backend.status()['running']:
        raise RuntimeError('The wrapper started during independent playback; repeat the check after stopping it')
    result={'song_id':song_id,'file':str(path),'wrapper_running':False,'player':'ffplay',
            'audio_muted_for_automated_check':True,'tested_seconds':3,'seek_position_seconds':30,
            'exit_code':process.returncode,'error_output_present':bool(process.stderr.strip()),
            'file_hash_unchanged':digest==entry['sha256'],'network_protocols_allowed':['file','pipe']}
    result['passed']=process.returncode==0 and not process.stderr.strip() and result['file_hash_unchanged']
    results.append(result)
report={'checked_at_utc':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),
        'checks':results,'all_passed':all(item['passed'] for item in results)}
(ROOT/'reports'/'independent-playback.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf-8')
print(json.dumps(report,indent=2,ensure_ascii=False))
raise SystemExit(0 if report['all_passed'] else 1)
