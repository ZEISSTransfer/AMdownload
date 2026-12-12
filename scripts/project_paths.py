"""Windows deployment paths shared by the launchers and validation tools."""
import os
from pathlib import Path
import shutil
import sys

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


def scoped(path: Path, base: Path, *, root: Path = ROOT) -> Path:
    """Resolve a path within a project directory, including through Windows junctions."""
    if ".." in path.parts or ".." in base.parts:
        raise ValueError("Traversal is outside the intended file scope")
    if os.name == "nt" and any(":" in part or Path(part).is_reserved() or part.endswith((" ", "."))
                                or any(ord(c) < 32 or c in '<>"|?*' for c in part)
                                for item in (path, base) for part in item.parts if part != item.anchor):
        raise ValueError("Windows devices and alternate data streams are outside the intended file scope")
    project = root.resolve()
    base = Path(os.path.abspath(base))
    relative = base.relative_to(Path(os.path.abspath(root)))
    absolute = Path(os.path.abspath(path))
    if not absolute.is_relative_to(base):
        raise ValueError("File operation escaped the intended project directory")
    boundary = base.resolve()
    resolved = absolute.resolve()
    if boundary != project / relative or resolved != boundary / absolute.relative_to(base):
        raise ValueError("File operation escaped the intended project directory")
    if os.name == "nt" and any(":" in part for part in resolved.relative_to(boundary).parts):
        raise ValueError("Alternate data streams are outside the intended file scope")
    return resolved


def scoped_files(base: Path, pattern: str, *, root: Path = ROOT):
    """Check each directory before descent, including Windows junctions."""
    base = scoped(base, base, root=root)
    if not base.exists():
        return
    directories = [base]
    while directories:
        directory = scoped(directories.pop(), base, root=root)
        for candidate in directory.iterdir():
            path = scoped(candidate, base, root=root)
            if path != candidate:
                continue
            if path.is_dir():
                directories.append(path)
            elif path.match(pattern) and path.is_file():
                yield path


def require_tools(*names):
    missing = [name for name in names if not (FFMPEG_BIN / name).is_file()]
    if missing:
        raise RuntimeError("Missing " + ", ".join(missing) +
                           ". Install FFmpeg and set AMDOWNLOAD_FFMPEG_BIN to its bin directory.")


def configure_environment():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    os.environ.update({key: str(value) for key, value in {
        "TEMP": ROOT / "tmp", "TMP": ROOT / "tmp", "TMPDIR": ROOT / "tmp",
        "PIP_CACHE_DIR": ROOT / "cache" / "pip", "UV_CACHE_DIR": ROOT / "cache" / "uv",
        "XDG_CACHE_HOME": ROOT / "cache", "XDG_CONFIG_HOME": ROOT / "state" / "config",
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "PYTHONNOUSERSITE": "1",
    }.items()})
    os.environ["PATH"] = str(FFMPEG_BIN) + os.pathsep + os.environ.get("PATH", "")


if __name__ == "__main__":
    print(FFMPEG_BIN)
