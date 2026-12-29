from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import re
from time import monotonic

from catalog_metadata import redact_message


def clean(value):
    value = re.sub(r"https?://\S+", "[link]", str(value or ""), flags=re.I)
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]", " ", redact_message(value))


@dataclass(frozen=True)
class Row:
    title: str
    status: str
    quality: str = ""
    reason: str = ""
    folder: str = ""

    @classmethod
    def read(cls, track, pending=False):
        spec = track.get("expected") or {}
        rate, bits = spec.get("sample_rate"), spec.get("bit_depth")
        quality = f"ALAC {bits}bit/{rate / 1000:g}kHz" if bits and isinstance(rate, int) else track.get("codec_id")
        path = track.get("library_path")
        status = track["status"]
        if pending and status == "retryable":
            status = "waiting"
        return cls(clean(track.get("title") or track.get("song_id")), status, clean(quality),
                   clean(track.get("reason")), clean(Path(path).parent) if path else "")


@dataclass(frozen=True)
class Event:
    key: tuple
    seq: int
    phase: str
    index: int = -1
    rows: tuple = ()
    album: str = ""
    artist: str = ""
    received: int = 0
    total: int = 0
    when: float = 0
    kind: str = ""
    region: str = ""
    codec: str = ""


class Observer:
    """Project only display fields on the runner thread. One instance per submission."""
    def __init__(self, emit, artwork):
        self.emit, self.artwork = emit, artwork
        self.seq = 0
        self.positions = {}

    def __call__(self, task, phase, track=None, received=0, total=0):
        self.seq += 1
        key = task["task_id"], task["attempt_count"]
        rows, album, artist = (), "", ""
        update = track is not None and phase in ("Preparing transfer", "Verifying and importing", "Result")
        if phase == "Loading tracks" or (update and len(task["tracks"]) == 1):
            tracks = task["tracks"]
            self.positions = {id(t): i for i, t in enumerate(tracks)}
            rows = tuple(Row.read(t, phase != "Result") for t in tracks)
            first = tracks[0] if tracks else {}
            playlist = first.get("playlist_info") or {}
            album = clean(playlist.get("name") or first.get("album") or first.get("title"))
            artist = clean(playlist.get("curator") or first.get("album_artist") or first.get("artist"))
        elif update:
            rows = (Row.read(track, phase != "Result"),)
        source = track or next(iter(task.get("tracks", ())), {})
        region = source.get("catalog_region") or task.get("catalog_region") or task.get("link_region")
        kind = task.get("url_type")
        # The runner only accepts ALAC. Don't label non-audio resources or
        # treat a track's sample rate as a property of the whole album.
        codec = "ALAC" if kind in ("song", "album", "playlist") else ""
        self.emit(Event(key, self.seq, phase, self.positions.get(id(track), -1), rows,
                        album, artist, received, total, monotonic(), kind or "",
                        clean(region).upper() if region else "", codec))


class Model:
    def __init__(self):
        self.rows = []
        self.counts = Counter()
        self.event = Event((), 0, "Resolving")
        self.album = self.artist = ""
        self.kind = self.region = self.codec = ""
        self.speed = 0
        self.page = self.art = None

    def apply(self, event):
        old = self.event
        if event.seq <= old.seq or old.key and old.key != event.key:
            return
        self.kind = event.kind or self.kind
        self.region = event.region or self.region
        self.codec = event.codec or self.codec
        if event.phase == "Loading tracks":
            self.rows = list(event.rows)
            self.counts = Counter(r.status for r in self.rows)
            self.album, self.artist = event.album, event.artist
        elif event.rows and 0 <= event.index < len(self.rows):
            self.album, self.artist = event.album or self.album, event.artist or self.artist
            self.counts[self.rows[event.index].status] -= 1
            self.rows[event.index] = event.rows[0]
            self.counts[event.rows[0].status] += 1
        delta = event.received - old.received
        if (event.index == old.index and event.phase == old.phase == "Downloading"
                and event.when > old.when and delta > 0):
            rate = delta / (event.when - old.when)
            self.speed = .65 * self.speed + .35 * rate if self.speed else rate
        else:
            self.speed = 0
        self.event = event


def receipt(task):
    s, tid = task["summary"], clean(task["task_id"])
    lines = [f"{tid}  ·  {clean(task['status'])}  ·  Available {s['completed']} / Missing {s['missing']}",
             "  ".join(f"{label} {s.get(key, 0)}" for key, label in (
                 ("imported", "Added"), ("already_in_library", "Existing"), ("skipped", "Skipped"),
                 ("retryable", "Retry"), ("needs_review", "Review"), ("failed", "Failed")))]
    if task["tracks"]:
        first = task["tracks"][0]
        name = (first.get("playlist_info") or {}).get("name") or first.get("album") or first.get("title")
        if name:
            lines.insert(0, clean(name))
    reasons = dict.fromkeys(clean(t.get("reason")) for t in task["tracks"]
                            if t["status"] in ("failed", "needs_review", "retryable"))
    if error := task.get("task_error"):
        lines.append("Task error · " + clean(error["reason"]))
    lines.extend(reason for reason in reasons if reason)
    if s.get("needs_review"):
        lines.append("Check the task history")
    if task.get("cover_finalization_error"):
        lines.append("Could not finalize artwork")
    if task.get("folder_open_error"):
        lines.append("Could not open folder")
    if task.get("destination_folders"):
        lines.extend(clean(p) for p in task["destination_folders"])
        lines.append("open " + tid)
    if s.get("retryable") or task.get("cover_finalization_error"):
        lines.append("retry " + tid)
    return "\n".join(lines)
