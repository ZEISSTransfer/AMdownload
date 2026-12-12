"""Open each validated ALAC in ffplay with the wrapper stopped, muted."""
import json
from pathlib import Path
import time

import backend
from catalog_metadata import report_safe
import library_index
from project_paths import ROOT, scoped
from validate_audio import ToolUnavailableError, _run_media_tool, digest


def playback_path(key, entry):
    song_id, _ = library_index.parse_index_key(key)
    if not library_index.valid_entry(entry) or not library_index.matching_index_entries({key: entry}, song_id):
        raise ValueError("Invalid library entry")
    return scoped(Path(entry["file"]), ROOT / "library", root=ROOT)


def check_entry(key, entry):
    song_id, tier = library_index.parse_index_key(key)
    result = dict(song_id=song_id, wrapper_running=False, player="ffplay", passed=False,
                  audio_muted_for_automated_check=True, tested_seconds=3, seek_position_seconds=30,
                  network_protocols_allowed=["file", "pipe"])
    if tier:
        result["index_key"] = key
    try:
        path = playback_path(key, entry)
        result.update(file=str(path), file_hash_unchanged=digest(path) == entry["sha256"])
        if not result["file_hash_unchanged"]:
            result.update(status="needs_review", reason="sha256_mismatch")
            return result
        process = _run_media_tool("ffplay.exe", ["-hide_banner", "-loglevel", "error", "-nostats",
                                  "-nodisp", "-autoexit", "-ss", "30", "-t", "3", "-volume", "0", str(path)],
                                  timeout=20)
        result.update(exit_code=process.returncode, error_output_present=bool(process.stderr.strip()),
                      file_hash_unchanged=digest(path) == entry["sha256"])
        result["passed"] = not process.returncode and not process.stderr.strip() and result["file_hash_unchanged"]
    except ToolUnavailableError as error:
        result.update(status=error.outcome, reason=error.reason, error_type=type(error).__name__,
                      retry_hint="Restore ffplay and file access, then retry playback.")
    except OSError:
        result.update(status="retryable", reason="library_file_unreadable")
    except (ValueError, RuntimeError):
        result.update(status="needs_review", reason="invalid_index_entry")
    return result


def main():
    if backend.status()["running"]:
        raise SystemExit("Stop the wrapper before the independent playback check")
    reports = ROOT / "reports"
    index = library_index.load_index(reports / "library-index.json")
    results = []
    for key, entry in index.items():
        if backend.status()["running"]:
            raise SystemExit("The wrapper must remain stopped throughout independent playback")
        results.append(check_entry(key, entry))
        if backend.status()["running"]:
            raise SystemExit("The wrapper started during playback. Stop it and repeat the check.")
    passed = bool(results) and all(item["passed"] for item in results)
    report = report_safe(dict(checked_at_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                              checks=results, all_passed=passed, signed_urls_saved=False))
    library_index.atomic_write_json(scoped(reports / "independent-playback.json", reports, root=ROOT), report)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(f"Playback check stopped ({type(error).__name__}).") from None
