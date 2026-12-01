"""Test the actual patched guest boot path, replacing Apple lite with a fixture.

The account disk is never opened. The disposable disk comes from the original
public ZIP; the VM has no network device. Only synthetic input is used.
"""
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import zipfile

import backend
from login_transport import relay, send_paced

ROOT = Path(__file__).resolve().parent.parent
service_stuck = '--service-stuck' in sys.argv
delay_ms = int(next((arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--input-delay-ms=')), '3500'))
if not 0 <= delay_ms <= 15000:
    raise ValueError('Probe delay is outside the allowed range')

fake = b'''#!/bin/busybox sh
echo "[full-probe] fixture-started"
echo "Enter your 2FA code into /data/2fa.txt"
count=0
while [ ! -s /data/2fa.txt ] && [ "$count" -lt 15 ]; do
    /bin/busybox sleep 1
    count=$((count + 1))
done
code=$(/bin/busybox cat /data/2fa.txt 2>/dev/null)
/bin/busybox rm -f /data/2fa.txt
if [ "$code" = "314159" ]; then
    echo "Code file detected! Logging in..."
    echo "[probe] simulated-code-accepted"
    exit 0
fi
echo "[full-probe] fixture-input-missing-or-incomplete"
exit 3
'''
if service_stuck:
    fake = b'''#!/bin/busybox sh
trap '' TERM
echo "[probe] service-fixture-ready"
while :; do /bin/busybox sleep 1; done
'''
raw = gzip.decompress(backend.PATCHED.read_bytes())
chunks, pos, replaced = [], 0, 0
while pos + 110 <= len(raw):
    start = pos
    header = bytearray(raw[pos:pos + 110])
    if header[:6] not in (b'070701', b'070702'):
        raise RuntimeError('Unexpected archive format')
    size, nlen = int(header[54:62], 16), int(header[94:102], 16)
    name_start = pos + 110
    name = raw[name_start:name_start + nlen - 1].decode()
    payload_start = (name_start + nlen + 3) & ~3
    next_pos = (payload_start + size + 3) & ~3
    if name in ('system/bin/lite', './system/bin/lite'):
        header[54:62] = f'{len(fake):08x}'.encode()
        if header[:6] == b'070702':
            header[102:110] = f'{sum(fake) & 0xffffffff:08x}'.encode()
        chunks += [bytes(header) + raw[name_start:payload_start], fake + b'\0' * (-len(fake) % 4)]
        replaced += 1
    else:
        chunks.append(raw[start:next_pos])
    pos = next_pos
    if name == 'TRAILER!!!':
        chunks.append(raw[pos:])
        break
if replaced != 1:
    raise RuntimeError('The real lite executable was not replaced exactly once')
image = ROOT / 'tmp' / 'full-login-probe.cpio.gz'
image.write_bytes(gzip.compress(b''.join(chunks), compresslevel=6, mtime=0))
del raw, chunks

disk = ROOT / 'tmp' / 'full-login-probe-data.img'
archive = ROOT / 'packages' / 'wrapper-lite-e51e370a6b06-windows-x86_64.zip'
with zipfile.ZipFile(archive) as package:
    names = [name for name in package.namelist() if name.replace('\\', '/').endswith('qemu/data.img')]
    if len(names) != 1:
        raise RuntimeError('The original public blank disk was not found')
    disk.write_bytes(package.read(names[0]))

args_file = ROOT / 'tmp' / 'full-login-probe-args.txt'
backend.guest_args(args_file, None if service_stuck else 'offline-fixture:NOT-A-REAL-PASSWORD')
legacy_crlf = '--legacy-crlf' in sys.argv
if legacy_crlf:
    args_file.write_bytes(args_file.read_bytes().replace(b'\n', b'\r\n'))
arguments = backend.qemu_args(args_file, 'whpx')
arguments[arguments.index('-initrd') + 1] = str(image)
arguments[arguments.index('-nic') + 1] = 'none'
arguments[arguments.index('-drive') + 1] = f'file={disk},format=raw,if=virtio'
assert str(backend.ASSETS / 'data.img') not in ' '.join(arguments)
assert arguments[arguments.index('-nic') + 1] == 'none'

case = 'service-stuck' if service_stuck else f'{delay_ms}-' + ('crlf' if legacy_crlf else 'lf')
transcript_path = ROOT / 'reports' / f'full-login-probe-{case}-synthetic-console.txt'
transcript = transcript_path.open('wb')
process = subprocess.Popen(arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)

class FixtureOutput:
    def __init__(self, stream):
        self.stream = stream
    def read1(self, count):
        chunk = self.stream.read1(count)
        transcript.write(chunk)
        transcript.flush()
        return chunk

process.stdout = FixtureOutput(process.stdout)

def provider():
    time.sleep(delay_ms / 1000)
    return '314159'

try:
    if service_stuck:
        ready=threading.Event()
        chunks=[]
        def collect():
            while True:
                chunk=process.stdout.read1(512)
                if not chunk: break
                chunks.append(chunk)
                if b'[probe] service-fixture-ready' in b''.join(chunks)[-2048:]: ready.set()
        reader=threading.Thread(target=collect,daemon=True)
        reader.start()
        if not ready.wait(timeout=15):
            process.terminate()
            raise RuntimeError('Service fixture did not start')
        send_paced(process,b'q\n')
        try:
            process.wait(timeout=28)
        except subprocess.TimeoutExpired:
            process.terminate()
            raise RuntimeError('Bounded guest shutdown failed')
        reader.join(timeout=2)
        captured=b''.join(chunks)
        result={'qemu_exit_code':process.returncode,
                'native_termination_escalated':b'[local-service] native-termination-escalated' in captured,
                'data_synced_and_unmounted':b'data synced and unmounted' in captured,
                'service_stuck_fixture':True}
    else:
        result = relay(process, code_provider=provider, timeout=45)
finally:
    transcript.close()
    args_file.unlink(missing_ok=True)
result.update({'input_delay_ms': delay_ms, 'full_production_guest_boot': True,
               'input_line_endings': 'CRLF compatibility input' if legacy_crlf else 'LF',
               'apple_lite_replaced_with_fixture': True, 'account_disk_attached': False,
               'network_device': 'none', 'synthetic_console': str(transcript_path),
               'checked_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())})
result['passed'] = all([result.get('transport_ready'), result.get('code_delivery_acknowledged'),
                        result.get('wrapper_consumed_code'), result.get('wrapper_exit_code') == 0,
                        result.get('probe_simulated_code_accepted'), result.get('qemu_exit_code') == 0,
                        not result.get('timed_out'), not result.get('forced_stop')])
if service_stuck:
    result['passed']=all([result['qemu_exit_code']==0,result['native_termination_escalated'],result['data_synced_and_unmounted']])
(ROOT / 'reports' / f'full-login-probe-{case}.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
print(json.dumps(result, indent=2))
raise SystemExit(0 if result['passed'] else 1)
