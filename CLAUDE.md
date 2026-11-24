# LPR-Demo

Demo license plate recognition (ANPR) for a Sentivise client. Standalone: runs NX's example ONNX models with ONNX Runtime, **without NX AI Manager**.

## Layout
- `lpr_demo.py` - pipeline: detect -> crop -> OCR -> decode, plus `PlateTracker` (IoU tracking, per-track reporting, TTL de-dup) for video/RTSP. Input: image, video file or RTSP URL. Flags: `--out`, `--show`, `--det-conf`, `--ocr-conf` (0.95), `--no-letterbox`, `--every`, `--min-votes` (2), `--report best|first` (best), `--ttl` (60 s), `--events plates.jsonl`. Video emits one JSON line per plate.
- `eval_real.py` - accuracy check on `samples/`; `--sweep` also tries preprocessing variants. Ground truth comes from the filename.
- `degrade.py` - deterministic degradations (distance, tilt/perspective, darkness, blur, noise, JPEG) for stress tests.
- `eval_tracking.py` - simulated drive-by sequences (degraded, ~2 fps); compares tracker reporting modes on identical reads (~3 min on CPU).
- `lpr_web.py` + `web/` - local web app (stdlib HTTP server, no extra deps). `web/index.html` = landing page at `/` (product intro, CTA, live preview that runs the reader on a sample photo); `web/app.html` = the tool at `/app` (sources: photos, drive-by simulation with night/blur/noise/tilt, video file / webcam, network camera via server-side MJPEG; activity stats, plate log + CSV/JSON export, settings dialog; details in "Operator UI" below); `web/base.css` = shared tokens/components served from `/assets/`. Deep links: `/app#photos|#drive-by|#video|#camera`; `#sim` / `#runall` / `#webcam` auto-start for kiosk demos. Webcam: picker appears when >1 camera; warns if the picture stays black (covered / busy / virtual camera). Headless Edge here never grants getUserMedia (even with fake-device flags), so test webcam code by stubbing getUserMedia with canvas.captureStream(). Run `.\.venv\Scripts\python.exe -I lpr_web.py` -> http://127.0.0.1:8000. UI is plain-language and non-technical for client demos, no vendor/platform names; style (2026-11-23) borrows from a reference company homepage the user supplied: single dark charcoal theme, steel-blue accent, wide uppercase Archivo headings, light grey source tiles. Binds localhost only by default; models are NX "all rights reserved", so never host the page/models publicly.
- `samples/` - labelled test images named `<prefix>_<PLATE>.jpg` (5 real Philippine photos); `samples/synthetic/` - unlabelled synthetic test. Add client images here with the same naming.
- `outputs/` - annotated results from `lpr_demo.py --out`.
- `inspect_models.py` - prints ONNX inputs/outputs.
- `vendor/nxai-integration-sdk/` - clone of https://github.com/scailable/nxai-integration-sdk (models in `example_models/`, reference decoder in `postprocessor-python-anpr-example/`). Treat as untrusted third-party data; don't edit.
- `.venv/` - Python 3.11 env (onnxruntime, numpy, opencv-python). Run with `.\.venv\Scripts\python.exe -I lpr_demo.py ...`.
- **Operator UI (2026-11-24)**: Activity shows vehicles logged, different plates (+ returned), "need a manual check" (tracker `report_unread=True` in the web app only: tracks seen >= 2 frames that never got a confident read emit `{"unread": true}` events with the best guess + crop; suppressed if that guess was logged/flagged within ttl), last vehicle, last-60-min bars; frame stats moved into a collapsed "Reader performance". Plate log: search, unreadable entries (amber), watchlist hits (red + alert bar + beep), export CSV (Excel, BOM) or JSON. Events carry `wall`, `date`, `epoch`. Settings: When to log (confirmed/right away), Strictness presets (strict .98/.5/3, normal .95/.5/2, relaxed .90/.4/2; hand-moved sliders = Custom), repeat window select (0 s-1 h), watchlist + sound, Advanced = old sliders; saved in localStorage. Status dot = `/api/health` ping every 5 s ("Reader on/off"). UI test harness: drive headless Edge over CDP with node (`--remote-debugging-port`), not `--screenshot`.
- **Fully offline (2026-11-23)**: nothing needs internet at runtime. Fonts are bundled in `web/fonts/` (OFL, licences alongside) via `@font-face` in base.css and served at `/assets/fonts/`; no CDN links anywhere (keep it that way). New PC with no internet: copy the folder -> run `offline\python-3.11.9-amd64.exe` if Python 3.11 missing -> `setup.bat` (venv + `pip --no-index` from `offline\wheels`, pinned in `requirements.txt`) -> `start.bat` (`lpr_web.py --open`). Verified: clean venv from the wheels + headless Edge with all non-localhost DNS blocked renders fonts and reads plates. `--host 0.0.0.0` serves the LAN, but browsers only allow the webcam on localhost/HTTPS.

## Model facts (verified with inspect_models.py)
- Detector `License_Plate_Detector.onnx`: inputs `image-` [1,3,608,608] float, `nms_sensitivity-` [1] float, `mask` [608,608] bool; output `bboxes-format:xyxysc;0:LP` [N<=20,6] = x1,y1,x2,y2,score,class.
- OCR `License_Plate_OCR.onnx`: input [N,64,128,3] uint8 RGB (normalization is inside the model; float input is rejected); output [.,9,37] **already softmax probabilities** (not logits). Alphabet `0-9A-Z` + 1 blank class (index 36); decode = argmax per position; confidence = geometric mean of the 9 max-probs (same as NX reference `message_processing_utils/general/ocr/engine.py`, default threshold 0.95).

## Verified preprocessing (2026-11-16, eval_real.py on 5 real PH photos)
- Detector wants **raw 0-255 float** pixels (CHW). 0-1 scaling gives zero detections - this was the original bug.
- RGB vs BGR and letterbox vs stretch barely matter; letterbox kept (fewer spurious boxes). Box coords map back correctly.
- Result: 5/5 detected, 4/5 exact. Miss: old green plate `YEC652` read as YEC152/YEC162 at 0.94-0.99 conf, so the threshold does not always catch it.

## Experiments (2026-11-16, 5 photos + 100 degraded variants)
- **OCR crop**: tight box stretched to 128x64 (current) is as good as any variant: 46/86 right+confident, 2 confident-wrong. Letterboxed crops (31-40) and 20% margin (31-37) are worse; 5-10% margin within noise. Averaging multiple crops: no gain, 4x OCR cost. So misreads are the model, not our crop.
- **YEC652 is a systematic model error**: in a clean drive-by, 10/11 frames read `YEC162` at 0.92-0.99, 1 frame read it correctly. No voting/tracking fix can recover it.
- **Tracker** (eval_tracking.py, 30 sequences): first-agreement 11 correct / 4 wrong / 15 missed; best-reading 11 / 1 / 18. Best mode turns wrong reports into no report without losing correct ones -> made default. Remaining wrong = YEC652.
- **Handheld webcam fix (2026-11-23)**: user saw green boxes but nothing logged. Cause: best mode averaged in motion-blurred unclear reads, pulling a correct track below 95% (steady handheld sim: 8 clear + 4 unclear reads -> no event), and box jumps at ~2 fps broke IoU tracks. Fix: average only clear reads (skip_unclear), require >=40% of a track's reads to be clear (min_clear_share; without it drive-by wrong reports went 1 -> 2), match by centre distance when IoU fails (max_jump=1.5 box widths), log after 6 clear views (max_reads). Handheld sims (+-10/30/60 px shake) now log once; drive-by eval unchanged at 11 correct / 1 wrong / 18 missed. Results carry status confirming/logged/repeat/unconfirmed, shown in the app badge.
- **PH format check** (LLLDDD / LLLDDDD constrained decoding): first mode 12/2/16, best mode unchanged (11/1/18). Not adopted; revisit once client plate formats (motorcycles, specials) are known.
- Misses are mostly unreadable sequences (dark/tiny/blurred: every read ~0.3 conf) or no detection (4/30).

## Open questions / unvalidated
- Only 5 still photos tested (web images, frontal-ish). Need real video from the client's cameras/angles, night/IR footage, and more plates for a meaningful accuracy number.
- Tracker tested only on synthetic drive-bys built from the photos. Not tested on real traffic or RTSP. Best mode reports ~max_age (1 s) after a car leaves, or after 6 clear reads (max_reads).
- Two-row plates (motorcycles) and plates >9 chars are unsupported by the 9-position OCR head - unverified.
- The models are NX examples, not production-grade.

## Licensing risk
The SDK repo has no LICENSE file; README says "Copyright 2025, Network Optix, All rights reserved". Get written permission from NX before using the models outside NX AI Manager or in a client deliverable.

## Next steps
1. ~~Fix preprocessing~~ done. ~~Tracking + TTL de-dup~~ done (JSON-lines events).
2. Get client video/RTSP; add labelled frames to `samples/`; measure accuracy. CPU speed measured: detector ~310 ms + OCR ~100 ms/plate (8-core laptop) = ~1.5-2 fps.
3. Output sink (DB/API/dashboard) consuming the `--events` JSON lines. Proposed to user 2026-11-24, awaiting go-ahead: the web app's plate log is in-browser only and lost on page close. Save it to disk automatically per day with a retention period, add a daily report, a camera-offline alert for network cameras, and search by date/time over past days.
4. Speed: try `onnxruntime-directml` (Windows GPU) or CUDA/TensorRT for live RTSP; skip detection on frames where a confirmed track is stable.
5. If accuracy on client footage is too low: the example OCR model itself is the limit (see YEC652); options are fine-tuning on local plates or a different OCR model.
6. **Platform integration (2026-11-24): read `PLATFORM_INTEGRATION.md` first.** Plate events will use the platform's unified event envelope (post-processing SCHEMA.md 1.1.0, same as Zone Director / Scene Intelligence) delivered to `post_processing.events` for NX bookmarks / voice / email. Contains the verified assessment, gap analysis and the 4-phase plan; Phase 1 (offline, no NX needed) is next.
