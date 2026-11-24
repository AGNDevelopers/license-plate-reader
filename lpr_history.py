"""Plate history: search the daily event logs (events/<day>.jsonl, written by lpr_store.EventStore)
across days, and export the results. Pure file reading, no database; used by lpr_web.py (/api/history).

Times are the box's local time, as written in each envelope's context.detected_time
("YYYY-MM-DD HH:MM:SS", the first sighting); a day's file holds the events first seen that day.
"""
import csv
import io
import json
import re
from pathlib import Path

from lpr_events import normalize_plate

_DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")
KINDS = {"plate_read": "Logged", "plate_watchlist_hit": "Watchlist", "plate_unreadable": "Unreadable - check manually"}
SOURCES = {"camera": "Network camera", "webcam": "Webcam", "video": "Video file", "sim": "Drive-by demo", "test": "Test"}
CSV_COLUMNS = ["Date", "Time", "Plate", "Result", "Certainty %", "Camera", "Source", "Picture", "Event ID"]


def days(events_dir):
    """Days that have a log, newest first."""
    d = Path(events_dir)
    if not d.is_dir():
        return []
    return sorted((m.group(1) for p in d.iterdir() if (m := _DAY_FILE.match(p.name))), reverse=True)


def iter_day(events_dir, day):
    """Envelopes of one day in file order; unreadable lines (a crash mid-write) are skipped."""
    p = Path(events_dir) / f"{day}.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        try:
            env = json.loads(line)
        except ValueError:
            continue
        if isinstance(env, dict) and env.get("event_id"):
            yield env


def row(env, capture_exists=None):
    """One envelope as a flat history row (what the UI and the exports show)."""
    ctx = env.get("context") or {}
    subj = env.get("subject") or {}
    reason = env.get("reason_code")
    detected = str(ctx.get("detected_time") or "")
    thumb = (env.get("media") or {}).get("thumbnail_url")
    if thumb and capture_exists is not None and not capture_exists(thumb):
        thumb = None  # picture pruned (captures_keep_days) or missing
    return {
        "event_id": env.get("event_id"),
        "date": detected[:10], "time": detected[11:19], "detected_time": detected,
        "plate": subj.get("plate") or ctx.get("best_guess") or "",
        "unread": reason == "plate_unreadable",
        "reason": reason, "result": KINDS.get(reason, reason or ""),
        "confidence": subj.get("confidence"),
        "camera": (env.get("camera") or {}).get("name") or "",
        "source": ctx.get("source") or "", "source_name": SOURCES.get(ctx.get("source"), ctx.get("source") or ""),
        "thumb": thumb,
        "actions": [a.get("type") for a in env.get("requested_actions") or []],
        "envelope": env,
    }


def _bound(text, end=False):
    """'2026-11-24' / '2026-11-24T14:05' / '2026-11-24 14:05:09' -> 'YYYY-MM-DD HH:MM:SS' (local), or None."""
    if not text:
        return None
    t = str(text).strip().replace("T", " ")
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?: (\d{2}):(\d{2})(?::(\d{2}))?)?$", t)
    if not m:
        raise ValueError(f"not a date/time: {text!r}")
    day, hh, mm, ss = m.groups()
    if hh is None:
        return f"{day} {'23:59:59' if end else '00:00:00'}"
    return f"{day} {hh}:{mm}:{ss or ('59' if end else '00')}"


def search(events_dir, *, plate=None, start=None, end=None, kinds=None, sources=None, limit=100, offset=0,
           capture_exists=None):
    """Newest first. `plate`: part of a plate (spaces/dashes ignored; also matches an unreadable
    event's best guess). `start`/`end`: local date or date-time, inclusive. `kinds`/`sources`: sets
    of reason codes / sources (None = all). Returns {"total", "events", "days"}."""
    q = normalize_plate(plate)
    lo, hi = _bound(start), _bound(end, end=True)
    all_days = days(events_dir)
    wanted = [d for d in all_days if (lo is None or d >= lo[:10]) and (hi is None or d <= hi[:10])]
    matches = []
    for day in wanted:  # newest day first
        day_rows = []
        for env in iter_day(events_dir, day):
            r = row(env, capture_exists)
            if lo and r["detected_time"] < lo or hi and r["detected_time"] > hi:
                continue
            if kinds and r["reason"] not in kinds or sources and r["source"] not in sources:
                continue
            if q and q not in normalize_plate(r["plate"]):
                continue
            day_rows.append(r)
        day_rows.sort(key=lambda r: r["detected_time"], reverse=True)
        matches += day_rows
    offset, limit = max(0, int(offset)), max(0, int(limit))
    return {"total": len(matches), "events": matches[offset:offset + limit] if limit else matches[offset:],
            "days": all_days}


def _cell(value):
    """Text cell safe for Excel: a leading = + - @ would be run as a formula (e.g. a camera name)."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def to_csv(rows, columns=CSV_COLUMNS, values=None):
    """Excel-friendly CSV (UTF-8 with BOM, CRLF)."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(columns)
    for r in rows:
        w.writerow([_cell(v) for v in (values(r) if values else _history_values(r))])
    return "﻿" + buf.getvalue()


def _history_values(r):
    conf = r["confidence"]
    return [r["date"], r["time"], r["plate"], r["result"],
            "" if r["unread"] or conf is None else int(float(conf) * 100),
            r["camera"], r["source_name"], r["thumb"] or "", r["event_id"]]


def to_json(rows):
    """The event records themselves (the platform envelope), newest first."""
    return json.dumps([r["envelope"] for r in rows], indent=2, ensure_ascii=False)
