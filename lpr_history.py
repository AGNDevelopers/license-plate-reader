"""Plate history: search the daily event logs (events/<day>.jsonl, written by lpr_store.EventStore)
across days, and export the results. Pure file reading, no database; used by lpr_web.py (/api/history).

Times are the box's local time, as written in each envelope's context.detected_time
("YYYY-MM-DD HH:MM:SS", the first sighting); a day's file holds the events first seen that day.

A person's checks (events/reviews.jsonl, lpr_store.EventStore.add_review) are applied on top: a
row's `status` is its clarity grade (confirmed | likely | check) until someone checks it, then
"reviewed" (plate confirmed or corrected; `plate` is the person's, `read` the camera's) or
"dismissed" (not a plate). "todo" in a filter = likely + check not yet reviewed.
"""
import csv
import io
import json
import re
from pathlib import Path

from lpr_events import GRADE_TEXT, grade_of, normalize_plate

_DAY_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")
KINDS = {"plate_read": "Logged", "plate_watchlist_hit": "Watchlist", "plate_unreadable": "Unreadable - check manually"}
SOURCES = {"camera": "Network camera", "webcam": "Webcam", "video": "Video file", "sim": "Drive-by demo", "test": "Test"}
CSV_COLUMNS = ["Date", "Time", "Plate", "Clarity", "Read by camera", "Checked by a person", "Result", "Certainty %",
               "Other possible plates", "Camera", "Source", "Picture", "Event ID"]
STATUS_TEXT = {**GRADE_TEXT, "reviewed": "Checked by a person", "dismissed": "Not a plate (dismissed)"}
TODO = {"likely", "check"}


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


def row(env, capture_exists=None, review=None, watchlist=None):
    """One envelope as a flat history row (what the UI and the exports show), with a person's check
    (`review`, from EventStore.load_reviews) applied. `watchlist`: plates to flag a corrected plate."""
    ctx = env.get("context") or {}
    subj = env.get("subject") or {}
    media = env.get("media") or {}
    reason = env.get("reason_code")
    detected = str(ctx.get("detected_time") or "")

    def kept(url):  # picture pruned (captures_keep_days) or missing -> None
        return url if url and (capture_exists is None or capture_exists(url)) else None
    thumb, scene = kept(media.get("thumbnail_url")), kept(media.get("scene_url"))
    grade = ctx.get("grade") or grade_of({"unread": reason == "plate_unreadable"})
    read = subj.get("plate") or ctx.get("best_guess") or ""
    action = (review or {}).get("action")
    status = "reviewed" if action in ("confirm", "correct") else "dismissed" if action == "dismiss" else grade
    plate = review["plate"] if status == "reviewed" else read
    watch = status != "dismissed" and (reason == "plate_watchlist_hit" and status != "reviewed"
                                       or bool(watchlist) and normalize_plate(plate) in watchlist)
    return {
        "status": status, "status_text": STATUS_TEXT.get(status, status), "read": read,
        "review": {k: review[k] for k in ("action", "plate", "at", "by") if k in review} if review else None,
        "scene": scene, "watch": watch,
        "needs_review": status in TODO,
        "event_id": env.get("event_id"),
        "date": detected[:10], "time": detected[11:19], "detected_time": detected,
        "grade": grade, "grade_text": GRADE_TEXT.get(grade, grade),
        "alternatives": [a.get("plate") for a in ctx.get("alternatives") or [] if a.get("plate")],
        "alternatives_clear": [a.get("plate") for a in ctx.get("alternatives") or [] if a.get("plate") and a.get("clear")],
        "plate": plate,
        "unread": status == "check",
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


def search(events_dir, *, plate=None, start=None, end=None, kinds=None, sources=None, grades=None, limit=100, offset=0,
           capture_exists=None, reviews=None, watchlist=None):
    """Newest first. `plate`: part of a plate (spaces/dashes ignored; also matches an unreadable
    event's best guess). `start`/`end`: local date or date-time, inclusive. `kinds`/`sources`: sets
    of reason codes / sources (None = all). `grades`: statuses (confirmed, likely, check, reviewed,
    dismissed; "todo" = likely + check not yet reviewed). `reviews`: EventStore.load_reviews().
    Returns {"total", "events", "days", "todo"} (todo: unreviewed likely/check among the matches
    before the grade filter)."""
    reviews = reviews or {}
    want = set(grades or ())
    if "todo" in want:
        want |= TODO
    q = normalize_plate(plate)
    lo, hi = _bound(start), _bound(end, end=True)
    all_days = days(events_dir)
    wanted = [d for d in all_days if (lo is None or d >= lo[:10]) and (hi is None or d <= hi[:10])]
    matches, todo = [], 0
    for day in wanted:  # newest day first
        day_rows = []
        for env in iter_day(events_dir, day):
            r = row(env, capture_exists, reviews.get(env.get("event_id")), watchlist)
            if lo and r["detected_time"] < lo or hi and r["detected_time"] > hi:
                continue
            if kinds and r["reason"] not in kinds or sources and r["source"] not in sources:
                continue
            if q and not any(q in normalize_plate(x) for x in [r["plate"], r["read"]] + r["alternatives"]):
                continue
            todo += r["needs_review"]
            if want and r["status"] not in want:
                continue
            day_rows.append(r)
        day_rows.sort(key=lambda r: r["detected_time"], reverse=True)
        matches += day_rows
    offset, limit = max(0, int(offset)), max(0, int(limit))
    return {"total": len(matches), "events": matches[offset:offset + limit] if limit else matches[offset:],
            "days": all_days, "todo": todo}


def daily_summary(events_dir, day, sources=None, capture_exists=None, reviews=None, watchlist=None):
    """One day at a glance. `day`: 'YYYY-MM-DD' (local). Counts, with people's checks applied
    (dismissed "not a plate" events are left out; corrected plates count as corrected):
    vehicles = every event (logged + watchlist + unreadable), logged = with a plate (not unreadable),
    different_plates = distinct logged plates, returning = plates logged more than once that day,
    to_check = likely + unreadable not yet checked, reviewed = checked by a person."""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(day or "")):
        raise ValueError(f"not a day: {day!r}")
    reviews = reviews or {}
    rows = [row(e, capture_exists, reviews.get(e.get("event_id")), watchlist) for e in iter_day(events_dir, day)]
    rows = [r for r in rows if r["date"] == day and (not sources or r["source"] in sources) and r["status"] != "dismissed"]
    rows.sort(key=lambda r: r["detected_time"])
    logged = [r for r in rows if not r["unread"]]
    hits = [r for r in rows if r["watch"]]
    counts = {}
    for r in logged:
        counts[r["plate"]] = counts.get(r["plate"], 0) + 1
    hours = [0] * 24
    for r in rows:
        if r["time"][:2].isdigit():
            hours[int(r["time"][:2])] += 1
    peak = max(hours)
    busiest = [h for h in sorted(range(24), key=lambda h: (-hours[h], h)) if hours[h]][:3] if peak else []
    return {
        "day": day,
        "vehicles": len(rows),
        "logged": len(logged),
        "different_plates": len(counts),
        "returning": sum(1 for c in counts.values() if c > 1),
        "watchlist_hits": len(hits),
        "unreadable": len(rows) - len(logged),
        "confirmed": sum(1 for r in rows if r["status"] == "confirmed"),
        "likely": sum(1 for r in rows if r["status"] == "likely"),
        "to_check": sum(1 for r in rows if r["needs_review"]),
        "reviewed": sum(1 for r in rows if r["status"] == "reviewed"),
        "first_seen": rows[0]["time"] if rows else None,
        "last_seen": rows[-1]["time"] if rows else None,
        "hours": hours,
        "busiest_hours": [{"hour": h, "label": f"{h:02d}:00–{(h + 1) % 24:02d}:00", "vehicles": hours[h]} for h in busiest],
        "watchlist": [{"time": r["time"], "plate": r["plate"], "camera": r["camera"], "thumb": r["thumb"],
                       "event_id": r["event_id"], "grade": r["status"]} for r in hits],
        "top_plates": [{"plate": p, "times": c} for p, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
                       if c > 1][:10],
        "days": days(events_dir),
    }


def summary_csv(s):
    """The daily summary as a small spreadsheet: totals, vehicles per hour, watchlist hits, repeat plates."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["Daily summary", s["day"]])
    for label, key in (("Vehicles seen", "vehicles"), ("Plates logged", "logged"), ("Confirmed", "confirmed"),
                       ("Likely (please check)", "likely"), ("To check (likely + unreadable)", "to_check"),
                       ("Checked by a person", "reviewed"),
                       ("Different plates", "different_plates"),
                       ("Plates seen more than once", "returning"), ("Watchlist plates", "watchlist_hits"),
                       ("Need a manual check (unreadable)", "unreadable"), ("First vehicle", "first_seen"),
                       ("Last vehicle", "last_seen")):
        w.writerow([label, "" if s[key] is None else s[key]])
    w.writerow(["Busiest hours", "; ".join(f"{b['label']} ({b['vehicles']})" for b in s["busiest_hours"])])
    w.writerow([])
    w.writerow(["Hour", "Vehicles"])
    for h, n in enumerate(s["hours"]):
        w.writerow([f"{h:02d}:00", n])
    w.writerow([])
    w.writerow(["Watchlist plates", "Time", "Camera", "Clarity"])
    for x in s["watchlist"]:
        w.writerow([_cell(x["plate"]), x["time"], _cell(x["camera"]), STATUS_TEXT.get(x.get("grade"), "")])
    w.writerow([])
    w.writerow(["Plates seen more than once", "Times"])
    for x in s["top_plates"]:
        w.writerow([_cell(x["plate"]), x["times"]])
    return "﻿" + buf.getvalue()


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
    rv = r.get("review") or {}
    checked = "" if not rv else ("not a plate" if rv.get("action") == "dismiss" else "confirmed" if rv.get("action") == "confirm"
                                 else f"corrected from {r['read']}") + f" ({rv.get('at', '')})"
    return [r["date"], r["time"], r["plate"], r["status_text"], r["read"], checked, r["result"],
            "" if r["unread"] or conf is None else int(float(conf) * 100), " ".join(r["alternatives"]),
            r["camera"], r["source_name"], r["thumb"] or "", r["event_id"]]


def to_json(rows):
    """The event records themselves (the platform envelope), newest first."""
    return json.dumps([r["envelope"] for r in rows], indent=2, ensure_ascii=False)
