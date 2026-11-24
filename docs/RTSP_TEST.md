# Testing the network-camera path without a camera

A video file can be served as a local network camera (RTSP), so the Reader's **Network camera** mode
can be tested without NX or a real camera. This includes what happens when the signal drops. Everything runs
on this computer (127.0.0.1) and works offline.

## What you need

| Tool | Where | Notes |
|---|---|---|
| **MediaMTX** (RTSP server) | `offline\mediamtx\mediamtx.exe` | Already unpacked there (v1.21.4, checksum checked). To get it again: the `mediamtx_v…_windows_amd64.zip` release from github.com/bluenviron/mediamtx, unzipped into `offline\mediamtx\`. |
| **ffmpeg** | on PATH | Check with `ffmpeg -version`. To install it: `winget install Gyan.FFmpeg` (or copy `ffmpeg.exe` from another PC onto PATH). |
| Python environment | `.venv` | As for the Reader. |

## Quick start (helper script)

1. **Make a test video.** Skip this if you have your own video (see "Using your own video" below).

   ```
   .\.venv\Scripts\python.exe -I tools\make_test_video.py
   ```
   This makes `outputs\rtsp\cars_loop.mp4`: 90 s, with the 5 sample cars driving past in day, dusk and
   night light. It also makes `cars_loop.labels.csv`, which lists the plates and when each one passes.

2. **Serve it as a camera.** Leave this window open:

   ```
   .\.venv\Scripts\python.exe -I tools\rtsp_loop.py outputs\rtsp\cars_loop.mp4
   ```
   It prints `rtsp://127.0.0.1:8554/cars`. The video loops until you press Ctrl+C.

3. **Connect the Reader.** Start the Reader (`start.bat`), go to **Network camera**, paste
   `rtsp://127.0.0.1:8554/cars` and click **Connect**. Plates appear in the plate log as the cars pass.

4. **Test a signal drop.** Run step 2 with a drop schedule, for example 20 s without a signal every 2 minutes:

   ```
   .\.venv\Scripts\python.exe -I tools\rtsp_loop.py outputs\rtsp\cars_loop.mp4 --drop-every 120 --drop-for 20
   ```
   The Reader should then:
   - show a red **Camera signal lost** banner and sound an alarm, which repeats every minute until you
     click **Silence alarm**;
   - show "signal lost, reconnecting" on the picture;
   - reconnect by itself;
   - show **Camera back at …** with a short chime.

## Using your own video (for example client footage)

`rtsp_loop.py` sends the file without re-encoding, so the video must be H.264 with regular
keyframes. Convert it once:

```
ffmpeg -i client.mp4 -an -c:v libx264 -preset veryfast -pix_fmt yuv420p -g 50 -bf 0 client_h264.mp4
```

`-g 50` puts a keyframe every 2 s at 25 fps, so a reconnecting reader gets a picture quickly. Then serve it:
`tools\rtsp_loop.py client_h264.mp4 --name gate1` serves `rtsp://127.0.0.1:8554/gate1`.

## Without the helper (by hand)

Use two windows.

1. Start MediaMTX: `offline\mediamtx\mediamtx.exe`. It uses `offline\mediamtx\mediamtx.yml`; its
   default RTSP port is 8554, and by default it also opens other protocols and listens on every
   network interface. The helper writes a config that allows RTSP on 127.0.0.1 only.
2. Publish the video in a loop:
   `ffmpeg -re -stream_loop -1 -i cars_loop.mp4 -c copy -f rtsp -rtsp_transport tcp rtsp://127.0.0.1:8554/cars`

To cause a drop, stop ffmpeg (Ctrl+C) and start it again.

## Long unattended test

```
.\.venv\Scripts\python.exe -I tools\long_test.py --minutes 30 --drop-every 300 --drop-for 20
```

This starts its own RTSP loop (port 8654) and its own Reader (port 8799, separate data folder), so it
doesn't disturb a Reader you have open. It then reads the stream the way the browser does. When it
finishes, it writes `outputs\long_test\<time>\report.txt` and `report.json`, which cover:
- plates logged correctly, logged wrongly and unreadable, matched against the labels;
- signal drops injected and detected, and how long each reconnect took;
- the Reader's memory over time.

### Results (24 Nov 2026, 30 minutes, 20 s without a signal every 5 minutes)

| | |
|---|---|
| Car passes | about 300 (15 per 90 s loop) |
| Logged with the right plate | 89 |
| Logged with a wrong plate | 8, all the same old green plate (YEC652 read as YEC162), a known weakness of the example model |
| Unreadable (manual check) | 64, mostly the night passes |
| Signal drops | 5 caused, 5 noticed, all reconnected by themselves |
| Memory | between 160 and 310 MB, no growth over the 30 minutes |

Day and dusk plates were read reliably; the night passes in the test video are too dark for the
example model. This test found that the reader fell behind a live camera that sends frames faster
than it can read them, and that reconnecting after a drop was slow; both are fixed (the reader always
reads the newest frame; after a drop it retries every 5 s for the first minute).

## Troubleshooting

- **"Couldn't connect" in the Reader.** Check that `rtsp_loop.py` is still running and that the
  address and port are right. Another program may already be using port 8554 (try `--port 8555`).
- **Picture freezes or is grey at first.** The video has few keyframes. Convert it as shown above.
- **"MediaMTX not found".** Unzip MediaMTX into `offline\mediamtx\`, or pass `--mediamtx <path>`.
