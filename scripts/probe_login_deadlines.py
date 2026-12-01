"""Prove that missing guest receipts terminate promptly, using a local fixture."""
import json
from pathlib import Path
import subprocess
import sys
import time

from login_transport import relay

ROOT = Path(__file__).resolve().parent.parent
fixture = '''import sys
print("[local-login] transport-ready", flush=True)
print("Enter your 2FA code into /data/2fa.txt", flush=True)
for line in sys.stdin:
    if line.strip() == "q":
        break
'''
process = subprocess.Popen([sys.executable, '-B', '-u', '-c', fixture], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           creationflags=subprocess.CREATE_NO_WINDOW)
began = time.monotonic()
updates = []
result = relay(process, code_provider=lambda: '314159', timeout=20,
               delivery_timeout=2, on_update=lambda progress: updates.append(dict(progress)))
elapsed = time.monotonic() - began
result.update({'elapsed_test_seconds': round(elapsed, 2), 'apple_components_executed': False,
               'account_data_used': False, 'input_was_synthetic': True,
               'checkpoint_phases': [update['phase'] for update in updates]})
result['passed'] = all([result.get('timeout_reason') == 'guest_ack_timeout', result.get('timed_out'),
                        not result.get('code_delivery_acknowledged'), elapsed < 8,
                        not result.get('forced_stop'), result.get('qemu_exit_code') == 0,
                        'waiting_for_guest_ack' in result['checkpoint_phases']])
(ROOT/'reports'/'login-deadline-check.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
print(json.dumps(result,indent=2))
raise SystemExit(0 if result['passed'] else 1)
