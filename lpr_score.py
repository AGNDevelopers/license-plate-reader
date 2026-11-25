"""Score the Plate Reader against a labelled video (accuracy check for client footage).

Labels: a CSV next to the video, `<video>.labels.csv`, with columns time,plate[,note]:
    time   when the plate is clearly in view: seconds (12.5), mm:ss (0:12.5) or hh:mm:ss
    plate  the plate as written (spaces/dashes ignored), or ? if a person can't read it either
           (such cars are not scored, and reads near them don't count as extra)
Make labels with the /accuracy page (web/label.html), or by hand in Excel.

    python -I lpr_score.py client.mp4                     # labels: client.labels.csv
    python -I lpr_score.py client.mp4 --labels mine.csv --rate 3 --out outputs/score/client

The video is read the way the live reader would see it: about --rate frames per second (default 3,
what a CPU manages), through the same tracker as the app (best mode, unreadable plates reported).
Each label is matched to a logged plate whose sighting (first..last seen) is within --window seconds
(default 3) of the label's time. Repeat window 0 by default, so every pass is scored and a car
logged twice shows up as an extra. Results per label: correct | wrong (logged as another plate) |
unreadable (vehicle seen, plate not read; needs a manual check) | missed (nothing logged).
Logged plates matching no label are "extra" (a wrong extra read, or a car not labelled).
Writes report.txt, results.csv (one row per label + extras) and report.json to --out.
"""
import argparse
import csv
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from lpr_events import normalize_plate  # noqa: E402

UNKNOWN = "?"


def parse_time(text):
    """'12.5' / '0:12.5' / '1:02:03' -> seconds."""
    t = str(text).strip()
    if not re.match(r"^\d+(?::\d{1,2}){0,2}(?:\.\d+)?$", t):
        raise ValueError(f"not a time: {text!r} (use seconds, mm:ss or hh:mm:ss)")
    secs = 0.0
    for part in t.split(":"):
        secs = secs * 60 + float(part)
    return secs


def fmt_time(sec):
    m, s = divmod(max(0.0, sec), 60)
    h, m = divmod(int(m), 60)
    return f"{h}:{m:02d}:{s:04.1f}" if h else f"{m}:{s:04.1f}"


def load_labels(path):
    """[{time, plate, note}] sorted by time; plate normalized or '?'. Bad rows raise ValueError with the line."""
    out = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = csv.DictReader(f)
        if not rows.fieldnames or "time" not in rows.fieldnames or "plate" not in rows.fieldnames:
            raise ValueError(f"{path}: needs a header row with time and plate columns")
        for i, r in enumerate(rows, start=2):
            if not (r.get("time") or "").strip() and not (r.get("plate") or "").strip():
                continue
            try:
                t = parse_time(r["time"])
            except ValueError as e:
                raise ValueError(f"{path} line {i}: {e}") from None
            raw = (r.get("plate") or "").strip()
            plate = UNKNOWN if raw in ("", UNKNOWN) else normalize_plate(raw)
            if not plate:
                raise ValueError(f"{path} line {i}: no plate (write ? if it can't be read)")
            out.append({"time": t, "plate": plate, "note": (r.get("note") or "").strip()})
    return sorted(out, key=lambda x: x["time"])


def read_video(video, rate=3.0, every=None, reader_kw=None, tracker_kw=None, progress=None):
    """Run reader + tracker over a video file. Returns (events, info). Event times are video seconds."""
    import cv2
    from lpr_demo import PlateReader, PlateTracker, crop_b64
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise ValueError(f"can't open video {video}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    step = every or max(1, round(fps / rate))
    reader = PlateReader(**(reader_kw or {}))
    tracker = PlateTracker(**{"report_unread": True, "ttl": 0.0, **(tracker_kw or {})})
    events, n, t, started, used = [], 0, 0.0, time.monotonic(), 0
    while True:
        ok = cap.grab()
        if not ok:
            break
        n += 1
        if (n - 1) % step:
            continue
        ok, frame = cap.retrieve()
        if not ok:
            break
        used += 1
        t = (n - 1) / fps
        results = reader.process(frame)
        for r in results:
            r["crop"] = crop_b64(frame, r["box"])
        events += tracker.update(results, t)
        if progress and used % 25 == 0:
            progress(n, total, time.monotonic() - started)
    events += tracker.flush(t + 10)
    cap.release()
    info = {"fps": fps, "frames": n, "frames_read": used, "step": step, "seconds": round(n / fps, 1),
            "processing_seconds": round(time.monotonic() - started, 1)}
    return events, info


def match(labels, events, window=3.0):
    """Pair labels with events (one-to-one). Returns (rows, extras). An event is a candidate for a label
    when the label time is within `window` s of its sighting [first_seen, last_seen]. Same-plate pairs
    first, then by time distance."""
    def dist(lab, ev):
        a, b = ev.get("first_seen", ev["time"]), ev.get("last_seen", ev["time"])
        return 0.0 if a <= lab["time"] <= b else min(abs(lab["time"] - a), abs(lab["time"] - b))
    pairs = []
    for i, lab in enumerate(labels):
        for j, ev in enumerate(events):
            d = dist(lab, ev)
            if d <= window:
                same = not ev.get("unread") and normalize_plate(ev["plate"]) == lab["plate"]
                pairs.append((0 if same else 1, d, i, j))
    pairs.sort()
    lab_ev, used = {}, set()
    for _, _, i, j in pairs:
        if i not in lab_ev and j not in used:
            lab_ev[i] = j
            used.add(j)
    rows = []
    for i, lab in enumerate(labels):
        ev = events[lab_ev[i]] if i in lab_ev else None
        if lab["plate"] == UNKNOWN:
            result = "not scored"
        elif ev is None:
            result = "missed"
        elif ev.get("unread"):
            result = "unreadable"
        elif normalize_plate(ev["plate"]) == lab["plate"]:
            result = "correct"
        else:
            result = "wrong"
        rows.append({"label": lab, "event": ev, "result": result})
    extras = [ev for j, ev in enumerate(events) if j not in used and not ev.get("unread")]
    return rows, extras


def char_errors(a, b):
    """Edit distance between two plates (how many characters were misread)."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def summarize(rows, extras):
    scored = [r for r in rows if r["result"] != "not scored"]
    count = {k: sum(1 for r in scored if r["result"] == k) for k in ("correct", "wrong", "unreadable", "missed")}
    n = len(scored)
    logged = count["correct"] + count["wrong"] + len(extras)
    pct = lambda x, d: round(100 * x / d, 1) if d else None  # noqa: E731
    by_grade = lambda res, g: sum(1 for r in scored if r["result"] == res and (r["event"] or {}).get("grade", "confirmed") == g)  # noqa: E731
    return {
        "labelled": len(rows), "scored": n, **count, "extra": len(extras),
        # clarity grades (PlateTracker): how often a confirmed / likely plate was right
        "confirmed_correct": by_grade("correct", "confirmed"), "confirmed_wrong": by_grade("wrong", "confirmed"),
        "likely_correct": by_grade("correct", "likely"), "likely_wrong": by_grade("wrong", "likely"),
        "correct_pct": pct(count["correct"], n),          # of labelled cars, logged with the right plate
        "wrong_pct": pct(count["wrong"], n),
        "unreadable_pct": pct(count["unreadable"], n),
        "missed_pct": pct(count["missed"], n),
        "logged_right_pct": pct(count["correct"], logged),  # of plates the reader logged, how many were right
    }


def write_report(out, video, labels_path, rows, extras, summary, info, settings, crops=True):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    pics = out / "pictures"
    with open(out / "results.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, lineterminator="\r\n")
        w.writerow(["Label time", "Expected plate", "Reader logged", "Result", "Clarity", "Other possible plates", "Certainty %",
                    "Seen from", "Seen to", "Characters wrong", "Note", "Picture"])
        for k, r in enumerate(rows):
            lab, ev = r["label"], r["event"]
            got = "" if ev is None else ("(unreadable) " + ev["plate"] if ev.get("unread") else ev["plate"])
            pic = ""
            if crops and ev is not None and r["result"] in ("wrong", "unreadable") and ev.get("crop"):
                pic = _save_crop(pics, f"{k:03d}_{r['result']}_{lab['plate']}.jpg", ev["crop"])
            w.writerow([fmt_time(lab["time"]), lab["plate"], got, r["result"],
                        "" if ev is None else ev.get("grade", ""),
                        "" if ev is None else " ".join(a["plate"] for a in ev.get("alternatives", [])),
                        "" if ev is None or ev.get("unread") else int(ev["ocr_conf"] * 100),
                        "" if ev is None else fmt_time(ev.get("first_seen", ev["time"])),
                        "" if ev is None else fmt_time(ev.get("last_seen", ev["time"])),
                        char_errors(normalize_plate(ev["plate"]), lab["plate"]) if r["result"] == "wrong" else "",
                        lab["note"], pic])
        for k, ev in enumerate(extras):
            pic = _save_crop(pics, f"extra_{k:03d}_{ev['plate']}.jpg", ev.get("crop")) if crops else ""
            w.writerow(["", "", ev["plate"], "extra (no label)", ev.get("grade", ""),
                        " ".join(a["plate"] for a in ev.get("alternatives", [])), int(ev["ocr_conf"] * 100),
                        fmt_time(ev.get("first_seen", ev["time"])), fmt_time(ev.get("last_seen", ev["time"])), "", "", pic])
    by_note = {}
    for r in rows:
        if r["result"] != "not scored":
            d = by_note.setdefault(r["label"]["note"] or "-", {"correct": 0, "wrong": 0, "unreadable": 0, "missed": 0})
            d[r["result"]] += 1
    report = {"video": str(video), "labels": str(labels_path), "settings": settings, "video_info": info,
              "summary": summary, "by_note": by_note,
              "wrong_reads": [{"time": fmt_time(r["label"]["time"]), "expected": r["label"]["plate"], "read": r["event"]["plate"]}
                              for r in rows if r["result"] == "wrong"],
              "extras": [{"time": fmt_time(e.get("first_seen", e["time"])), "read": e["plate"]} for e in extras]}
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    s = summary
    lines = [f"Accuracy check: {Path(video).name} ({fmt_time(info['seconds'])}, read at about {info['fps'] / info['step']:.1f} frames/s)",
             f"Labelled cars: {s['scored']}" + (f" (+{s['labelled'] - s['scored']} marked ? and not scored)" if s["labelled"] > s["scored"] else ""),
             f"  Correct plate logged:     {s['correct']:>4}  ({s['correct_pct']}%)",
             f"  Wrong plate logged:       {s['wrong']:>4}  ({s['wrong_pct']}%)",
             f"  Unreadable (manual check):{s['unreadable']:>4}  ({s['unreadable_pct']}%)",
             f"  Missed (nothing logged):  {s['missed']:>4}  ({s['missed_pct']}%)",
             f"  of the plates logged: confirmed {s['confirmed_correct']} right / {s['confirmed_wrong']} wrong, "
             f"likely {s['likely_correct']} right / {s['likely_wrong']} wrong",
             f"Extra plates logged with no label nearby: {s['extra']}",
             f"Of all plates the reader logged, right: {s['logged_right_pct']}%"]
    if len(by_note) > 1 or "-" not in by_note:
        lines.append("By note (correct / wrong / unreadable / missed):")
        lines += [f"  {k:<16} {v['correct']:>4} {v['wrong']:>4} {v['unreadable']:>4} {v['missed']:>4}" for k, v in sorted(by_note.items())]
    if report["wrong_reads"]:
        lines.append("Wrong reads: " + ", ".join(f"{w['read']} for {w['expected']} at {w['time']}" for w in report["wrong_reads"]))
    lines.append(f"Details: {out / 'results.csv'}" + (f"; pictures of wrong/unreadable/extra in {pics}" if pics.is_dir() else ""))
    text = "\n".join(lines) + "\n"
    (out / "report.txt").write_text(text, encoding="utf-8")
    return text


def _save_crop(folder, name, crop):
    import base64
    if not crop or not crop.startswith("data:image/jpeg;base64,"):
        return ""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(base64.b64decode(crop.split(",", 1)[1]))
    return f"pictures/{name}"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("video")
    ap.add_argument("--labels", help="default: <video name>.labels.csv next to the video")
    ap.add_argument("--rate", type=float, default=3.0, help="frames per second the reader looks at (like live on CPU)")
    ap.add_argument("--every", type=int, help="instead of --rate: read every Nth frame")
    ap.add_argument("--window", type=float, default=3.0, help="seconds a label may be from the plate's sighting")
    ap.add_argument("--ocr-conf", type=float, default=0.95)
    ap.add_argument("--det-conf", type=float, default=0.5)
    ap.add_argument("--min-votes", type=int, default=2)
    ap.add_argument("--report", choices=["best", "first"], default="best")
    ap.add_argument("--ttl", type=float, default=0.0, help="repeat window in s (0: score every pass; the app uses 60)")
    ap.add_argument("--out", help="default: outputs/score/<video name>_<time>")
    ap.add_argument("--no-pictures", action="store_true")
    a = ap.parse_args()
    video = Path(a.video)
    labels_path = Path(a.labels) if a.labels else video.with_name(video.stem + ".labels.csv")
    if not video.is_file():
        sys.exit(f"no such video: {video}")
    if not labels_path.is_file():
        sys.exit(f"no labels file {labels_path}: make one on the Reader's Accuracy page (/accuracy) or pass --labels")
    try:
        labels = load_labels(labels_path)
    except ValueError as e:
        sys.exit(str(e))
    settings = {"rate": a.rate, "every": a.every, "window": a.window, "ocr_conf": a.ocr_conf, "det_conf": a.det_conf,
                "min_votes": a.min_votes, "report": a.report, "ttl": a.ttl}

    def progress(n, total, secs):
        print(f"  {n}/{total or '?'} frames, {secs:.0f} s", file=sys.stderr, flush=True)
    print(f"Reading {video.name} with {len(labels)} labels…", file=sys.stderr)
    events, info = read_video(video, a.rate, a.every, {"det_conf": a.det_conf, "ocr_conf": a.ocr_conf},
                              {"ocr_conf": a.ocr_conf, "min_votes": a.min_votes, "report": a.report, "ttl": a.ttl}, progress)
    rows, extras = match(labels, events, a.window)
    out = a.out or ROOT / "outputs" / "score" / f"{video.stem}_{time.strftime('%Y%m%d_%H%M%S')}"
    print(write_report(out, video, labels_path, rows, extras, summarize(rows, extras), info, settings, not a.no_pictures))


if __name__ == "__main__":
    main()
