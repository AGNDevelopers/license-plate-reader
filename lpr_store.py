"""Files behind plate events: lpr_config.json, plate pictures in captures/ and the daily event log
in events/ (one JSON envelope per line). Used by lpr_web.py and lpr_demo.py; lpr_events.py stays pure.

    captures/2026-11-24/<event_id>.jpg        plate picture, served at /captures/... (media.thumbnail_url)
    captures/2026-11-24/<event_id>_scene.jpg  wider view around the plate, for a person to check it (media.scene_url)
    events/2026-11-24.jsonl                   every envelope, local date (the archive of the plate log)
    events/reviews.jsonl                      a person's checks: confirm / correct / not a plate (append-only;
                                              the latest per event wins; the original read is never changed)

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
_FILE = re.compile(r"^[0-9a-f-]{36}(?:_scene)?\.jpg$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
REVIEW_ACTIONS = ("confirm", "correct", "dismiss", "undo")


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

    def save_capture(self, event_id, crop, ms, suffix=""):
        """Save the plate picture (or, with suffix "_scene", the wider view); returns its URL path
        ('/captures/<day>/<id>.jpg') or None."""
        data = decode_jpeg(crop)
        if not data:
            return None
        day = datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d")
        name = f"{event_id}{suffix}.jpg"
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
            scene = self.save_capture(event_id, ev.get("scene"), first_seen_ms, "_scene")
        except OSError:
            thumb = scene = None  # a full or read-only disk must not stop plate reading
        env = build_plate_event(ev, config, first_seen_ms=first_seen_ms, last_seen_ms=last_seen_ms, linked=linked,
                                source=source, camera_name=camera_name, thumbnail_url=thumb, event_id=event_id,
                                emitted_at_ms=now_ms)
        if scene:
            env["media"]["scene_url"] = scene
        try:
            self.append(env, first_seen_ms)
        except OSError:
            pass
        return env

    # --- a person's checks -------------------------------------------------------------------------
    @property
    def reviews_path(self):
        return self.events / "reviews.jsonl"

    def find_event(self, event_id, day):
        """The envelope with this id in events/<day>.jsonl, or None."""
        if not _UUID.match(str(event_id or "")) or not _DAY.match(str(day or "")):
            return None
        p = self.events / f"{day}.jsonl"
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    if event_id in line:
                        try:
                            env = json.loads(line)
                        except ValueError:
                            continue
                        if env.get("event_id") == event_id:
                            return env
        except OSError:
            pass
        return None

    def add_review(self, event_id, day, action, plate=None, by=""):
        """Record a person's check of an event. action: confirm (the read is right) | correct (it is
        `plate`) | dismiss (not a plate) | undo (back to unchecked). Returns the review record.
        Raises ValueError for an unknown event, action or plate."""
        from lpr_events import _clean_text, normalize_plate
        if action not in REVIEW_ACTIONS:
            raise ValueError(f"unknown action {action!r}")
        env = self.find_event(event_id, day)
        if env is None:
            raise ValueError("no such plate event")
        read = (env.get("subject") or {}).get("plate") or (env.get("context") or {}).get("best_guess") or ""
        if action == "correct":
            plate = normalize_plate(plate)
            if not 2 <= len(plate) <= 12:
                raise ValueError("type the plate as it is written (2 to 12 letters and digits)")
        elif action == "confirm":
            plate = normalize_plate(read)
            if not plate:
                raise ValueError("there is no read to confirm; type the plate instead")
        else:
            plate = None
        rec = {"event_id": event_id, "day": day, "action": action, "plate": plate, "read": read,
               "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "by": _clean_text(by, 40, "")}
        self.events.mkdir(parents=True, exist_ok=True)
        with self._lock, open(self.reviews_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        return rec

    def load_reviews(self):
        """{event_id: latest review} (an "undo" removes it)."""
        out = {}
        try:
            with open(self.reviews_path, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(r, dict) or not r.get("event_id"):
                        continue
                    if r.get("action") == "undo":
                        out.pop(r["event_id"], None)
                    else:
                        out[r["event_id"]] = r
        except OSError:
            pass
        return out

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
