"""Standalone license plate recognition using NX's example ONNX models (no NX AI Manager).

Usage:
    python lpr_demo.py <image|video|rtsp-url> [--out annotated.(jpg|mp4)] [--show] [--events plates.jsonl]

Video/RTSP: each plate is reported once (tracking + vote + TTL de-dup) as one JSON line in the
platform's event envelope (lpr_events.py): plate_read, plate_watchlist_hit (watchlist in
lpr_config.json) or plate_unreadable. Pictures go to captures/, every envelope also to
events/<day>.jsonl (lpr_store.py). Only an RTSP/HTTP source is "linked" to the configured NX camera id.
For a video file, event times are the processing start plus the video time.
With LPR_EMIT_EVENTS=1 + LPR_DATABASE_URL, envelopes are delivered to post_processing.events
(lpr_delivery.py; LPR_EMIT_SOURCES, default "camera" = RTSP/HTTP sources only).
"""
import argparse
import base64
import json
import sys
import time
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

ort.set_default_logger_severity(3)  # detector returns <20 rows; silence shape-mismatch warnings

MODELS = Path(__file__).parent / "vendor" / "nxai-integration-sdk" / "example_models"
ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"  # 36 chars + 1 blank/pad class (index 36)
DET_SIZE = 608


class PlateReader:
    _sessions = {}

    # Defaults verified on real plates (eval_real.py): the detector normalizes internally and wants
    # raw 0-255 floats (1/255 scaling -> zero detections). RGB/BGR and letterbox make little difference.
    def __init__(self, det_conf=0.5, ocr_conf=0.95, nms=0.5, letterbox=True, providers=None,
                 det_rgb=True, det_scale=1.0, ocr_rgb=True):
        providers = providers or ["CPUExecutionProvider"]
        key = tuple(providers)
        if key not in self._sessions:
            self._sessions[key] = (
                ort.InferenceSession(str(MODELS / "License_Plate_Detector.onnx"), providers=providers),
                ort.InferenceSession(str(MODELS / "License_Plate_OCR.onnx"), providers=providers))
        self.det, self.ocr = self._sessions[key]
        self.det_in = [i.name for i in self.det.get_inputs()]
        self.ocr_in = self.ocr.get_inputs()[0].name
        self.det_conf, self.ocr_conf, self.nms, self.letterbox = det_conf, ocr_conf, nms, letterbox
        self.det_rgb, self.det_scale, self.ocr_rgb = det_rgb, det_scale, ocr_rgb

    def _prep(self, bgr):
        h, w = bgr.shape[:2]
        if self.letterbox:
            s = DET_SIZE / max(h, w)
            nw, nh = round(w * s), round(h * s)
            canvas = np.zeros((DET_SIZE, DET_SIZE, 3), np.uint8)
            canvas[:nh, :nw] = cv2.resize(bgr, (nw, nh))
            sx = sy = 1 / s
        else:
            canvas = cv2.resize(bgr, (DET_SIZE, DET_SIZE))
            sx, sy = w / DET_SIZE, h / DET_SIZE
        img = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB) if self.det_rgb else canvas
        tensor = (img.astype(np.float32) * self.det_scale).transpose(2, 0, 1)[None]
        return tensor, sx, sy

    def detect(self, bgr):
        tensor, sx, sy = self._prep(bgr)
        feed = {
            self.det_in[0]: tensor,
            self.det_in[1]: np.array([self.nms], np.float32),
            self.det_in[2]: np.ones((DET_SIZE, DET_SIZE), bool),
        }
        out = self.det.run(None, feed)[0]  # [20, 6]: x1, y1, x2, y2, score, class
        h, w = bgr.shape[:2]
        boxes = []
        for x1, y1, x2, y2, score, _ in out:
            if score < self.det_conf:
                continue
            x1, x2 = int(np.clip(x1 * sx, 0, w)), int(np.clip(x2 * sx, 0, w))
            y1, y2 = int(np.clip(y1 * sy, 0, h)), int(np.clip(y2 * sy, 0, h))
            if x2 - x1 > 2 and y2 - y1 > 2:
                boxes.append((x1, y1, x2, y2, float(score)))
        return boxes

    def read(self, bgr, box):
        x1, y1, x2, y2, _ = box
        crop = cv2.resize(bgr[y1:y2, x1:x2], (128, 64))
        if self.ocr_rgb:
            crop = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        # Output is already softmax probabilities (rows sum to 1), despite the "logits" naming.
        # Crop choice verified 2026-11-16: tight box + stretch beats letterbox/wider margins (see CLAUDE.md).
        probs = self.ocr.run(None, {self.ocr_in: crop[None]})[0].reshape(-1, 9, 37)[0]
        return (*decode(probs), probs)

    def process(self, bgr):
        """List of {box, det_score, text, ocr_conf, probs}. `probs` is a [9,37] array (not JSON-able)."""
        results = []
        for box in self.detect(bgr):
            text, conf, probs = self.read(bgr, box)
            results.append({"box": box[:4], "det_score": box[4], "text": text, "ocr_conf": conf, "probs": probs})
        return results


def decode(probs):
    """[9,37] probabilities -> (text, conf). Same as the NX reference decoder: argmax per position,
    confidence = geometric mean of the 9 max-probs (blanks included)."""
    idx = probs.argmax(axis=1)
    conf = np.clip(probs.max(axis=1), 1e-9, 1.0)
    return "".join(ALPHABET[i] for i in idx if i < len(ALPHABET)), float(np.exp(np.log(conf).mean()))


def iou(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union else 0.0


class PlateTracker:
    """Tracker that reports each vehicle once, with TTL de-duplication across tracks, and a clarity grade.

    report="best" (default): average the OCR probabilities of the track's clear reads (weighted by
        read confidence) and report once when the track ends (unseen for `max_age` s) or, if it is
        already confirmed, after `max_reads` clear reads. Needs >= `min_votes` clear reads and averaged
        confidence >= `ocr_conf`. Unclear reads (below `ocr_conf`, e.g. motion-blurred frames) are
        skipped by default (`skip_unclear`): averaging them in dragged good tracks below the bar
        (handheld webcam test). But a track must have >= `min_clear_share` of its reads clear, or a few
        confident misreads amid mostly-unclear frames would win (eval_tracking: 0.4 keeps 11 correct /
        1 wrong). Clear reads that disagree with the result must be outnumbered 2:1 by agreeing ones.
    report="first": report as soon as `min_votes` confident reads agree on the same text. Lowest
        latency, but an early wrong read wins and later better reads are ignored.
    Matching: IoU >= `iou_thr`, or, for handheld cameras / low frame rates where the box jumps,
    centres within `max_jump` x box width and similar box size.
    A reported plate text is not reported again for `ttl` seconds, even on a new track.

    Grades (event["grade"]): "confirmed" = the rules above. With `report_unread` (the app, the CLI,
    the scorer) a vehicle that isn't confirmed is still reported when its track ends, graded from
    ALL its reads instead of being dropped (drive_test.mp4, 2026-11-25: the only two clear reads said
    NIE5787 and NIE3787; a vote over every good read picked the right NIE5787, the single most
    confident frame the wrong one):
      "likely" - a vote over reads >= `cand_conf` (score = summed confidence) has a winner backed by
                 at least one clear read, or by >= 3 agreeing good reads that are >= 60% of the good
                 reads. Logged, marked for a check, with the runners-up in event["alternatives"].
                 Often a near-miss (one character off) on poor footage: the alternatives help.
      "check"  - nothing usable; event["unread"] = True and "plate" is the best guess (vote winner,
                 else the average of the 5 most confident reads). Needs a manual check.
    Each result gets r["track"] and r["status"]: "confirming" (collecting views) | "logged" (reported)
    | "repeat" (same plate already reported within ttl) | "unconfirmed" (track closed without a plate).
    """

    def __init__(self, ocr_conf=0.95, min_votes=2, iou_thr=0.2, max_age=1.0, ttl=60.0,
                 report="best", max_reads=6, skip_unclear=True, max_jump=1.5, min_clear_share=0.4,
                 report_unread=False, cand_conf=0.85):
        self.report_unread = report_unread  # also report vehicles that aren't confirmed, graded (see _grade)
        self.ocr_conf, self.min_votes, self.iou_thr = ocr_conf, min_votes, iou_thr
        self.max_age, self.ttl, self.report, self.max_reads = max_age, ttl, report, max_reads
        self.skip_unclear, self.max_jump, self.min_clear_share = skip_unclear, max_jump, min_clear_share
        self.cand_conf = cand_conf
        self.tracks, self.next_id, self.last_reported, self.last_unread = [], 1, {}, {}

    def _match(self, tr_box, box):
        """> 0 if `box` plausibly continues the track whose last box was `tr_box` (higher = better)."""
        o = iou(tr_box, box)
        if o >= self.iou_thr:
            return 1.0 + o
        if not self.max_jump:
            return 0.0
        aw, ah = tr_box[2] - tr_box[0], tr_box[3] - tr_box[1]
        bw, bh = box[2] - box[0], box[3] - box[1]
        if not (aw and ah and bw and bh) or not 0.5 <= (bw * bh) / (aw * ah) <= 2.0:
            return 0.0
        d = np.hypot((box[0] + box[2] - tr_box[0] - tr_box[2]) / 2, (box[1] + box[3] - tr_box[1] - tr_box[3]) / 2)
        reach = self.max_jump * max(aw, bw)
        return 1.0 - d / reach if d < reach else 0.0

    @staticmethod
    def _alternatives(tr, plate, limit=2):
        """Other plates the reads suggested, best first: [{"plate", "score", "reads", "clear"}]. Other
        clear ("green") readings come first, so a disagreeing green read is always shown."""
        green = {x: tr["clear_texts"].count(x) for x in set(tr["clear_texts"])}
        others = sorted(((t, c) for t, c in tr["cands"].items() if t != plate),
                        key=lambda kv: (-green.get(kv[0], 0), -kv[1][0], kv[0]))
        return [{"plate": t, "score": round(c[0], 2), "reads": c[1], "clear": green.get(t, 0)}
                for t, c in others[:max(limit, sum(1 for t in green if t != plate))]]

    def _event(self, tr, t, text, conf, votes, grade, reads):
        b = tr["best_r"]
        ev = {"time": round(t, 2), "first_seen": round(tr["first"], 2), "last_seen": round(tr["last"], 2),
              "plate": text, "ocr_conf": round(float(conf), 3), "track": tr["id"], "votes": votes, "reads": reads,
              "box": list(b["box"]), "grade": grade, "clear_reads": len(tr["clear_texts"]),
              "alternatives": self._alternatives(tr, text)}
        if "crop" in b:  # set by callers that want a thumbnail of the best read
            ev["crop"] = b["crop"]
        if "scene" in b:  # wider view for a person to check the plate (lpr_web)
            ev["scene"] = b["scene"]
        return ev

    def _emit(self, tr, text, conf, votes, t, events, grade="confirmed"):
        tr["reported"] = True
        if not text or t - self.last_reported.get(text, -1e9) < self.ttl:
            tr["repeat"] = bool(text)
            return
        self.last_reported[text] = t
        tr["emitted"] = True
        events.append(self._event(tr, t, text, conf, votes, grade, tr["good"] if self.report == "best" else tr["n"]))

    def _try_confirm(self, tr, t, events):
        """Best mode: emit a confirmed plate if the clear reads support one. True if emitted (or a repeat)."""
        if not (self.report == "best" and tr["good"] >= self.min_votes and tr["wsum"] > 0
                and tr["good"] >= self.min_clear_share * tr["n"]):
            return False
        text, conf = decode(tr["psum"] / tr["wsum"])
        if conf < self.ocr_conf:
            return False
        agree = sum(1 for x in tr["clear_texts"] if x == text)
        conflict = len(tr["clear_texts"]) - agree
        if agree < 2 * conflict:
            return False  # e.g. NIE5787 vs NIE3787 both read clearly: not confirmed, graded instead
        self._emit(tr, text, conf, agree, t, events)
        return True

    def _finalize(self, tr, t, events):
        if tr["reported"]:
            return
        if self._try_confirm(tr, t, events):
            return
        tr["reported"] = True
        # a plate read clearly ("green box") is always logged, even if it was seen in a single frame
        if self.report_unread and not tr["repeat"] and (tr["n"] >= 2 or tr["clear_texts"]):
            self._grade(tr, t, events)

    def _grade(self, tr, t, events):
        """A vehicle seen in >= 2 frames that wasn't confirmed: log it as "likely" or "check" (class doc)."""
        cands = tr["cands"]
        if tr["clear_texts"]:
            # Green reads win (user request 2026-11-25: every green box is logged): the green reading
            # seen most often, then the one with most support from all good reads. Logged as "likely"
            # because it wasn't confirmed; other green readings are listed as alternatives.
            green = {x: tr["clear_texts"].count(x) for x in set(tr["clear_texts"])}
            win = max(green, key=lambda x: (green[x], cands.get(x, [0.0, 0, 0.0])[0], cands.get(x, [0.0, 0, 0.0])[2]))
        else:
            win = max(cands.items(), key=lambda kv: (kv[1][0], kv[1][2]))[0] if cands else None
        if win:
            score, count, best = cands[win]
            clear_for_win = sum(1 for x in tr["clear_texts"] if x == win)
            good_total = sum(c[1] for c in cands.values())
            # without a clear read, only a solid majority of good reads counts (eval_tracking: 2 agreeing
            # reads gave 'likely' near-misses like KLC4391 for NIC4391)
            if clear_for_win >= 1 or (count >= 3 and count >= 0.6 * good_total):
                # A fragment of a car (e.g. one green frame as it slides in) whose plate another track that
                # is still open has also read: leave it to that track, which may confirm it. Otherwise the
                # fragment's "likely" would block the confirmed log through the repeat window.
                if any(o is not tr and not o["reported"] and (win in o["clear_texts"] or win in o["cands"])
                       for o in self.tracks):
                    tr["repeat"] = True
                    return
                if t - self.last_reported.get(win, -1e9) < self.ttl:
                    tr["repeat"] = True  # the same vehicle was already logged
                    return
                self.last_reported[win] = t
                tr["emitted"] = True
                events.append(self._event(tr, t, win, score / count, count, "likely", tr["n"]))
                return
        # Needs a manual check: best guess from the combined reads, not the single most confident frame.
        if win:
            guess, conf = win, cands[win][0] / cands[win][1]
        elif tr["top"] and tr["top"][0][1] is not None:
            top = tr["top"]
            guess, conf = decode(sum(c * p for c, p in top) / sum(c for c, _ in top))
        else:
            guess, conf = tr["best_r"]["text"], tr["best_r"]["ocr_conf"]
        # Skip if this guess was already logged or flagged within ttl: usually the same car entering/leaving
        # the frame (partial plate), which would otherwise inflate the "needs a manual check" count.
        if guess and (t - self.last_reported.get(guess, -1e9) < self.ttl or t - self.last_unread.get(guess, -1e9) < self.ttl):
            return
        if guess:
            self.last_unread[guess] = t
        ev = self._event(tr, t, guess, conf, cands.get(guess, [0, 0])[1] if guess else 0, "check", tr["n"])
        ev["unread"] = True
        events.append(ev)

    def update(self, results, t):
        """Assign results to tracks (sets r['track'], r['status']); return list of new plate events."""
        events = []
        free = list(self.tracks)
        placed = []
        for r in sorted(results, key=lambda r: -r["det_score"]):
            tr = max(free, key=lambda x: self._match(x["box"], r["box"]), default=None)
            if tr is None or self._match(tr["box"], r["box"]) <= 0:
                tr = {"id": self.next_id, "votes": {}, "reported": False, "repeat": False, "first": t, "n": 0,
                      "good": 0, "psum": 0.0, "wsum": 0.0, "texts": [], "best_r": r,
                      "cands": {}, "clear_texts": [], "top": []}
                self.next_id += 1
                self.tracks.append(tr)
            else:
                free.remove(tr)
            tr["box"], tr["last"] = r["box"], t
            r["track"] = tr["id"]
            placed.append((r, tr))
            if tr["reported"]:
                continue
            tr["n"] += 1
            conf = float(r["ocr_conf"])
            clear = conf >= self.ocr_conf
            if conf > tr["best_r"]["ocr_conf"] or tr["best_r"] is r:
                tr["best_r"] = r
            # every read is kept for grading: candidate votes, clear texts, the 5 most confident reads
            if r["text"] and conf >= self.cand_conf:
                c = tr["cands"].setdefault(r["text"], [0.0, 0, 0.0])
                c[0] += conf
                c[1] += 1
                c[2] = max(c[2], conf)
            if clear and r["text"]:
                tr["clear_texts"].append(r["text"])
            if r.get("probs") is not None:
                tr["top"] = sorted(tr["top"] + [(conf, r["probs"])], key=lambda x: -x[0])[:5]
            if self.report == "best":
                if r.get("probs") is not None and (clear or not self.skip_unclear):
                    tr["good"] += 1
                    tr["texts"].append(r["text"])
                    tr["psum"] = tr["psum"] + conf * r["probs"]
                    tr["wsum"] += conf
                if tr["good"] >= self.max_reads:
                    self._try_confirm(tr, t, events)  # early only when confirmed; otherwise keep collecting
                continue
            # report == "first"
            if not clear:
                continue
            v = tr["votes"].setdefault(r["text"], [0, 0.0])
            v[0] += 1
            v[1] = max(v[1], conf)
            text, (count, vconf) = max(tr["votes"].items(), key=lambda kv: kv[1][0])
            if count >= self.min_votes:
                self._emit(tr, text, vconf, count, t, events)
        for r, tr in placed:
            r["status"] = ("logged" if tr.get("emitted") else "repeat" if tr["repeat"]
                           else "unconfirmed" if tr["reported"] else "confirming")
        for tr in self.tracks:
            if t - tr["last"] > self.max_age:
                self._finalize(tr, t, events)
        self.tracks = [tr for tr in self.tracks if t - tr["last"] <= self.max_age]
        return events

    def flush(self, t):
        """Finalize all open tracks (end of video / stream). Returns remaining events."""
        events = []
        for tr in self.tracks:
            self._finalize(tr, t, events)
        self.tracks = []
        return events


def crop_b64(img, box, pad=4):
    """The plate area as a 'data:image/jpeg;base64,...' URL (thumbnails, saved captures)."""
    x1, y1, x2, y2 = box
    h, w = img.shape[:2]
    crop = img[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)]
    if crop.size == 0:
        return None
    ok, buf = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return "data:image/jpeg;base64," + base64.b64encode(buf).decode() if ok else None


def scene_b64(img, box, max_w=640):
    """A wider view around the plate (about 4x its width, the car around it) for a person to check
    the read: the tight crop is exactly what the model saw, often too small for eyes."""
    x1, y1, x2, y2 = box
    h, w = img.shape[:2]
    bw, bh = max(1, x2 - x1), max(1, y2 - y1)
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    half_w = max(bw * 2.2, 80)
    half_h = max(half_w * 0.56, bh * 2)
    xa, xb = int(max(0, cx - half_w)), int(min(w, cx + half_w))
    ya, yb = int(max(0, cy - half_h)), int(min(h, cy + half_h))
    view = img[ya:yb, xa:xb]
    if view.size == 0:
        return None
    scale = max_w / view.shape[1]
    view = cv2.resize(view, (max_w, max(1, int(view.shape[0] * scale))),
                      interpolation=cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", view, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return "data:image/jpeg;base64," + base64.b64encode(buf).decode() if ok else None


def annotate(frame, results, ocr_conf):
    for r in results:
        x1, y1, x2, y2 = r["box"]
        ok = r["ocr_conf"] >= ocr_conf
        color = (0, 200, 0) if ok else (0, 165, 255)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
        cv2.putText(frame, f'{r["text"]} {r["ocr_conf"]:.2f}', (x1, max(y1 - 8, 12)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
    return frame


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source")
    ap.add_argument("--out")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--det-conf", type=float, default=0.5)
    ap.add_argument("--ocr-conf", type=float, default=0.95)
    ap.add_argument("--no-letterbox", action="store_true", help="stretch to 608x608 instead of padding")
    ap.add_argument("--every", type=int, default=1, help="process every Nth video frame")
    ap.add_argument("--min-votes", type=int, default=2, help="reads needed on a track before reporting")
    ap.add_argument("--report", choices=["best", "first"], default="best",
                    help="best: averaged reading when the car leaves (accurate); first: first agreeing reads (fast)")
    ap.add_argument("--ttl", type=float, default=60.0, help="seconds before the same plate is reported again")
    ap.add_argument("--events", help="also append the event envelopes as JSON lines to this file")
    ap.add_argument("--config", help="lpr_config.json (camera id/name, site, watchlist, actions); default: next to this script")
    ap.add_argument("--store", help="folder for captures/ and events/ (default: next to this script)")
    a = ap.parse_args()

    reader = PlateReader(a.det_conf, a.ocr_conf, letterbox=not a.no_letterbox)
    is_image = Path(a.source).suffix.lower() in {".jpg", ".jpeg", ".png", ".bmp"}

    if is_image:
        frame = cv2.imread(a.source)
        if frame is None:
            sys.exit(f"cannot read {a.source}")
        results = reader.process(frame)
        for r in results:
            print(f'{r["text"]}  ocr={r["ocr_conf"]:.2f} det={r["det_score"]:.2f} box={r["box"]}')
        if not results:
            print("no plates detected")
        if a.out:
            cv2.imwrite(a.out, annotate(frame, results, a.ocr_conf))
        return

    cap = cv2.VideoCapture(a.source)
    if not cap.isOpened():
        sys.exit(f"cannot open {a.source}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    live = "://" in a.source
    t0 = time.monotonic()
    tracker = PlateTracker(a.ocr_conf, min_votes=a.min_votes, ttl=a.ttl, report=a.report, report_unread=True)
    events_f = open(a.events, "a", encoding="utf-8") if a.events else None
    sys.path.insert(0, str(Path(__file__).parent))  # python -I leaves the script folder off sys.path
    from lpr_events import wall_times
    from lpr_store import CONFIG_PATH, EventStore, load_config
    import lpr_delivery
    config = load_config(a.config or CONFIG_PATH)
    store = EventStore(a.store or Path(__file__).parent)
    emit_on, dsn, sources = lpr_delivery.settings_from_env()
    delivery = (lpr_delivery.Delivery(dsn, lpr_delivery.Outbox(store.events / "outbox.sqlite3"), sources=sources,
                                      log=lambda m: print(m, file=sys.stderr)).start() if emit_on else None)
    start_ms = time.time() * 1000

    def emit(events, frame_no):
        for ev in events:
            ev["frame"] = frame_no
            now_ms = time.time() * 1000
            if live:
                first_ms, last_ms = wall_times(ev, now_ms)
            else:  # a file has no clock of its own: processing start + video time
                first_ms = start_ms + ev["first_seen"] * 1000
                last_ms = start_ms + ev["last_seen"] * 1000
            env = store.record(ev, config, first_seen_ms=first_ms, last_seen_ms=last_ms, linked=live,
                               source="camera" if live else "video", camera_name=None if live else "Video file",
                               now_ms=now_ms)
            if delivery is not None:
                delivery.submit(env)
            line = json.dumps(env)
            print(line, flush=True)
            if events_f:
                events_f.write(line + "\n")
                events_f.flush()

    writer, n, t = None, 0, 0.0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        n += 1
        if n % a.every:
            continue
        t = time.monotonic() - t0 if live else n / fps  # seconds; video time for files
        results = reader.process(frame)
        for r in results:  # before annotate() draws on the frame
            r["crop"] = crop_b64(frame, r["box"])
        emit(tracker.update(results, t), n)
        frame = annotate(frame, results, a.ocr_conf)
        if a.out and writer is None:
            h, w = frame.shape[:2]
            writer = cv2.VideoWriter(a.out, cv2.VideoWriter_fourcc(*"mp4v"), cap.get(cv2.CAP_PROP_FPS) or 25, (w, h))
        if writer:
            writer.write(frame)
        if a.show:
            cv2.imshow("lpr", frame)
            if cv2.waitKey(1) == 27:
                break
    emit(tracker.flush(t), n)  # plates still in view when the video ends
    if writer:
        writer.release()
    if events_f:
        events_f.close()
    if delivery is not None:  # one last attempt for plates seen at the very end; the rest stay in the outbox
        result = delivery.stop(flush=True)
        if result and result[1]:
            print(f"{result[1]} platform event(s) still waiting in {delivery.outbox.path}", file=sys.stderr)


if __name__ == "__main__":
    main()
