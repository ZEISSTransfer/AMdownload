"""Decode staged ALAC completely and import only files matching source QA."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

from launch import ROOT, FFMPEG_BIN
from project_paths import require_tools
import backend
from mutagen.mp4 import MP4

STAGING = ROOT/'staging'
LIBRARY = ROOT/'library'
QUARANTINE = ROOT/'quarantine'


def digest(path):
    value=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            value.update(chunk)
    return value.hexdigest()


def scoped(path, base):
    resolved=path.resolve()
    if not base.resolve().is_relative_to(ROOT.resolve()) or not resolved.is_relative_to(base.resolve()):
        raise RuntimeError('File operation escaped the intended project directory')
    return resolved


def catalog_id(path):
    tags=MP4(path).tags or {}
    values=tags.get('cnID',[])
    if not values or not str(values[0]).isdecimal():
        raise RuntimeError('An embedded Apple song ID is required')
    return str(values[0])


def check(path):
    path=scoped(path,STAGING)
    song_id=catalog_id(path)
    quality=json.loads((ROOT/'reports'/'quality'/f'{song_id}.json').read_text(encoding='utf-8'))
    expected=quality.get('selected_alac')
    if not expected or not quality.get('selected_not_dominated_by_another_alac'):
        raise RuntimeError('No accepted highest-specification ALAC reference is available')
    source_duration=quality.get('selected_media_duration_seconds')
    if not source_duration:
        raise RuntimeError('Source media duration is required before import')
    probe=subprocess.run([str(FFMPEG_BIN/'ffprobe.exe'),'-v','error','-protocol_whitelist','file,pipe',
                          '-select_streams','a','-show_entries',
                          'stream=index,codec_name,sample_rate,channels,bits_per_sample,bits_per_raw_sample,duration:format=duration,format_name',
                          '-of','json',str(path)],capture_output=True,text=True,encoding='utf-8',timeout=45)
    if probe.returncode:
        raise RuntimeError('ffprobe could not inspect the completed file')
    info=json.loads(probe.stdout)
    audio=info.get('streams',[])
    if len(audio)!=1:
        raise RuntimeError('Exactly one audio stream is required')
    stream=audio[0]
    tags=MP4(path).tags or {}
    actual={'codec':stream.get('codec_name'),'sample_rate':int(stream.get('sample_rate',0)),
            'bit_depth':int(stream.get('bits_per_raw_sample') or stream.get('bits_per_sample') or 0),
            'channels':int(stream.get('channels',0)),
            'duration_seconds':float(stream.get('duration') or info['format']['duration'])}
    decode=subprocess.run([str(FFMPEG_BIN/'ffmpeg.exe'),'-hide_banner','-nostdin','-v','error','-xerror',
                           '-err_detect','explode','-protocol_whitelist','file,pipe','-i',str(path),
                           '-map','0:a:0','-progress','pipe:1','-f','null','-'],
                          capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=300)
    progress={}
    for line in decode.stdout.splitlines():
        if '=' in line:
            key,value=line.split('=',1)
            progress[key]=value
    decoded_seconds=int(progress.get('out_time_us','0'))/1_000_000
    metadata={key:(tags.get(atom) or [''])[0] for key,atom in
              [('title','\xa9nam'),('artist','\xa9ART'),('album','\xa9alb')]}
    checks={
        'codec_is_alac':actual['codec']=='alac',
        'sample_rate_matches_source':actual['sample_rate']==expected['sample_rate'],
        'effective_bit_depth_matches_source':actual['bit_depth']==expected['bit_depth'],
        'channels_match_source':actual['channels']==int(expected['channels'].split('/')[0]),
        'highest_available_specification_confirmed':quality['selected_not_dominated_by_another_alac'],
        'container_duration_matches_media':abs(actual['duration_seconds']-source_duration)<=0.02,
        'decoded_duration_matches_media':abs(decoded_seconds-source_duration)<=0.02,
        'duration_matches_catalog':abs(actual['duration_seconds']-quality['duration_ms']/1000)<=0.25,
        'full_decode_exit_success':decode.returncode==0,
        'no_decoder_error_output':not decode.stderr.strip(),
        'decode_reached_end':progress.get('progress')=='end',
        'metadata_present':all(metadata.values()),
        'title_matches_catalog':metadata['title']==quality['title'],
        'embedded_song_id_matches_catalog':song_id==quality['song_id'],
    }
    return {'song_id':song_id,'file':str(path),'metadata':metadata,'actual':actual,
            'expected':expected,'source_media_duration_seconds':source_duration,
            'decoded_duration_seconds':decoded_seconds,'checks':checks,'passed':all(checks.values()),
            'sha256':digest(path),'bytes':path.stat().st_size,'decoder_exit_code':decode.returncode,
            'decoder_error_output_present':bool(decode.stderr.strip()),'network_protocols_allowed':['file','pipe'],
            'checked_at_utc':datetime.now(timezone.utc).isoformat(timespec='seconds')}


def move_audio(path,base):
    path=scoped(path,STAGING)
    destination=scoped(base/path.relative_to(STAGING.resolve()),base)
    destination.parent.mkdir(parents=True,exist_ok=True)
    if destination.exists():
        raise RuntimeError('Destination exists; no existing library or quarantine file will be overwritten')
    shutil.move(str(path),str(destination))
    for suffix in ('.lrc','.ttml'):
        sidecar=path.with_suffix(suffix)
        if sidecar.exists():
            target=scoped(destination.with_suffix(suffix),base)
            if not target.exists():
                shutil.move(str(sidecar),str(target))
    for cover in path.parent.glob('cover.*'):
        if cover.is_file():
            target=scoped(destination.parent/cover.name,base)
            if not target.exists():
                shutil.copy2(cover,target)
    return destination


def main(args):
    paths=[Path(value) for value in args.files] if args.files else sorted(STAGING.rglob('*.m4a'))
    paths=[scoped(path,STAGING) for path in paths]
    if not paths:
        print('No staged M4A files need validation.')
        return True
    require_tools("ffprobe.exe", "ffmpeg.exe")
    if args.fetch_quality:
        missing=[]
        for path in paths:
            try:
                song_id=catalog_id(path)
            except Exception:
                continue  # The normal validation loop will isolate this file.
            missing.append(song_id)
        missing=sorted(set(missing))
        was_running=backend.status()['running']
        if missing:
            backend.start()
            try:
                if 'cn' not in backend.status()['regions']:
                    raise RuntimeError('Run Login-AMdownload.cmd locally to restore the CN session')
                result=subprocess.run([sys.executable,'-B',str(ROOT/'scripts'/'music_qa.py'),*missing],
                                      stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=90*len(missing))
                if result.returncode:
                    raise RuntimeError('Quality lookup failed; files remain staged')
            finally:
                if not was_running:
                    backend.stop()
    directory=ROOT/'reports'/'validation'
    directory.mkdir(parents=True,exist_ok=True)
    index_path=ROOT/'reports'/'library-index.json'
    index=json.loads(index_path.read_text(encoding='utf-8')) if index_path.exists() else {}
    results=[]
    success=True
    for path in paths:
        try:
            record=check(path)
            if args.import_files:
                target=move_audio(path,LIBRARY if record['passed'] else QUARANTINE)
                record['imported']=record['passed']
                record['destination']=str(target)
                record['sha256_after_move']=digest(target)
                record['file_unchanged_by_import']=record['sha256_after_move']==record['sha256']
                if not record['file_unchanged_by_import']:
                    raise RuntimeError('Unexpected file change during import')
                if record['passed']:
                    index[record['song_id']]={'file':str(target),'sha256':record['sha256'],
                                             'metadata':record['metadata'],'audio':record['actual'],
                                             'validated_at_utc':record['checked_at_utc']}
                    backend.save_json(index_path,index)
            (directory/f"{record['song_id']}.json").write_text(json.dumps(record,indent=2,ensure_ascii=False),encoding='utf-8')
            success &= record['passed']
            results.append(record)
            print(json.dumps(record,ensure_ascii=False),flush=True)
        except Exception as error:
            success=False
            record={'file':str(path),'passed':False,'held_for_review':True,'error_type':type(error).__name__}
            if args.import_files and path.exists():
                try:
                    record['destination']=str(move_audio(path,QUARANTINE))
                    record['quarantined']=True
                except Exception as move_error:
                    record['quarantined']=False
                    record['isolation_error_type']=type(move_error).__name__
            results.append(record)
            print(json.dumps(record,ensure_ascii=False),flush=True)
    (directory/'latest-run.json').write_text(json.dumps(results,indent=2,ensure_ascii=False),encoding='utf-8')
    return success


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('files',nargs='*')
    parser.add_argument('--import',dest='import_files',action='store_true')
    parser.add_argument('--fetch-quality',action='store_true')
    args=parser.parse_args()
    try:
        raise SystemExit(0 if main(args) else 1)
    except (KeyboardInterrupt,EOFError):
        print('Validation/import cancelled.')
        raise SystemExit(130)
    except Exception as error:
        detail=str(error) if isinstance(error,RuntimeError) else type(error).__name__
        print('Validation/import stopped: '+detail)
        raise SystemExit(1)
