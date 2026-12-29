"""Optional inline terminal frontend."""
import hashlib
import sys


def activate(root):
    version = hashlib.sha256((root / "config/cli-ui.lock.txt").read_bytes()).hexdigest()
    path = root / "app" / ("cli-ui-" + version)
    if path.is_dir() and str(path) not in sys.path:
        sys.path.insert(0, str(path))
