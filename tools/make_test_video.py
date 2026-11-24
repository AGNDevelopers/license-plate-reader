"""Build a looping drive-by test video from samples/ (for the RTSP loop and the scoring tool).

Each labelled photo drives past a fixed "camera" (slides in, approaches, leaves) under day, dusk and
night conditions, with empty road between cars and a burned-in camera clock. H.264 via ffmpeg with a
keyframe every 2 s, so a reader that reconnects gets a picture quickly.

    python -I tools/make_test_video.py outputs/rtsp/cars_loop.mp4
        -> outputs/rtsp/cars_loop.mp4 and outputs/rtsp/cars_loop.labels.csv (time,plate,note)

The labels file is the ground truth: the moment each plate is best in view (mid-pass). YEC652 is a
known misread of the example model (CLAUDE.md), kept on purpose.
"""
import argparse
import csv
import shutil
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from eval_real import labelled_samples  # noqa: E402

W, H, FPS = 960, 540, 10
PASS_SEC, GAP_SEC = 4.0, 2.0
CONDITIONS = {"day": (1.0, 0.0, 0.0), "dusk": (0.6, 0.6, 0.08), "night": (0.35, 1.0, 0.18)}  # brightness, blur, noise


def render(img, u, bri, blur, noise, rng):
    """One frame of a pass at progress u in [0, 1] (like the web app's drive-by demo)."""
    dx = (1 - u / 0.12) * W if u < 0.12 else -((u - 0.88) / 0.12) * W if u > 0.88 else 0.0
    zoom = 0.95 + 0.3 * u
    s = max(W / img.shape[1], H / img.shape[0]) * zoom
    M = np.float32([[s, 0, W / 2 + dx - img.shape[1] * s / 2], [0, s, H / 2 - img.shape[0] * s / 2]])
    f = cv2.warpAffine(img, M, (W, H), borderMode=cv2.BORDER_CONSTANT, borderValue=(51, 47, 43)).astype(np.float32)
    f *= bri
    if blur:
        f = cv2.GaussianBlur(f, (0, 0), blur)
    if noise:
        f += rng.normal(0, 255 * noise, f.shape)
    return np.clip(f, 0, 255).astype(np.uint8)


def road(bri):
    return np.full((H, W, 3), [int(51 * bri), int(47 * bri), int(43 * bri)], np.uint8)


def stamp(f, t):
    hh, mm, ss = int(t // 3600), int(t // 60 % 60), int(t % 60)
    cv2.rectangle(f, (0, H - 28), (210, H), (0, 0, 0), -1)
    cv2.putText(f, f"CAM 01  {hh:02d}:{mm:02d}:{ss:02d}", (10, H - 9), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
    return f


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", nargs="?", default=str(ROOT / "outputs" / "rtsp" / "cars_loop.mp4"))
    ap.add_argument("--conditions", default="day,dusk,night")
    ap.add_argument("--seed", type=int, default=5)
    a = ap.parse_args()
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        sys.exit("ffmpeg not found on PATH (see docs/RTSP_TEST.md)")
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(a.seed)
    samples = list(labelled_samples().items())
    proc = subprocess.Popen([ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}",
                             "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                             "-g", str(2 * FPS), "-bf", "0", str(out)], stdin=subprocess.PIPE)
    labels, n = [], 0
    for cond in a.conditions.split(","):
        bri, blur, noise = CONDITIONS[cond]
        for path, plate in samples:
            img = cv2.imread(str(path))
            for _ in range(int(GAP_SEC * FPS)):
                proc.stdin.write(stamp(road(bri), n / FPS).tobytes())
                n += 1
            start = n / FPS
            frames = int(PASS_SEC * FPS)
            for i in range(frames):
                proc.stdin.write(stamp(render(img, i / (frames - 1), bri, blur, noise, rng), n / FPS).tobytes())
                n += 1
            labels.append({"time": f"{start + PASS_SEC / 2:.1f}", "plate": plate, "note": cond})
    proc.stdin.close()
    if proc.wait() != 0:
        sys.exit("ffmpeg failed")
    lab = out.with_suffix(".labels.csv")
    with open(lab, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["time", "plate", "note"])
        w.writeheader()
        w.writerows(labels)
    print(f"{out}: {n / FPS:.0f} s, {len(labels)} cars; labels in {lab}")


if __name__ == "__main__":
    main()
