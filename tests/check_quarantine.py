"""Verify the daily importer rejects a labelled invalid container fixture."""
import json
from pathlib import Path
import subprocess
import sys
import uuid

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from launch import ROOT

folder=ROOT/'staging'/'_controlled_negative'
folder.mkdir(parents=True,exist_ok=True)
source=folder/f'invalid-container-fixture-{uuid.uuid4().hex[:8]}.m4a'
source.write_bytes(b'CONTROLLED INVALID CONTAINER. NOT APPLE MUSIC AUDIO.\n')
destination=ROOT/'quarantine'/source.relative_to(ROOT/'staging')
index=ROOT/'reports'/'library-index.json'
before=(index.read_bytes() if index.exists() else None)
latest=ROOT/'reports'/'validation'/'latest-run.json'
saved=latest.read_bytes() if latest.exists() else None
try:
    result=subprocess.run([sys.executable,'-B',str(ROOT/'scripts'/'validate_audio.py'),
                           '--import','--fetch-quality',str(source)],capture_output=True,text=True,
                          encoding='utf-8',timeout=30)
finally:
    if saved is not None:
        latest.parent.mkdir(parents=True,exist_ok=True)
        latest.write_bytes(saved)
    else:
        latest.unlink(missing_ok=True)
report={'controlled_invalid_container':True,'real_apple_audio':False,'return_code':result.returncode,
        'staged_fixture_removed':not source.exists(),'quarantined':destination.exists(),
        'library_index_unchanged':(index.read_bytes() if index.exists() else None)==before,
        'quarantine_file':str(destination)}
report['passed']=all([result.returncode==1,report['staged_fixture_removed'],report['quarantined'],report['library_index_unchanged']])
(ROOT/'reports').mkdir(parents=True,exist_ok=True)
(ROOT/'reports'/'quarantine-fixture-check.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
print(json.dumps(report,indent=2))
raise SystemExit(0 if report['passed'] else 1)
