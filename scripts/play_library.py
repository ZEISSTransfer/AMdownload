"""A small local menu for the independently playable, validated ALAC library."""
from catalog_metadata import redact_message
from library_index import load_index
from playback_check import playback_path
from project_paths import ROOT, configure_environment
from validate_audio import ToolUnavailableError, _run_media_tool, digest


def main():
    configure_environment()
    entries = []
    for key, entry in load_index(ROOT / "reports" / "library-index.json").items():
        try:
            path = playback_path(key, entry)
        except (OSError, ValueError, RuntimeError):
            print("Skipped an invalid library entry.")
            continue
        entries.append((path, entry))
        audio, labels = entry["audio"], entry["metadata"]
        print(redact_message(f"{len(entries)}. {labels['artist']} - {labels['title']} "
                             f"({audio['bit_depth']}bit/{audio['sample_rate']/1000:g}kHz)"))
    if not entries:
        print("No validated tracks in the library yet.")
        return 0
    try:
        choice = int(input("Choose a number to play locally (Enter cancels): ")) - 1
    except (ValueError, EOFError, KeyboardInterrupt):
        return 0
    if not 0 <= choice < len(entries):
        raise SystemExit("Invalid selection")
    path, entry = entries[choice]
    if digest(path) != entry["sha256"]:
        raise SystemExit("Library file changed. Review it before playback.")
    result = _run_media_tool("ffplay.exe", ["-hide_banner", "-loglevel", "error", "-nostats",
                             "-autoexit", str(path)], timeout=None)
    return result.returncode or int(bool(result.stderr.strip()))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ToolUnavailableError:
        raise SystemExit("[retryable] tool_unavailable. Restore ffplay and file access, then retry.") from None
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(f"Playback stopped ({type(error).__name__}).") from None
