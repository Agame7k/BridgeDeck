"""Timelapse: frames at the job's left edge from position reads, storage, .avi export, fast polling."""
import json
import os
import shutil
import struct
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from http.server import ThreadingHTTPServer

from helpers import load

app = load("lbcam_stream")


def jpeg(w=640, h=480, tag=b""):
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 17, 8, h, w, 3) + b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    return b"\xff\xd8" + sof + tag + b"\xff\xd9"


def raster_job(x0=10.0, x1=110.0, lines=600, step=0.1, y0=20.0):
    """A Ruida job file: absolute move to each line start, cut across, alternating direction."""
    out = b""
    for k in range(lines):
        a, b = (x0, x1) if k % 2 == 0 else (x1, x0)
        y = int((y0 + k * step) * 1000)
        out += b"\x88" + app.encode35(int(a * 1000)) + app.encode35(y)
        out += b"\xA8" + app.encode35(int(b * 1000)) + app.encode35(y)
    return out + b"\xD7"


class PlanTest(unittest.TestCase):
    def test_engraving_plans_left_edge(self):
        mode, pts = app.job_snapshot_plan(app.ruida_job_path(raster_job()))
        self.assertEqual(mode, "edge")
        self.assertEqual(len(pts), app.TL_TARGET_FRAMES)
        self.assertTrue(all(x == 10000 for x, _ in pts))
        self.assertEqual([y for _, y in pts], sorted(y for _, y in pts))

    def test_cutting_plans_points_along_the_path(self):
        out = b""
        for i in range(30):  # 30 squares in a row
            x, y = 10000 + i * 15000, 10000
            out += b"\x88" + app.encode35(x) + app.encode35(y)
            for cx, cy in ((x + 10000, y), (x + 10000, y + 10000), (x, y + 10000), (x, y)):
                out += b"\xA8" + app.encode35(cx) + app.encode35(cy)
        mode, pts = app.job_snapshot_plan(app.ruida_job_path(out + b"\xD7"))
        self.assertEqual(mode, "path")
        self.assertEqual(len(pts), app.TL_TARGET_FRAMES)
        squares = [(x - 10000) // 15000 for x, _ in pts]  # which square each point belongs to
        self.assertEqual(squares, sorted(squares))  # in path order
        self.assertEqual(len(set(squares)), 30)  # spread over all of them

    def test_fast_raster_found_between_sparse_reads(self):
        """At 600 mm/s the head is at the edge for a few ms, far less than the 67 ms between
        position reads: the turnaround must come from X changing direction."""
        path = app.ruida_job_path(raster_job())
        mode, pts = app.job_snapshot_plan(path)
        plan, hits = app.SnapshotPlan(mode, pts), []
        corners = [(x, y) for x, y, _ in path[1:]]
        seg_t = [(abs(b[0] - a[0]) + abs(b[1] - a[1])) / 600000.0 + 0.04 for a, b in zip(corners, corners[1:])]  # + turn pause
        t, k, now = 0.0, 0, 0.0
        while k < len(seg_t):
            while k < len(seg_t) and now > t + seg_t[k]:
                t += seg_t[k]
                k += 1
            if k >= len(seg_t):
                break
            (xa, ya), (xb, yb) = corners[k], corners[k + 1]
            f = min(1.0, (now - t) / (seg_t[k] - 0.04))
            hit = plan.feed(now, xa + (xb - xa) * f, ya + (yb - ya) * f)
            if hit:
                hits.append(hit)
            now += 1 / 15.0
        self.assertGreaterEqual(len(hits), 0.9 * len(pts))
        for _, x, y in hits:  # each frame at the planned height, within a line
            self.assertEqual(x, 10000)
            self.assertLessEqual(min(abs(y - ty) for _, ty in pts), 200)

    def test_path_plan_takes_stillest_moment_each_step(self):
        plan = app.SnapshotPlan("path", [(0, 0)] * 10, step=10000)
        hits, x, t = [], 0, 0.0
        for k in range(300):  # 20 mm/s, pausing for 2 reads every 10 reads
            t += 1 / 15.0
            if k % 10 not in (4, 5):
                x += 1333
            h = plan.feed(t, x, 0)
            if h:
                hits.append(h)
        self.assertEqual(len(hits), 10)
        for a, b in zip(hits, hits[1:]):
            self.assertAlmostEqual(b[1] - a[1], 10000, delta=1500)  # one per 10 mm
        self.assertTrue(plan.done)

    def test_path_plan_skips_long_moves(self):
        plan = app.SnapshotPlan("path", [(0, 0)] * 20, step=5000)
        hits = [plan.feed(i / 15.0, x, 0) for i, x in enumerate((0, 1000, 2000, 80000, 81000))]
        self.assertEqual(len([h for h in hits if h]), 1)  # one frame, not 15 of the same spot

    def test_turnaround_right_of_the_edge_ignored(self):
        plan = app.SnapshotPlan("edge", [(10000, 20000 + i * 500) for i in range(40)])
        hits = [plan.feed(i / 15.0, x, 20000) for i, x in enumerate((90000, 70000, 50000, 60000, 80000))]
        self.assertEqual(hits, [None] * 5)  # turned at 50 mm: not the 10 mm edge

    def test_empty(self):
        self.assertEqual(app.job_snapshot_plan([]), (None, []))


class FakeCam:
    def __init__(self):
        self.ring = None
        self.touched = 0

    def touch(self):
        self.touched += 1

    def frame_at(self, t, within=0.3):
        return jpeg(tag=("%.2f" % t).encode()) if self.ring is not None else None


class Sim:
    """A raster job: lines from x0 to x1 and back, stepping down in Y, read at `rate` per second."""

    def __init__(self, tl, x0=10.0, x1=110.0, lines=600, step=0.1, speed=300.0, rate=15.0, ramp=0.15):
        self.tl, self.t, self.progress = tl, 1000.0, 0.0
        self.x0, self.x1, self.lines, self.step, self.speed, self.rate, self.ramp = x0, x1, lines, step, speed, rate, ramp

    def run(self):
        width = self.x1 - self.x0
        line_t = width / self.speed + self.ramp  # sweep plus slow-down/turnaround
        total = self.lines * line_t
        t0, now = self.t, 0.0
        while now < total:
            k = int(now // line_t)
            f = (now - k * line_t) / line_t
            frac = min(1.0, f * line_t / (width / self.speed))  # flat stop at the far end
            x = self.x0 + width * frac if k % 2 == 0 else self.x1 - width * frac
            y = 20.0 + k * self.step
            self.progress = round(100.0 * now / total, 1)
            self.t = t0 + now
            self.tl.on_position(self.t, int(x * 1000), int(y * 1000))
            now += 1.0 / self.rate
        return total


class TimelapseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = app.Config(os.path.join(self.tmp, "c.json"))
        self.cam = FakeCam()
        self.sim = None
        self.tl = app.Timelapse(self.cam, self.cfg, path=os.path.join(self.tmp, "tl"),
                                progress=lambda: self.sim.progress if self.sim else None,
                                job_info=lambda start=None: {"job": "20261204-120000-abcdef"},
                                stats=lambda: {"reads": 10, "misses": 0}, clock=lambda: self.sim.t)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def finish(self):
        rec = self.tl.rec
        with self.tl.lock:
            self.tl._finish(rec)
        for _ in range(100):
            if self.tl.writes.empty():
                break
            time.sleep(0.02)
        time.sleep(0.1)
        return rec["id"]

    def test_raster_frames_at_left_edge_moving_down(self):
        self.sim = Sim(self.tl)
        self.sim.run()
        rid = self.finish()
        m = self.tl.frames(rid)
        fr = m["frames"]
        self.assertTrue(120 <= len(fr) <= 220, len(fr))
        edge = [f for f in fr if f["kind"] == "edge"]
        self.assertGreater(len(edge), 0.9 * len(fr))
        self.assertTrue(all(abs(f["x"] - 10.0) <= 2.5 for f in edge), [f["x"] for f in edge][:10])
        ys = [f["y"] for f in fr]
        self.assertEqual(ys, sorted(ys))  # steadily down the job
        self.assertGreater(self.cam.touched, 0)  # kept the camera awake
        self.assertIsNone(self.cam.ring)  # released after the job
        self.assertEqual(m["job"], "20261204-120000-abcdef")

    def test_plan_from_job_file(self):
        """With the job file, frames land on the planned left-edge turnarounds, in order."""
        data = raster_job(x0=10.0, x1=110.0, lines=600, step=0.1)
        self.tl._job_info = lambda start=None: {"job": "j", "data": data, "placement": "absolute"}
        self.sim = Sim(self.tl)
        self.sim.run()
        m = self.tl.frames(self.finish())
        fr = m["frames"]
        self.assertIn("planned", m["plan"])
        self.assertGreater(len(fr), 0.85 * m["planned"])  # most planned points caught at 15 reads/s
        self.assertTrue(all(f["kind"] == "edge" and abs(f["x"] - 10.0) <= 3.0 for f in fr))
        ys = [f["y"] for f in fr]
        self.assertEqual(ys, sorted(ys))
        self.assertGreater(ys[-1] - ys[0], 50)  # spread over the whole job, not bunched at the start

    def test_plan_offset_for_current_position_jobs(self):
        data = raster_job(x0=0.0, x1=100.0, lines=300, step=0.1, y0=0.0)
        self.tl._job_info = lambda start=None: {"job": "j", "data": data, "placement": "current", "ref": (10000, 20000)}
        self.sim = Sim(self.tl, lines=300)
        self.sim.run()
        fr = self.tl.frames(self.finish())["frames"]
        self.assertGreater(len(fr), 50)
        self.assertTrue(all(abs(f["x"] - 10.0) <= 3.0 for f in fr))

    def test_unknown_placement_follows_the_head(self):
        data = raster_job(lines=100)
        self.tl._job_info = lambda start=None: {"job": "j", "data": data, "placement": "origin"}
        self.sim = Sim(self.tl, lines=300)
        self.sim.run()
        m = self.tl.frames(self.finish())
        self.assertIn("unknown", m["plan"])
        self.assertGreater(len(m["frames"]), 20)

    def test_no_progress_uses_time(self):
        self.tl._progress = lambda: None
        self.sim = Sim(self.tl, lines=300)
        total = self.sim.run()
        n = len(self.tl.frames(self.finish())["frames"])
        self.assertAlmostEqual(n, total / app.TL_TIMED_STEP, delta=total / app.TL_TIMED_STEP * 0.4)

    def test_vector_job_still_gets_frames(self):
        self.sim = Sim(self.tl)
        t, self.sim.t = 0.0, 1000.0
        import math
        while t < 120:  # a circle cut, never turning at a left edge
            self.sim.progress = round(t / 120 * 100, 1)
            self.sim.t = 1000 + t
            self.tl.on_position(self.sim.t, int((60 + 40 * math.cos(t)) * 1000), int((60 + 40 * math.sin(t)) * 1000))
            t += 1 / 15.0
        n = len(self.tl.frames(self.finish())["frames"])
        self.assertGreater(n, 20)

    def test_thins_long_jobs(self):
        self.sim = Sim(self.tl, lines=200)
        old = app.TL_MAX_FRAMES
        app.TL_MAX_FRAMES = 40
        try:
            self.sim.run()
        finally:
            app.TL_MAX_FRAMES = old
        rid = self.finish()
        fr = self.tl.frames(rid)["frames"]
        self.assertLess(len(fr), 40)
        files = sorted(f for f in os.listdir(os.path.join(self.tl.path, rid)) if f.endswith(".jpg"))
        self.assertEqual(files, sorted(f["f"] for f in fr))

    def test_off_records_nothing(self):
        self.cfg.update(timelapse=False)
        self.sim = Sim(self.tl, lines=50)
        self.sim.run()
        self.assertIsNone(self.tl.rec)

    def test_avi_list_delete(self):
        self.sim = Sim(self.tl, lines=100)
        self.sim.run()
        rid = self.finish()
        length, chunks = self.tl.avi(rid, 15)
        data = b"".join(chunks)
        self.assertEqual(len(data), length)
        self.assertEqual((data[:4], data[8:12]), (b"RIFF", b"AVI "))
        self.assertEqual(struct.unpack("<I", data[4:8])[0], length - 8)
        n = len(self.tl.frames(rid)["frames"])
        self.assertEqual(data.count(b"00dc"), 2 * n)  # chunk + index entry each
        self.assertIn(b"idx1", data)
        [item] = self.tl.list()
        self.assertEqual((item["id"], item["frames"]), (rid, n))
        self.assertIsNone(self.tl.frame_path(rid, "../c.json"))
        self.assertIsNone(self.tl.frames("../x"))
        self.assertTrue(self.tl.delete(rid))
        self.assertEqual(self.tl.list(), [])

    def test_prune_keeps_newest(self):
        self.stored(app.TL_KEEP + 3)
        self.tl.prune()
        left = sorted(os.listdir(self.tl.path))
        self.assertEqual(len(left), app.TL_KEEP)
        self.assertEqual(left[-1], "20261204-1200%02d" % (app.TL_KEEP + 2))

    def stored(self, n, started=None, recording=None):
        os.makedirs(self.tl.path, exist_ok=True)
        for i in range(n):
            d = os.path.join(self.tl.path, "20261204-1200%02d" % i)
            os.makedirs(d)
            with open(os.path.join(d, "f00001.jpg"), "wb") as f:
                f.write(jpeg())
            with open(os.path.join(d, "meta.json"), "w") as f:
                json.dump({"started": (started or (lambda i: time.time()))(i), "seconds": 1,
                           "frames": [{"f": "f00001.jpg", "kind": "edge"}]}, f)
        if recording:
            os.makedirs(os.path.join(self.tl.path, recording))  # no meta.json until it finishes

    def test_keep_setting(self):
        self.cfg.update(timelapse_keep=3)
        self.stored(6, recording="20261204-130000")
        self.assertEqual(self.tl.prune(), 3)
        self.assertEqual(sorted(os.listdir(self.tl.path)),
                         ["20261204-120003", "20261204-120004", "20261204-120005", "20261204-130000"])

    def test_older_than_days_deleted(self):
        self.cfg.update(timelapse_days=7)
        now = time.time()
        self.stored(4, started=lambda i: now - (10 - i * 3) * 86400)  # 10, 7, 4, 1 days old
        self.tl.prune()
        self.assertEqual(sorted(os.listdir(self.tl.path)), ["20261204-120002", "20261204-120003"])
        self.cfg.update(timelapse_days=0)  # never
        self.assertEqual(self.tl.prune(), 0)

    def test_sd_card_full_deletes_oldest_first(self):
        self.stored(5, recording="20261204-130000")
        free = {"b": app.TL_MIN_FREE - 1}
        self.tl._free = lambda: free["b"]
        self.assertEqual(self.tl.prune(), 1)  # one frame's worth makes room in this fake
        left = sorted(os.listdir(self.tl.path))
        self.assertNotIn("20261204-120000", left)
        self.assertIn("20261204-130000", left)
        free["b"] = 0  # still no room: everything stored goes, never the recording
        self.tl.prune()
        self.assertEqual(os.listdir(self.tl.path), ["20261204-130000"])

    def test_full_card_makes_room_before_recording(self):
        self.stored(2)
        calls = []
        self.tl._free = lambda: 0 if not calls else app.TL_MIN_FREE * 2
        old = self.tl.prune
        self.tl.prune = lambda: calls.append(1) or old()
        self.sim = Sim(self.tl)
        self.assertIsNotNone(self.tl._start(1000.0))
        self.assertEqual(len(calls), 1)

    def test_settings_api(self):
        cfg = self.cfg
        srv = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(app.Camera(cfg, b""), cfg, b"<html>", None, timelapse=self.tl))
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = "http://%s:%d" % srv.server_address
            def post(body):
                req = urllib.request.Request(url + "/api/config", json.dumps(body).encode(),
                                             {"Content-Type": "application/json", "X-LBCam": "1"})
                try:
                    return urllib.request.urlopen(req, timeout=5).status
                except urllib.error.HTTPError as e:
                    return e.code
            self.assertEqual(post({"timelapse_keep": 5, "timelapse_days": 0}), 200)
            self.assertEqual((cfg.get("timelapse_keep"), cfg.get("timelapse_days")), (5, 0))
            self.assertEqual(post({"timelapse_keep": 0}), 400)
            self.assertEqual(post({"timelapse_days": "x"}), 400)
            st = json.load(urllib.request.urlopen(url + "/api/timelapses", timeout=5))
            self.assertEqual((st["keep"], st["days"]), (5, 0))
            self.assertIn("free", st)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_jpeg_size(self):
        self.assertEqual(app.jpeg_size(jpeg(1280, 720)), (1280, 720))
        self.assertIsNone(app.jpeg_size(b"nope"))


class FastPositionTest(unittest.TestCase):
    """Ruida._fast_positions: reads X/Y, reports them, slows down when replies go missing."""

    class T:
        def __init__(self, miss_every=0):
            self.n, self.miss_every = 0, miss_every

        def read(self, addr, magic, timeout=None, tries=2):
            self.n += 1
            if self.miss_every and self.n % self.miss_every == 0:
                return None
            return 12345 if addr == 0x0221 else 67890

    def ruida(self):
        r = app.Ruida(laser=None, enabled=False)
        r.magic = 0x88
        r.pos_rate = 200.0  # fast for the test
        return r

    def test_reports_positions(self):
        r, got = self.ruida(), []
        r.on_position = lambda t, x, y: got.append((x, y))
        r._fast_positions(self.T(), 0.3)
        self.assertGreater(len(got), 10)
        self.assertEqual(got[0], (12345, 67890))
        self.assertEqual(r.pos_stats["misses"], 0)

    def test_slows_down_on_misses(self):
        r = self.ruida()
        r.on_position = lambda t, x, y: None
        r._fast_positions(self.T(miss_every=3), 0.6)
        self.assertLess(r.pos_rate, 200.0)
        self.assertGreater(r.pos_stats["slowed"], 0)

    def test_stops_for_a_command(self):
        r = self.ruida()
        r.on_position = lambda t, x, y: None
        r.cmd = {"name": "pause"}
        start = time.time()
        r._fast_positions(self.T(), 2.0)
        self.assertLess(time.time() - start, 0.2)


if __name__ == "__main__":
    unittest.main()
