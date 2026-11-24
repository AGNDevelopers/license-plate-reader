"""Deterministic image degradations to stress-test the pipeline without new footage.

Simulates distance (downscale), camera tilt/perspective, darkness, blur, sensor noise and
JPEG compression. Same seed -> same set, so accuracy numbers are comparable between changes.
These are variations of the same few plates, so they measure robustness, not real-world accuracy.
"""
import cv2
import numpy as np


def degrade(img, rng):
    """Return (degraded_image, params) with randomly drawn conditions."""
    h, w = img.shape[:2]
    p = {
        "scale": float(rng.uniform(0.35, 1.0)),
        "rot": float(rng.uniform(-12, 12)),
        "persp": float(rng.uniform(0, 0.06)),
        "bright": float(rng.choice([rng.uniform(0.25, 0.6), rng.uniform(0.6, 1.25)])),
        "blur": float(rng.choice([0, 0, rng.uniform(0.5, 2.0)])),
        "motion": int(rng.choice([0, 0, rng.integers(3, 10)])),
        "noise": float(rng.choice([0, rng.uniform(3, 18)])),
        "jpeg": int(rng.integers(35, 95)),
    }
    out = img
    # perspective + rotation in one warp
    j = p["persp"] * np.array([w, h])
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dst = (src + rng.uniform(-1, 1, (4, 2)) * j).astype(np.float32)
    M = cv2.getPerspectiveTransform(src, dst)
    R = np.vstack([cv2.getRotationMatrix2D((w / 2, h / 2), p["rot"], 1.0), [0, 0, 1]])
    out = cv2.warpPerspective(out, R @ M, (w, h), borderMode=cv2.BORDER_REFLECT)
    # distance
    out = cv2.resize(out, (max(32, int(w * p["scale"])), max(32, int(h * p["scale"]))), interpolation=cv2.INTER_AREA)
    # optics
    if p["blur"]:
        out = cv2.GaussianBlur(out, (0, 0), p["blur"])
    if p["motion"]:
        k = np.zeros((p["motion"], p["motion"]), np.float32)
        k[p["motion"] // 2, :] = 1 / p["motion"]
        out = cv2.filter2D(out, -1, k)
    # exposure + sensor
    out = out.astype(np.float32) * p["bright"]
    if p["noise"]:
        out += rng.normal(0, p["noise"], out.shape)
    out = np.clip(out, 0, 255).astype(np.uint8)
    ok, buf = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, p["jpeg"]])
    return cv2.imdecode(buf, cv2.IMREAD_COLOR), p


def degraded_set(images, per_image=20, seed=0):
    """images: {plate: bgr}. Yields (plate, idx, degraded_bgr, params); deterministic for a seed."""
    for k, (plate, img) in enumerate(sorted(images.items())):
        rng = np.random.default_rng([seed, k])
        for i in range(per_image):
            d, p = degrade(img, rng)
            yield plate, i, d, p
