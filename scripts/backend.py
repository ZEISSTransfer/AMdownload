"""Local, single-account wrapper-lite controller; no credentials in logs or argv."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import getpass
import gzip
import hashlib
import json
from multiprocessing.connection import Client, Listener
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.request

from catalog_metadata import normalize_regions, redact_message
from login_transport import GUEST_LOGIN_BLOCK, relay
from service_control import GUEST_SERVICE_BLOCK
from workspace_lock import workspace_lock

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend" / "lite-e51e370a6b06"
ASSETS = BACKEND / "qemu"
QEMU = ASSETS / "bin" / "qemu-system-x86_64.exe"
STATE = ROOT / "state"
CONTROL = STATE / "backend-control.json"
RUNTIME = ROOT / "reports" / "backend-runtime.json"
PATCHED = ASSETS / "lite-initramfs-local.cpio.gz"
STOP_LINE = b"q\n"
HTTP = "http://127.0.0.1:12340/status"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def save_json(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def identity(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    handle = kernel.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(exit_code)) or exit_code.value != 259:
            return None
        capacity = wintypes.DWORD(32768)
        name = ctypes.create_unicode_buffer(capacity.value)
        created, exited, kernel_time, user_time = [wintypes.FILETIME() for _ in range(4)]
        if not kernel.QueryFullProcessImageNameW(wintypes.HANDLE(handle), 0, name, ctypes.byref(capacity)):
            return None
        if not kernel.GetProcessTimes(wintypes.HANDLE(handle), ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(kernel_time), ctypes.byref(user_time)):
            return None
        return {"path": name.value.lower(), "created": (created.dwHighDateTime << 32) | created.dwLowDateTime}
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


def owner_alive(control):
    expected = control.get("supervisor_identity")
    return bool(expected and identity(control.get("supervisor_pid", 0)) == expected)


def _lifecycle():
    return workspace_lock(ROOT, "backend-lifecycle.lock", wait=True)


def status():
    with _lifecycle():
        return _status()


def _status():
    control = read_json(CONTROL)
    result = {"running": owner_alive(control), "ready": False, "regions": [], "accelerator": control.get("accelerator")}
    if result["running"]:
        result["qemu_pid"] = control.get("qemu_pid")
        try:
            with OPENER.open(HTTP, timeout=2) as response:
                data = json.load(response)
            result["ready"] = data.get("code") == 0
            result["regions"] = normalize_regions(data.get("data", {}).get("regions")) if result["ready"] else []
        except (OSError, ValueError):
            pass
    return result


def patch_initramfs():
    original = ASSETS / "lite-initramfs.cpio.gz"
    raw = gzip.decompress(original.read_bytes())
    chunks, pos, patched_count = [], 0, 0
    while pos + 110 <= len(raw):
        start = pos
        header = bytearray(raw[pos:pos + 110])
        if header[:6] not in (b"070701", b"070702"):
            raise RuntimeError("Unsupported initramfs archive format")
        size = int(header[54:62], 16)
        namesize = int(header[94:102], 16)
        name_start = pos + 110
        name = raw[name_start:name_start + namesize - 1].decode("utf-8")
        payload_start = (name_start + namesize + 3) & ~3
        payload = raw[payload_start:payload_start + size]
        next_pos = (payload_start + size + 3) & ~3
        if name in ("init", "./init"):
            text = payload.decode("utf-8").replace("/data/.lite-qemu-args", "/.lite-qemu-args")
            old_read = '/bin/busybox cat /sys/firmware/qemu_fw_cfg/by_name/lite_args/raw > /.lite-qemu-args'
            normalized_read = "/bin/busybox tr -d '\\r' < /sys/firmware/qemu_fw_cfg/by_name/lite_args/raw > /.lite-qemu-args"
            if text.count(old_read) != 1:
                raise RuntimeError("Guest argument loader differs from the audited version")
            text = text.replace(old_read, normalized_read)
            marker = 'if [ -s /.lite-qemu-args ]; then\n'
            if marker not in text:
                raise RuntimeError("Guest init differs from the audited version")
            text = text[:text.index(marker)] + '''# Local changes: arguments stay in initramfs RAM; service shutdown uses serial.
/bin/busybox chmod 600 /.lite-qemu-args 2>/dev/null || true
rc=0
if [ -s /.lite-qemu-args ]; then
    if /bin/busybox grep -qx -- '--login' /.lite-qemu-args; then
        LITE_ARGS_FILE=/.lite-qemu-args /system/bin/lite
        rc=$?
    else
        LITE_ARGS_FILE=/.lite-qemu-args /system/bin/lite </dev/null &
        lite_pid=$!
        while /bin/busybox kill -0 "$lite_pid" 2>/dev/null; do
            command=""
            if read -t 1 command; then
                if [ "$command" = "q" ]; then
                    /bin/busybox kill -TERM "$lite_pid" 2>/dev/null || true
                    break
                fi
            fi
        done
        wait "$lite_pid"
        rc=$?
    fi
fi
/bin/busybox rm -f /.lite-qemu-args
/bin/busybox sync
if /bin/busybox umount /data; then
    echo "[local-init] wrapper exited ($rc); data synced and unmounted; powering off"
else
    echo "[local-init] data unmount failed; powering off"
fi
/bin/busybox poweroff -f
'''
            old_login = '        LITE_ARGS_FILE=/.lite-qemu-args /system/bin/lite\n        rc=$?\n'
            if text.count(old_login) != 1:
                raise RuntimeError("Guest login block differs from the expected local version")
            text = text.replace(old_login, GUEST_LOGIN_BLOCK)
            service_start = text.index('        LITE_ARGS_FILE=/.lite-qemu-args /system/bin/lite </dev/null &')
            service_end = text.index('\n    fi\nfi\n/bin/busybox rm -f /.lite-qemu-args', service_start)
            text = text[:service_start] + GUEST_SERVICE_BLOCK + text[service_end:]
            payload = text.encode("utf-8")
            if b"/data/.lite-qemu-args" in payload:
                raise RuntimeError("Persistent credential argument path remains")
            header[54:62] = f"{len(payload):08x}".encode()
            if header[:6] == b"070702":
                header[102:110] = f"{sum(payload) & 0xffffffff:08x}".encode()
            chunks.append(bytes(header) + raw[name_start:payload_start])
            chunks.append(payload + b"\0" * (-len(payload) % 4))
            (ROOT / "reports" / "guest-init.local.sh").write_bytes(payload)
            patched_count += 1
        else:
            chunks.append(raw[start:next_pos])
        pos = next_pos
        if name == "TRAILER!!!":
            chunks.append(raw[pos:])
            break
    if patched_count != 1:
        raise RuntimeError("Expected exactly one guest init script")
    PATCHED.write_bytes(gzip.compress(b"".join(chunks), compresslevel=6, mtime=0))
    report = {"original_sha256": hashlib.sha256(original.read_bytes()).hexdigest(),
              "local_sha256": hashlib.sha256(PATCHED.read_bytes()).hexdigest(),
              "changes": ["login arguments in guest RAM", "no base64 credentials in host process command line",
                          "serial-controlled shutdown with data sync/unmount",
                          "explicit 2FA relay to a RAM file; no direct console input dependency",
                          "normalize CRLF before shell login-mode selection",
                          "bounded guest process-group shutdown with disk sync/unmount"],
              "apple_libraries_modified": False}
    save_json(ROOT / "reports" / "guest-patch.json", report)
    print("Local guest init prepared; upstream archive and original initramfs retained.")


def guest_args(path, login=None):
    arguments = ["--base-dir", "/data", "--host", "0.0.0.0", "--port", "12340",
                 "--tls", "auto", "--log-level", "warn" if login else "error"]
    if login:
        arguments += ["--login", login, "--code-from-file"]
    if any("\n" in arg or "\r" in arg for arg in arguments):
        raise RuntimeError("Login input contains a line break")
    path.write_text("\n".join(arguments) + "\n", encoding="utf-8", newline="\n")


def qemu_args(args_file, accelerator):
    if not PATCHED.exists():
        raise RuntimeError("Run prepare before starting the backend")
    return [str(QEMU), "-L", str(ASSETS / "bin"),
            "-accel", "whpx,kernel-irqchip=off" if accelerator == "whpx" else "tcg",
            "-cpu", "qemu64-v1,svm=off" if accelerator == "whpx" else "max", "-m", "512", "-smp", "2",
            "-kernel", str(ASSETS / "vmlinuz-lite-qemu"), "-initrd", str(PATCHED),
            "-append", "console=ttyS0 quiet net.ifnames=0 biosdevname=0", "-display", "none",
            "-serial", "stdio", "-monitor", "none", "-no-reboot",
            "-nic", "user,model=e1000,hostfwd=tcp:127.0.0.1:12340-:12340",
            "-drive", f"file={ASSETS / 'data.img'},format=raw,if=virtio",
            "-fw_cfg", f"name=lite_args,file={args_file}"]


def stop():
    with _lifecycle():
        _stop(read_json(CONTROL))


def stop_if_owner(expected_identity):
    with _lifecycle():
        control = read_json(CONTROL)
        if not expected_identity or control.get("supervisor_identity") != expected_identity or not owner_alive(control):
            return False
        _stop(control)
        return True


def _stop(control):
    if not owner_alive(control):
        print("Backend is stopped.")
        return
    with Client(control["pipe"], family="AF_PIPE", authkey=bytes.fromhex(control["key"])) as conn:
        conn.send_bytes(b'{"action":"stop"}')
        conn.recv_bytes()
    for _ in range(80):
        if not owner_alive(control):
            result = read_json(RUNTIME)
            if result.get("forced_stop") or not result.get("guest_shutdown_observed"):
                raise RuntimeError("Backend stopped without a confirmed clean guest shutdown; inspect backend-runtime.json")
            print("Backend stopped; guest shutdown confirmed." +
                  (" Native service required bounded termination." if result.get("native_termination_escalated") else ""))
            return
        time.sleep(0.5)
    raise RuntimeError("Backend shutdown did not finish; inspect backend-runtime.json")


def daemon():
    control = read_json(CONTROL)
    control.update(supervisor_pid=os.getpid(), supervisor_identity=identity(os.getpid()))
    listener = Listener(control["pipe"], family="AF_PIPE", authkey=bytes.fromhex(control["key"]))
    save_json(CONTROL, control)
    stopping = threading.Event()
    holder = {}
    log = (ROOT / "logs" / "backend-service.log").open("a", encoding="utf-8", buffering=1)

    def commands():
        while not stopping.is_set():
            try:
                with listener.accept() as conn:
                    message = json.loads(conn.recv_bytes())
                    if message.get("action") == "stop":
                        stopping.set()
                        proc = holder.get("process")
                        if proc and proc.poll() is None:
                            proc.stdin.write(STOP_LINE)
                            proc.stdin.flush()
                        conn.send_bytes(b'{"accepted":true}')
            except (OSError, EOFError, ValueError):
                if stopping.is_set():
                    break

    threading.Thread(target=commands, daemon=True).start()
    args_file = STATE / "service-args.txt"
    last_result = {}
    try:
        for accelerator in ("whpx", "tcg"):
            if stopping.is_set():
                break
            guest_args(args_file)
            log.write(f"[local-controller] starting {accelerator}, no account login requested\n")
            proc = subprocess.Popen(qemu_args(args_file, accelerator), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            holder["process"] = proc
            control.update(qemu_pid=proc.pid, qemu_identity=identity(proc.pid), accelerator=accelerator)
            save_json(CONTROL, control)
            clean_shutdown = threading.Event()
            termination = {"native_termination_escalated": False, "native_payload_exit_code": None}

            def capture(stream, clean):
                for raw_line in iter(stream.readline, b""):
                    line = raw_line.decode("utf-8", errors="replace")
                    if "[local-init] wrapper exited" in line:
                        clean.set()
                    if "[local-service] native-termination-escalated" in line:
                        termination["native_termination_escalated"] = True
                    native_exit = re.search(r'\[local-service\] payload-exit=(\d+)', line)
                    if native_exit:
                        termination["native_payload_exit_code"] = int(native_exit.group(1))
                    line = re.sub(r"(?i)(bearer\s+)[^\s]+", r"\1[redacted]", line)
                    line = re.sub(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[redacted-token]", line)
                    log.write(line)

            capture_thread = threading.Thread(target=capture, args=(proc.stdout, clean_shutdown), daemon=True)
            capture_thread.start()
            stop_started = None
            forced = False
            while proc.poll() is None:
                if stopping.is_set():
                    stop_started = stop_started or time.monotonic()
                    if time.monotonic() - stop_started > 30:
                        proc.terminate()  # Only this exact child, never unrelated QEMU processes.
                        forced = True
                        break
                else:
                    try:
                        with OPENER.open(HTTP, timeout=0.5) as response:
                            ready = json.load(response).get("code") == 0
                        if ready:
                            args_file.unlink(missing_ok=True)
                    except (OSError, ValueError):
                        pass
                time.sleep(0.5)
            proc.wait(timeout=5)
            capture_thread.join(timeout=3)
            last_result = {"accelerator": accelerator, "exit_code": proc.returncode,
                           "forced_stop": forced, "guest_shutdown_observed": clean_shutdown.is_set(), **termination,
                           "stopped_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            save_json(RUNTIME, last_result)
            with (ROOT / "reports" / "backend-run-history.jsonl").open("a", encoding="utf-8") as history:
                history.write(json.dumps(last_result) + "\n")
            if stopping.is_set() or proc.returncode == 0 or accelerator == "tcg":
                break
            log.write("[local-controller] WHPX failed; trying TCG without changing Windows settings\n")
    finally:
        args_file.unlink(missing_ok=True)
        listener.close()
        log.close()


def start():
    _, _, result = acquire_backend()
    print(json.dumps(result))


def acquire_backend():
    """Return ownership only for the child created inside this transition."""
    with _lifecycle():
        result = _status()
        if result["running"]:
            return False, None, result
        return _start()


def _start():
    with socket.socket() as check:
        try:
            check.bind(("127.0.0.1", 12340))
        except OSError:
            raise RuntimeError("Port 12340 is already in use; no process was stopped") from None
    control = {"pipe": r"\\.\pipe\AMdownload-lite-" + secrets.token_hex(8), "key": secrets.token_hex(32)}
    save_json(CONTROL, control)
    with (ROOT / "logs" / "backend-controller.log").open("a", encoding="utf-8") as output:
        child = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "daemon"],
                                 stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                 creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)
    expected = identity(child.pid)
    for _ in range(240):
        if child.poll() is not None:
            raise RuntimeError("Backend exited before readiness; inspect the local backend logs")
        result = _status()
        if result["ready"]:
            current = read_json(CONTROL)
            if (expected and current.get("supervisor_pid") == child.pid
                    and current.get("supervisor_identity") == expected and owner_alive(current)):
                return True, expected, result
            raise RuntimeError("Backend supervisor changed during startup")
        time.sleep(0.5)
    current = read_json(CONTROL)
    if expected and current.get("supervisor_pid") == child.pid and current.get("supervisor_identity") == expected:
        _stop(current)
    raise RuntimeError("Backend readiness timed out; login has not been attempted")


def login():
    with _lifecycle():
        return _login()


def _login():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("Login must be opened by the owner in a local interactive console")
    _stop(read_json(CONTROL))
    print("Enter credentials locally. This login session is not written to a log.")
    username = input("Apple ID: ").strip()
    password = getpass.getpass("Password (hidden): ")
    if not username or not password:
        raise RuntimeError("Login cancelled: empty input")
    args_file = STATE / ("login-" + secrets.token_hex(8) + ".args")
    accelerator = read_json(RUNTIME).get("accelerator", "tcg")
    attempt = {"flow_version": 3, "started_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "raw_console_logged": False, "credentials_logged": False}
    try:
        guest_args(args_file, username + ":" + password)
        password = username = ""
        print("Wait for the explicit '2FA code' prompt. Only phase names are reported; the raw console is not logged.")
        process = subprocess.Popen(qemu_args(args_file, accelerator), stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
        def checkpoint(progress):
            attempt.update(progress)
            save_json(ROOT / "reports" / "login-attempt.json", attempt)

        result = relay(process, on_ready=lambda: args_file.unlink(missing_ok=True), on_update=checkpoint)
        attempt.update(result)
        success = (result.get("wrapper_exit_code") == 0 and result.get("qemu_exit_code") == 0
                   and result.get("transport_ready") and not result.get("transport_protocol_error")
                   and not result.get("timed_out") and not result.get("cancelled"))
        if success:
            print("Login component completed. The launcher will now verify the Apple Music session.")
        else:
            print("Login did not complete. See reports/login-attempt.json for the last login phase.")
        return 0 if success else 1
    finally:
        args_file.unlink(missing_ok=True)
        password = username = ""
        attempt["finished_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        save_json(ROOT / "reports" / "login-attempt.json", attempt)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "start", "stop", "status", "login", "daemon"])
    action = parser.parse_args().action
    actions = {"prepare": patch_initramfs, "start": start, "stop": stop,
               "status": lambda: print(json.dumps(status())), "login": login, "daemon": daemon}
    try:
        result = actions[action]()
        return result if isinstance(result, int) else 0
    except Exception as error:
        if action == "login":
            print("Login could not complete. Credentials have not been saved to a log.")
        else:
            print(f"Backend error: {redact_message(error)}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
