"""A small local menu for the independently playable, validated ALAC library."""
import json
from pathlib import Path
import subprocess

from launch import ROOT, FFMPEG_BIN

index_path = ROOT / 'reports' / 'library-index.json'
index = json.loads(index_path.read_text(encoding='utf-8')) if index_path.exists() else {}
if not index:
    print('No validated tracks in the library yet.')
    raise SystemExit(0)
entries=list(index.values())
for number,entry in enumerate(entries,1):
    audio=entry['audio']
    print(f"{number}. {entry['metadata']['artist']} - {entry['metadata']['title']} ({audio['bit_depth']}bit/{audio['sample_rate']/1000:g}kHz)")
try:
    choice=int(input('Choose a number to play locally (Enter cancels): '))-1
except (ValueError,EOFError,KeyboardInterrupt):
    raise SystemExit(0)
if not 0<=choice<len(entries):
    raise SystemExit('Invalid selection')
path=Path(entries[choice]['file']).resolve()
if not path.is_relative_to((ROOT/'library').resolve()):
    raise SystemExit('File is outside the validated library')
raise SystemExit(subprocess.call([str(FFMPEG_BIN/'ffplay.exe'),'-hide_banner','-loglevel','warning',
                                 '-autoexit','-protocol_whitelist','file,pipe',str(path)]))
