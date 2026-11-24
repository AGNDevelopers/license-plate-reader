"""Accuracy check on labelled real images in samples/.

Ground truth comes from the filename: samples/<anything>_<PLATE>.jpg (e.g. ph_AHA8208.jpg).
Drop new client images in samples/ with that naming and rerun.

Usage:
    python eval_real.py            # current defaults, per-image results
    python eval_real.py --sweep    # also try preprocessing variants
"""
import itertools
import sys
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).parent))
from lpr_demo import PlateReader  # noqa: E402

SAMPLES = Path(__file__).parent / "samples"
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp"}


def labelled_samples():
    """{path: plate} for every samples/*_<PLATE>.<ext> file."""
    return {p: p.stem.rsplit("_", 1)[-1].upper()
            for p in sorted(SAMPLES.iterdir()) if p.suffix.lower() in IMAGE_EXT and "_" in p.stem}


def run(**kw):
    r = PlateReader(det_conf=0.3, **kw)
    labels = labelled_samples()
    hits, dets, rows = 0, 0, []
    for path, gt in labels.items():
        res = sorted(r.process(cv2.imread(str(path))), key=lambda x: -x["det_score"])
        dets += bool(res)
        top = res[0] if res else None
        ok = top is not None and top["text"] == gt
        hits += ok
        rows.append(f"  {gt:8} -> {top['text'] if top else '-':10} "
                    f"det={top['det_score'] if top else 0:.2f} ocr={top['ocr_conf'] if top else 0:.2f} "
                    f"n={len(res)} {'OK' if ok else ''}")
    return hits, dets, len(labels), rows


if __name__ == "__main__":
    hits, dets, n, rows = run()
    print(f"defaults: detected {dets}/{n}, exact {hits}/{n}")
    print("\n".join(rows))
    if "--sweep" in sys.argv:
        for lb, det_rgb, det_scale, ocr_rgb in itertools.product(
                [True, False], [True, False], [1 / 255, 1.0], [True, False]):
            kw = dict(letterbox=lb, det_rgb=det_rgb, det_scale=det_scale, ocr_rgb=ocr_rgb)
            hits, dets, n, _ = run(**kw)
            print(f"{kw}: detected {dets}/{n}, exact {hits}/{n}")
