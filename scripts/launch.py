"""Double-click entry points using bundled Python; no PowerShell policy changes."""
import json
import subprocess
import sys

from project_paths import APP, ROOT, FFMPEG_BIN, configure_environment, require_tools

configure_environment()

import backend
from catalog_metadata import normalize_regions
from task_store import ActiveInstanceError, RunLock


def run_tui(args):
    with RunLock(ROOT):
        require_tools("ffmpeg.exe", "ffprobe.exe")
        _, owner, status = backend.acquire_backend()
        try:
            if not normalize_regions(status.get("regions")):
                print("No Apple Music account is available. Run Login-AMdownload.cmd locally first.")
                return 1
            return subprocess.call([sys.executable, "-B", str(ROOT / "scripts" / "music_runtime.py"), *args], cwd=APP)
        finally:
            if owner:
                backend.stop_if_owner(owner)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    action, *args = argv or ["status"]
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
        _, owner, status = backend.acquire_backend()
        regions = normalize_regions(status.get("regions"))
        if regions:
            print(f"The Apple Music session is ready for {', '.join(regions)}. No music has been downloaded.")
        else:
            print("No signed-in Apple Music regions are available. No music has been downloaded.")
            if owner:
                backend.stop_if_owner(owner)
            return 1
    elif action == "tui":
        return run_tui(args)
    elif action in {"run", "retry", "tasks", "open", "client"}:
        import pipeline
        return pipeline.main("run" if action == "client" else action, args)
    else:
        raise RuntimeError("Unknown launcher action")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyboardInterrupt, EOFError):
        print("Local input cancelled. No automatic login retry will be made.")
        raise SystemExit(130)
    except ActiveInstanceError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)
    except (LookupError, FileNotFoundError):
        print("No matching task or file is available. Use launch.py tasks to list recent submissions.", file=sys.stderr)
        raise SystemExit(1)
    except Exception as error:
        print("Login did not complete; credentials were not written to a log." if len(sys.argv) > 1 and sys.argv[1] == "login"
              else f"Startup error ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1)
