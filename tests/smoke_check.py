"""Check deployment and wrapper account status without login or song requests."""
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from project_paths import APP, ROOT, configure_environment
import backend

configure_environment()
sys.path.insert(0, str(APP))
os.chdir(APP)

from src.config import Config

config = Config.load_from_config()
checks = {
    "external_lite": not config.localInstance.enable and config.localInstance.wrapperType == "lite",
    "loopback_api": config.instance.url == "127.0.0.1:12340" and not config.instance.secure,
    "alac_only": not config.download.codecAlternative and config.download.codecPriority == ["alac"],
    "integrity_required": config.download.failedSongNotPassIntegrityCheck,
    "no_automatic_alac_repair": not config.download.alacFix,
    "selection_limits": config.download.maxSampleRate == 192000 and config.download.maxBitDepth == 24,
    "staging_output": Path(config.download.dirPathFormat).resolve().is_relative_to((ROOT / "staging").resolve()),
    "temp_on_project_drive": Path(tempfile.gettempdir()).resolve() == (ROOT / "tmp").resolve(),
    "ffmpeg_available": shutil.which("ffmpeg") is not None,
    "ffprobe_available": shutil.which("ffprobe") is not None,
}
dependencies = ["temari", "httpx", "pydantic", "textual", "lxml.etree", "pywidevine", "pyplayready"]
for module in dependencies:
    importlib.import_module(module)
checks["dependency_imports"] = True

status = backend.status()
account_regions = status["regions"]
result = subprocess.run([sys.executable, "-B", "main.py", "--legacy-ui"], input="status\nexit\n",
                        text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=45)
output = result.stdout + result.stderr
regions_line = re.search(r"Regions available on wrapper instance:[^\S\r\n]*([^\r\n]*)", output)
reported_regions = (
    [region for region in map(str.strip, regions_line[1].split(",")) if region] if regions_line else []
)
account_state = "backend_unavailable"
checks["account_status_confirmed"] = False
if status["running"] and status["ready"]:
    account_state = "logged_in" if account_regions else "unauthenticated"
    checks["account_status_confirmed"] = (
        regions_line is not None
        and reported_regions == account_regions
        and ("no available account" in output) == (not account_regions)
    )
checks["downloader_started"] = regions_line is not None
checks["downloader_exited_cleanly"] = result.returncode == 0 and "Exit." in output
checks["no_missing_ffmpeg_warning"] = "ffmpeg was not found" not in output
checks["no_traceback"] = "Traceback (most recent call last)" not in output

report = {
    "checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    "python": sys.version.split()[0],
    "ffmpeg": shutil.which("ffmpeg"),
    "ffprobe": shutil.which("ffprobe"),
    "backend_accelerator": status["accelerator"],
    "account_state": account_state,
    "account_regions": account_regions,
    "reported_regions": reported_regions,
    "backend_running": status["running"],
    "backend_ready": status["ready"],
    "checks": checks,
    "all_passed": all(checks.values()),
    "music_downloaded": False,
    "account_login_attempted": False,
}
(ROOT / "reports").mkdir(parents=True, exist_ok=True)
(ROOT / "reports" / "smoke-check.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
# Avoid saving raw output to disk because it may contain public developer tokens/URLs.
if not report["all_passed"]:
    print(output[-6000:])
print(json.dumps(report, indent=2))
raise SystemExit(0 if report["all_passed"] else 1)
