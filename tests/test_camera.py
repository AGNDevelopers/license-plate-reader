"""Network camera robustness in lpr_web.stream: a live camera that drops shows "signal lost", is
reconnected automatically, and the state reaches the UI through /api/events. Uses a fake capture
(no models needed: run_frame is replaced too) so it runs in seconds."""
import json
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

import numpy as np

import lpr_web

FRAME = np.full((120, 160, 3), 90, np.uint8)


class FakeCam:
    """Scripted camera: `plan` is a list of what successive open_capture() calls give:
    an int N = opens and delivers N frames then drops; 0 = fails to open; -1 = frames forever."""

    def __init__(self, plan):
        self.plan, self.opens = list(plan), 0

    def __call__(self, src):
        self.opens += 1
        frames = self.plan.pop(0) if self.plan else -1
        return _Cap(frames)


class _Cap:
    def __init__(self, frames):
        self.left, self.opened = frames, frames != 0

    def isOpened(self):  # noqa: N802 - OpenCV's name
        return self.opened

    def get(self, prop):
        return 25.0

    def read(self):
        if self.left == 0:
            return False, None
        if self.left > 0:
            self.left -= 1
        time.sleep(0.02)
        return True, FRAME.copy()

    def release(self):
        pass


def fake_run_frame(img, q, sess):
    return [], [], 1.0


class Camera(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), lpr_web.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.patches = [mock.patch.object(lpr_web, "run_frame", fake_run_frame),
                        mock.patch.object(lpr_web, "RECONNECT_DELAYS", (0.3, 0.3)),
                        mock.patch("builtins.print")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def watch(self, path, stop):
        """Read the MJPEG stream in a thread; count frames until `stop` is set."""
        out = {"frames": 0, "bytes": 0}

        def run():
            with urllib.request.urlopen(self.base + path, timeout=10) as r:
                while not stop.is_set():
                    chunk = r.read1(65536) if hasattr(r, "read1") else r.read(4096)
                    if not chunk:
                        break
                    out["bytes"] += len(chunk)
                    out["frames"] += chunk.count(b"--frame")
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return out, t

    def camera(self, sid):
        return json.loads(urllib.request.urlopen(f"{self.base}/api/events?session={sid}", timeout=5).read())["camera"]

    def wait_state(self, sid, want, timeout=8):
        deadline, seen = time.monotonic() + timeout, None
        while time.monotonic() < deadline:
            seen = self.camera(sid)
            if seen and want(seen):
                return seen
            time.sleep(0.05)
        self.fail(f"camera state never matched; last: {seen}")

    def test_drop_shows_lost_reconnects_and_comes_back(self):
        cam = FakeCam([20, 0, 0, -1])  # 20 frames, drop, two failed reconnects, then fine
        stop = threading.Event()
        with mock.patch.object(lpr_web, "open_capture", cam):
            got, t = self.watch("/stream?src=rtsp://cam/1&session=c1", stop)
            first = self.wait_state("c1", lambda c: c["state"] == "live")
            self.assertEqual(first["drops"], 0)
            lost = self.wait_state("c1", lambda c: c["state"] == "reconnecting")
            self.assertEqual(lost["drops"], 1)
            frames_at_drop = got["frames"]
            back = self.wait_state("c1", lambda c: c["state"] == "live" and c["drops"] == 1)
            self.assertGreaterEqual(cam.opens, 4, "reconnected after two failed attempts")
            self.assertEqual(len(back["outages"]), 1)
            self.assertGreater(back["outages"][0]["back"], back["outages"][0]["lost"])
            self.assertGreater(got["frames"], frames_at_drop, "the viewer kept getting pictures (signal-lost frames, then live)")
            self.assertLess(back["last_frame_age"], 2)
            stop.set()
            t.join(5)
            self.wait_state("c1", lambda c: c["state"] == "ended")

    def test_signal_lost_picture_is_sent_during_outage(self):
        cam = FakeCam([5, 0, 0, 0, 0, 0, 0, 0, 0])
        stop = threading.Event()
        with mock.patch.object(lpr_web, "open_capture", cam):
            got, t = self.watch("/stream?src=rtsp://cam/2&session=c2", stop)
            self.wait_state("c2", lambda c: c["state"] == "reconnecting")
            before = got["frames"]
            time.sleep(1.5)
            self.assertGreaterEqual(got["frames"] - before, 1, "lost frame sent about once a second")
            c = self.camera("c2")
            self.assertEqual(c["state"], "reconnecting")
            self.assertGreaterEqual(c["attempt"], 2)
            stop.set()
            t.join(5)
            self.wait_state("c2", lambda c: c["state"] == "ended")  # the reader noticed the viewer left

    def test_video_file_ends_without_reconnect(self):
        cam = FakeCam([5])
        stop = threading.Event()
        with mock.patch.object(lpr_web, "open_capture", cam):
            got, t = self.watch("/stream?src=C:/videos/cars.mp4&session=c3", stop)
            c = self.wait_state("c3", lambda c: c["state"] == "ended")
            self.assertEqual((c["drops"], cam.opens, c["live"]), (0, 1, False))
            stop.set()
            t.join(5)

    def test_resume_keeps_the_session(self):
        cam = FakeCam([-1, -1])
        stop1, stop2 = threading.Event(), threading.Event()
        with mock.patch.object(lpr_web, "open_capture", cam):
            _, t1 = self.watch("/stream?src=rtsp://cam/4&session=c4", stop1)
            self.wait_state("c4", lambda c: c["state"] == "live")
            sess = lpr_web.get_session("c4")
            sess.camera["drops"] = 3  # as if it had dropped before
            got2, t2 = self.watch("/stream?src=rtsp://cam/4&session=c4&resume=1", stop2)
            time.sleep(0.5)
            self.assertIs(lpr_web.get_session("c4"), sess, "same session (tracker, plate log)")
            self.assertEqual(self.camera("c4")["drops"], 3)
            self.assertGreater(got2["frames"], 0)
            stop1.set(), stop2.set()
            t1.join(5), t2.join(5)
            self.wait_state("c4", lambda c: c["state"] == "ended")

    def test_slow_reading_never_falls_behind_the_camera(self):
        """Camera at ~50 fps, reading takes 0.2 s: the reader must skip to the newest frame instead of
        queueing (the long test found plates matched to the next car before the Grabber)."""
        seen = []

        class Numbered(_Cap):
            n = 0

            def read(self):
                time.sleep(0.02)
                Numbered.n += 1
                return True, np.full((60, 80, 3), Numbered.n % 250, np.uint8)

        def slow_run_frame(img, q, sess):
            seen.append(int(img[0, 0, 0]))
            time.sleep(0.2)
            return [], [], 200.0
        stop = threading.Event()
        with mock.patch.object(lpr_web, "open_capture", lambda src: Numbered(-1)), \
                mock.patch.object(lpr_web, "run_frame", slow_run_frame):
            _, t = self.watch("/stream?src=rtsp://cam/6&session=c6", stop)
            time.sleep(2.0)
            stop.set()
            t.join(5)
            self.wait_state("c6", lambda c: c["state"] == "ended")
        self.assertGreaterEqual(len(seen), 5)
        gaps = [b - a for a, b in zip(seen, seen[1:]) if b > a]
        # typical gap ~10 frames (0.2 s reading / 0.02 s per frame); a busy CPU can make one gap small
        self.assertGreaterEqual(sorted(gaps)[len(gaps) // 2], 5, f"frames skipped while reading: {seen}")
        self.assertGreater(Numbered.n - seen[-1], -1)
        self.assertLess(Numbered.n % 250 - seen[-1], 30, "the last frame read was recent, not a queued old one")

    def test_initial_connect_failure_is_an_error(self):
        with mock.patch.object(lpr_web, "open_capture", FakeCam([0])):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(f"{self.base}/stream?src=rtsp://wrong&session=c5", timeout=5)
            self.assertEqual(cm.exception.code, 400)

    def test_lost_frame_picture(self):
        img = lpr_web.lost_frame(None, 3, time.time())
        self.assertEqual(img.shape, (540, 960, 3))
        dimmed = lpr_web.lost_frame(np.full((200, 300, 3), 200, np.uint8), 1, time.time())
        self.assertEqual(dimmed.shape, (200, 300, 3))
        self.assertLess(int(np.median(dimmed)), 60, "last picture dimmed behind the words")


if __name__ == "__main__":
    unittest.main()
