"""Prepare a fresh installation or verify the configuration of an existing one."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import tomllib

import backend
from project_paths import APP, ROOT, require_tools


def prepare_config():
    template = (ROOT / "config" / "downloader.toml").read_text(encoding="utf-8")
    # The placeholder occurs inside quoted TOML strings.
    staging = json.dumps((ROOT / "staging").as_posix(), ensure_ascii=False)[1:-1]
    rendered = template.replace("@STAGING@", staging)
    expected = tomllib.loads(rendered)
    target = APP / "config.toml"
    if target.exists():
        current = target.read_bytes()
        if tomllib.loads(current.decode("utf-8-sig")) == expected:
            return
        upstream_hash = "f5583eeb1375abdda6148d4c369d0108ebd7492f74d840a0b68c691afb08c107"
        if hashlib.sha256(current).hexdigest() != upstream_hash:
            raise RuntimeError("Existing downloader config has local changes. Save a copy, "
                               "then move config.toml aside and rerun setup to render the template.")
    handle = tempfile.NamedTemporaryFile(dir=APP, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(rendered.encode("utf-8"))
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    require_tools("ffmpeg.exe", "ffprobe.exe", "ffplay.exe")
    for name in ("staging", "library", "quarantine", "cache", "tmp", "state", "logs", "reports"):
        (ROOT / name).mkdir(exist_ok=True)
    prepare_config()
    if not backend.PATCHED.is_file():
        backend.patch_initramfs()
    print("AMdownload is configured. Open Login-AMdownload.cmd for the first login.")


if __name__ == "__main__":
    main()
