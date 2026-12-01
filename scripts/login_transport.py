"""A local 2FA relay. Only phase names and numeric error codes leave the parser."""
from __future__ import annotations

import getpass
import json
import queue
import re
import subprocess
import threading
import time


GUEST_LOGIN_BLOCK = r'''
        # The Android callback always uses file input; the file target is RAM.
        /bin/busybox stty -echo 2>/dev/null || true
        /bin/busybox rm -f /.local-2fa-code /.local-2fa-code.tmp /data/2fa.txt
        /bin/busybox ln -s /.local-2fa-code /data/2fa.txt
        umask 077
        echo "[local-login] transport-ready"
        LITE_ARGS_FILE=/.lite-qemu-args /bin/busybox setsid /system/bin/lite </dev/null &
        lite_pid=$!
        (
            while IFS= read -r command; do
                case "$command" in
                    c??????)
                        code=${command#c}
                        case "$code" in
                            *[!0-9]*) echo "[local-login] code-rejected" ;;
                            *)
                                /bin/busybox printf '%s\n' "$code" > /.local-2fa-code.tmp
                                /bin/busybox mv -f /.local-2fa-code.tmp /.local-2fa-code
                                /bin/busybox ln -sf /.local-2fa-code /data/2fa.txt
                                echo "[local-login] code-forwarded"
                                ;;
                        esac
                        unset code command
                        ;;
                    q)
                        /bin/busybox kill -TERM -- "-$lite_pid" 2>/dev/null || /bin/busybox kill -TERM "$lite_pid" 2>/dev/null || true
                        break
                        ;;
                esac
            done
        ) </dev/console &
        input_pid=$!
        wait "$lite_pid"
        rc=$?
        /bin/busybox kill -TERM "$input_pid" 2>/dev/null || true
        wait "$input_pid" 2>/dev/null || true
        /bin/busybox rm -f /data/2fa.txt /.local-2fa-code /.local-2fa-code.tmp
        echo "[local-login] wrapper-exit=$rc"
'''


def send_paced(process, payload):
    """Avoid losing input in the emulated UART receive FIFO on Windows/WHPX."""
    for byte in payload:
        process.stdin.write(bytes([byte]))
        process.stdin.flush()
        time.sleep(0.06)


def request_owner_code():
    while True:
        code = getpass.getpass("2FA code (6 digits, hidden; Enter cancels): ").strip()
        if not code:
            raise KeyboardInterrupt
        if re.fullmatch(r"[0-9]{6}", code):
            return code
        print("Enter exactly six digits. The value was not sent or logged.")


def relay(process, code_provider=request_owner_code, on_ready=None, timeout=720, announce=print,
          on_update=None, delivery_timeout=5, read_timeout=15, result_timeout=120):
    events = queue.Queue()
    report = {"transport_ready": False, "twofa_requested": 0, "codes_submitted": 0,
              "code_delivery_acknowledged": False, "wrapper_consumed_code": False,
              "wrapper_exit_code": None, "auth_error_code": None, "timed_out": False,
              "cancelled": False, "raw_console_logged": False}

    def parse_output():
        buffer = ""
        seen = set()
        patterns = {
            "ready": r"\[local-login\] transport-ready",
            "twofa": r"Enter your 2FA code into",
            "delivered": r"\[local-login\] code-forwarded",
            "consumed": r"Code file detected! Logging in",
            "code_timeout": r"2FA code timeout",
            "wrapper_exit": r"\[local-login\] wrapper-exit=(-?\d+)",
            "auth_error": r"auth error: code=(-?\d+)",
            "probe_tty": r"\[probe\] stdin-isatty=([01])",
            "probe_accepted": r"\[probe\] simulated-code-accepted",
        }
        try:
            while True:
                chunk = process.stdout.read1(512)
                if not chunk:
                    break
                buffer = (buffer + chunk.decode("utf-8", errors="replace"))[-8192:]
                for name, pattern in patterns.items():
                    if name in seen:
                        continue
                    match = re.search(pattern, buffer)
                    if match:
                        # Numeric expressions need the terminating character, not
                        # a possibly partial value at the end of a pipe read.
                        if match.groups() and match.end() == len(buffer):
                            continue
                        seen.add(name)
                        events.put((name, int(match.group(1)) if match.groups() else None))
        finally:
            events.put(("eof", None))

    reader = threading.Thread(target=parse_output, daemon=True)
    reader.start()
    began = time.monotonic()
    deadline = began + timeout
    phase_deadline = None
    phase_timeout_reason = None

    def checkpoint(phase):
        report["phase"] = phase
        report["phase_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        report["elapsed_seconds"] = round(time.monotonic() - began, 2)
        if on_update:
            on_update(dict(report))

    checkpoint("starting_guest")
    eof = False
    try:
        while not eof or process.poll() is None or not events.empty():
            if time.monotonic() > deadline:
                report["timed_out"] = True
                report["timeout_reason"] = "total_deadline"
                announce("The login timed out. No automatic login retry will be made.")
                break
            if phase_deadline is not None and time.monotonic() > phase_deadline:
                report["timed_out"] = True
                report["timeout_reason"] = phase_timeout_reason
                announce({"guest_ack_timeout": f"No guest receipt within {delivery_timeout:g} seconds. The local input channel failed; stopping this attempt.",
                          "component_read_timeout": "The guest received input but the login component did not read it in time; stopping.",
                          "apple_result_timeout": "The login component read the code, but the authentication result timed out; stopping."}[phase_timeout_reason])
                break
            try:
                name, value = events.get(timeout=0.2)
            except queue.Empty:
                continue
            if name == "ready":
                report["transport_ready"] = True
                if on_ready:
                    on_ready()
                checkpoint("guest_ready")
                announce("Local login channel is ready. Waiting for Apple's response...")
            elif name == "twofa":
                report["twofa_requested"] += 1
                if not report["transport_ready"]:
                    report["transport_protocol_error"] = "verification_requested_before_transport_ready"
                    announce("The guest verification channel is not ready. Stop here; do not enter a code.")
                    break
                checkpoint("waiting_for_owner_2fa")
                announce("Apple is waiting for verification. Obtain a fresh code from your trusted device.")
                code = code_provider()
                if not re.fullmatch(r"[0-9]{6}", code):
                    raise ValueError("The local code provider returned an invalid value")
                send_paced(process, ("c" + code + "\n").encode("ascii"))
                code = ""
                report["codes_submitted"] += 1
                phase_deadline = time.monotonic() + delivery_timeout
                phase_timeout_reason = "guest_ack_timeout"
                checkpoint("waiting_for_guest_ack")
                announce("Code sent locally; waiting for confirmation...")
            elif name == "delivered":
                report["code_delivery_acknowledged"] = True
                phase_deadline = time.monotonic() + read_timeout
                phase_timeout_reason = "component_read_timeout"
                checkpoint("waiting_for_component_read")
                announce("Guest received the verification input.")
            elif name == "consumed":
                report["wrapper_consumed_code"] = True
                phase_deadline = time.monotonic() + result_timeout
                phase_timeout_reason = "apple_result_timeout"
                checkpoint("waiting_for_apple_result")
                announce("The Apple login component read the code; waiting for the result...")
            elif name == "wrapper_exit":
                report["wrapper_exit_code"] = value
                phase_deadline = None
                checkpoint("login_component_exited")
            elif name == "auth_error":
                report["auth_error_code"] = value
                announce(f"Apple returned authentication error code {value}.")
            elif name == "code_timeout":
                report["timed_out"] = True
                announce("The verification request expired. Stop here before trying again.")
            elif name == "probe_tty":
                report["probe_stdin_isatty"] = bool(value)
            elif name == "probe_accepted":
                report["probe_simulated_code_accepted"] = True
            elif name == "eof":
                eof = True
    except (KeyboardInterrupt, EOFError):
        report["cancelled"] = True
        announce("Cancelling this login attempt...")
    except (OSError, ValueError) as error:
        report["transport_error_type"] = type(error).__name__
        announce("The local verification channel could not complete. Stop here; no automatic login retry will be made.")
    finally:
        checkpoint("stopping_guest" if process.poll() is None else "guest_exited")
        if process.poll() is None:
            try:
                send_paced(process, b"q\n")
                process.wait(timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                process.terminate()  # This exact child only; never kill by name.
                process.wait(timeout=5)
                report["forced_stop"] = True
        reader.join(timeout=2)
        report["qemu_exit_code"] = process.returncode
        checkpoint("finished")
    return report
