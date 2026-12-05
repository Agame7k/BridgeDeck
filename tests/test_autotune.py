"""Auto-tune: fps cap, judging measured resolutions, and the tune run itself (camera faked)."""
import os
import shutil
import tempfile
import time
import unittest

from helpers import load

app = load("lbcam_stream")


def result(w, h, fps=15.0, mbps=8.0, max_gap=0.1, bad=0, camera_fps=30.0, **kw):
    r = {"width": w, "height": h, "fps": fps, "mbps": mbps, "max_gap": max_gap, "bad": bad,
         "camera_fps": camera_fps}
    r.update(kw)
    return r


class FrameCapTest(unittest.TestCase):
    def count(self, cap_fps, cam_fps, seconds=2.0):
        cap, n, t = app.FrameCap(cap_fps), 0, 0.0
        while t < seconds:
            n += cap.allow(t)
            t += 1.0 / cam_fps
        return n / seconds

    def test_30fps_camera_capped_to_steady_15(self):
        self.assertAlmostEqual(self.count(15, 30), 15, delta=0.6)

    def test_odd_camera_rate_still_gives_target(self):
        self.assertAlmostEqual(self.count(15, 25, 4.0), 15, delta=0.6)
        self.assertAlmostEqual(self.count(15, 20, 4.0), 15, delta=0.6)

    def test_slower_camera_passes_everything(self):
        self.assertAlmostEqual(self.count(15, 10), 10, delta=0.6)

    def test_zero_means_no_cap(self):
        self.assertAlmostEqual(self.count(0, 30), 30, delta=0.6)


class JudgeTest(unittest.TestCase):
    def judge(self, r):
        return app.judge_mode(r, 15, 16.0)

    def test_smooth_mode_passes(self):
        self.assertTrue(self.judge(result(1280, 720))["ok"])

    def test_reasons(self):
        cases = [(result(1280, 720, fps=6), "fps"), (result(1280, 720, max_gap=2.5), "stalled"),
                 (result(1280, 720, bad=3), "corrupt"), (result(1920, 1080, mbps=30), "WiFi"),
                 ({"width": 640, "height": 480, "error": "boom"}, "boom")]
        for r, word in cases:
            j = self.judge(r)
            self.assertFalse(j["ok"], r)
            self.assertIn(word, j["why"])

    def test_slow_camera_judged_against_its_own_rate(self):
        self.assertTrue(self.judge(result(640, 480, fps=10, camera_fps=10))["ok"])

    def test_picks_sharpest_that_passed(self):
        rs = [self.judge(r) for r in (result(1920, 1080, mbps=30), result(1280, 720), result(640, 480, mbps=3))]
        self.assertEqual((app.pick_mode(rs)["width"]), 1280)

    def test_all_too_heavy_picks_lightest(self):
        rs = [self.judge(r) for r in (result(1280, 720, mbps=18), result(640, 480, mbps=6, max_gap=3),
                                      result(960, 720, mbps=10))]
        best = app.pick_mode([self.judge(r) for r in (result(1280, 720, mbps=18), result(960, 720, mbps=17))])
        self.assertEqual((best["width"], best["over_budget"]), (960, True))
        self.assertEqual(app.pick_mode(rs)["width"], 960)  # the stalled 640 doesn't count

    def test_nothing_passed(self):
        self.assertIsNone(app.pick_mode([self.judge(result(1280, 720, max_gap=5))]))


class FakeCam(app.Camera):
    """Camera with the capture thread replaced: measure() returns canned numbers."""

    def __init__(self, cfg, canned):
        super().__init__(cfg, b"")
        self.canned = canned
        self.state = "streaming"

    def modes(self, dev_id=None):
        return [{"width": w, "height": h, "fps": [30]} for (w, h) in self.canned]

    def measure(self, w, h, fps, **kw):
        return dict(self.canned[(w, h)])


class AutotuneRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = app.Config(os.path.join(self.tmp, "c.json"))
        self.cfg.update(width=640, height=480, fps=30)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_tune(self, canned):
        cam = FakeCam(self.cfg, canned)
        cam.start_autotune(15, 16.0)
        end = time.time() + 5
        while cam.tune["running"] and time.time() < end:
            time.sleep(0.02)
        self.assertFalse(cam.tune["running"])
        self.assertIsNone(cam.override)
        self.assertTrue(cam.reopen.is_set())
        return cam

    def test_saves_best(self):
        cam = self.run_tune({(1920, 1080): result(1920, 1080, mbps=40),
                             (1280, 720): result(1280, 720),
                             (640, 480): result(640, 480, mbps=3)})
        self.assertEqual(cam.tune["best"]["width"], 1280)
        self.assertEqual((self.cfg.get("width"), self.cfg.get("height"), self.cfg.get("fps")), (1280, 720, 15))
        self.assertEqual(len(cam.tune["results"]), 3)

    def test_keeps_old_settings_when_nothing_works(self):
        cam = self.run_tune({(1280, 720): result(1280, 720, max_gap=4)})
        self.assertIn("kept the old settings", cam.tune["error"])
        self.assertEqual((self.cfg.get("width"), self.cfg.get("fps")), (640, 30))

    def test_refuses_without_camera_or_twice(self):
        cam = FakeCam(self.cfg, {})
        cam.state, cam.message = "searching", "No USB camera detected"
        with self.assertRaises(RuntimeError):
            cam.start_autotune()
        cam.state, cam.tune = "streaming", {"running": True}
        with self.assertRaises(RuntimeError):
            cam.start_autotune()


if __name__ == "__main__":
    unittest.main()
