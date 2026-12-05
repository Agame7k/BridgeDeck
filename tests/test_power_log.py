"""PowerLog: power flags and uptime survive the reboot they may have caused."""
import json
import os
import shutil
import tempfile
import unittest

from helpers import load

app = load("lbcam_stream")
UV_NOW, UV_SINCE = 1 << 0, 1 << 16


class FakePi:
    def __init__(self, boot="boot-1"):
        self.bits, self.up, self.boot = 0, 5, boot

    def make(self, path):
        return app.PowerLog(path, throttled=lambda: self.bits, uptime=lambda: self.up, boot_id=lambda: self.boot)


class PowerLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "power_log.json")
        self.pi = FakePi()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def saved(self):
        with open(self.path) as f:
            return json.load(f)["boots"]

    def test_under_voltage_is_saved_at_once(self):
        log = self.pi.make(self.path)
        log.last_save = 1e18  # heartbeat not due: only a flag change may write
        self.pi.bits = UV_NOW | UV_SINCE
        log.sample()
        self.assertEqual(self.saved()[-1]["flags"], UV_NOW | UV_SINCE)

    def test_brownout_reboot_shows_on_next_boot(self):
        log = self.pi.make(self.path)
        self.pi.bits, self.pi.up = UV_NOW | UV_SINCE, 190
        log.sample(force=True)
        # power dips: no stop(), new boot_id, flags cleared by the reboot
        self.pi.boot, self.pi.bits, self.pi.up = "boot-2", 0, 3
        s = self.pi.make(self.path).summary()
        self.assertEqual(s["previous_boot"]["ended"], "power lost or crash")
        self.assertTrue(s["previous_boot"]["under_voltage"])
        self.assertEqual(s["previous_boot"]["uptime"], 190)
        self.assertEqual((s["unexpected_reboots"], s["under_voltage_boots"]), (1, 1))

    def test_clean_stop_is_remembered(self):
        self.pi.make(self.path).stop()
        self.pi.boot = "boot-2"
        s = self.pi.make(self.path).summary()
        self.assertEqual(s["previous_boot"]["ended"], "shutdown")
        self.assertEqual(s["unexpected_reboots"], 0)

    def test_service_restart_is_not_a_new_boot(self):
        self.pi.make(self.path).stop()
        log = self.pi.make(self.path)  # same boot_id
        self.assertEqual(len(log.boots), 1)
        self.assertEqual(log.cur["restarts"], 1)
        self.assertFalse(log.cur["clean"])
        self.assertNotIn("previous_boot", log.summary())

    def test_keeps_last_boots_only(self):
        for i in range(app.POWER_LOG_KEEP + 5):
            self.pi.boot = "boot-%d" % i
            self.pi.make(self.path)
        boots = self.saved()
        self.assertEqual(len(boots), app.POWER_LOG_KEEP)
        self.assertEqual(boots[-1]["boot_id"], "boot-%d" % (app.POWER_LOG_KEEP + 4))

    def test_damaged_or_missing_file_starts_fresh(self):
        with open(self.path, "w") as f:
            f.write("{not json")
        log = self.pi.make(self.path)
        self.assertEqual(len(log.boots), 1)
        self.assertEqual(log.summary()["boots_logged"], 0)

    def test_recovers_from_leftover_tmp(self):
        with open(self.path + ".tmp", "w") as f:
            json.dump({"boots": [{"boot_id": "old", "uptime": 42, "flags": UV_SINCE, "clean": False}]}, f)
        s = self.pi.make(self.path).summary()
        self.assertEqual(s["previous_boot"]["uptime"], 42)

    def test_off_a_pi_still_works(self):
        log = app.PowerLog(self.path, throttled=lambda: None, uptime=lambda: None, boot_id=lambda: None)
        log.sample(force=True)
        log.stop()
        self.assertTrue(self.saved()[-1]["clean"])

    def test_history_marks_current(self):
        self.pi.make(self.path)
        self.pi.boot = "boot-2"
        h = self.pi.make(self.path).history()
        self.assertEqual([b["current"] for b in h], [False, True])


if __name__ == "__main__":
    unittest.main()
