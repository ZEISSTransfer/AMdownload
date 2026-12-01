"""Exercise 2FA transport in a tiny offline VM with a synthetic code only."""
import gzip
import json
from pathlib import Path
import subprocess
import sys
import time

import backend
from login_transport import GUEST_LOGIN_BLOCK, relay

ROOT = Path(__file__).resolve().parent.parent
raw = gzip.decompress((backend.ASSETS / "lite-initramfs.cpio.gz").read_bytes())
pos = 0
busybox = None
while pos + 110 <= len(raw):
    header = raw[pos:pos + 110]
    if header[:6] not in (b"070701", b"070702"):
        raise RuntimeError("Unexpected archive format")
    size, namesize = int(header[54:62], 16), int(header[94:102], 16)
    start = pos + 110
    name = raw[start:start + namesize - 1].decode()
    data_start = (start + namesize + 3) & ~3
    if name in ("bin/busybox", "./bin/busybox"):
        busybox = raw[data_start:data_start + size]
        break
    pos = (data_start + size + 3) & ~3
if not busybox or not busybox.startswith(b"\x7fELF"):
    raise RuntimeError("Public bundled BusyBox not found")
del raw


def entry(name, mode, data=b"", major=0, minor=0):
    encoded = name.encode() + b"\0"
    values = [1, mode, 0, 0, 1, 0, len(data), 0, 0, major, minor, len(encoded), 0]
    header = b"070701" + b"".join(f"{value:08x}".encode() for value in values)
    prefix = header + encoded
    return prefix + b"\0" * (-len(prefix) % 4) + data + b"\0" * (-len(data) % 4)


fake = b'''#!/bin/busybox sh
echo "Enter your 2FA code into /data/2fa.txt"
count=0
while [ ! -s /data/2fa.txt ] && [ "$count" -lt 20 ]; do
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
exit 3
'''
native = 'LITE_ARGS_FILE=/.lite-qemu-args /bin/busybox setsid /system/bin/lite </dev/null &'
replacement = 'LITE_ARGS_FILE=/.lite-qemu-args /bin/busybox setsid /bin/busybox sh /fake-lite.sh </dev/null &'
assert GUEST_LOGIN_BLOCK.count(native) == 1
guest = '''#!/bin/busybox sh
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
/bin/busybox mount -t devtmpfs devtmpfs /dev
/bin/busybox mount -t tmpfs tmpfs /data
if [ -t 0 ]; then echo "[probe] stdin-isatty=1"; else echo "[probe] stdin-isatty=0"; fi
'''
guest += GUEST_LOGIN_BLOCK.replace(native, replacement)
guest += '''
/bin/busybox sync
/bin/busybox umount /data
/bin/busybox poweroff -f
'''
archive = b"".join(entry(name, 0o40755) for name in ("bin", "dev", "proc", "sys", "data"))
archive += entry("dev/console", 0o20600, major=5, minor=1)
archive += entry("dev/null", 0o20666, major=1, minor=3)
archive += entry("bin/busybox", 0o100755, busybox)
archive += entry("init", 0o100755, guest.encode())
archive += entry("fake-lite.sh", 0o100755, fake)
archive += entry("TRAILER!!!", 0)
image = ROOT / "tmp" / "login-console-probe.cpio.gz"
image.write_bytes(gzip.compress(archive, mtime=0))

arguments = [str(backend.QEMU), "-L", str(backend.ASSETS / "bin"),
             "-accel", "whpx,kernel-irqchip=off", "-cpu", "qemu64-v1,svm=off",
             "-m", "128", "-smp", "2", "-kernel", str(backend.ASSETS / "vmlinuz-lite-qemu"),
             "-initrd", str(image), "-append", "console=ttyS0 quiet net.ifnames=0 biosdevname=0",
             "-display", "none", "-serial", "stdio", "-monitor", "none", "-no-reboot", "-nic", "none"]
assert "-drive" not in arguments and "-fw_cfg" not in arguments
cancel_test = '--cancel' in sys.argv
delay_ms = int(next((arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--input-delay-ms=')), '0'))
if not 0 <= delay_ms <= 15000:
    raise ValueError('Probe delay is outside the allowed range')
process = subprocess.Popen(arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
def cancel_provider():
    raise KeyboardInterrupt

def delayed_provider():
    time.sleep(delay_ms / 1000)
    return "314159"

result = relay(process, code_provider=cancel_provider if cancel_test else delayed_provider, timeout=40)
result.update({"checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "network_device": "none", "account_disk_attached": False,
               "apple_components_executed": False, "input_was_synthetic": True,
               "tested_production_guest_relay": True})
result["passed"] = all([result.get("transport_ready"), result.get("twofa_requested") == 1,
                        result.get("codes_submitted") == 1, result.get("code_delivery_acknowledged"),
                        result.get("wrapper_consumed_code"), result.get("wrapper_exit_code") == 0,
                        result.get("qemu_exit_code") == 0, result.get("probe_simulated_code_accepted"),
                        not result.get("timed_out"), not result.get("forced_stop")])
if cancel_test:
    result["passed"] = all([result.get("transport_ready"), result.get("twofa_requested") == 1,
                            result.get("codes_submitted") == 0, result.get("cancelled"),
                            result.get("qemu_exit_code") == 0, not result.get("forced_stop"),
                            not result.get("timed_out")])
result["cancel_test"] = cancel_test
result["input_delay_ms"] = delay_ms
report_name = 'login-transport-cancel-check.json' if cancel_test else 'login-transport-check.json'
if delay_ms:
    report_name = f'login-transport-delay-{delay_ms}-check.json'
(ROOT / "reports" / report_name).write_text(json.dumps(result, indent=2), encoding="utf-8")
print(json.dumps(result, indent=2))
raise SystemExit(0 if result["passed"] else 1)
