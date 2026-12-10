"""Windows deployment paths shared by the launchers and validation tools."""
import os
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app" / "amd-e1fc954b1dcb"


def ffmpeg_directory():
    override = os.environ.get("AMDOWNLOAD_FFMPEG_BIN")
    if override:
        return Path(override).expanduser().resolve()
    executable = shutil.which("ffmpeg.exe")
    if executable:
        return Path(executable).resolve().parent
    # Older deployments placed the pinned FFmpeg distribution beside the project.
    return ROOT.parent / "FFmpeg" / "9.0.2" / "ffmpeg-9.0.2-essentials_build" / "bin"


FFMPEG_BIN = ffmpeg_directory()


def require_tools(*names):
    missing = [name for name in names if not (FFMPEG_BIN / name).is_file()]
    if missing:
        raise RuntimeError("Missing " + ", ".join(missing) +
                           ". Install FFmpeg and set AMDOWNLOAD_FFMPEG_BIN to its bin directory.")


def configure_environment():
    os.environ.update({key: str(value) for key, value in {
        "TEMP": ROOT / "tmp", "TMP": ROOT / "tmp", "TMPDIR": ROOT / "tmp",
        "PIP_CACHE_DIR": ROOT / "cache" / "pip", "UV_CACHE_DIR": ROOT / "cache" / "uv",
        "XDG_CACHE_HOME": ROOT / "cache", "XDG_CONFIG_HOME": ROOT / "state" / "config",
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "PYTHONNOUSERSITE": "1",
    }.items()})
    os.environ["PATH"] = str(FFMPEG_BIN) + os.pathsep + os.environ.get("PATH", "")


if __name__ == "__main__":
    print(FFMPEG_BIN)
