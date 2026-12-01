"""Double-click entry points using bundled Python; no PowerShell policy changes."""
import json
import subprocess
import sys

from project_paths import APP, ROOT, FFMPEG_BIN, configure_environment, require_tools

configure_environment()

import backend


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action == "start":
        backend.start()
    elif action == "stop":
        backend.stop()
    elif action == "status":
        print(json.dumps(backend.status()))
    elif action == "login":
        code = backend.login()
        if code:
            return code
        backend.start()
        if "cn" in backend.status()["regions"]:
            print("The CN session is ready. No music has been downloaded.")
        else:
            print("CN is not available yet. Stop here and report the result; no music has been downloaded.")
            backend.stop()
            return 1
    elif action == "client":
        require_tools("ffmpeg.exe", "ffprobe.exe")
        backend.start()
        if "cn" not in backend.status()["regions"]:
            backend.stop()
            print("No CN account session is available. Open Login-AMdownload.cmd locally first.")
            return 1
        try:
            return subprocess.call([sys.executable, "-B", "main.py"], cwd=APP)
        finally:
            backend.stop()
    else:
        raise RuntimeError("Unknown launcher action")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyboardInterrupt, EOFError):
        print("Local input cancelled. No automatic login retry will be made.")
        raise SystemExit(130)
    except Exception as error:
        print("Login did not complete; credentials were not written to a log." if len(sys.argv) > 1 and sys.argv[1] == "login"
              else f"Startup error: {error}")
        raise SystemExit(1)
