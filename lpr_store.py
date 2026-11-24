"""Files behind plate events: lpr_config.json, plate pictures in captures/ and the daily event log
in events/ (one JSON envelope per line). Used by lpr_web.py and lpr_demo.py; lpr_events.py stays pure.

    captures/2026-11-24/<event_id>.jpg   served by lpr_web.py at /captures/... (media.thumbnail_url)
    events/2026-11-24.jsonl              every envelope, local date (the archive of the plate log)

Pictures older than config["captures_keep_days"] are deleted (prune). The JSONL logs are small and kept.
"""
import base64
import json
import os
import re
import shutil
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from lpr_events import clean_config

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "lpr_config.json"
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FILE = re.compile(r"^[0-9a-f-]{36}\.jpg$")


def load_config(path=CONFIG_PATH):
    """The cleaned config; defaults when the file is missing or unreadable."""
    try:
        return clean_config(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return clean_config({})


def save_config(config, path=CONFIG_PATH):
    """Write the cleaned config atomically (a crash never leaves half a file). Returns it."""
    config = clean_config(config)
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".lpr_config.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)
    os.replace(tmp, path)
    return config


def decode_jpeg(crop):
    """JPEG bytes from a 'data:image/jpeg;base64,...' URL (the tracker's crop) or bytes."""
    if isinstance(crop, (bytes, bytearray)):
        return bytes(crop)
    if isinstance(crop, str) and crop.startswith("data:image/jpeg;base64,"):
        try:
            return base64.b64decode(crop.split(",", 1)[1], validate=True)
        except ValueError:
            return None
    return None


class EventStore:
    def __init__(self, root=ROOT):
        self.root = Path(root)
        self.captures = self.root / "captures"
        self.events = self.root / "events"
        self._lock = threading.Lock()

    def save_capture(self, event_id, crop, ms):
        """Save the plate picture; returns its URL path ('/captures/<day>/<id>.jpg') or None."""
        data = decode_jpeg(crop)
        if not data:
            return None
        day = datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")
        name = f"{event_id}.jpg"
        if not _FILE.match(name):
            return None
        folder = self.captures / day
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
        return f"/captures/{day}/{name}"

    def capture_path(self, url_path):
        """The file for a '/captures/<day>/<id>.jpg' URL path, or None (whitelist: no traversal)."""
        parts = url_path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "captures" or not _DAY.match(parts[1]) or not _FILE.match(parts[2]):
            return None
        p = self.captures / parts[1] / parts[2]
        return p if p.is_file() else None

    def append(self, envelope, ms=None):
        """Append one envelope to events/<local day>.jsonl."""
        day = datetime.fromtimestamp((ms if ms is not None else time.time() * 1000) / 1000).strftime("%Y-%m-%d")
        self.events.mkdir(parents=True, exist_ok=True)
        line = json.dumps(envelope, ensure_ascii=False)
        with self._lock, open(self.events / f"{day}.jsonl", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def record(self, ev, config, *, first_seen_ms, last_seen_ms, linked, source=None, camera_name=None, now_ms=None):
        """Tracker event -> envelope with its picture saved and the envelope appended to the day's log."""
        import uuid
        from lpr_events import build_plate_event
        now_ms = now_ms if now_ms is not None else time.time() * 1000
        event_id = str(uuid.uuid4())
        try:
            thumb = self.save_capture(event_id, ev.get("crop"), first_seen_ms)
        except OSError:
            thumb = None  # a full or read-only disk must not stop plate reading
        env = build_plate_event(ev, config, first_seen_ms=first_seen_ms, last_seen_ms=last_seen_ms, linked=linked,
                                source=source, camera_name=camera_name, thumbnail_url=thumb, event_id=event_id,
                                emitted_at_ms=now_ms)
        try:
            self.append(env, first_seen_ms)
        except OSError:
            pass
        return env

    def prune(self, keep_days, today=None):
        """Delete capture folders older than keep_days. Returns the days removed."""
        cutoff = (today or date.today()) - timedelta(days=keep_days)
        removed = []
        if not self.captures.is_dir():
            return removed
        for d in self.captures.iterdir():
            if d.is_dir() and _DAY.match(d.name) and date.fromisoformat(d.name) < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                removed.append(d.name)
        return sorted(removed)
