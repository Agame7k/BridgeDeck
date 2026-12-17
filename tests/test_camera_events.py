"""Camera drop-out log: what counts as a drop-out, frame rate dips, and surviving a reboot."""
import os
import shutil
import tempfile
import unittest

from helpers import load

app = load("lbcam_stream")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class CameraEventsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "camera_events.json")
        self.clock = Clock()
        self.ev = self.make()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make(self, boot="boot-aaaa"):
        return app.CameraEvents(self.path, clock=self.clock, uptime=lambda: 50, temp=lambda: 41.0,
                                boot_id=lambda: boot)

    def kinds(self, ev=None):
        return [e["kind"] for e in (ev or self.ev).history()]

    def test_stall_records_how_long_it_ran_and_recovery(self):
        self.ev.state_change("starting", "streaming", "")
        self.clock.t += 2700  # 45 min into a job
        self.ev.state_change("streaming", "error", "Capture stopped: no frames from camera for 3 s")
        self.ev.state_change("error", "starting", "")     # retry
        self.ev.state_change("starting", "error", "Capture stopped: no frames from camera for 3 s")
        self.clock.t += 4
        self.ev.state_change("error", "streaming", "")
        h = self.ev.history()
        self.assertEqual(self.kinds(), ["stalled", "recovered"])  # retries are one drop-out
        self.assertEqual(h[0]["ran_for"], 2700)
        self.assertEqual(h[0]["cpu_temp"], 41.0)
        self.assertEqual(h[1]["down_for"], 4)

    def test_settings_changes_and_idling_are_not_dropouts(self):
        self.ev.state_change("starting", "streaming", "")
        for a, b in (("streaming", "starting"), ("starting", "streaming"), ("streaming", "idle"),
                     ("idle", "starting"), ("starting", "streaming")):
            self.ev.state_change(a, b, "")
        self.assertEqual(self.kinds(), [])

    def test_unplugged_and_missing_at_boot(self):
        self.ev.state_change("starting", "searching", "No USB camera detected")
        self.ev.state_change("searching", "streaming", "")
        self.ev.state_change("streaming", "searching", "Camera unplugged")
        self.assertEqual(self.kinds(), ["missing", "recovered", "unplugged"])

    def test_fps_dip_logged_once_when_long_enough(self):
        self.ev.state_change("starting", "streaming", "")
        self.clock.t += 10
        for raw in (30, 6, 4, 5, 3, 30):
            self.ev.fps_sample(raw, 30.0)
            self.clock.t += 2
        slow = [e for e in self.ev.history() if e["kind"] == "slow"]
        self.assertEqual(len(slow), 1)
        self.assertEqual((slow[0]["min_fps"], slow[0]["lasted"]), (3, 8))

    def test_dim_light_third_rate_ignored(self):
        self.ev.state_change("starting", "streaming", "")
        self.clock.t += 10
        for raw in (30, 10, 10, 10, 10, 10, 10, 30):  # auto exposure at 100 ms in the enclosure
            self.ev.fps_sample(raw, 30.0)
            self.clock.t += 2
        self.assertEqual(self.kinds(), [])

    def test_idle_ends_a_dip_and_startup_ignored(self):
        self.ev.state_change("starting", "streaming", "")
        self.ev.fps_sample(0, 30.0)  # first seconds after opening
        self.clock.t += 2
        self.ev.state_change("streaming", "idle", "")
        self.clock.t += 1500  # nobody watching
        self.ev.state_change("idle", "starting", "")
        self.ev.state_change("starting", "streaming", "")
        self.clock.t += 6
        self.ev.fps_sample(30, 30.0)
        self.assertEqual(self.kinds(), [])

    def test_short_dip_and_dim_light_ignored(self):
        self.ev.state_change("starting", "streaming", "")
        self.clock.t += 10
        for raw in (5, 30, 20, 18, 20):  # one 2 s blip; 18-20 of 30 is just auto exposure
            self.ev.fps_sample(raw, 30.0)
            self.clock.t += 2
        self.assertEqual(self.kinds(), [])

    def test_survives_reboot_and_counts_this_boot_only(self):
        self.ev.state_change("starting", "streaming", "")
        self.ev.state_change("streaming", "searching", "Camera unplugged")
        again = self.make(boot="boot-bbbb")
        self.assertEqual(self.kinds(again), ["unplugged"])
        s = again.summary()
        self.assertEqual((s["this_boot"], s["logged"]), (0, 1))
        self.assertEqual(self.ev.summary()["this_boot"], 1)

    def test_keeps_last_events_only(self):
        for i in range(app.CAMERA_EVENTS_KEEP + 10):
            self.ev.state_change("starting", "streaming", "")
            self.ev.state_change("streaming", "error", "boom %d" % i)
        self.assertEqual(len(self.make().history()), app.CAMERA_EVENTS_KEEP)


class CameraHookTest(unittest.TestCase):
    """Camera._set feeds the log on state changes only."""

    def test_set_feeds_events(self):
        tmp = tempfile.mkdtemp()
        try:
            cam = app.Camera(app.Config(os.path.join(tmp, "c.json")), b"")
            cam.events = app.CameraEvents(os.path.join(tmp, "ev.json"), boot_id=lambda: "b")
            cam._set("streaming")
            cam._set("streaming")
            cam._set("error", "Capture stopped: camera is sending corrupt frames")
            self.assertEqual([e["kind"] for e in cam.events.history()], ["corrupt"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class RestoreControlsTest(unittest.TestCase):
    """A saved manual exposure must not be pushed while auto exposure makes it inactive."""

    def test_inactive_values_skipped(self):
        tmp = tempfile.mkdtemp()
        calls, auto = [], {"on": False}

        def list_controls(fd):
            return [{"id": 1, "type": "menu", "inactive": False},
                    {"id": 2, "type": "int", "inactive": auto["on"]},
                    {"id": 3, "type": "int", "inactive": False}]

        def set_control(fd, cid, val):
            calls.append((cid, val))
            if cid == 1:
                auto["on"] = val == 3

        old = app.list_controls, app.set_control
        app.list_controls, app.set_control = list_controls, set_control
        try:
            cfg = app.Config(os.path.join(tmp, "c.json"))
            cfg.set_control("cam", 1, 3)    # auto exposure
            cfg.set_control("cam", 2, 613)  # manual exposure left over
            cfg.set_control("cam", 3, 4)    # gain
            app.Camera(cfg, b"")._apply_saved_controls(None, "cam")
            self.assertEqual(calls, [(1, 3), (3, 4)])
            self.assertEqual(cfg.controls_for("cam")["2"], 613)  # still saved for manual mode
        finally:
            app.list_controls, app.set_control = old
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
