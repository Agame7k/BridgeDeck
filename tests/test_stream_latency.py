"""A viewer too slow for every frame must get fewer frames, not old ones (no growing delay)."""
import os
import shutil
import socket
import struct
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

from helpers import load

app = load("lbcam_stream")
FRAME = 120 * 1024  # about a 720p MJPEG frame


def frame(n):
    body = struct.pack(">I", n) + os.urandom(16) * (FRAME // 16)
    return b"\xff\xd8" + body + b"\xff\xd9"


class StreamLatencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        cfg = app.Config(os.path.join(self.tmp, "cfg.json"))
        self.cam = app.Camera(cfg, b"\xff\xd8ph")
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(self.cam, cfg, b"<html>", None))
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.n = 0
        self.stop = False

        def publish():  # a 30 fps camera
            while not self.stop:
                self.n += 1
                self.cam._publish(frame(self.n), True)
                time.sleep(1 / 30.0)
        threading.Thread(target=publish, daemon=True).start()

    def tearDown(self):
        self.stop = True
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def lag_after(self, seconds, rate):
        """Read the stream at `rate` bytes/s (like slow WiFi); return how many frames behind it ends up."""
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32 * 1024)  # data waits at the sender, as on WiFi
        s.connect(self.srv.server_address)
        s.sendall(b"GET /stream HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        buf, end, lag = b"", time.time() + seconds, None
        while time.time() < end:
            buf += s.recv(8192)
            time.sleep(8192.0 / rate)
            a = buf.rfind(b"\xff\xd8")
            if a >= 0 and len(buf) >= a + 6:
                lag = self.n - struct.unpack(">I", buf[a + 2:a + 6])[0]
                buf = buf[a + 6:]
        s.close()
        return lag

    def test_slow_viewer_stays_current(self):
        # ~1 Mbit/s: room for about one frame a second out of 30
        lag = self.lag_after(6, 130 * 1024)
        self.assertIsNotNone(lag)
        self.assertLessEqual(lag, 45, "viewer is %d frames (%.1f s) behind" % (lag, lag / 30.0))


if __name__ == "__main__":
    unittest.main()
