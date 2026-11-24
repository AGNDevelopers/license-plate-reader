# LPR -> Sentivise platform integration (handoff, 2026-11-24)

Assessment done in a Zone Director session on 2026-11-24. Question: can LPR plate events use the
same JSON structure as the platform's post-processing / NX bookmark events? **Answer: yes.**
The work is camera identity, bookmark timing, a server-side watchlist and a Postgres writer, not the format.

## How the platform does it today (verified in code)

- **One format, shared by Zone Director (ZD) and Scene Intelligence (SI):** `post-processing/SCHEMA.md`
  v`1.1.0`. Each module inserts its event straight into Postgres table `post_processing.events`
  (`event_id, schema_version, source_module, reason_code, severity, occurred_at, envelope`)
  with `ON CONFLICT DO NOTHING`, inside its own transaction (savepoint, 2-3 s limits), and resends
  undelivered events every 30 s. n8n webhooks are gone.
- **The Post-Processing worker** reads `requested_actions` and carries out each one: `voice_alert`
  (box speaker via the audio bridge), `nx_bookmark`, `escalate` (email through the NX "Send Email"
  rule captioned `airaFace Restricted Alert Escalation`). It also groups emails (SCHEMA.md "Email grouping").
- Reference code (read these before building):
  - SI: `C:\Users\user\Documents\GitHub\cctv_intelligence_platform\scene-intelligence\si_events.py`
    (`build_incident_event`, `actions_for`, `clean_alarm_actions`) and `scene_intelligence/incidents.py`
    (`_deliver_incident_event`, resend loop, `has_any_column_privilege` check).
  - ZD: `C:\Users\user\Documents\GitHub\cctv_intelligence_platform\zone-director\zone-director`, **branch
    `origin/local`**. Local `main` is stale (3 old commits); read with
    `git show origin/local:zone_director/events.py` (also `zone_director/alerts.py` `_insert_event`,
    `zone_director/tones.py`, `tests/test_events.py`), or `git checkout local` there.
  - `post-processing/` repo (SCHEMA.md + `post_processing.schema.validate`) is **not on this machine**
    and isn't at `github.com/AGNDevelopers/post-processing`. ZD tests expect it next to `zone-director/`
    or at `POST_PROCESSING_PATH`. Ask its owner.
- Rules worth copying:
  - No NX camera id -> no `nx_bookmark` action (the event is still sent).
  - Bookmark window: `start_ms = event time - 2000` and `duration_ms` 5000 (ZD) / 8000 (SI), or the
    incident's own clip window.
  - Voice older than `max_age_sec: 120` is dropped. Text passes through `_clean_text` (no control
    chars, length limits). `camera.id` must be a UUID (`_uuid_or_none`). Timestamps are ISO UTC with `Z`.
  - Each module's DB login may only insert its own `source_module` (post-processing migration `0004`).
  - High-volume kinds don't bookmark by default (SI CrossPoint is off). ZD rate-limits sighting
    bookmarks (`ROLE_BOOKMARK_MIN_MINUTES = 5`, per-camera gap of 5 min).
  - Tone IDs live in `zone-director/zone_director/tones.py`. SI added its own there.

## Target envelope for LPR

```json
{
  "schema_version": "1.1.0", "event_id": "<uuid4>", "correlation_id": null,
  "emitted_at": "2026-11-24T06:03:14Z", "source_module": "lpr",
  "timestamp": "2026-11-24T06:03:09Z",
  "camera": { "id": "<NX device UUID or null>", "name": "Gate 1" },
  "reason_code": "plate_watchlist_hit", "severity": "high", "decision": "violation",
  "subject": { "plate": "ABC1234", "confidence": 0.97 },
  "context": { "description": "Watchlist plate ABC1234", "detected_time": "2026-11-24 14:03:09",
               "track_id": 17, "votes": 5, "reads": 6, "site": "..." },
  "media": { "thumbnail_url": "/captures/....jpg", "clip_url": null,
             "position_ms": 1795240987000, "duration_ms": 8000 },
  "source_ref": { "track_id": 17 },
  "requested_actions": [
    { "type": "voice_alert", "text": "Watchlist vehicle. A B C 1 2 3 4, Gate 1.", "tone": "asset_alert", "max_age_sec": 120 },
    { "type": "nx_bookmark", "camera_id": "<NX device UUID>", "caption": "Plate ABC1234",
      "description": "Watchlist plate ABC1234 at Gate 1, 2026-11-24 14:03:09",
      "start_ms": 1795240987000, "duration_ms": 8000, "tags": ["lpr", "plate_watchlist_hit"] }
  ]
}
```

| reason_code | severity | decision | default actions |
|---|---|---|---|
| `plate_read` | low | null | bookmark optional (off by default, volume), no sound |
| `plate_watchlist_hit` | high | violation | voice + bookmark, email optional |
| `plate_unreadable` | low | null | bookmark (manual check) |

`source_module` "lpr" and these reason codes are proposals. They must be added to SCHEMA.md and the
validator if those keep fixed lists (unverified).

## Gap analysis against current LPR code

| LPR today | Envelope | Status |
|---|---|---|
| `plate`, `ocr_conf` (`PlateTracker._emit`, lpr_demo.py) | `subject` | direct |
| `track`, `votes`, `reads`, `status` | `context` / `source_ref` | direct |
| `unread: true` (`_finalize`) | `plate_unreadable` | direct |
| `epoch` (`stamp()` in lpr_web.py) | `emitted_at` | fine, but it is emit time, not first sighting |
| `crop` base64 | `media.thumbnail_url` | save to `captures/` and serve |
| none | `camera.id` | missing: config now, VisionSync later |
| none | bookmark `start_ms` | missing: carry `tr["first"]` (first sighting) into the event, convert to wall clock |
| watchlist in browser localStorage (app.html) | `plate_watchlist_hit` | must move server-side |
| no DB | Postgres writer | add `psycopg` to `offline/wheels` + requirements.txt |

Timing note: in best mode the event fires ~1 s after the car leaves (max_age), so the bookmark must
start from the track's first sighting minus ~2 s lead, not from `epoch`.

## Phased plan

**Phase 1: offline, start now (no NX, no DB)**
1. `lpr_events.py`: pure builder like `si_events.py` (envelope, reason codes, severity, `actions_for`, text cleaning).
2. `lpr_config.json`: `camera_id` (empty = no bookmark action), camera name, site, per-kind actions (sound voice/tone/off, bookmark, escalate + recipients).
3. Tracker: add first-seen time to events.
4. Server-side watchlist (move out of localStorage), producing `plate_watchlist_hit`.
5. Save crops to `captures/` and serve them, for `thumbnail_url`.
6. Write envelopes to `--events` JSONL and show them in the web app.
7. Unit tests for each kind, with and without a camera id. Test inputs: samples/, the drive-by sim and video files (frame time = future bookmark position).

**Phase 2: Post-Processing (needs the repo, not cameras)**
- Validate envelopes with `post_processing.schema.validate`.
- Request the schema change (`lpr`, `plate_*`) and a DB login for `source_module = 'lpr'`.
- Postgres writer copying SI's pattern: store the event first, insert in a savepoint with timeouts, resend every 30 s. A dead or slow DB must never stall reading.

**Phase 3: fake NX camera from a video file**
- Loop a car video as RTSP: MediaMTX + `ffmpeg -re -stream_loop -1 -i cars.mp4 -c copy -f rtsp rtsp://localhost:8554/cars`.
- Add it to NX as a generic RTSP camera (NX's `testcamera` tool may also work, depending on version).
- NX records it and gives it a device id. Link it in VisionSync, read the stream via VisionSync
  `/api/internal/resolve-camera`, and put the id in config. Check bookmarks land correctly on the NX timeline.

**Phase 4: client camera.** Swap the camera id; spend the effort on accuracy (night/IR, angles, thresholds).

## Open items / risks
- Get the `post-processing` repo + DB migration from its owner (the only external blocker).
- NX licensing: written permission before NX-model output goes into NX bookmarks or a client system.
- Joining the platform ends "standalone offline": LPR then runs on the box with Postgres, VisionSync and NX.
- This folder is not a git repo. `git init` and commit the demo-ready state before Phase 1.
