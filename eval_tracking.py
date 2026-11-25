"""Compare tracker reporting modes on simulated drive-by sequences built from samples/.

Each sequence: one plate under one set of degraded conditions (see degrade.py), the car slides in,
approaches (zoom/drift) and leaves, sampled at ~2 fps like CPU inference. The model runs once per
frame; every reporting mode then replays the identical reads, so differences are due to the tracker.

Usage: python eval_tracking.py [--seqs 6] [--frames 12]
"""
import argparse
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from degrade import degrade  # noqa: E402
from eval_real import labelled_samples  # noqa: E402
from lpr_demo import PlateReader, PlateTracker  # noqa: E402

FPS = 2.0


def drive_by(img, frames, rng):
    """Frames of a car entering from the right, approaching, and leaving to the left."""
    h, w = img.shape[:2]
    drift = rng.uniform(-0.04, 0.04) * w
    out = []
    for i in range(frames):
        u = i / (frames - 1)
        z = 0.9 + 0.4 * u
        dx = 0.55 * w if i == 0 else 0.25 * w if i == 1 else -0.35 * w if i == frames - 1 else 0
        M = np.float32([[z, 0, (1 - z) * w / 2 + dx + drift * u], [0, z, (1 - z) * h / 2]])
        out.append(cv2.warpAffine(img, M, (w, h), borderMode=cv2.BORDER_CONSTANT, borderValue=(40, 43, 46)))
    return out


def replay(reads, **kw):
    """reads: list of per-frame result lists. Returns plate events from a fresh tracker."""
    tr = PlateTracker(ttl=0, **kw)
    events = []
    for i, res in enumerate(reads):
        events += tr.update([dict(r) for r in res], i / FPS)
    return events + tr.flush(len(reads) / FPS)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seqs", type=int, default=6, help="sequences per plate (first is undegraded)")
    ap.add_argument("--frames", type=int, default=12)
    a = ap.parse_args()

    reader = PlateReader()
    seqs = []  # (plate, per-frame reads)
    for k, (path, plate) in enumerate(labelled_samples().items()):
        base = cv2.imread(str(path))
        rng = np.random.default_rng([7, k])
        for s in range(a.seqs):
            img = base if s == 0 else degrade(base, rng)[0]
            seqs.append((plate, [reader.process(f) for f in drive_by(img, a.frames, rng)]))
        print(f"  {plate}: {a.seqs} sequences read", file=sys.stderr)

    modes = {
        "first, 2 votes": dict(report="first", min_votes=2),
        "first, 3 votes": dict(report="first", min_votes=3),
        "best (v1: all reads, IoU only)": dict(report="best", min_votes=2, skip_unclear=False, max_jump=0, max_reads=10),
        "best,  2 reads": dict(report="best", min_votes=2),
        "best,  3 reads": dict(report="best", min_votes=3),
    }
    n = len(seqs)
    print(f"\n{n} drive-by sequences ({a.seqs} per plate, {a.frames} frames each)")
    print(f"{'mode':31} {'correct':>8} {'WRONG':>6} {'missed':>7} {'dupes':>6}   per plate (correct/wrong)")
    for name, kw in modes.items():
        correct = wrong = missed = dupes = 0
        per = {}
        for plate, reads in seqs:
            ev = replay(reads, **kw)
            texts = [e["plate"] for e in ev]
            ok = plate in texts
            bad = any(t != plate for t in texts)
            correct += ok
            wrong += bad
            missed += not ev
            dupes += max(0, len(ev) - 1)
            c = per.setdefault(plate, [0, 0])
            c[0] += ok
            c[1] += bad
        pp = " ".join(f"{p}:{c}/{w}" for p, (c, w) in sorted(per.items()))
        print(f"{name:31} {correct:>8} {wrong:>6} {missed:>7} {dupes:>6}   {pp}")

    # The app/CLI also report vehicles that aren't confirmed, with a clarity grade (PlateTracker doc).
    # Per sequence, the best outcome: confirmed right > likely right > likely wrong > check > nothing;
    # "confirmed wrong" is counted whenever a confirmed event has the wrong plate.
    print()
    print("Graded reporting (best mode + report_unread, as in the app), per sequence:")
    counts = {}
    for plate, reads in seqs:
        ev = replay(reads, report="best", min_votes=2, report_unread=True)
        conf_ok = any(e["grade"] == "confirmed" and e["plate"] == plate for e in ev)
        conf_bad = any(e["grade"] == "confirmed" and e["plate"] != plate for e in ev)
        lik_ok = any(e["grade"] == "likely" and e["plate"] == plate for e in ev)
        lik_bad = any(e["grade"] == "likely" and e["plate"] != plate for e in ev)
        chk = any(e["grade"] == "check" for e in ev)
        key = ("confirmed, right" if conf_ok else "likely, right" if lik_ok else "likely, wrong" if lik_bad
               else "needs check" if chk else "nothing logged")
        counts[key] = counts.get(key, 0) + 1
        counts["(confirmed wrong)"] = counts.get("(confirmed wrong)", 0) + conf_bad
        counts["(right plate among alternatives)"] = counts.get("(right plate among alternatives)", 0) + (
            not conf_ok and not lik_ok and any(a["plate"] == plate for e in ev for a in e.get("alternatives", [])))
    for k in ("confirmed, right", "likely, right", "likely, wrong", "needs check", "nothing logged",
              "(confirmed wrong)", "(right plate among alternatives)"):
        print(f"  {k:<34} {counts.get(k, 0):>4}")


if __name__ == "__main__":
    main()
