"""Viewers list (per-viewer fps, disconnect + block) and the WiFi monitor."""
import http.client
import os
import shutil
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

from helpers import load

app = load("lbcam_stream")


class ViewersTest(unittest.TestCase):
    def setUp(self):
        self.t = [100.0]
        self.v = app.Viewers(clock=lambda: self.t[0])

    def test_rates_and_list(self):
        vid = self.v.add("10.0.0.5", "LightBurn/1.7", None, "")
        for _ in range(20):
            self.t[0] += 0.5
            self.v.sent(vid, 50000)
        [row] = self.v.list()
        self.assertAlmostEqual(row["fps"], 2.0, delta=0.3)
        self.assertAlmostEqual(row["mbps"], 0.8, delta=0.15)
        self.assertEqual(row["connected_for"], 10)
        self.assertNotIn("_conn", row)

    def test_disconnect_blocks_whole_device_until_expiry(self):
        a = self.v.add("10.0.0.5", "", None, "setup")
        b = self.v.add("10.0.0.5", "", 5, "monitor")
        c = self.v.add("10.0.0.9", "", None, "")
        self.assertTrue(self.v.disconnect(a, 600))
        self.assertEqual([self.v.kicked(x) for x in (a, b, c)], [True, True, False])
        self.assertTrue(self.v.blocked("10.0.0.5"))
        self.t[0] += 601
        self.assertIsNone(self.v.blocked("10.0.0.5"))

    def test_plain_disconnect_and_allow(self):
        a = self.v.add("10.0.0.5", "", None, "")
        b = self.v.add("10.0.0.5", "", None, "")
        self.v.disconnect(a)
        self.assertEqual([self.v.kicked(a), self.v.kicked(b)], [True, False])
        self.assertIsNone(self.v.blocked("10.0.0.5"))
        self.v.disconnect(b, 60)
        self.assertTrue(self.v.unblock("10.0.0.5"))
        self.assertIsNone(self.v.blocked("10.0.0.5"))
        self.assertFalse(self.v.disconnect(999))


class StreamOptionsTest(unittest.TestCase):
    """End to end: ?fps= limits one viewer; a blocked device gets 403."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        cfg = app.Config(os.path.join(self.tmp, "c.json"))
        self.cam = app.Camera(cfg, b"\xff\xd8ph")
        self.viewers = app.Viewers()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(self.cam, cfg, b"<html>", None,
                                                                         viewers=self.viewers))
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.stop = False

        def publish():
            n = 0
            while not self.stop:
                n += 1
                self.cam._publish(b"\xff\xd8" + str(n).encode() * 100 + b"\xff\xd9", True)
                time.sleep(1 / 30.0)
        threading.Thread(target=publish, daemon=True).start()

    def tearDown(self):
        self.stop = True
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def frames(self, path, seconds):
        c = http.client.HTTPConnection(*self.srv.server_address, timeout=5)
        c.request("GET", path, headers={"Host": "127.0.0.1"})
        r = c.getresponse()
        if r.status != 200:
            return r.status
        n, end = 0, time.time() + seconds
        while time.time() < end:
            n += r.read(1024).count(b"Content-Type: image/jpeg")
        c.close()
        return n

    def test_fps_param_limits_this_viewer(self):
        n = self.frames("/stream?fps=5&who=setup", 2.0)
        self.assertTrue(7 <= n <= 13, n)

    def test_blocked_device_gets_403(self):
        vid = self.viewers.add("127.0.0.1", "", None, "")
        self.viewers.disconnect(vid, 60)
        self.assertEqual(self.frames("/stream", 0.5), 403)
        self.viewers.unblock("127.0.0.1")
        self.assertGreater(self.frames("/stream", 0.5), 0)

    def test_disconnect_ends_a_live_stream(self):
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("n", self.frames("/stream", 4.0)))
        t.start()
        time.sleep(0.5)
        [v] = self.viewers.list()
        started = time.time()
        self.viewers.disconnect(v["id"])
        t.join(5)
        self.assertLess(time.time() - started, 4.5)
        self.assertEqual(self.viewers.list(), [])


PROC = """Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE
 face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22
 wlan0: 0000   41.  -69.  -256        0      0      0     12      3        0
"""


class WifiTest(unittest.TestCase):
    def test_parse_proc_wireless(self):
        tmp = tempfile.mkdtemp()
        try:
            p = os.path.join(tmp, "w")
            with open(p, "w") as f:
                f.write(PROC)
            real = open

            def fake_open(path, *a, **k):
                return real(p, *a, **k) if path == "/proc/net/wireless" else real(path, *a, **k)
            app.open = fake_open
            try:
                self.assertEqual(app.read_wireless(), {"iface": "wlan0", "quality": 41, "dbm": -69, "retries": 12})
                self.assertIsNone(app.read_wireless("eth0"))
            finally:
                del app.open
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_monitor_rates_and_rating(self):
        t, tx, retries = [0.0], [0], [10]
        w = app.WifiMonitor(wireless=lambda i: {"iface": "wlan0", "quality": 40, "dbm": -72, "retries": retries[0]},
                            bitrate=lambda i: {"bitrate": 65.0, "ssid": "King", "band": "2.4 GHz"},
                            tx=lambda i: tx[0], clock=lambda: t[0])
        w.sample()
        t[0], tx[0], retries[0] = 10.0, 10 * 1000 * 1000, 25
        w.sample()
        s = w.summary()
        self.assertEqual((s["sending"], s["retries"], s["rating"], s["ssid"], s["bitrate"]), (8.0, 15, "fair", "King", 65.0))
        self.assertEqual(len(w.history()["samples"]), 2)

    def test_no_wifi(self):
        w = app.WifiMonitor(wireless=lambda i: None)
        self.assertIsNone(w.sample())
        self.assertIsNone(w.summary())

    def test_ratings(self):
        self.assertEqual([app.signal_rating(d) for d in (-50, -60, -70, -80)], ["excellent", "good", "fair", "poor"])


if __name__ == "__main__":
    unittest.main()
