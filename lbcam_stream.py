#!/usr/bin/env python3
"""
lbcam_stream.py - dependency-free MJPEG camera server + dashboard for the LightBurn Bridge.

Runs on the Bridge's stock Raspberry Pi OS (Python 3.7, no OpenCV/ffmpeg). Talks to V4L2
directly (ioctl + mmap) and passes the camera's own MJPEG frames through, so CPU use is tiny.

Endpoints
  /                  dashboard (camera picker, resolution/fps, image controls, status)
  /monitor           monitoring view (live camera, job, laser controller, Bridge health)
  /stream            MJPEG stream  -> LightBurn "network camera" (MJPEG)
  /snapshot[.jpg]    single JPEG   -> LightBurn "network camera" (snapshot)
  /status            short JSON status
  /api/...           JSON API used by the dashboard (/api/jobs: jobs captured from LightBurn's relay)
                     (POST /api/laser/command {"cmd": pause|resume|stop} commands the laser;
                      resume needs {"password"} when the update password is set)

When no camera is usable, /stream and /snapshot serve a "Camera not connected" image
(placeholder.jpg) instead of hanging, and switch back to live video automatically.

Settings are saved to CAM_CONFIG (default /boot/lbcam.json, editable from any computer).
Environment variables give the defaults: CAM_DEVICE, CAM_WIDTH, CAM_HEIGHT, CAM_FPS, CAM_PORT.
"""

import base64
import collections
import ctypes
import errno
import fcntl
import glob
import hashlib
import hmac
import io
import json
import math
import mmap
import os
import queue
import re
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "3.12"
LBCAM_HOME = os.environ.get("LBCAM_HOME", "/opt/lbcam")

# ======================================================================== V4L2

_IOC_WRITE, _IOC_READ = 1, 2


def _IOC(d, t, nr, size):
    return (d << 30) | (size << 16) | (ord(t) << 8) | nr


def _IOR(t, nr, st):
    return _IOC(_IOC_READ, t, nr, ctypes.sizeof(st))


def _IOW(t, nr, st):
    return _IOC(_IOC_WRITE, t, nr, ctypes.sizeof(st))


def _IOWR(t, nr, st):
    return _IOC(_IOC_READ | _IOC_WRITE, t, nr, ctypes.sizeof(st))


def fourcc(s):
    return ord(s[0]) | (ord(s[1]) << 8) | (ord(s[2]) << 16) | (ord(s[3]) << 24)


def fourcc_str(v):
    return "".join(chr((v >> (8 * i)) & 0xFF) for i in range(4))


BUF_TYPE_CAPTURE = 1
MEMORY_MMAP = 1
CAP_VIDEO_CAPTURE = 0x00000001
CAP_STREAMING = 0x04000000
CAP_DEVICE_CAPS = 0x80000000
PIX_FMT_MJPEG = fourcc("MJPG")
PIX_FMT_JPEG = fourcc("JPEG")

CTRL_TYPE_INTEGER, CTRL_TYPE_BOOLEAN, CTRL_TYPE_MENU, CTRL_TYPE_BUTTON = 1, 2, 3, 4
CTRL_TYPE_CLASS, CTRL_TYPE_INTEGER_MENU = 6, 9
CTRL_FLAG_DISABLED, CTRL_FLAG_READ_ONLY, CTRL_FLAG_INACTIVE = 0x1, 0x4, 0x10
CTRL_FLAG_NEXT_CTRL = 0x80000000

U32 = ctypes.c_uint32
S32 = ctypes.c_int32


class v4l2_capability(ctypes.Structure):
    _fields_ = [("driver", ctypes.c_char * 16), ("card", ctypes.c_char * 32), ("bus_info", ctypes.c_char * 32),
                ("version", U32), ("capabilities", U32), ("device_caps", U32), ("reserved", U32 * 3)]


class v4l2_pix_format(ctypes.Structure):
    _fields_ = [(n, U32) for n in ("width", "height", "pixelformat", "field", "bytesperline", "sizeimage",
                                   "colorspace", "priv", "flags", "ycbcr_enc", "quantization", "xfer_func")]


class _fmt_union(ctypes.Union):
    # kernel union contains pointers (v4l2_window) -> match its alignment
    _fields_ = [("pix", v4l2_pix_format), ("raw_data", ctypes.c_uint8 * 200), ("_align", ctypes.c_void_p)]


class v4l2_format(ctypes.Structure):
    _fields_ = [("type", U32), ("fmt", _fmt_union)]


class v4l2_fract(ctypes.Structure):
    _fields_ = [("numerator", U32), ("denominator", U32)]


class v4l2_captureparm(ctypes.Structure):
    _fields_ = [("capability", U32), ("capturemode", U32), ("timeperframe", v4l2_fract),
                ("extendedmode", U32), ("readbuffers", U32), ("reserved", U32 * 4)]


class _parm_union(ctypes.Union):
    _fields_ = [("capture", v4l2_captureparm), ("raw_data", ctypes.c_uint8 * 200)]


class v4l2_streamparm(ctypes.Structure):
    _fields_ = [("type", U32), ("parm", _parm_union)]


class v4l2_requestbuffers(ctypes.Structure):
    _fields_ = [("count", U32), ("type", U32), ("memory", U32), ("capabilities", U32), ("reserved", U32 * 1)]


class timeval(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_long)]


class v4l2_timecode(ctypes.Structure):
    _fields_ = [("type", U32), ("flags", U32), ("frames", ctypes.c_uint8), ("seconds", ctypes.c_uint8),
                ("minutes", ctypes.c_uint8), ("hours", ctypes.c_uint8), ("userbits", ctypes.c_uint8 * 4)]


class _buf_m(ctypes.Union):
    _fields_ = [("offset", U32), ("userptr", ctypes.c_ulong), ("planes", ctypes.c_void_p), ("fd", S32)]


class _buf_req(ctypes.Union):
    _fields_ = [("request_fd", S32), ("reserved", U32)]


class v4l2_buffer(ctypes.Structure):
    _fields_ = [("index", U32), ("type", U32), ("bytesused", U32), ("flags", U32), ("field", U32),
                ("timestamp", timeval), ("timecode", v4l2_timecode), ("sequence", U32), ("memory", U32),
                ("m", _buf_m), ("length", U32), ("reserved2", U32), ("u", _buf_req)]


class v4l2_fmtdesc(ctypes.Structure):
    _fields_ = [("index", U32), ("type", U32), ("flags", U32), ("description", ctypes.c_char * 32),
                ("pixelformat", U32), ("mbus_code", U32), ("reserved", U32 * 3)]


class _frmsize_discrete(ctypes.Structure):
    _fields_ = [("width", U32), ("height", U32)]


class _frmsize_stepwise(ctypes.Structure):
    _fields_ = [(n, U32) for n in ("min_width", "max_width", "step_width", "min_height", "max_height", "step_height")]


class _frmsize_union(ctypes.Union):
    _fields_ = [("discrete", _frmsize_discrete), ("stepwise", _frmsize_stepwise)]


class v4l2_frmsizeenum(ctypes.Structure):
    _fields_ = [("index", U32), ("pixel_format", U32), ("type", U32), ("u", _frmsize_union), ("reserved", U32 * 2)]


class _frmival_stepwise(ctypes.Structure):
    _fields_ = [("min", v4l2_fract), ("max", v4l2_fract), ("step", v4l2_fract)]


class _frmival_union(ctypes.Union):
    _fields_ = [("discrete", v4l2_fract), ("stepwise", _frmival_stepwise)]


class v4l2_frmivalenum(ctypes.Structure):
    _fields_ = [("index", U32), ("pixel_format", U32), ("width", U32), ("height", U32), ("type", U32),
                ("u", _frmival_union), ("reserved", U32 * 2)]


class v4l2_queryctrl(ctypes.Structure):
    _fields_ = [("id", U32), ("type", U32), ("name", ctypes.c_char * 32), ("minimum", S32), ("maximum", S32),
                ("step", S32), ("default_value", S32), ("flags", U32), ("reserved", U32 * 2)]


class _qmenu_union(ctypes.Union):
    _pack_ = 1
    _fields_ = [("name", ctypes.c_char * 32), ("value", ctypes.c_int64)]


class v4l2_querymenu(ctypes.Structure):
    _pack_ = 1  # __attribute__((packed)) in the kernel header
    _fields_ = [("id", U32), ("index", U32), ("u", _qmenu_union), ("reserved", U32)]


class v4l2_control(ctypes.Structure):
    _fields_ = [("id", U32), ("value", S32)]


VIDIOC_QUERYCAP = _IOR("V", 0, v4l2_capability)
VIDIOC_ENUM_FMT = _IOWR("V", 2, v4l2_fmtdesc)
VIDIOC_S_FMT = _IOWR("V", 5, v4l2_format)
VIDIOC_REQBUFS = _IOWR("V", 8, v4l2_requestbuffers)
VIDIOC_QUERYBUF = _IOWR("V", 9, v4l2_buffer)
VIDIOC_QBUF = _IOWR("V", 15, v4l2_buffer)
VIDIOC_DQBUF = _IOWR("V", 17, v4l2_buffer)
VIDIOC_STREAMON = _IOW("V", 18, ctypes.c_int)
VIDIOC_STREAMOFF = _IOW("V", 19, ctypes.c_int)
VIDIOC_S_PARM = _IOWR("V", 22, v4l2_streamparm)
VIDIOC_G_CTRL = _IOWR("V", 27, v4l2_control)
VIDIOC_S_CTRL = _IOWR("V", 28, v4l2_control)
VIDIOC_QUERYCTRL = _IOWR("V", 36, v4l2_queryctrl)
VIDIOC_QUERYMENU = _IOWR("V", 37, v4l2_querymenu)
VIDIOC_ENUM_FRAMESIZES = _IOWR("V", 74, v4l2_frmsizeenum)
VIDIOC_ENUM_FRAMEINTERVALS = _IOWR("V", 75, v4l2_frmivalenum)

# ======================================================================== helpers


LOG_LINES = collections.deque(maxlen=400)  # recent log for the dashboard


def log(*a):
    line = " ".join([time.strftime("%H:%M:%S")] + [str(x) for x in a])
    LOG_LINES.append(line)
    print(line, flush=True)


def recent_log(n=300):
    """Service log incl. launcher/update messages (journald on the Bridge), else this process's lines."""
    n = max(1, min(int(n), 1000))
    try:
        r = subprocess.run(["journalctl", "-u", "lbcam", "-n", str(n), "--no-pager", "-o", "cat"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=5)
        lines = [l for l in r.stdout.splitlines() if l.strip() and not l.startswith("-- ")]
        if r.returncode == 0 and lines:
            return {"source": "journal", "lines": lines}
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {"source": "process", "lines": list(LOG_LINES)[-n:]}


def querycap(fd):
    cap = v4l2_capability()
    fcntl.ioctl(fd, VIDIOC_QUERYCAP, cap)
    caps = cap.device_caps if cap.capabilities & CAP_DEVICE_CAPS else cap.capabilities
    return cap, caps


def _video_sort_key(p):
    tail = p[len("/dev/video"):]
    return int(tail) if tail.isdigit() else 9999


def stable_ids():
    """Map /dev/videoN -> /dev/v4l/by-id/... so a saved camera survives re-plugging."""
    out = {}
    for link in sorted(glob.glob("/dev/v4l/by-id/*")):
        try:
            out.setdefault(os.path.realpath(link), link)
        except OSError:
            pass
    return out


def list_cameras():
    """Every UVC node that can stream video (UVC cams also expose metadata-only nodes)."""
    ids = stable_ids()
    cams = []
    for path in sorted(glob.glob("/dev/video*"), key=_video_sort_key):
        try:
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        except OSError as e:
            if e.errno in (errno.EBUSY, errno.EACCES):
                cams.append({"id": ids.get(path, path), "path": path, "name": path, "error": os.strerror(e.errno)})
            continue
        try:
            cap, caps = querycap(fd)
            if cap.driver.decode(errors="ignore") != "uvcvideo":
                continue
            if not (caps & CAP_VIDEO_CAPTURE and caps & CAP_STREAMING):
                continue
            cams.append({
                "id": ids.get(path, path),
                "path": path,
                "name": cap.card.decode(errors="ignore"),
                "bus": cap.bus_info.decode(errors="ignore"),
                "mjpeg": supports_mjpeg(fd),
            })
        except OSError:
            pass
        finally:
            os.close(fd)
    return cams


_cam_cache = {"t": 0.0, "nodes": None, "list": []}
_cam_cache_lock = threading.Lock()
CAMERA_CACHE_SECONDS = 10.0


def cameras_cached(max_age=CAMERA_CACHE_SECONDS):
    """
    list_cameras() for the dashboard's polling, reused for up to max_age seconds.
    Refreshed immediately when /dev/video* nodes appear/disappear (plug/unplug).
    """
    nodes = tuple(sorted(glob.glob("/dev/video*")))
    with _cam_cache_lock:
        c = _cam_cache
        if c["nodes"] == nodes and time.time() - c["t"] < max_age:
            return c["list"]
    fresh = list_cameras()
    with _cam_cache_lock:
        _cam_cache.update(t=time.time(), nodes=nodes, list=fresh)
    return fresh


def resolve_device(dev_id):
    """by-id path or /dev/videoN -> current /dev/videoN, or None if gone."""
    if not dev_id:
        return None
    try:
        real = os.path.realpath(dev_id)
    except OSError:
        return None
    return real if os.path.exists(real) else None


def supports_mjpeg(fd):
    i = 0
    while True:
        d = v4l2_fmtdesc(index=i, type=BUF_TYPE_CAPTURE)
        try:
            fcntl.ioctl(fd, VIDIOC_ENUM_FMT, d)
        except OSError:
            return False
        if d.pixelformat in (PIX_FMT_MJPEG, PIX_FMT_JPEG):
            return True
        i += 1


def enum_modes(fd, pixfmt=PIX_FMT_MJPEG):
    """[{'width','height','fps':[...]}] for the MJPEG format, largest first."""
    modes = []
    i = 0
    while True:
        fs = v4l2_frmsizeenum(index=i, pixel_format=pixfmt)
        try:
            fcntl.ioctl(fd, VIDIOC_ENUM_FRAMESIZES, fs)
        except OSError:
            break
        if fs.type == 1:  # discrete
            sizes = [(fs.u.discrete.width, fs.u.discrete.height)]
        else:  # stepwise/continuous: offer common sizes inside the range
            sw = fs.u.stepwise
            common = [(640, 480), (800, 600), (1024, 768), (1280, 720), (1280, 960), (1600, 1200), (1920, 1080),
                      (2048, 1536), (2592, 1944), (3264, 2448)]
            sizes = [(w, h) for w, h in common if sw.min_width <= w <= sw.max_width and sw.min_height <= h <= sw.max_height]
        for w, h in sizes:
            modes.append({"width": w, "height": h, "fps": enum_fps(fd, pixfmt, w, h)})
        if fs.type != 1:
            break
        i += 1
    modes.sort(key=lambda m: (m["width"] * m["height"], m["width"]), reverse=True)
    return modes


def enum_fps(fd, pixfmt, w, h):
    rates = set()
    i = 0
    while True:
        fi = v4l2_frmivalenum(index=i, pixel_format=pixfmt, width=w, height=h)
        try:
            fcntl.ioctl(fd, VIDIOC_ENUM_FRAMEINTERVALS, fi)
        except OSError:
            break
        if fi.type == 1:
            f = fi.u.discrete
            if f.numerator:
                rates.add(round(f.denominator / f.numerator))
            i += 1
        else:
            lo, hi = fi.u.stepwise.max, fi.u.stepwise.min  # max interval = min fps
            lo_fps = lo.denominator / lo.numerator if lo.numerator else 1
            hi_fps = hi.denominator / hi.numerator if hi.numerator else 30
            rates.update(r for r in (1, 2, 5, 10, 15, 20, 24, 25, 30, 60) if lo_fps <= r <= hi_fps)
            break
    return sorted(r for r in rates if r > 0)


def list_controls(fd):
    ctrls = []
    qid = CTRL_FLAG_NEXT_CTRL
    while True:
        q = v4l2_queryctrl(id=qid)
        try:
            fcntl.ioctl(fd, VIDIOC_QUERYCTRL, q)
        except OSError:
            break
        qid = q.id | CTRL_FLAG_NEXT_CTRL
        if q.type in (CTRL_TYPE_CLASS, CTRL_TYPE_BUTTON) or q.flags & CTRL_FLAG_DISABLED:
            continue
        if q.type not in (CTRL_TYPE_INTEGER, CTRL_TYPE_BOOLEAN, CTRL_TYPE_MENU, CTRL_TYPE_INTEGER_MENU):
            continue
        c = {
            "id": q.id,
            "name": q.name.decode(errors="ignore"),
            "type": {1: "int", 2: "bool", 3: "menu", 9: "menu"}[q.type],
            "min": q.minimum, "max": q.maximum, "step": q.step or 1, "default": q.default_value,
            "readonly": bool(q.flags & CTRL_FLAG_READ_ONLY),
            "inactive": bool(q.flags & CTRL_FLAG_INACTIVE),
        }
        try:
            c["value"] = get_control(fd, q.id)
        except OSError:
            c["value"] = q.default_value
        if q.type in (CTRL_TYPE_MENU, CTRL_TYPE_INTEGER_MENU):
            items = []
            for idx in range(q.minimum, q.maximum + 1):
                m = v4l2_querymenu(id=q.id, index=idx)
                try:
                    fcntl.ioctl(fd, VIDIOC_QUERYMENU, m)
                except OSError:
                    continue
                label = m.u.name.decode(errors="ignore") if q.type == CTRL_TYPE_MENU else str(m.u.value)
                items.append({"value": idx, "label": label})
            c["menu"] = items
        ctrls.append(c)
    return ctrls


def get_control(fd, cid):
    c = v4l2_control(id=cid)
    fcntl.ioctl(fd, VIDIOC_G_CTRL, c)
    return c.value


def set_control(fd, cid, value):
    fcntl.ioctl(fd, VIDIOC_S_CTRL, v4l2_control(id=int(cid), value=int(value)))


def find_asset(name):
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.environ.get("CAM_ASSETS", ""), here, "/usr/local/share/lbcam"):
        p = os.path.join(d, name) if d else ""
        if p and os.path.isfile(p):
            return p
    return None


def read_asset(name, default=b""):
    p = find_asset(name)
    if not p:
        return default
    with open(p, "rb") as f:
        return f.read()


# The Bridge is powered from the laser, so switching the laser off cuts power with no
# shutdown: every file we keep has to survive that at any moment.

def fsync_dir(path):
    """Make a create/rename inside `path` reach the disk (best effort: not every filesystem allows it)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_durable(path, data):
    """Replace `path` with `data` (bytes or str) so a power cut leaves the old or the new file, never a torn one."""
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data.encode() if isinstance(data, str) else data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    fsync_dir(os.path.dirname(os.path.abspath(path)))


# ======================================================================== config


class Config:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {
            "device": os.environ.get("CAM_DEVICE") or "auto",
            "width": int(os.environ.get("CAM_WIDTH", "1280")),
            "height": int(os.environ.get("CAM_HEIGHT", "720")),
            "fps": int(os.environ.get("CAM_FPS", "15")),
            "controls": {},  # {camera id: {control id (str): value}}
            "update_auth": None,  # {"salt": hex, "hash": hex} - password for software updates
            "flip_x": False,  # the machine's X runs right-to-left: mirror drawings, swap jog arrows
            "flip_y": False,  # the machine's Y runs bottom-to-top
            "timelapse": True,  # record a timelapse of every job
            "timelapse_keep": TL_KEEP,  # how many timelapses to keep
            "timelapse_days": TL_DAYS,  # delete timelapses older than this (0 = never)
        }
        self.load_error = None
        self.save_error = None
        self._written = None   # last JSON written, to skip identical writes
        self._timer = None     # pending batched save
        # path + ".tmp" is only ever a complete, synced copy waiting to be renamed in; on the
        # FAT /boot partition a power cut during that rename can leave it as the only good copy.
        for src in (path, path + ".tmp"):
            try:
                with open(src) as f:
                    saved = json.load(f)
                if not isinstance(saved, dict):
                    raise ValueError("not a JSON object")
            except FileNotFoundError:
                continue
            except Exception as e:
                if src == path:
                    self.load_error = "could not read %s: %s (using defaults)" % (path, e)
                continue
            for k in ("device", "width", "height", "fps", "controls", "update_auth",
                      "flip_x", "flip_y", "timelapse", "timelapse_keep", "timelapse_days"):
                if k in saved:
                    self.data[k] = saved[k]
            if src != path:
                self.load_error = None
                log("settings recovered from", src, "(the last save was cut off)")
            break
        if self.load_error:
            log(self.load_error)

    def get(self, k):
        with self.lock:
            return self.data[k]

    def update(self, **kw):
        with self.lock:
            self.data.update(kw)
            self._save()

    def set_control(self, cam_id, cid, value):
        with self.lock:
            self.data["controls"].setdefault(cam_id, {})[str(cid)] = int(value)
            self._save_later()

    def clear_controls(self, cam_id):
        with self.lock:
            self.data["controls"].pop(cam_id, None)
            self._save_later()

    SAVE_DELAY = 3.0  # seconds; slider drags become one write instead of dozens

    def _save_later(self):
        """Batch frequent changes (image controls) into one write - easier on the SD card."""
        if self._timer is None:
            self._timer = threading.Timer(self.SAVE_DELAY, self.flush)
            self._timer.daemon = True
            self._timer.start()

    def flush(self):
        """Write any batched changes now (also called on shutdown)."""
        with self.lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._save()

    def controls_for(self, cam_id):
        with self.lock:
            return dict(self.data["controls"].get(cam_id, {}))

    def public(self):
        with self.lock:
            d = {k: self.data[k] for k in ("device", "width", "height", "fps")}
            d["flip_x"] = bool(self.data.get("flip_x"))
            d["flip_y"] = bool(self.data.get("flip_y"))
            d["timelapse"] = bool(self.data.get("timelapse", True))
            d["timelapse_keep"] = int(self.data.get("timelapse_keep", TL_KEEP))
            d["timelapse_days"] = int(self.data.get("timelapse_days", TL_DAYS))
        d["path"] = self.path
        d["load_error"] = self.load_error
        d["save_error"] = self.save_error
        return d

    def _save(self):
        text = json.dumps(self.data, indent=2)
        if text == self._written:
            return  # nothing changed - don't touch the SD card
        if self._timer is not None:  # an immediate save covers any batched one
            self._timer.cancel()
            self._timer = None
        try:
            write_durable(self.path, text)
            self._written = text
            self.save_error = None
        except Exception as e:
            self.save_error = "could not save settings to %s: %s" % (self.path, e)
            log(self.save_error)


# ======================================================================== updates

UPDATE_FILES = ("lbcam_stream.py", "dashboard.html", "placeholder.jpg")
MAX_UPDATE_BYTES = 10 * 1024 * 1024
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,31}$")


class UpdateError(Exception):
    pass


class Updater:
    """Installs uploaded update packages into LBCAM_HOME/releases and hands over to the launcher."""

    def __init__(self, cfg, home=LBCAM_HOME):
        self.cfg = cfg
        self.home = home
        self.lock = threading.Lock()
        self.fail_time = 0.0

    # ------------------------------------------------------------ password
    @staticmethod
    def _hash(pw, salt):
        return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 60000).hex()

    def password_set(self):
        return bool(self.cfg.get("update_auth"))

    def check_password(self, pw):
        auth = self.cfg.get("update_auth")
        if not auth:
            return  # no password set: updates are open (fine on a trusted home network)
        ok = hmac.compare_digest(self._hash(pw or "", auth["salt"]), auth["hash"])
        if not ok:
            time.sleep(1.0)  # slow down guessing
            raise PermissionError("Wrong password")

    def set_password(self, new, current=None):
        """Set/change the optional update password. An empty new password removes it."""
        if self.password_set():
            self.check_password(current)
        if not new:
            self.cfg.update(update_auth=None)
        elif len(new) < 6:
            raise UpdateError("Password must be at least 6 characters")
        else:
            salt = secrets.token_hex(16)
            self.cfg.update(update_auth={"salt": salt, "hash": self._hash(new, salt)})
        if self.cfg.save_error:
            raise UpdateError(self.cfg.save_error)

    # ------------------------------------------------------------ info
    def managed(self):
        """True when running from the launcher layout (updates possible)."""
        return os.path.islink(os.path.join(self.home, "current")) and \
            os.path.isfile(os.path.join(self.home, "launcher.py"))

    def _link_version(self, name):
        try:
            return os.path.basename(os.readlink(os.path.join(self.home, name)).rstrip("/"))
        except OSError:
            return None

    def info(self):
        last = None
        try:
            with open(os.path.join(self.home, "last_update.json")) as f:
                last = json.load(f)
        except (OSError, ValueError):
            pass
        return {
            "version": VERSION,
            "managed": self.managed(),
            "previous": self._link_version("previous") if self.managed() else None,
            "password_set": self.password_set(),
            "sha256": self._package_sha256(),
            "last_update": last,
            "home": self.home,
        }

    def _package_sha256(self):
        """SHA-256 of the update file the running release was installed from (None if unknown)."""
        try:
            with open(os.path.join(self.home, "current", "manifest.json")) as f:
                return json.load(f).get("package_sha256")
        except (OSError, ValueError, AttributeError):
            return None

    # ------------------------------------------------------------ install
    def install(self, blob, pw, expect_sha256=None):
        self.check_password(pw)
        if not self.managed():
            raise UpdateError("This install can't self-update (not running under the lbcam launcher)")
        digest = hashlib.sha256(blob).hexdigest()
        if expect_sha256 and expect_sha256.strip().lower() != digest:
            raise UpdateError("Update file SHA-256 doesn't match (got %s)" % digest)
        with self.lock:
            files, manifest = self._unpack(blob)
            manifest["package_sha256"] = digest
            version = manifest["version"]
            if version == VERSION:
                raise UpdateError("Version %s is already running" % version)
            releases = os.path.join(self.home, "releases")
            os.makedirs(releases, exist_ok=True)
            stage = os.path.join(releases, ".stage-%s" % secrets.token_hex(4))
            os.makedirs(stage)
            try:
                for name, data in files.items():
                    with open(os.path.join(stage, name), "wb") as f:
                        f.write(data)
                        f.flush()
                        os.fsync(f.fileno())
                with open(os.path.join(stage, "manifest.json"), "w") as f:
                    json.dump(manifest, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                fsync_dir(stage)
                self._selftest(stage, version)
                final = os.path.join(releases, version)
                if os.path.exists(final):
                    shutil.rmtree(final)
                os.rename(stage, final)
                fsync_dir(releases)  # the release is on disk before "current" can point at it
            except Exception:
                shutil.rmtree(stage, ignore_errors=True)
                raise
            self._switch("releases/" + version, version)
            self._prune()
            return version

    def rollback(self, pw):
        self.check_password(pw)
        if not self.managed():
            raise UpdateError("This install can't self-update")
        with self.lock:
            prev = self._link_version("previous")
            if not prev or not os.path.isfile(os.path.join(self.home, "releases", prev, "lbcam_stream.py")):
                raise UpdateError("No previous version to roll back to")
            self._switch("releases/" + prev, prev)
            return prev

    def _unpack(self, blob):
        if len(blob) > MAX_UPDATE_BYTES:
            raise UpdateError("Update file is too large")
        try:
            tf = tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz")
        except (tarfile.TarError, OSError, EOFError):
            raise UpdateError("Not an lbcam update file (expected .tar.gz from make_update.py)")
        files, manifest = {}, None
        with tf:
            for m in tf.getmembers():
                name = m.name[2:] if m.name.startswith("./") else m.name
                if not m.isfile() or "/" in name or name not in UPDATE_FILES + ("manifest.json",):
                    raise UpdateError("Unexpected item in update file: %s" % m.name)
                data = tf.extractfile(m).read()
                if name == "manifest.json":
                    try:
                        manifest = json.loads(data.decode())
                    except ValueError:
                        raise UpdateError("Update manifest is not valid JSON")
                else:
                    files[name] = data
        if not manifest or manifest.get("name") != "lbcam":
            raise UpdateError("Update file has no lbcam manifest")
        version = str(manifest.get("version", ""))
        if not VERSION_RE.match(version):
            raise UpdateError("Update has an invalid version: %r" % version)
        if "lbcam_stream.py" not in files:
            raise UpdateError("Update is missing lbcam_stream.py")
        sums = manifest.get("files") or {}
        if set(sums) != set(files):
            raise UpdateError("Update manifest doesn't match its files")
        for name, data in files.items():
            if hashlib.sha256(data).hexdigest() != sums[name]:
                raise UpdateError("%s is corrupted (checksum mismatch)" % name)
        # carry over assets the package didn't include
        cur = os.path.join(self.home, "current")
        for name in UPDATE_FILES:
            if name not in files and os.path.isfile(os.path.join(cur, name)):
                with open(os.path.join(cur, name), "rb") as f:
                    files[name] = f.read()
        manifest["version"] = version
        return files, manifest

    def _selftest(self, stage, version):
        try:
            r = subprocess.run([sys.executable, os.path.join(stage, "lbcam_stream.py"), "--selftest"],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30,
                               universal_newlines=True)
        except subprocess.TimeoutExpired:
            raise UpdateError("New version's self-test timed out")
        out = (r.stdout or "").strip()
        if r.returncode != 0 or ("selftest ok " + version) not in out:
            tail = "\n".join(out.splitlines()[-6:])
            raise UpdateError("New version failed its self-test on this Bridge:\n" + tail)

    def _switch(self, target, version):
        home = self.home
        cur = os.readlink(os.path.join(home, "current"))
        try:
            old_prev = os.readlink(os.path.join(home, "previous"))
        except OSError:
            old_prev = None

        def link(name, tgt):
            tmp = os.path.join(home, name + ".tmp")
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            os.symlink(tgt, tmp)
            os.replace(tmp, os.path.join(home, name))
            fsync_dir(home)

        link("previous", cur)
        link("current", target)
        # restore_previous: what "previous" should point at again if this version gets rolled back
        write_durable(os.path.join(home, "pending.json"),
                      json.dumps({"version": version, "from": VERSION, "time": int(time.time()),
                                  "restore_previous": old_prev}))
        log("switching to", version, "- restarting")
        threading.Timer(1.0, self.restart).start()  # launcher starts + health-checks the new one

    def restart(self):
        """Exit so the launcher starts the new current release (tests replace this)."""
        self.cfg.flush()
        os._exit(0)

    def _prune(self, keep=3):
        rel = os.path.join(self.home, "releases")
        protected = {self._link_version("current"), self._link_version("previous")}
        dirs = [d for d in os.listdir(rel) if not d.startswith(".") and os.path.isdir(os.path.join(rel, d))]
        dirs.sort(key=lambda d: os.path.getmtime(os.path.join(rel, d)), reverse=True)
        for d in dirs[keep:]:
            if d not in protected:
                shutil.rmtree(os.path.join(rel, d), ignore_errors=True)


# ======================================================================== network (WiFi IP)

NET_CONFIRM_SECONDS = int(os.environ.get("LBCAM_NET_CONFIRM", "90"))


class NetError(Exception):
    pass


def _nm_split(line):
    """Split one `nmcli -t` line on unescaped ':' and unescape '\\:' / '\\\\'."""
    out, cur, i = [], "", 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur += line[i + 1]
            i += 2
            continue
        if c == ":":
            out.append(cur)
            cur = ""
        else:
            cur += c
        i += 1
    out.append(cur)
    return out


class Network:
    """
    Static IP / DHCP for the Bridge's WiFi connection via NetworkManager (nmcli).

    Never touches the laser's Ethernet link. Every change must be confirmed from the
    new address within NET_CONFIRM_SECONDS, otherwise the previous settings come back
    (also after a crash or reboot, via net_pending.json).
    LBCAM_NET_DRYRUN=1 logs changes instead of applying them (for testing on a PC).
    """

    def __init__(self, home=LBCAM_HOME):
        self.pending_path = os.path.join(home if os.path.isdir(home) else
                                         os.path.dirname(os.path.abspath(__file__)), "net_pending.json")
        self.dry = os.environ.get("LBCAM_NET_DRYRUN") == "1"
        self.lock = threading.Lock()
        self.timer = None
        self.last_error = None
        p = self._pending()
        if p:  # resume the confirm countdown after a restart
            self._arm(max(1.0, p["deadline"] - time.time()))

    # ------------------------------------------------------------ nmcli
    def _run(self, args, write=False, timeout=20):
        if write and self.dry:
            log("[net dry-run] nmcli", " ".join(args))
            return ""
        try:
            r = subprocess.run(["nmcli"] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               universal_newlines=True, timeout=timeout)
        except FileNotFoundError:
            raise NetError("NetworkManager (nmcli) is not available on this system")
        except subprocess.TimeoutExpired:
            raise NetError("nmcli timed out")
        if r.returncode != 0:
            raise NetError((r.stderr or r.stdout).strip() or "nmcli failed")
        return r.stdout

    def _fields(self, args):
        d = {}
        for line in self._run(args).splitlines():
            parts = _nm_split(line)
            if len(parts) >= 2:
                d.setdefault(parts[0], parts[1])
        return d

    def _wifi_conn(self):
        for line in self._run(["-t", "-f", "NAME,UUID,TYPE,DEVICE", "connection", "show", "--active"]).splitlines():
            name, uuid, ctype, dev = (_nm_split(line) + ["", "", "", ""])[:4]
            if ctype == "802-11-wireless" and dev:
                return {"name": name, "uuid": uuid, "device": dev}
        return None

    def _laser_net(self):
        """The laser's Ethernet subnet (LBBDirect), so WiFi can't be put on it."""
        import ipaddress
        try:
            v = self._fields(["-t", "-f", "ipv4.addresses", "connection", "show", "LBBDirect"]).get("ipv4.addresses", "")
            return ipaddress.ip_interface(v.split(",")[0].strip()).network if v else None
        except (NetError, ValueError):
            return None

    # ------------------------------------------------------------ state
    def _pending(self):
        try:
            with open(self.pending_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def info(self):
        try:
            conn = self._wifi_conn()
        except NetError as e:
            return {"available": False, "error": str(e)}
        if not conn:
            return {"available": False, "error": "No active WiFi connection"}
        cfg = self._fields(["-t", "-f", "ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns",
                            "connection", "show", conn["uuid"]])
        live = self._fields(["-t", "-f", "IP4.ADDRESS,IP4.GATEWAY,IP4.DNS", "device", "show", conn["device"]])
        addr = live.get("IP4.ADDRESS[1]", "")
        p = self._pending()
        return {
            "available": True,
            "connection": conn["name"],
            "device": conn["device"],
            "method": "static" if cfg.get("ipv4.method") == "manual" else "dhcp",
            "address": addr.split("/")[0] if addr else "",
            "prefix": int(addr.split("/")[1]) if "/" in addr else 24,
            "gateway": live.get("IP4.GATEWAY", "") or cfg.get("ipv4.gateway", ""),
            "dns": live.get("IP4.DNS[1]", ""),
            "pending": {"deadline": p["deadline"], "remaining": max(0, int(p["deadline"] - time.time())),
                        "target": p.get("target")} if p else None,
            "last_error": self.last_error,
            "dry_run": self.dry,
        }

    # ------------------------------------------------------------ change
    def apply(self, req):
        import ipaddress
        with self.lock:
            if self._pending():
                raise NetError("A network change is waiting for confirmation - confirm or revert it first")
            conn = self._wifi_conn()
            if not conn:
                raise NetError("No active WiFi connection to configure")
            cur = self._fields(["-t", "-f", "ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns",
                                "connection", "show", conn["uuid"]])
            live = self._fields(["-t", "-f", "IP4.ADDRESS", "device", "show", conn["device"]])
            cur_ip = live.get("IP4.ADDRESS[1]", "").split("/")[0]

            mode = req.get("mode")
            if mode == "dhcp":
                new = {"ipv4.method": "auto", "ipv4.addresses": "", "ipv4.gateway": "", "ipv4.dns": ""}
                target = None
            elif mode == "static":
                try:
                    prefix = int(req.get("prefix", 24))
                    iface = ipaddress.ip_interface("%s/%d" % (str(req.get("address", "")).strip(), prefix))
                    gw = ipaddress.ip_address(str(req.get("gateway", "")).strip())
                    dns = [ipaddress.ip_address(x.strip()) for x in str(req.get("dns", "")).replace(";", ",").split(",") if x.strip()]
                except ValueError as e:
                    raise NetError("Invalid address: %s" % e)
                if iface.version != 4 or not (8 <= prefix <= 30):
                    raise NetError("Use an IPv4 address with a subnet prefix between /8 and /30")
                ip, net = iface.ip, iface.network
                if ip in (net.network_address, net.broadcast_address):
                    raise NetError("%s is the network/broadcast address of %s" % (ip, net))
                if gw not in net or gw == ip:
                    raise NetError("Gateway %s must be a different address inside %s" % (gw, net))
                laser = self._laser_net()
                if laser and ip in laser:
                    raise NetError("%s is on the laser's Ethernet subnet (%s) - pick an address on your WiFi network" % (ip, laser))
                if str(ip) != cur_ip and self._in_use(str(ip)):
                    raise NetError("%s is already used by another device on the network" % ip)
                new = {"ipv4.method": "manual", "ipv4.addresses": "%s/%d" % (ip, prefix),
                       "ipv4.gateway": str(gw), "ipv4.dns": ",".join(str(d) for d in (dns or [gw]))}
                target = str(ip)
            else:
                raise NetError("mode must be 'dhcp' or 'static'")

            previous = {k: cur.get(k, "") for k in ("ipv4.method", "ipv4.addresses", "ipv4.gateway", "ipv4.dns")}
            if previous["ipv4.method"] not in ("auto", "manual"):
                previous["ipv4.method"] = "auto"
            token = secrets.token_hex(6)
            pend = {"uuid": conn["uuid"], "device": conn["device"], "previous": previous, "new": new,
                    "target": target, "from_ip": cur_ip, "deadline": time.time() + NET_CONFIRM_SECONDS,
                    "token": token}
            self._write_pending(pend)
            # apply shortly after replying so the browser gets the answer first
            threading.Timer(1.5, self._apply_if_pending, [token]).start()
            self._arm(NET_CONFIRM_SECONDS)
            log("network change to", new, "- waiting for confirmation")
            return {"target": target, "confirm_seconds": NET_CONFIRM_SECONDS}

    def confirm(self):
        with self.lock:
            if not self._pending():
                raise NetError("No network change is waiting for confirmation")
            self._clear()
            log("network change confirmed")

    def revert(self, reason="reverted"):
        with self.lock:
            p = self._pending()
            if not p:
                raise NetError("No network change to revert")
            self._clear()
        log("reverting network change:", reason)
        if p.get("applied"):
            self._set(p["uuid"], p["device"], p["previous"])

    def _apply_if_pending(self, token):
        """Delayed apply - skipped if the change was reverted/replaced in the meantime."""
        with self.lock:
            p = self._pending()
            if not p or p.get("token") != token:
                log("network change was cancelled before it was applied")
                return
            p["applied"] = True
            self._write_pending(p)
        self._set(p["uuid"], p["device"], p["new"])

    def _set(self, uuid, device, settings):
        args = ["connection", "modify", uuid]
        for k in ("ipv4.method", "ipv4.addresses", "ipv4.gateway", "ipv4.dns"):
            args += [k, settings.get(k, "")]
        # going to DHCP: clear static values first or nmcli rejects 'auto' with addresses set
        try:
            if settings.get("ipv4.method") == "auto":
                self._run(["connection", "modify", uuid, "ipv4.addresses", "", "ipv4.gateway", ""], write=True)
            self._run(args, write=True)
            try:
                self._run(["device", "reapply", device], write=True, timeout=30)
            except NetError:
                self._run(["connection", "up", uuid], write=True, timeout=45)
            self.last_error = None
        except NetError as e:
            self.last_error = "Applying network settings failed: %s" % e
            log(self.last_error)

    def _in_use(self, ip):
        try:
            return subprocess.run(["ping", "-c", "2", "-W", "1", ip], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=6).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _arm(self, seconds):
        if self.timer:
            self.timer.cancel()
        self.timer = threading.Timer(seconds, self._expire)
        self.timer.daemon = True
        self.timer.start()

    def _expire(self):
        if self._pending():
            try:
                self.revert("not confirmed within %d s" % NET_CONFIRM_SECONDS)
                self.last_error = "The new network settings weren't confirmed in time, so the previous ones were restored."
            except NetError:
                pass

    def _write_pending(self, data):
        write_durable(self.pending_path, json.dumps(data))

    def _clear(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        try:
            os.unlink(self.pending_path)
        except FileNotFoundError:
            pass


# ======================================================================== camera


# ---------------------------------------------------------------- laser controller check
RELAY_LEVELS = {1: "none", 2: "ok", 3: "warn", 4: "error"}  # LightBurn's proc_status.STATUS


class Laser:
    """Read-only check of the link to the laser controller.

    The Bridge talks to the controller over eth0 (10.0.3.1/24); LightBurn's relay
    (lbrelay.service) forwards LightBurn's traffic to the controller's IP from
    /boot/bridge.json. Here we only look: cable link, whether the IP answers ping/ARP,
    and the relay's own status files. (Controller status reads are in Ruida below, from
    a separate network namespace so the relay is never disturbed.)
    """

    CACHE_SECONDS = 5.0

    def __init__(self, bridge_json="/boot/bridge.json", iface="eth0", proc_dir="/mnt/lbproc",
                 sys_net="/sys/class/net"):
        self.bridge_json, self.iface, self.proc_dir, self.sys_net = bridge_json, iface, proc_dir, sys_net
        self.lock = threading.Lock()
        self.cached, self.cached_at = None, 0.0
        self.last_seen = None  # time the controller last answered

    # ---- pieces (replaced in tests)
    def bridge_config(self):
        try:
            with open(self.bridge_json) as f:
                d = json.load(f)
            return {"laser_ip": str(d.get("laser_ip") or "10.0.3.3"),
                    "device_type": str(d.get("device_type") or "ruida"), "found": True}
        except (OSError, ValueError, AttributeError):
            return {"laser_ip": "10.0.3.3", "device_type": "ruida", "found": False}

    def _sys(self, name):
        try:
            with open(os.path.join(self.sys_net, self.iface, name)) as f:
                return f.read().strip()
        except OSError:
            return None

    def link(self):
        """(exists, cable_up, speed_mbps)."""
        if not os.path.isdir(os.path.join(self.sys_net, self.iface)):
            return False, False, None
        up = self._sys("carrier") == "1"
        speed = self._sys("speed") if up else None
        try:
            speed = int(speed) if speed and int(speed) > 0 else None
        except ValueError:
            speed = None
        return True, up, speed

    def ping(self, ip):
        try:
            r = subprocess.run(["ping", "-c", "1", "-W", "1", "-I", self.iface, ip],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
            return r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def arp(self, ip):
        """True if the kernel has a complete ARP entry for ip (answers even with ping blocked)."""
        try:
            with open("/proc/net/arp") as f:
                for line in f.readlines()[1:]:
                    p = line.split()
                    if len(p) >= 6 and p[0] == ip and p[5] == self.iface and int(p[2], 16) & 0x2:
                        return True
        except (OSError, ValueError):
            pass
        return False

    def relay_running(self):
        try:
            r = subprocess.run(["systemctl", "is-active", "--quiet", "lbrelay"], timeout=5)
            return r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return None  # unknown (not a Bridge)

    def relay_status(self, name):
        """LightBurn's /mnt/lbproc/<name>.status: level on line 1, message after."""
        try:
            with open(os.path.join(self.proc_dir, name + ".status")) as f:
                lines = f.read().splitlines()
        except OSError:
            return None
        if not lines:
            return None
        try:
            level = RELAY_LEVELS.get(int(lines[0].strip()), "none")
            msg = "\n".join(lines[1:]).strip()
        except ValueError:
            level, msg = "none", "\n".join(lines).strip()
        return {"level": level, "message": msg[:300]}

    # ---- summary
    def check(self, fresh=False):
        with self.lock:
            if not fresh and self.cached and time.time() - self.cached_at < self.CACHE_SECONDS:
                return self.cached
            r = self._check()
            self.cached, self.cached_at = r, time.time()
            return r

    def _check(self):
        cfg = self.bridge_config()
        ip = cfg["laser_ip"]
        exists, cable, speed = self.link()
        answers = bool(cable and (self.ping(ip) or self.arp(ip)))
        if answers:
            self.last_seen = time.time()
        running = self.relay_running()
        relay = self.relay_status("relay")
        details = self.relay_status("relay_details")
        r = {"laser_ip": ip, "device_type": cfg["device_type"], "bridge_config": cfg["found"],
             "interface": self.iface, "interface_found": exists, "cable": cable, "speed": speed,
             "answers": answers, "last_seen": self.last_seen,
             "relay_running": running, "relay": relay, "relay_details": details}
        if not exists:
            r["state"], r["message"] = "unknown", "No %s interface on this device" % self.iface
        elif not cable:
            r["state"], r["message"] = "no_cable", \
                "No Ethernet link: check the cable from the Bridge to the laser and that the laser is on"
        elif not answers:
            r["state"], r["message"] = "no_answer", \
                ("Cable connected, but nothing answers at %s. Check the controller's IP is %s "
                 "(set on the laser's panel) or change it in the LightBurn Bridge settings" % (ip, ip))
        elif running is False:
            r["state"], r["message"] = "relay_down", \
                "Controller found at %s, but LightBurn's relay service isn't running" % ip
        elif any(x and x["level"] == "error" for x in (relay, details)):
            bad = relay if relay and relay["level"] == "error" else details
            r["state"], r["message"] = "relay_error", "Controller found; relay reports: " + bad["message"]
        else:
            r["state"], r["message"] = "ok", "Controller found at %s" % ip
        return r


# ---------------------------------------------------------------- Ruida controller status (read-only)
# Protocol per the open-source MeerK40t driver: UDP to controller:50200, replies always go to
# port 40200. Every byte is "swizzled" with a model-specific magic key; requests carry a 16-bit
# checksum of the swizzled bytes. Memory reads: DA 00 <addr:2x7bit> -> DA 01 <addr> <value:5x7bit>.
RUIDA_PORT, RUIDA_REPLY_PORT = 50200, 40200
RUIDA_MAGICS = (0x88, 0x11, 0x38)  # 644x/654x/320, 634x, RDL9635
RUIDA_MODELS = {0x65106510: "RDC6442S", 0x65006500: "RDC6442G"}
MEM = {  # address -> key (addresses are 14-bit: byte pair hi*128+lo)
    0x0200: "status", 0x0221: "x", 0x0231: "y", 0x0241: "z", 0x0251: "u",
    0x0201: "open_time", 0x0202: "work_time", 0x0203: "work_count", 0x0205: "doc_count",
    0x0208: "prev_work_time", 0x0211: "laser_time", 0x0320: "file_total", 0x0321: "file_progress",
    0x02FE: "card_id",
    # The origin (Go to origin target). Two copies; after jogging away from the origin both
    # kept it while 0x0221/0x0231 followed the head. Verified on an RDC6442G.
    0x0224: "origin_x", 0x0234: "origin_y", 0x0229: "origin_x2", 0x0239: "origin_y2",
    # Axis travel (bed size) from the per-axis settings blocks (X 0x0020.., Y 0x0030..): read
    # 700000 / 500000 on a 700 x 500 mm machine. Jog and Move to never leave 0..travel.
    0x0026: "bed_x", 0x0036: "bed_y",
}
POS_RATE = 15.0     # X/Y reads a second during a job while the timelapse listens
POS_RATE_MIN = 4.0
MEM_FAST = (0x0200, 0x0221, 0x0231, 0x0241, 0x0251, 0x0320, 0x0321, 0x0203, 0x0208, 0x0211)
MEM_SLOW = (0x0201, 0x0202, 0x0205, 0x02FE, 0x0224, 0x0234, 0x0229, 0x0239, 0x0026, 0x0036)
# Status bits as seen on an RDC6442G: bit 0 = busy (job or manual move); during a job bit 9
# (0x200) is clear and bit 1 means paused. Jogging sets bits 0 and 9 (and 1), and the job file
# total reads FILE_TOTAL_UNKNOWN. (MeerK40t calls bit 1 "part end"; on hardware it is paused.)
STATUS_BUSY, STATUS_PAUSED, STATUS_MANUAL = 0x01, 0x02, 0x200
FILE_TOTAL_UNKNOWN = 1000000000  # reported while framing / no job loaded
MOVING_HOLD = 3.0  # s: show "moving" this long after the last position change
# "Machine protected, work paused" (door open, Water Prot) on an RDC6442G: the controller takes the
# job and sits at 0x10603 - the same bits as a jog - with the head still. Not readable anywhere else.
HELD_AFTER = 3.0  # s of jog bits with a still head (and no move of ours) before calling it held
# A job that has been running (not paused) this long without the laser-on counter moving is
# probably blocked by an alarm. Water protection, for example, isn't readable from the controller.
NOT_FIRING_AFTER = 20.0
# Some controllers (an RDC6442G) don't update the laser-on counter while a job runs. So the warning
# is only armed once the counter has been seen to tick during a job, and waits at least twice the
# longest gap seen between ticks.
# Control commands (MeerK40t's Ruida driver): sent on 50200 like everything else, answered with ACK.
# name -> (bytes, states it is allowed in). Verified on an RDC6442G.
# Deliberately NOT here: D8 2A ("Home XY" in MeerK40t) reset/rebooted an RDC6442G, and the
# panel Frame key A5 53 00 is acknowledged but ignored on port 50200.
RUIDA_COMMANDS = {
    "pause":  (b"\xD8\x02", ("running",)),
    "resume": (b"\xD8\x03", ("paused",)),
    "stop":   (b"\xD8\x01", ("running", "paused", "moving", "held")),
}
RUIDA_ACK, RUIDA_NAK = 0xCC, 0xCF
SEND_WAIT = 1.0  # s to wait for the ACK of one command packet
SEND_BUDGET = 2 * SEND_WAIT  # one send plus the single resend after a NAK


def _swz(b, m):
    b ^= (b >> 7) & 0xFF
    b ^= (b << 7) & 0xFF
    b ^= (b >> 7) & 0xFF
    b ^= m
    return (b + 1) & 0xFF


def _unswz(b, m):
    b = (b - 1) & 0xFF
    b ^= m
    b ^= (b >> 7) & 0xFF
    b ^= (b << 7) & 0xFF
    b ^= (b >> 7) & 0xFF
    return b


_SWZ = {m: bytes(_swz(b, m) for b in range(256)) for m in RUIDA_MAGICS}
_UNSWZ = {m: bytes(_unswz(b, m) for b in range(256)) for m in RUIDA_MAGICS}


def ruida_swizzle(data, magic):
    return bytes(data).translate(_SWZ[magic])


def ruida_unswizzle(data, magic):
    return bytes(data).translate(_UNSWZ[magic])


def ruida_packet(payload, magic):
    sw = ruida_swizzle(payload, magic)
    return struct.pack(">H", sum(sw) & 0xFFFF) + sw


def ruida_read_request(addr):
    return bytes((0xDA, 0x00, (addr >> 7) & 0x7F, addr & 0x7F))


def decode35(b, signed=True):
    v = 0
    for x in b[:5]:
        v = (v << 7) | (x & 0x7F)
    if signed and v & (1 << 34):
        v -= 1 << 35
    return v


def encode35(v):
    v &= (1 << 35) - 1
    return bytes((v >> s) & 0x7F for s in (28, 21, 14, 7, 0))


def ruida_parse_reply(data, magic):
    """(addr, value) from a memory-read reply, or None."""
    d = ruida_unswizzle(data, magic)
    if len(d) >= 9 and d[0] == 0xDA and d[1] == 0x01:
        return ((d[2] & 0x7F) << 7) | (d[3] & 0x7F), decode35(d[4:9])
    return None


class RuidaUDP:
    """Request/reply over UDP. bind=(host, 40200) inside our own network namespace."""

    def __init__(self, laser_ip, bind=("", RUIDA_REPLY_PORT), port=RUIDA_PORT, timeout=0.3):
        self.addr = (laser_ip, port)
        self.timeout = timeout
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(bind)

    def close(self):
        self.sock.close()

    def read(self, addr, magic, timeout=None, tries=2):
        timeout = timeout or self.timeout
        req = ruida_read_request(addr)
        try:
            while True:  # drop anything stale
                self.sock.setblocking(False)
                self.sock.recv(2048)
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            pass
        self.sock.settimeout(timeout)
        for _ in range(tries):
            self.sock.sendto(ruida_packet(req, magic), self.addr)
            end = time.time() + timeout
            while time.time() < end:
                try:
                    self.sock.settimeout(max(0.01, end - time.time()))
                    data, src = self.sock.recvfrom(2048)
                except socket.timeout:
                    break
                if src[0] != self.addr[0]:
                    continue
                r = ruida_parse_reply(data, magic)
                if r and r[0] == addr:
                    return r[1]
        return None


def _ruida_send(self, payload, magic):
    """Send one command and wait for its 1-byte answer: "ack", "nak" or None (no answer).
    Never retried here: a command that may have run must not run twice."""
    try:
        while True:  # drop stale replies
            self.sock.setblocking(False)
            self.sock.recv(2048)
    except (BlockingIOError, InterruptedError, OSError):
        pass
    self.sock.sendto(ruida_packet(payload, magic), self.addr)
    end = time.time() + SEND_WAIT
    while time.time() < end:
        try:
            self.sock.settimeout(max(0.01, end - time.time()))
            data, src = self.sock.recvfrom(2048)
        except socket.timeout:
            break
        if src[0] != self.addr[0] or len(data) != 1:
            continue
        b = ruida_unswizzle(data, magic)[0]
        if b == RUIDA_ACK:
            return "ack"
        if b == RUIDA_NAK:
            return "nak"
    return None


RuidaUDP.send = _ruida_send


# ---- head moves: Go to origin and Frame, built the way LightBurn builds them.
# Recorded from LightBurn on an RDC6442G: laser power set to 0 first, speed with C9 02, then
# D9 10 00 <x> <y> rapid moves to absolute positions in µm (laser off).
FRAME_SPEED = 100.0      # mm/s, what LightBurn used for framing and Go to origin
# The controller keeps running D9 moves it already has after Stop (D8 01 is ACKed, the head goes
# on). So moves are fed a few at a time while watching the head: Stop then ends within about
# MOVES_AHEAD x MOVE_CHUNK.
MOVE_CHUNK = 50000       # µm: longer moves are split into pieces this long
MOVES_AHEAD = 2          # moves handed to the controller beyond the one the head has finished
ARRIVED = 500            # µm: "at" a target
JOG_SPEED_MAX = 300.0    # mm/s: jog / move-to speed limit
BED_MIN, BED_MAX = 50000, 3000000  # µm: a travel outside this is a bad read, not a bed size
MAX_COORD = 3000000      # µm: no laser bed is bigger than 3 m; anything beyond is garbage
POWER_OFF_ORIGIN = (b"\xC6\x01\x00\x00", b"\xC6\x21\x00\x00")  # as LightBurn's Go to origin
POWER_OFF_FRAME = (b"\xC6\x01\x00\x00", b"\xC6\x02\x00\x00", b"\xC6\x21\x00\x00", b"\xC6\x22\x00\x00")
_RUIDA_TOKEN = re.compile(rb"[\x80-\xff][\x00-\x7f]*")


# LightBurn's Home on an RDC6442G, recorded byte for byte: 100 mm/s, power 0, then one packet with
# D0 29 89 89 (meaning unknown) and a rapid move to 0, 0. Sent exactly like this, never rebuilt.
HOME_PACKETS = (bytes.fromhex("C9 02 00 00 06 0D 20"), bytes.fromhex("C6 01 00 00"), bytes.fromhex("C6 21 00 00"),
                bytes.fromhex("D0 29 89 89 D9 10 00 00 00 00 00 00 00 00 00 00 00"))


def ruida_speed(mm_s):
    return b"\xC9\x02" + encode35(int(round(mm_s * 1000)))


def ruida_rapid(x, y):
    x, y = int(round(x)), int(round(y))
    if not (0 <= x <= MAX_COORD and 0 <= y <= MAX_COORD):
        raise RuidaCommandError("position %.1f, %.1f mm is outside the machine" % (x / 1000.0, y / 1000.0))
    return b"\xD9\x10\x00" + encode35(x) + encode35(y)


def chunked(start, points, chunk=MOVE_CHUNK):
    """points with every segment (from start) longer than chunk split into equal pieces."""
    out, prev = [], start
    for p in points:
        d = ((p[0] - prev[0]) ** 2 + (p[1] - prev[1]) ** 2) ** 0.5
        n = max(1, int(-(-d // chunk)))
        for k in range(1, n):
            out.append((int(round(prev[0] + (p[0] - prev[0]) * k / n)), int(round(prev[1] + (p[1] - prev[1]) * k / n))))
        out.append(p)
        prev = p
    return out


def passed(head, targets):
    """Index of the last target the head has reached or gone past along the path, else -1."""
    hx, hy = head
    best = -1
    for k, (tx, ty) in enumerate(targets):
        if abs(hx - tx) <= ARRIVED and abs(hy - ty) <= ARRIVED:
            best = k
        elif k + 1 < len(targets):  # on the way from this target to the next one
            nx, ny = targets[k + 1]
            dx, dy = nx - tx, ny - ty
            L2 = dx * dx + dy * dy
            if L2:
                u = ((hx - tx) * dx + (hy - ty) * dy) / float(L2)
                off = abs((hx - tx) * dy - (hy - ty) * dx) / L2 ** 0.5
                if 0 < u < 1 and off <= ARRIVED:
                    best = k
    return best


def _moves(start, points):
    return [(ruida_rapid(*p), p) for p in chunked(start, points)]


def origin_packets(x, y, start=None):
    """[(packet, target or None)]; targets are waited for (paced) when sent."""
    moves = _moves(start, [(x, y)]) if start else [(ruida_rapid(x, y), (x, y))]
    return [(p, None) for p in [ruida_speed(FRAME_SPEED)] + list(POWER_OFF_ORIGIN)] + moves


def frame_packets(points, back):
    """Trace a closed outline at FRAME_SPEED with the laser at 0 power, then go back to `back`."""
    pts = list(points)
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    setup = [(p, None) for p in [ruida_speed(0)] + list(POWER_OFF_FRAME)]
    return (setup + _moves(back, pts[:1]) + [(ruida_speed(FRAME_SPEED), None)] + _moves(pts[0], pts[1:])
            + [(ruida_speed(0), None)] + _moves(pts[-1], [back]))


def path_seconds(points, speed=FRAME_SPEED):
    d = sum(((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5 for a, b in zip(points, points[1:]))
    return d / 1000.0 / speed


def _rel14(b):
    v = ((b[0] & 0x7F) << 7) | (b[1] & 0x7F)
    return v - 0x4000 if v >= 0x2000 else v


# LightBurn's Start From, as the job's reference point mode (D8 10 / 11 / 12; MeerK40t's names
# "machine zero", "anchor point", "current position"). Checked on an RDC6442G: Absolute Coords
# sends D8 10, Current Position D8 12.
JOB_PLACEMENT = {0x10: "absolute", 0x11: "origin", 0x12: "current"}


def job_coord(b):
    """A coordinate in a job file (µm). LightBurn writes negative ones as 32-bit two's complement
    inside the 35-bit field (-279.4 mm arrives as 4294687896), so read those as negative."""
    v = decode35(b)
    return v - (1 << 32) if (1 << 31) <= v < (1 << 32) else v


def ruida_job_geometry(data):
    """Cut endpoints of a job (µm), their bounds, and how it is placed.

    placement: "absolute" (Start From: Absolute Coords, the file's coordinates are bed positions),
    "current" (Current Position: relative to where the head is when it starts), "origin" (User
    Origin) or None. "absolute" is only True when the header's top-left (E7 03) and bottom-right
    (E7 07) are present and match the cuts and an absolute move comes before the first cut."""
    x = y = 0
    pts, header, abs_seen, abs_first, placement = set(), {}, False, None, None
    for m in _RUIDA_TOKEN.finditer(data):
        t = m.group()
        c, p = t[0], t[1:]
        nx = None
        if c == 0xD8 and p[:1] and p[0] in JOB_PLACEMENT and placement is None:
            placement = JOB_PLACEMENT[p[0]]
        elif c == 0x88 and len(p) >= 10:
            x, y, abs_seen = job_coord(p[:5]), job_coord(p[5:10]), True
        elif c == 0x89 and len(p) >= 4:
            x, y = x + _rel14(p), y + _rel14(p[2:])
        elif c == 0x8A and len(p) >= 2:
            x += _rel14(p)
        elif c == 0x8B and len(p) >= 2:
            y += _rel14(p)
        elif c == 0xA8 and len(p) >= 10:
            nx, ny, abs_seen = job_coord(p[:5]), job_coord(p[5:10]), True
        elif c == 0xA9 and len(p) >= 4:
            nx, ny = x + _rel14(p), y + _rel14(p[2:])
        elif c == 0xAA and len(p) >= 2:
            nx, ny = x + _rel14(p), y
        elif c == 0xAB and len(p) >= 2:
            nx, ny = x, y + _rel14(p)
        elif c == 0xE7 and len(p) >= 11 and p[0] in (0x03, 0x07):
            header[p[0]] = (job_coord(p[1:6]), job_coord(p[6:11]))
        if nx is not None:
            if abs_first is None:
                abs_first = abs_seen
            pts.add((x, y))
            pts.add((nx, ny))
            x, y = nx, ny
    if not pts:
        return {"points": pts, "bounds": None, "absolute": False, "placement": placement}
    xs, ys = [q[0] for q in pts], [q[1] for q in pts]
    bounds = (min(xs), min(ys), max(xs), max(ys))
    hb = (header[3] + header[7]) if 3 in header and 7 in header else None
    fits = bool(abs_first and hb and all(abs(a - b) <= 1000 for a, b in zip(hb, bounds)))
    if placement is None and fits:
        placement = "absolute"  # no D8 1x seen (older captures, other software): judge by the header
    absolute = fits and placement == "absolute"
    return {"points": pts, "bounds": bounds, "absolute": absolute,
            "placement": placement if placement != "absolute" or absolute else None}


def ruida_job_path(data):
    """The head's path through a job in order: [(x, y, cut)] in µm, cut=True when the laser
    fires on the way to that point. Same decoding as ruida_job_geometry."""
    x = y = 0
    path = []
    for m in _RUIDA_TOKEN.finditer(data):
        t = m.group()
        c, p = t[0], t[1:]
        nx, cut = None, False
        if c == 0x88 and len(p) >= 10:
            nx, ny = job_coord(p[:5]), job_coord(p[5:10])
        elif c == 0x89 and len(p) >= 4:
            nx, ny = x + _rel14(p), y + _rel14(p[2:])
        elif c == 0x8A and len(p) >= 2:
            nx, ny = x + _rel14(p), y
        elif c == 0x8B and len(p) >= 2:
            nx, ny = x, y + _rel14(p)
        elif c == 0xA8 and len(p) >= 10:
            nx, ny, cut = job_coord(p[:5]), job_coord(p[5:10]), True
        elif c == 0xA9 and len(p) >= 4:
            nx, ny, cut = x + _rel14(p), y + _rel14(p[2:]), True
        elif c == 0xAA and len(p) >= 2:
            nx, ny, cut = x + _rel14(p), y, True
        elif c == 0xAB and len(p) >= 2:
            nx, ny, cut = x, y + _rel14(p), True
        if nx is not None:
            if not path:
                path.append((x, y, False))
            path.append((nx, ny, cut))
            x, y = nx, ny
    return path


def convex_hull(points):
    """Monotone chain; counter-clockwise, first point not repeated."""
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def frame_outline(geo, kind):
    """Points of a box or rubber-band ("outline") frame for a job geometry."""
    if not geo["bounds"]:
        raise RuidaCommandError("the job has no cuts to frame")
    if geo.get("placement") == "origin":
        raise RuidaCommandError("jobs placed at the User Origin can't be framed from here yet")
    if not geo["absolute"] and geo.get("placement") != "current":
        raise RuidaCommandError("the job's position on the bed isn't known (LightBurn: Start From "
                                "\"Absolute Coords\" or \"Current Position\")")
    x0, y0, x1, y1 = geo["bounds"]
    if kind == "box":
        return [(x0, y0), (x0, y1), (x1, y1), (x1, y0), (x0, y0)]
    if kind == "outline":
        hull = convex_hull(geo["points"])
        return hull + hull[:1]
    raise RuidaCommandError("unknown frame type")


class NetNS:
    """Our own network namespace with a macvlan on eth0, so we can use port 40200
    without touching the one LightBurn's relay listens on."""

    CLONE_NEWNET = 0x40000000

    def __init__(self, name="lbcam", parent="eth0", link="lbcamlaser"):
        self.name, self.parent, self.link = name, parent, link
        self.ip = None

    def _ip(self, *args, check=True):
        r = subprocess.run(["ip"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=10)
        if check and r.returncode != 0:
            raise OSError((r.stderr or r.stdout).strip() or "ip %s failed" % " ".join(args))
        return r.stdout

    def setup(self, laser_ip):
        if os.geteuid() != 0:
            raise OSError("needs root")
        prefix = ".".join(laser_ip.split(".")[:3])
        want = os.environ.get("LBCAM_RUIDA_IP") or prefix + ".254"
        if self.name not in self._ip("netns", "list", check=False).split():
            self._ip("netns", "add", self.name)
        ns = ["netns", "exec", self.name, "ip"]
        have = subprocess.run(["ip"] + ns + ["-o", "-4", "addr", "show", "dev", self.link],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True).stdout
        if want + "/" not in have:
            subprocess.run(["ip"] + ns + ["link", "del", self.link], stderr=subprocess.DEVNULL)
            # created straight into the namespace so NetworkManager never sees it
            self._ip("link", "add", self.link, "link", self.parent, "netns", self.name, "type", "macvlan", "mode", "bridge")
            self._ip("netns", "exec", self.name, "ip", "addr", "add", want + "/24", "dev", self.link)
            self._ip("netns", "exec", self.name, "ip", "link", "set", self.link, "up")
            self._ip("netns", "exec", self.name, "ip", "link", "set", "lo", "up")
        self.ip = want

    home_fd = None

    def _setns(self, fd):
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.setns(fd, self.CLONE_NEWNET) != 0:
            raise OSError(ctypes.get_errno(), "setns failed")

    def enter(self):
        """Move the calling thread (only) into the namespace."""
        if self.home_fd is None:
            self.home_fd = os.open("/proc/thread-self/ns/net", os.O_RDONLY)
        fd = os.open("/var/run/netns/" + self.name, os.O_RDONLY)
        try:
            self._setns(fd)
        finally:
            os.close(fd)

    def leave(self):
        """Back to the normal namespace (needed to see eth0 when re-creating the link)."""
        if self.home_fd is not None:
            self._setns(self.home_fd)


class RuidaCommandError(Exception):
    pass


class Ruida:
    """Polls the controller's status in the background (read-only memory reads)."""

    def __init__(self, laser, enabled=None, transport_factory=None):
        self.laser = laser
        self.enabled = (os.environ.get("LBCAM_RUIDA", "1") != "0") if enabled is None else enabled
        self.transport_factory = transport_factory  # tests: (laser_ip) -> transport
        self.lock = threading.Lock()
        self.wanted_until = 0.0
        self.wake = threading.Event()
        self.state = {"available": False, "reason": "starting" if self.enabled else "turned off (LBCAM_RUIDA=0)"}
        self.values, self.raw = {}, {}
        self.magic = None
        self.job = None       # the run in progress: {"start", "count0", "progress"}
        self.last_job = None  # {"seconds", "ended", "result": finished|stopped, "progress"}
        self.recheck_until = 0.0
        self.first_u, self.u_moved = None, False
        self.last_pos, self.moved_at = None, 0.0
        self.held_since = None  # jog bits seen with the head still since then
        self.idle_pos = None  # (x, y) µm while last idle: where a Current Position job starts from
        self.cmd = None  # {"name", "payload", "who", "done": Event, "result"}
        self.scan_job = None  # {"start", "count", "done": Event, "result"}
        self.cmd_lock = threading.Lock()
        self.on_run_end = None  # (run dict) -> None, called when a job run ends (JobCapture)
        self.motion = None  # {"name", "build", "who", "done", "error", "result"}: Go to origin / Frame
        self.motion_until = 0.0  # Stop is allowed until then (the head may still be moving)
        self.laser_live, self.laser_gap = False, 0.0  # laser-on counter seen ticking during a job?
        self.jog_target = None  # last jog's target (µm), so quick taps add up
        self.updated = None
        self.ns = None
        # While a job runs and someone listens (the timelapse), X/Y are read many times a second
        # between the normal status polls. The rate halves by itself if replies start going missing.
        self.on_position = None  # (t, x_um, y_um) -> None
        self.pos_rate = POS_RATE
        self.pos_stats = {"reads": 0, "misses": 0, "ms": 0.0, "rate": POS_RATE, "slowed": 0}

    def want(self):
        """The dashboard is looking: poll fast for a while."""
        self.wanted_until = time.time() + 30
        self.wake.set()

    def start(self):
        if self.enabled:
            threading.Thread(target=self.run, daemon=True).start()

    # ---- polling
    def _transport(self, laser_ip):
        if self.transport_factory:
            return self.transport_factory(laser_ip)
        direct = os.environ.get("LBCAM_RUIDA_DIRECT")  # development: host:port of an emulator
        if direct:
            host, _, port = direct.rpartition(":")
            return RuidaUDP(host, bind=("", 0), port=int(port))
        if self.ns is None:
            self.ns = NetNS(parent=self.laser.iface)
        self.ns.leave()
        self.ns.setup(laser_ip)
        self.ns.enter()  # this thread lives in the namespace from now on
        return RuidaUDP(laser_ip)

    def run(self):
        transport, laser_ip, fails, slow_at = None, None, 0, 0.0
        while True:
            ip = self.laser.bridge_config()["laser_ip"]
            try:
                if transport is None or ip != laser_ip:
                    if transport:
                        transport.close()
                    transport, laser_ip, self.magic = self._transport(ip), ip, None
                link = self.laser.link()[1]
                if link and self.cmd:
                    self._do_command(transport)
                if link and self.motion:
                    self._do_motion(transport)
                if link and self.scan_job:
                    self._do_scan(transport)
                if not link:
                    self._set(False, "no Ethernet link")
                elif self.poll_once(transport, slow=time.time() >= slow_at):
                    fails = 0
                    if time.time() >= slow_at:
                        slow_at = time.time() + 60
                else:
                    fails += 1
                    self._set(False, "controller doesn't answer status reads" if self.magic is None
                              else "no reply from controller")
                    if fails >= 3:
                        self.magic = None
            except Exception as e:  # setup problems: report and retry later
                transport = None
                self._set(False, "can't open a reader: %s" % e)
                self.wake.wait(60)
                self.wake.clear()
                continue
            fast = time.time() < self.wanted_until or self._running()
            if fast and link and self.on_position and self._running() and self.magic is not None:
                self._fast_positions(transport, 2.0)
                continue
            self.wake.wait(2 if fast else 20)
            self.wake.clear()

    def _fast_positions(self, t, seconds):
        """Read only X and Y, POS_RATE times a second, until the next status poll is due."""
        end, st, win = time.time() + seconds, self.pos_stats, [0, 0]
        while time.time() < end and not (self.cmd or self.motion or self.scan_job):
            t0 = time.time()
            x = t.read(0x0221, self.magic, timeout=0.08, tries=1)
            y = t.read(0x0231, self.magic, timeout=0.08, tries=1) if x is not None else None
            t1 = time.time()
            st["reads"] += 1
            win[0] += 1
            if x is None or y is None:
                st["misses"] += 1
                win[1] += 1
            else:
                st["ms"] = round(0.9 * st["ms"] + 0.1 * (t1 - t0) * 1000, 2) if st["reads"] > 1 else round((t1 - t0) * 1000, 2)
                cb = self.on_position
                if cb:
                    try:
                        cb((t0 + t1) / 2, x, y)
                    except Exception as e:  # noqa: BLE001 - never stop the poller
                        log("position listener:", e)
            if win[0] >= 40:  # judge every 40 reads
                if win[1] > 4 and self.pos_rate > POS_RATE_MIN:
                    self.pos_rate = max(POS_RATE_MIN, self.pos_rate / 2)
                    st["slowed"] += 1
                    log("controller missed %d of %d position reads - slowing to %.0f/s" % (win[1], win[0], self.pos_rate))
                win[0] = win[1] = 0
            st["rate"] = self.pos_rate
            time.sleep(max(0.0, 1.0 / self.pos_rate - (time.time() - t0)))

    # ---- control commands
    def command(self, name, who="?", timeout=5.0):
        """Run a control command from the dashboard. Raises RuidaCommandError with a reason."""
        if name not in RUIDA_COMMANDS:
            raise RuidaCommandError("unknown command")
        payload, allowed = RUIDA_COMMANDS[name]
        with self.lock:
            available, state = self.state.get("available"), self.values.get("state")
        if not self.enabled or not available or self.magic is None:
            raise RuidaCommandError("the controller isn't connected")
        if state not in allowed and not (name == "stop" and self.motion_busy()):  # incl. a move still queued
            raise RuidaCommandError("can't %s while the laser is %s" % (name, state or "unknown"))
        job = {"name": name, "payload": payload, "who": who, "done": threading.Event(), "result": None,
               "sent": False}
        with self.cmd_lock:
            if self.cmd:
                raise RuidaCommandError("another command is still being sent")
            if name == "stop" and self.motion and not self.motion.get("started"):
                self.motion["cancel"] = True  # a frame/move not started yet must not run after the Stop
            self.cmd = job
        self.wake.set()
        if not job["done"].wait(timeout):
            with self.cmd_lock:  # the worker sets "sent" under this lock, so this check is final
                if not job["sent"]:
                    if self.cmd is job:
                        self.cmd = None
                    raise RuidaCommandError("the Bridge couldn't send it in time (it was not sent)")
            # Already on the wire: its answer is due within SEND_BUDGET. Never report "failed" for
            # a command that may have run.
            if not job["done"].wait(SEND_BUDGET + 1):
                raise RuidaCommandError("it was sent but the result is unknown - check the machine")
        if job["result"] != "ack":
            raise RuidaCommandError("the laser didn't confirm it (%s) - check the machine"
                                    % (job["result"] or "no answer"))
        return True

    def _service_command(self, transport):
        """Called between reads, so a command (Stop!) never waits behind a whole poll or scan."""
        if self.cmd and not self.cmd["sent"]:
            self._do_command(transport)

    # ---- head moves (Go to origin, Frame): a list of packets, built in the worker from fresh reads
    def move(self, name, build, who="?", timeout=30.0, jog=False):
        """build(transport, magic) -> (packets, seconds the move takes). Idle only. Raises
        RuidaCommandError with a reason; returns {"packets", "sent", "seconds"}."""
        with self.lock:
            available, state = self.state.get("available"), self.values.get("state")
        if not self.enabled or not available or self.magic is None:
            raise RuidaCommandError("the controller isn't connected")
        own_move = jog and state == "moving" and time.time() < self.motion_until  # a jog still going
        if state != "idle" and not own_move:
            raise RuidaCommandError("only while the laser is idle (it is %s)" % (state or "unknown"))
        job = {"name": name, "build": build, "who": who, "done": threading.Event(), "error": None, "result": None}
        with self.cmd_lock:
            if self.motion or self.cmd or self.scan_job:
                raise RuidaCommandError("busy, try again in a moment")
            self.motion = job
        self.wake.set()
        if not job["done"].wait(timeout):
            raise RuidaCommandError("the Bridge couldn't finish sending it in time - check the machine")
        if job["error"]:
            raise RuidaCommandError(job["error"])
        return job["result"]

    def motion_busy(self):
        return bool(self.motion) or time.time() < self.motion_until

    def _do_motion(self, t):
        job = self.motion
        if job["name"] not in ("jog", "move to"):
            self.jog_target = None
        packets, seconds, sent = [], 0.0, 0
        with self.cmd_lock:
            job["started"] = True
            cancelled = job.get("cancel")
        if cancelled:
            job["error"] = "cancelled by stop before it started"
        else:
            try:
                packets, seconds = job["build"](t, self.magic)
            except RuidaCommandError as e:
                job["error"] = str(e)
        if packets:
            self.motion_until = time.time() + 10 + seconds  # Stop stays allowed while it moves
        pending = []  # targets of moves handed to the controller and not reached yet
        for i, (pkt, target) in enumerate(packets):
            if target is not None:
                err = self._wait_for_room(t, pending)
                if err:
                    job["error"] = err % (i, len(packets))
                    break
            if self.cmd and not self.cmd["sent"]:  # Stop (or Pause) arrived: don't send the rest
                job["error"] = "interrupted by %s after %d of %d parts" % (self.cmd["name"], i, len(packets))
                self._do_command(t)
                break
            try:
                res = t.send(pkt, self.magic)
                if res == "nak":  # checksum rejected: it did not run, safe to send once more
                    res = t.send(pkt, self.magic)
            except OSError as e:
                res = "error: %s" % e
            if res != "ack":
                job["error"] = ("the laser didn't confirm part %d of %d (%s) - check the machine"
                                % (i + 1, len(packets), res or "no answer"))
                break
            sent += 1
            if target is not None:
                pending.append(target)
        job["result"] = {"packets": len(packets), "sent": sent, "seconds": round(seconds, 1)}
        log("laser %s from %s: %d/%d parts sent%s" % (job["name"], job["who"], sent, len(packets),
                                                      " - " + job["error"] if job["error"] else ""))
        with self.cmd_lock:
            self.motion = None
        job["done"].set()
        self.want()

    def _wait_for_room(self, t, pending):
        """Wait until at most MOVES_AHEAD - 1 sent moves are unfinished, watching the head.
        Returns None, or an error format (with %d of %d) if Stop arrived or the head is stuck."""
        last, last_change = None, time.time()
        while len(pending) >= MOVES_AHEAD:
            if self.cmd and not self.cmd["sent"]:
                name = self.cmd["name"]
                self._do_command(t)
                return "interrupted by " + name + " after %d of %d parts"
            x, y = t.read(0x0221, self.magic), t.read(0x0231, self.magic)
            if x is not None and y is not None:
                with self.lock:  # keep the dashboard's head marker moving
                    self.raw["x"], self.raw["y"] = x, y
                if (x, y) != last:
                    last, last_change = (x, y), time.time()
                k = passed((x, y), pending)
                if k >= 0:  # polls can miss the head at a target, so also count it as passed
                    del pending[:k + 1]  # once the head is at a later one or on the way there
                    continue
            if time.time() - last_change > 5:  # not moving and not there
                return "the head stopped short of the frame after %d of %d parts - check the machine"
            time.sleep(0.03)
        return None

    @staticmethod
    def _read_all(t, magic, addrs):
        vals = [t.read(a, magic) for a in addrs]
        if any(v is None for v in vals):
            raise RuidaCommandError("couldn't read the controller's position - try again")
        return vals

    def go_to_origin(self, who="?"):
        def build(t, magic):
            ox, oy, ox2, oy2, cx, cy = self._read_all(t, magic, (0x0224, 0x0234, 0x0229, 0x0239, 0x0221, 0x0231))
            if (ox, oy) != (ox2, oy2):
                raise RuidaCommandError("the controller's two origin values disagree (%.1f, %.1f vs %.1f, %.1f mm)"
                                        " - not moving" % (ox / 1000.0, oy / 1000.0, ox2 / 1000.0, oy2 / 1000.0))
            return origin_packets(ox, oy, (cx, cy)), path_seconds([(cx, cy), (ox, oy)])
        return self.move("go to origin", build, who)

    def _bed(self, t, magic):
        bx, by = self._read_all(t, magic, (0x0026, 0x0036))
        if not (BED_MIN <= bx <= BED_MAX and BED_MIN <= by <= BED_MAX):
            raise RuidaCommandError("couldn't read a sensible bed size from the controller (%s x %s)" % (bx, by))
        return bx, by

    def jog(self, dx=0.0, dy=0.0, x=None, y=None, speed=FRAME_SPEED, who="?"):
        """Laser-off move by (dx, dy) mm, or to (x, y) mm when given. Jogs stop at the bed's edge;
        a move-to outside the bed is refused. Repeated jogs while one is still moving stack up."""
        speed = max(1.0, min(float(speed), JOG_SPEED_MAX))
        absolute = x is not None or y is not None

        def build(t, magic):
            bx, by = self._bed(t, magic)
            cx, cy = self._read_all(t, magic, (0x0221, 0x0231))
            # stack on the previous jog's target while that move is still going
            base = self.jog_target if (self.jog_target and time.time() < self.motion_until) else (cx, cy)
            if absolute:
                tx = int(round(float(x if x is not None else base[0] / 1000.0) * 1000))
                ty = int(round(float(y if y is not None else base[1] / 1000.0) * 1000))
                if not (0 <= tx <= bx and 0 <= ty <= by):
                    raise RuidaCommandError("%.1f, %.1f mm is outside the bed (0-%.0f x 0-%.0f mm)"
                                            % (tx / 1000.0, ty / 1000.0, bx / 1000.0, by / 1000.0))
            else:
                tx = min(max(int(round(base[0] + float(dx) * 1000)), 0), bx)
                ty = min(max(int(round(base[1] + float(dy) * 1000)), 0), by)
                if (tx, ty) == tuple(base):
                    raise RuidaCommandError("already at the edge of the bed")
            self.jog_target = (tx, ty)
            setup = [(p, None) for p in [ruida_speed(speed)] + list(POWER_OFF_ORIGIN)]
            return setup + _moves(base, [(tx, ty)]), path_seconds([base, (tx, ty)], speed)
        return self.move("move to" if absolute else "jog", build, who, jog=True)

    def home(self, who="?"):
        def build(t, magic):
            cx, cy = self._read_all(t, magic, (0x0221, 0x0231))
            return [(p, None) for p in HOME_PACKETS], path_seconds([(cx, cy), (0, 0)])
        return self.move("home", build, who)

    def frame(self, outline, who="?", label="frame", from_head=False):
        """Trace outline (µm points) and return to where the head was. from_head: the outline is
        relative to the head (a Current Position job), and must stay on the bed."""
        def build(t, magic):
            cx, cy = self._read_all(t, magic, (0x0221, 0x0231))
            pts_out = list(outline)
            if from_head:
                bx, by = self._bed(t, magic)
                pts_out = [(cx + x, cy + y) for x, y in outline]
                xs, ys = [q[0] for q in pts_out], [q[1] for q in pts_out]
                if min(xs) < 0 or min(ys) < 0 or max(xs) > bx or max(ys) > by:
                    raise RuidaCommandError(
                        "from where the head is (%.1f, %.1f mm) the job would go off the bed "
                        "(%.1f-%.1f x %.1f-%.1f mm on a %.0f x %.0f mm bed)"
                        % (cx / 1000, cy / 1000, min(xs) / 1000, max(xs) / 1000, min(ys) / 1000,
                           max(ys) / 1000, bx / 1000, by / 1000))
            outline_here = pts_out
            pts = [(cx, cy)] + outline_here + [(cx, cy)]
            return frame_packets(outline_here, (cx, cy)), path_seconds(pts)
        return self.move(label, build, who)

    # ---- diagnostics: read a range of controller memory (read-only, same reads as status)
    SCAN_MAX = 512           # ~30 s worst case at 0.06 s per address
    SCAN_STATUS_EVERY = 64   # re-read the status this often and stop if the laser got busy

    def scan(self, start, count, who="?"):
        """{address: value} for every address in range that answers. Only while idle."""
        count = max(1, min(int(count), self.SCAN_MAX))
        start = max(0, min(int(start), 0x3FFF))
        count = min(count, 0x4000 - start)
        with self.lock:
            available, state = self.state.get("available"), self.values.get("state")
        if not self.enabled or not available or self.magic is None:
            raise RuidaCommandError("the controller isn't connected")
        if state not in ("idle", None):
            raise RuidaCommandError("only while the laser is idle (it is %s)" % state)
        job = {"start": start, "count": count, "who": who, "done": threading.Event(), "result": None}
        with self.cmd_lock:
            if self.scan_job or self.cmd:
                raise RuidaCommandError("busy, try again in a moment")
            self.scan_job = job
        self.wake.set()
        if not job["done"].wait(10 + count * 0.12):
            raise RuidaCommandError("scan timed out")
        return job["result"]

    def _do_scan(self, transport):
        job = self.scan_job
        t0, out, missing, aborted = time.time(), {}, 0, None
        for i, addr in enumerate(range(job["start"], job["start"] + job["count"])):
            self._service_command(transport)
            if i and i % self.SCAN_STATUS_EVERY == 0:
                st = transport.read(0x0200, self.magic, timeout=0.2, tries=1)
                if st is not None and st & STATUS_BUSY:
                    aborted = "the laser became busy"
                    break
            v = transport.read(addr, self.magic, timeout=0.06, tries=1)
            if v is None:
                missing += 1
            else:
                out["0x%04X" % addr] = v
        job["result"] = {"start": "0x%04X" % job["start"], "count": job["count"], "answered": len(out),
                         "missing": missing, "seconds": round(time.time() - t0, 1), "values": out}
        if aborted:
            job["result"]["aborted"] = aborted
        log("controller memory scan 0x%04X+%d from %s: %d answered in %.1fs%s"
            % (job["start"], job["count"], job["who"], len(out), time.time() - t0,
               " (stopped: %s)" % aborted if aborted else ""))
        with self.cmd_lock:
            self.scan_job = None
        job["done"].set()
        if aborted:
            self.want()

    def _do_command(self, transport):
        with self.cmd_lock:
            job = self.cmd
            if not job or job["sent"]:
                return
            job["sent"] = True  # from here on the command may run: command() must not call it failed
        try:
            res = transport.send(job["payload"], self.magic)
            if res == "nak":  # checksum rejected: it did not run, safe to send once more
                res = transport.send(job["payload"], self.magic)
        except OSError as e:
            res = "error: %s" % e
        job["result"] = res
        log("laser command: %s from %s -> %s" % (job["name"], job["who"], res or "no answer"))
        with self.cmd_lock:
            self.cmd = None
        job["done"].set()
        self.want()  # poll fast so the dashboard shows the result

    def _detect_magic(self, t):
        for m in ((self.magic,) if self.magic else RUIDA_MAGICS):
            v = t.read(0x02FE, m)
            if v is not None:
                return m, v
        return None, None

    def poll_once(self, t, slow=True):
        if self.magic is None:
            m, card = self._detect_magic(t)
            if m is None:
                return False
            self.magic = m
            self.raw["card_id"] = card
            slow = True
        got = {}
        for addr in MEM_FAST + (MEM_SLOW if slow else ()):
            self._service_command(t)
            v = t.read(addr, self.magic)
            if v is None and addr == 0x0200:
                return False
            if v is not None:
                got[MEM[addr]] = v
        with self.lock:
            self.raw.update(got)
            self._interpret()
            self.updated = time.time()
            self.state = {"available": True, "reason": ""}
        return True

    def _set(self, ok, reason):
        with self.lock:
            self.state = {"available": ok, "reason": reason}

    def _running(self):
        return bool(self.values.get("running"))

    @property
    def job_started(self):
        return self.job["start"] if self.job else None

    def _interpret(self):
        r, v, now = self.raw, {}, time.time()
        tot, prog = r.get("file_total"), r.get("file_progress")
        progress = (round(100.0 * prog / tot, 1)
                    if tot and 0 < tot < FILE_TOTAL_UNKNOWN and prog is not None and 0 <= prog <= tot else None)
        count = r.get("work_count")
        lt = r.get("laser_time")
        st = r.get("status")
        if st is not None:
            busy = bool(st & STATUS_BUSY)
            has_file = bool(tot) and 0 < tot < FILE_TOTAL_UNKNOWN
            running = busy and not (st & STATUS_MANUAL) and has_file
            paused = running and bool(st & STATUS_PAUSED)
            # jogging from the panel doesn't touch the status bits at all, so also watch the position
            pos = tuple(r.get(k) for k in ("x", "y", "z", "u"))
            if self.last_pos and any(a is not None and b is not None and abs(a - b) > 50  # µm
                                     for a, b in zip(pos, self.last_pos)):
                self.moved_at = now
            self.last_pos = pos
            jog_bits = busy and bool(st & STATUS_MANUAL) and bool(st & STATUS_PAUSED)
            if not jog_bits or running or now - self.moved_at < HELD_AFTER or self.motion_busy():
                self.held_since = None
            elif self.held_since is None:
                self.held_since = now
            held = self.held_since is not None and now - self.held_since >= HELD_AFTER
            if held and not self.values.get("held"):
                log("laser held by the controller: machine protected (door open or water fault?)")
            moving = not running and not held and (busy or now - self.moved_at < MOVING_HOLD)
            v["running"], v["paused"], v["moving"], v["held"] = running, paused, moving, held
            v["state"] = ("paused" if paused else "running" if running else "held" if held
                          else "moving" if moving else "idle")
            if v["state"] == "idle" and None not in pos[:2]:
                self.idle_pos = pos[:2]
            if running:
                if not self.job:
                    self.job = {"start": now, "count0": count, "progress": None, "ref": self.idle_pos,
                                "laser0": lt, "run_s": 0.0, "tick": now, "fired": False, "lt_last": lt,
                                "lt_at": None}
                job = self.job
                if progress is not None:
                    job["progress"] = progress
                if not paused:
                    job["run_s"] += now - job["tick"]
                job["tick"] = now
                if job["laser0"] is None:
                    job["laser0"] = job["lt_last"] = lt
                elif lt is not None and lt > job["laser0"]:
                    job["fired"] = True
                if lt is not None and job["lt_last"] is not None and lt > job["lt_last"]:
                    if job["lt_at"] is not None:  # gap between two ticks while running
                        self.laser_gap = max(self.laser_gap, job["run_s"] - job["lt_at"])
                    job["lt_at"], job["lt_last"] = job["run_s"], lt
                    self.laser_live = True  # this controller updates the counter during jobs
            elif self.job:
                self._job_ended(self.job, now, count)
                self.job = None
        # the job counter can tick up a moment after the status goes idle
        lj = self.last_job
        if lj and lj["result"] == "stopped" and now < self.recheck_until and self._counted(lj.get("count0"), count):
            lj["result"], lj["progress"] = "finished", 100.0
            if self.on_run_end:
                try:
                    self.on_run_end(lj)  # replaces the "stopped" entry in the job history
                except Exception as e:
                    log("job history: %s" % e)
        v["elapsed"] = round(now - self.job["start"]) if self.job else None
        ref = self.job and self.job.get("ref")
        v["job_ref"] = {"x": ref[0] / 1000.0, "y": ref[1] / 1000.0} if ref else None  # head at the start
        j = self.job
        v["not_firing"] = bool(j and self.laser_live and not j["fired"] and j["laser0"] is not None
                               and j["run_s"] >= max(NOT_FIRING_AFTER, 2 * self.laser_gap))
        v["laser_counter_live"] = self.laser_live
        if v["not_firing"] and not j.get("warned"):
            j["warned"] = True
            log("laser job has run %ds without firing - alarm on the panel?" % j["run_s"])
        v["progress"] = progress if self.job else None
        v["position"] = {k: round(r[k] / 1000.0, 2) for k in ("x", "y", "z", "u") if k in r}
        if r.get("origin_x") is not None and (r.get("origin_x"), r.get("origin_y")) == (r.get("origin_x2"), r.get("origin_y2")):
            v["origin"] = {"x": round(r["origin_x"] / 1000.0, 2), "y": round(r["origin_y"] / 1000.0, 2)}
        v["motion"] = self.motion_busy()
        if r.get("bed_x") and BED_MIN <= r["bed_x"] <= BED_MAX and BED_MIN <= (r.get("bed_y") or 0) <= BED_MAX:
            v["bed"] = {"x": round(r["bed_x"] / 1000.0, 1), "y": round(r["bed_y"] / 1000.0, 1)}
        # U often reads a fixed value on machines without a rotary: show it once it has moved
        if "u" in r:
            self.first_u = r["u"] if self.first_u is None else self.first_u
            self.u_moved = self.u_moved or r["u"] != self.first_u
        v["axes"] = ["x", "y", "z"] + (["u"] if self.u_moved else [])
        v["counters"] = {k: r[k] for k in ("open_time", "work_time", "laser_time", "work_count",
                                             "doc_count", "prev_work_time") if k in r}
        cid = r.get("card_id")
        if cid is not None:
            v["model"] = RUIDA_MODELS.get(cid & 0xFFFFFFFF, "Ruida (card %08X)" % (cid & 0xFFFFFFFF))
        self.values = v

    @staticmethod
    def _counted(before, after):
        return before is not None and after is not None and after > before

    def _job_ended(self, job, now, count):
        last = job["progress"]
        if self._counted(job["count0"], count) or (last is not None and last >= 98):
            result = "finished"
        elif last is None:
            return  # no job file progress at all: framing or a move, not a job
        else:
            result = "stopped"
        self.last_job = {"start": job["start"], "seconds": round(now - job["start"]), "ended": now,
                         "result": result, "progress": 100.0 if result == "finished" else last,
                         "count0": job["count0"]}
        if self.on_run_end:
            try:
                self.on_run_end(self.last_job)
            except Exception as e:  # never break status polling over the job history
                log("job history: %s" % e)
        self.recheck_until = now + 15
        log("laser job %s after %ds%s" % (result, self.last_job["seconds"],
                                          "" if result == "finished" else " at %.0f%%" % last))

    def status(self):
        with self.lock:
            out = dict(self.state)
            out.update(self.values)
            out["last_job"] = self.last_job
            out["updated"] = self.updated
            out["magic"] = "0x%02X" % self.magic if self.magic else None
            out["raw"] = dict(self.raw)
            return out


# ================================================================== job capture
# LightBurn's relay sends each job to the controller over eth0 (UDP port 50200). We copy those
# packets from a packet socket, passively: nothing is ever sent, so neither the relay nor the
# laser can be disturbed. Jobs are stored as the plain (unswizzled) Ruida byte stream; the
# dashboard decodes and draws them.
ETH_P_ALL = 0x0003  # all protocols: a socket bound to IPv4 only never sees frames this host sends
JOB_EOF = 0xD7           # Ruida "end of file"
JOB_GAP = 10.0           # s without job data that also ends a job (no EOF seen)
JOB_KEEP = 10            # jobs kept on disk
JOB_MAX_BYTES = 32 << 20  # bigger than this: not kept
JOB_CUT_BYTES = (0xA8, 0xA9, 0xAA, 0xAB)  # cut abs / rel / rel x / rel y
RUN_MATCH_BEFORE = 600.0  # a run belongs to the job captured up to this long before it started
JOB_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")


def parse_udp_frame(frame):
    """(src_ip, src_port, dst_ip, dst_port, payload) of an Ethernet/IPv4/UDP frame, else None."""
    if len(frame) < 42 or frame[12:14] != b"\x08\x00":
        return None
    ip = frame[14:]
    if ip[0] >> 4 != 4 or ip[9] != 17:
        return None
    ihl = (ip[0] & 0x0F) * 4
    if struct.unpack(">H", ip[6:8])[0] & 0x3FFF:  # a fragment (more-fragments flag or offset)
        return None
    total = struct.unpack(">H", ip[2:4])[0]
    udp = ip[ihl:total]
    if len(udp) < 8:
        return None
    sport, dport, ulen = struct.unpack(">HHH", udp[:6])
    return socket.inet_ntoa(ip[12:16]), sport, socket.inet_ntoa(ip[16:20]), dport, bytes(udp[8:ulen])


def job_cuts(data):
    """Number of cut commands. Ruida parameter bytes are 7-bit, so any of these bytes is a command."""
    return sum(data.count(bytes((c,))) for c in JOB_CUT_BYTES)


class JobStore:
    """The last JOB_KEEP captured jobs: <id>.rd files plus index.json."""

    def __init__(self, path, keep=JOB_KEEP):
        self.path, self.keep = path, keep
        self.lock = threading.Lock()
        os.makedirs(path, exist_ok=True)
        self.index = self._load()
        self.unmatched = []  # runs that started while their job was still being captured

    def _file(self, jid):
        return os.path.join(self.path, jid + ".rd")

    def _load(self):
        try:
            with open(os.path.join(self.path, "index.json")) as f:
                idx = json.load(f)
            idx = [j for j in idx if JOB_ID_RE.match(str(j.get("id"))) and os.path.isfile(self._file(j["id"]))]
        except (OSError, ValueError, AttributeError, TypeError):
            idx = []
        # A power cut between storing a job and saving the index (or a lost index) leaves .rd
        # files the index doesn't list: add them back with what the file itself tells us.
        known = {j["id"] for j in idx}
        found = []
        try:
            names = sorted(os.listdir(self.path))
        except OSError:
            names = []
        for name in names:
            if name.endswith(".tmp"):  # half-written by a save the power cut stopped
                try:
                    os.unlink(os.path.join(self.path, name))
                except OSError:
                    pass
                continue
            jid = name[:-3]
            if name.endswith(".rd") and JOB_ID_RE.match(jid) and jid not in known:
                entry = self._recover(jid)
                if entry:
                    found.append(entry)
                else:  # torn by a power cut (jobs without cuts are never stored)
                    try:
                        os.unlink(self._file(jid))
                    except OSError:
                        pass
        if found:
            log("jobs: recovered %d job(s) missing from the index" % len(found))
            idx = sorted(idx + found, key=lambda j: j["id"])[-self.keep:]
            keep = {j["id"] for j in idx}
            for j in found:
                if j["id"] not in keep:
                    try:
                        os.unlink(self._file(j["id"]))
                    except OSError:
                        pass
        for j in idx:  # captured by an older version: work out the placement now
            if "placement" not in j:
                try:
                    with open(self._file(j["id"]), "rb") as f:
                        geo = ruida_job_geometry(f.read())
                    j.update(absolute=geo["absolute"], placement=geo["placement"],
                             bounds=list(geo["bounds"]) if geo["bounds"] else None)
                except OSError:
                    pass
        return idx

    def _recover(self, jid):
        """An index entry rebuilt from a job file alone (run history is lost), or None if unusable."""
        try:
            with open(self._file(jid), "rb") as f:
                data = f.read()
            start = time.mktime(time.strptime(jid[:15], "%Y%m%d-%H%M%S"))
            end = os.path.getmtime(self._file(jid))
        except (OSError, ValueError, OverflowError):
            return None
        try:
            if not job_cuts(data):
                return None
            geo = ruida_job_geometry(data)
        except Exception:  # noqa: BLE001 - a torn file is skipped, not fatal
            return None
        return {"id": jid, "start": start, "end": max(start, end), "bytes": len(data), "cuts": job_cuts(data),
                "complete": data.endswith(bytes((JOB_EOF,))), "runs": [], "absolute": geo["absolute"],
                "placement": geo["placement"], "bounds": list(geo["bounds"]) if geo["bounds"] else None}

    def _save(self):
        write_durable(os.path.join(self.path, "index.json"), json.dumps(self.index))

    def add(self, data, start, end, complete):
        jid = time.strftime("%Y%m%d-%H%M%S", time.localtime(start)) + "-" + hashlib.sha1(data).hexdigest()[:6]
        geo = ruida_job_geometry(data)
        entry = {"id": jid, "start": start, "end": end, "bytes": len(data), "cuts": job_cuts(data),
                 "complete": complete, "runs": [], "absolute": geo["absolute"],
                 "placement": geo["placement"], "bounds": list(geo["bounds"]) if geo["bounds"] else None}
        with self.lock:
            write_durable(self._file(jid), data)  # on disk before the index lists it
            self.index = [j for j in self.index if j["id"] != jid] + [entry]
            for run in list(self.unmatched):
                if self._matches(entry, run):
                    entry["runs"].append(run)
                    self.unmatched.remove(run)
            for old in self.index[:-self.keep]:
                try:
                    os.unlink(self._file(old["id"]))
                except OSError:
                    pass
            self.index = self.index[-self.keep:]
            self._save()
        return jid

    @staticmethod
    def _matches(job, run):
        return run["start"] - RUN_MATCH_BEFORE <= job["start"] <= run["start"] + 5

    def match(self, run_start):
        """Id of the job a run that started at run_start is most likely running, else None."""
        with self.lock:
            for j in reversed(self.index):
                if self._matches(j, {"start": run_start}):
                    return j["id"]
        return None

    def attach_run(self, run, capturing_since=None):
        """Record how a run ended on the job it ran. A job still being captured gets it when stored."""
        run = {k: run.get(k) for k in ("start", "seconds", "result", "progress")}
        with self.lock:
            if capturing_since is not None and capturing_since <= run["start"] + 5:
                self.unmatched = [r for r in self.unmatched if r["start"] != run["start"]][-5:] + [run]
                return
            for j in reversed(self.index):
                if self._matches(j, run):
                    runs = [r for r in j.get("runs", []) if r["start"] != run["start"]]  # a correction
                    j["runs"] = runs[-9:] + [run]
                    self._save()
                    return

    def list(self):
        with self.lock:
            return [dict(j) for j in reversed(self.index)]

    def read(self, jid):
        if not JOB_ID_RE.match(jid):
            return None
        with self.lock:
            if not any(j["id"] == jid for j in self.index):
                return None
            try:
                with open(self._file(jid), "rb") as f:
                    return f.read()
            except OSError:
                return None

    def clear(self):
        with self.lock:
            for j in self.index:
                try:
                    os.unlink(self._file(j["id"]))
                except OSError:
                    pass
            self.index, self.unmatched = [], []
            self._save()


class JobAssembler:
    """Turns the relay's packets into job files.

    A packet is kept once the controller ACKs it (or the next, different packet goes out);
    a resend of the same packet replaces it, a NAK drops it. LightBurn's own status polls
    (single DA 00 reads) are left out. A job ends at Ruida's EOF byte, or after JOB_GAP s
    of silence. Streams without a single cut (framing, jogging) aren't kept.
    """

    def __init__(self, store, magic_fn, clock=time.time):
        self.store, self.magic_fn, self.clock = store, magic_fn, clock
        self.on_start = None  # () -> None: LightBurn started sending a job
        self.lock = threading.Lock()
        self.pending = None
        self.buf, self.started, self.last = bytearray(), None, None
        self.stats = {"packets": 0, "replies": 0, "bad_checksum": 0, "no_magic": 0, "resent": 0, "nak": 0,
                      "jobs": 0, "ignored": 0}

    def to_controller(self, payload):
        if len(payload) < 3:
            return
        body = payload[2:]
        if struct.unpack(">H", payload[:2])[0] != sum(body) & 0xFFFF:
            self.stats["bad_checksum"] += 1
            return
        magic = self.magic_fn()
        if magic is None:  # not known until the status reader has talked to the controller
            self.stats["no_magic"] += 1
            return
        d = ruida_unswizzle(body, magic)
        with self.lock:
            self.stats["packets"] += 1
            if self.pending is not None:
                if d == self.pending:
                    self.stats["resent"] += 1
                    return
                self._commit()
            self.pending = d

    def from_controller(self, payload):
        magic = self.magic_fn()
        if magic is None or not payload:
            return
        with self.lock:
            self.stats["replies"] += 1
            if self.pending is None:
                return
            if len(payload) == 1 and ruida_unswizzle(payload, magic)[0] == RUIDA_NAK:
                self.stats["nak"] += 1
                self.pending = None  # rejected: LightBurn sends it again
            else:  # ACK, or the answer to a read
                self._commit()

    def _commit(self):
        d, self.pending = self.pending, None
        if len(d) == 4 and d[:2] == b"\xDA\x00":
            return  # status poll
        now = self.clock()
        if not self.buf:
            self.started = now
            if self.on_start:
                try:
                    self.on_start()
                except Exception as e:  # noqa: BLE001
                    log("job start hook:", e)
        self.buf += d
        self.last = now
        while True:
            i = self.buf.find(bytes((JOB_EOF,)))
            if i < 0:
                break
            data = bytes(self.buf[:i + 1])
            del self.buf[:i + 1]
            self._finish(data, True, self.started, now)
            self.started = now if self.buf else None
        if len(self.buf) > JOB_MAX_BYTES:
            log("job capture: over %d MB without an end, dropped" % (JOB_MAX_BYTES >> 20))
            self.buf, self.started = bytearray(), None

    def _finish(self, data, complete, start, end):
        cuts = job_cuts(data)
        if not cuts:
            self.stats["ignored"] += 1
            return
        try:
            jid = self.store.add(data, start, end, complete)
        except OSError as e:
            log("job capture: can't store job: %s" % e)
            return
        self.stats["jobs"] += 1
        log("job captured: %s, %d bytes, %d cuts%s" % (jid, len(data), cuts, "" if complete else " (no end seen)"))

    def tick(self):
        """Call regularly: ends a job after JOB_GAP s of silence."""
        with self.lock:
            now = self.clock()
            if self.pending is not None and self.last is not None and now - self.last > JOB_GAP:
                self._commit()
            if self.buf and now - self.last > JOB_GAP:
                data, start = bytes(self.buf), self.started
                self.buf, self.started = bytearray(), None
                self._finish(data, False, start, self.last)

    def live(self):
        """The job being captured right now, if it has cuts: (start, bytes)."""
        with self.lock:
            buf = bytes(self.buf) + (self.pending or b"")
            start = self.started
        if not buf or not job_cuts(buf):
            return None, None
        return start or self.clock(), buf


class PacketRecorder:
    """Timed recording of everything LightBurn's relay and the controller send each other, decoded.
    Diagnostics: e.g. press Home or Frame in LightBurn and see exactly which commands it uses.
    Passive like the job capture; LightBurn's status polls are only counted."""

    MAX_SECONDS, MAX_PACKETS, MAX_SHOWN = 120, 3000, 256

    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.until, self.t0 = 0.0, None
        self.packets, self.counts = [], {}

    def start(self, seconds):
        seconds = max(5, min(int(seconds), self.MAX_SECONDS))
        with self.lock:
            self.t0 = self.clock()
            self.until = self.t0 + seconds
            self.packets, self.counts = [], {"polls": 0, "acks": 0, "dropped": 0, "bad_checksum": 0}
        return seconds

    def active(self):
        return self.clock() < self.until

    @staticmethod
    def commands(d):
        """Split into commands: every byte >= 0x80 starts one (Ruida parameters are 7-bit)."""
        out, cur = [], []
        for b in d[:PacketRecorder.MAX_SHOWN]:
            if b >= 0x80 and cur:
                out.append(" ".join("%02X" % x for x in cur))
                cur = []
            cur.append(b)
        if cur:
            out.append(" ".join("%02X" % x for x in cur))
        if len(d) > PacketRecorder.MAX_SHOWN:
            out.append("... (%d bytes in all)" % len(d))
        return out

    def add(self, direction, payload, magic):
        if not self.active() or not payload:
            return
        with self.lock:
            c = self.counts
            if magic is None:
                d, note = bytes(payload), "swizzled (magic not known yet)"
            elif direction == "out":
                if len(payload) < 3 or struct.unpack(">H", payload[:2])[0] != sum(payload[2:]) & 0xFFFF:
                    c["bad_checksum"] += 1
                    return
                d, note = ruida_unswizzle(payload[2:], magic), None
            else:
                d, note = ruida_unswizzle(payload, magic), None
            if note is None:
                if direction == "out" and len(d) == 4 and d[:2] == b"\xDA\x00":
                    c["polls"] += 1
                    return
                if direction == "in" and d[:2] == b"\xDA\x01":
                    return  # answer to a poll
                if direction == "in" and d == bytes((RUIDA_ACK,)):
                    c["acks"] += 1
                    return
            if len(self.packets) >= self.MAX_PACKETS:
                c["dropped"] += 1
                return
            p = {"t": round(self.clock() - self.t0, 3), "dir": direction, "bytes": len(d), "cmds": self.commands(d)}
            if note:
                p["note"] = note
            self.packets.append(p)

    def status(self):
        with self.lock:
            now = self.clock()
            return {"active": now < self.until, "remaining": max(0, round(self.until - now)),
                    "started": self.t0, "packets": list(self.packets), "counts": dict(self.counts)}


class JobCapture:
    """Background thread: reads eth0 with a packet socket and feeds the assembler."""

    def __init__(self, laser, ruida, store, enabled=None):
        self.laser, self.ruida, self.store = laser, ruida, store
        self.enabled = (os.environ.get("LBCAM_JOBS", "1") != "0") if enabled is None else enabled
        self.asm = JobAssembler(store, lambda: ruida.magic if ruida else None)
        self.rec = PacketRecorder()
        self.state = "starting" if self.enabled else "turned off (LBCAM_JOBS=0)"
        self.laser_ip, self.ip_at = None, 0.0
        # diagnostics: what the socket actually sees (frames, UDP frames, UDP flows with counts)
        self.seen = {"frames": 0, "udp": 0, "errors": 0}
        self.flows = collections.OrderedDict()
        if ruida:
            ruida.on_run_end = self._run_ended
            self.asm.on_start = getattr(ruida, "want", None)  # a job is coming: poll fast so its start isn't missed

    def _run_ended(self, run):
        with self.asm.lock:
            since = self.asm.started if self.asm.buf else None
        self.store.attach_run(run, since)

    def start(self):
        """Call from the main thread: the capture must see the normal network namespace."""
        if self.enabled:
            threading.Thread(target=self.run, daemon=True).start()

    def _open(self):
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
        s.bind((self.laser.iface, 0))
        s.settimeout(1.0)
        return s

    def run(self):
        sock = None
        while True:
            if sock is None:
                try:
                    sock = self._open()
                    self.state = "on"
                    log("job capture: watching %s" % self.laser.iface)
                except PermissionError:
                    self.state = "off: needs root"
                    log("job capture off: needs root")
                    return
                except (OSError, AttributeError) as e:
                    self.state = "off: %s" % e
                    time.sleep(30)
                    continue
            try:
                frame = sock.recv(65535)
            except socket.timeout:
                frame = None
            except OSError as e:  # interface went away: reopen later
                log("job capture: %s" % e)
                sock.close()
                sock, self.state = None, "off: %s" % e
                time.sleep(5)
                continue
            try:
                if frame:
                    self.seen["frames"] += 1
                    self.handle(parse_udp_frame(frame))
                self.asm.tick()
            except Exception as e:  # keep capturing: one odd packet mustn't end it
                self.seen["errors"] += 1
                if self.seen["errors"] <= 5:
                    log("job capture error: %r" % e)

    def handle(self, p):
        if not p:
            return
        src, sport, dst, dport, payload = p
        self.seen["udp"] += 1
        key = "%s:%d > %s:%d" % (src, sport, dst, dport)
        self.flows[key] = self.flows.pop(key, 0) + 1  # most recent last
        while len(self.flows) > 12:
            self.flows.popitem(last=False)
        if self.laser_ip is None or time.time() - self.ip_at > 10:
            self.laser_ip, self.ip_at = self.laser.bridge_config()["laser_ip"], time.time()
        mine = self.ruida.ns.ip if self.ruida and self.ruida.ns else None  # our own status reads
        if dst == self.laser_ip and dport == RUIDA_PORT and src != mine:
            self.asm.to_controller(payload)
            self.rec.add("out", payload, self.asm.magic_fn())
        elif src == self.laser_ip and dport == RUIDA_REPLY_PORT and dst != mine:
            self.asm.from_controller(payload)
            self.rec.add("in", payload, self.asm.magic_fn())

    def running_job(self):
        """Id of the job the laser is running now, "live" if it is still being received, else None."""
        start = self.ruida.job_started if self.ruida else None
        if start is None:
            return None
        live_start, live = self.asm.live()
        if live is not None and live_start <= start + 5:
            return "live"
        return self.store.match(start)

    def status(self):
        return {"state": self.state, "stats": dict(self.asm.stats), "seen": dict(self.seen),
                "flows": dict(self.flows), "laser_ip": self.laser_ip,
                "own_ip": self.ruida.ns.ip if self.ruida and self.ruida.ns else None}


def jobs_dir():
    d = os.environ.get("LBCAM_JOBS_DIR")
    if d:
        return d
    if os.path.isdir(LBCAM_HOME) and os.access(LBCAM_HOME, os.W_OK):
        return os.path.join(LBCAM_HOME, "jobs")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "jobs")


THROTTLE_NAMES = {0: "under-voltage now", 1: "CPU speed capped now", 2: "throttled now", 3: "hot now",
                  16: "under-voltage since boot", 17: "speed capped since boot", 18: "throttled since boot",
                  19: "hot since boot"}


def throttle_issues(bits):
    return [n for b, n in sorted(THROTTLE_NAMES.items()) if bits & (1 << b)]


def read_throttled():
    """`vcgencmd get_throttled` as an int, or None off a Pi."""
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             universal_newlines=True, timeout=3).stdout
        return int(out.strip().split("=")[1], 16)
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def read_uptime():
    try:
        with open("/proc/uptime") as f:
            return int(float(f.read().split()[0]))
    except (OSError, ValueError, IndexError):
        return None


def pi_health():
    """CPU temperature and Raspberry Pi power/throttling flags."""
    h = {}
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            h["temp_c"] = round(int(f.read().strip()) / 1000.0, 1)
    except (OSError, ValueError):
        pass
    bits = read_throttled()
    if bits is not None:
        h["throttled"] = bits
        h["power_issues"] = throttle_issues(bits)
    try:
        with open("/proc/loadavg") as f:
            h["load"] = float(f.read().split()[0])
    except (OSError, ValueError):
        pass
    up = read_uptime()
    if up is not None:
        h["uptime"] = up
    return h


# The Pi forgets its power flags on every boot, so an under-voltage dip that resets it
# leaves no trace. PowerLog keeps them on the SD card: each boot's flags, how long it ran
# and whether it ended with a normal stop - so after a surprise reboot /api/health can say
# "the last boot saw under-voltage and ended without a shutdown after 3 min".
POWER_LOG_KEEP = 20          # boots remembered
POWER_POLL_SECONDS = 1.0     # under-voltage just before a reset only shows for a moment
POWER_HEARTBEAT_SECONDS = 30  # how often uptime is saved when nothing changes (SD card wear)


def power_log_path():
    d = os.environ.get("LBCAM_POWER_LOG")
    if d:
        return d
    if os.path.isdir(LBCAM_HOME) and os.access(LBCAM_HOME, os.W_OK):
        return os.path.join(LBCAM_HOME, "power_log.json")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "power_log.json")


def read_boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    except OSError:
        return None


class PowerLog:
    """Remembers power flags and uptime across reboots (see the comment above)."""

    def __init__(self, path=None, throttled=read_throttled, uptime=read_uptime, boot_id=read_boot_id):
        self.path = path or power_log_path()
        self._throttled, self._uptime = throttled, uptime
        self.lock = threading.Lock()
        self.running = False
        self.boots = self._load()
        bid = boot_id() or "unknown-%d" % int(time.time())
        cur = self.boots[-1] if self.boots and self.boots[-1].get("boot_id") == bid else None
        if cur is None:  # a real reboot (same boot_id = only the service restarted)
            cur = {"boot_id": bid, "uptime": 0, "flags": 0, "clean": False}
            self.boots.append(cur)
            del self.boots[:-POWER_LOG_KEEP]
        else:
            cur["clean"] = False
            cur["restarts"] = cur.get("restarts", 0) + 1
        self.cur = cur
        self.last_save = 0.0
        self.sample(force=True)

    def _load(self):
        for p in (self.path, self.path + ".tmp"):  # .tmp: power cut between write and rename
            try:
                with open(p) as f:
                    boots = json.load(f).get("boots")
                if isinstance(boots, list):
                    return [b for b in boots if isinstance(b, dict)]
            except (OSError, ValueError, AttributeError):
                continue
        return []

    def _save(self):
        try:
            write_durable(self.path, json.dumps({"boots": self.boots}, separators=(",", ":")))
            self.last_save = time.time()
        except OSError as e:
            log("power log: can't save %s (%s)" % (self.path, e))
            self.last_save = time.time()  # don't retry every second

    def sample(self, force=False):
        """Read the flags once; save straight away when they changed, else on the heartbeat."""
        bits, up = self._throttled(), self._uptime()
        with self.lock:
            changed = False
            if bits is not None and bits | self.cur["flags"] != self.cur["flags"]:
                self.cur["flags"] |= bits
                changed = True
                log("power flags:", ", ".join(throttle_issues(bits)) or "OK")
            if up is not None:
                self.cur["uptime"] = max(self.cur.get("uptime", 0), up)
            if force or changed or time.time() - self.last_save >= POWER_HEARTBEAT_SECONDS:
                self._save()

    def stop(self):
        """Normal shutdown (systemd stop / reboot): mark this boot as ended cleanly."""
        self.running = False
        up = self._uptime()
        with self.lock:
            if up is not None:
                self.cur["uptime"] = max(self.cur.get("uptime", 0), up)
            self.cur["clean"] = True
            self._save()

    def start(self):
        self.running = True
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while self.running:
            time.sleep(POWER_POLL_SECONDS)
            try:
                self.sample()
            except Exception as e:  # never let this take the service down
                log("power log:", e)

    @staticmethod
    def describe(b):
        return {"uptime": b.get("uptime", 0),
                "ended": "shutdown" if b.get("clean") else "power lost or crash",
                "power_issues": throttle_issues(b.get("flags", 0)),
                "under_voltage": bool(b.get("flags", 0) & ((1 << 0) | (1 << 16)))}

    def summary(self):
        """What /api/health shows: the previous boot and how many recent boots ended abruptly."""
        with self.lock:
            past = self.boots[:-1]
            out = {"boots_logged": len(past),
                   "unexpected_reboots": sum(1 for b in past if not b.get("clean")),
                   "under_voltage_boots": sum(1 for b in past if b.get("flags", 0) & ((1 << 0) | (1 << 16)))}
            if past:
                out["previous_boot"] = self.describe(past[-1])
            return out

    def history(self):
        with self.lock:
            return [dict(self.describe(b), current=(b is self.cur)) for b in self.boots]


class LivePlaceholder:
    """Animates placeholder.jpg (pulsing dot + "waiting" timer) without an image library.

    make_placeholder.py saves the image with a restart marker after every MCU, so each
    MCU is an independent run of bytes. Only the few MCUs under the dot and the timer are
    re-encoded here (baseline JPEG, the image's own quant/Huffman tables); every other MCU
    is copied as-is. The layout, colours and glyphs come from a JSON COM segment.
    Raises ValueError for any image it cannot animate - the caller then serves it static.
    """

    ZIGZAG = (0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48,
              41, 34, 27, 20, 13, 6, 7, 14, 21, 28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15,
              23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31, 39, 46, 53, 60, 61, 54, 47, 55, 62, 63)
    COS = [[(0.5 / 2 ** 0.5 if u == 0 else 0.5) * math.cos((2 * x + 1) * u * math.pi / 16)
            for x in range(8)] for u in range(8)]

    def __init__(self, data):
        if data[:2] != b"\xff\xd8":
            raise ValueError("not a JPEG")
        quant, huff, comps, spec, dri = {}, {}, None, None, 0
        header, i = [data[:2]], 2
        while True:
            if i + 4 > len(data) or data[i] != 0xFF:
                raise ValueError("bad marker at %d" % i)
            m = data[i + 1]
            n = struct.unpack(">H", data[i + 2:i + 4])[0]
            seg = data[i + 4:i + 2 + n]
            if m == 0xFE:  # COM: the live layout (not repeated in every frame we send)
                try:
                    obj = json.loads(seg.decode())
                    if isinstance(obj, dict) and obj.get("lbcam_live"):
                        spec = obj
                        i += 2 + n
                        continue
                except ValueError:
                    pass
            header.append(data[i:i + 2 + n])
            if m == 0xDB:
                j = 0
                while j < len(seg):
                    if seg[j] >> 4:
                        raise ValueError("16-bit quant tables are not supported")
                    quant[seg[j] & 15] = seg[j + 1:j + 65]
                    j += 65
            elif m == 0xC4:
                j = 0
                while j < len(seg):
                    bits = seg[j + 1:j + 17]
                    vals = seg[j + 17:j + 17 + sum(bits)]
                    huff[(seg[j] >> 4, seg[j] & 15)] = self._codes(bits, vals)
                    j += 17 + sum(bits)
            elif m == 0xC0:
                height, width = struct.unpack(">HH", seg[1:5])
                comps = {seg[6 + 3 * k]: (seg[7 + 3 * k] >> 4, seg[7 + 3 * k] & 15, seg[8 + 3 * k])
                         for k in range(seg[5])}
            elif 0xC1 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
                raise ValueError("only baseline JPEG is supported")
            elif m == 0xDD:
                dri = struct.unpack(">H", seg[:2])[0]
            elif m == 0xDA:
                scan = [(seg[1 + 2 * k], seg[2 + 2 * k] >> 4, seg[2 + 2 * k] & 15) for k in range(seg[0])]
                body = data[i + 2 + n:data.rindex(b"\xff\xd9")]
                break
            i += 2 + n
        if not spec or not comps or dri != 1:
            raise ValueError("image has no live layout (rebuild it with make_placeholder.py)")
        self.hmax = max(c[0] for c in comps.values())
        self.vmax = max(c[1] for c in comps.values())
        self.mw, self.mh = 8 * self.hmax, 8 * self.vmax
        self.cols = -(-width // self.mw)
        self.mcus = re.split(rb"\xff[\xd0-\xd7]", body)
        if len(self.mcus) != self.cols * -(-height // self.mh):
            raise ValueError("restart intervals do not match the image size")
        self.header = b"".join(header)
        self.plan = []  # per scan component: (h, v, sx, sy, quant, dc codes, ac codes)
        for cid, td, ta in scan:
            h, v, tq = comps[cid]
            if self.hmax % h or self.vmax % v:
                raise ValueError("unsupported sampling")
            self.plan.append((h, v, self.hmax // h, self.vmax // v, quant[tq], huff[(0, td)], huff[(1, ta)]))

        self.cell_w, self.cell_h = spec["cell"]
        self.bg, self.fg = tuple(spec["bg"]), tuple(spec["fg"])
        self.dot_on, self.dot_off = tuple(spec["dot_on"]), tuple(spec["dot_off"])
        self.dot_xy = tuple(spec["dot"])
        self.dot_mask = base64.b64decode(spec["dot_mask"])
        cx, cy, cells = spec["clock"]
        self.clock_xy, self.clock_w = (cx, cy), cells * self.cell_w
        self.glyphs = {ch: (w, base64.b64decode(a)) for ch, (w, a) in spec["glyphs"].items()}
        for x, y in (self.dot_xy, self.clock_xy):
            if x % self.mw or y % self.mh or self.cell_w % self.mw or self.cell_h % self.mh:
                raise ValueError("live cells are not MCU aligned")
        self.cache = {}

    @staticmethod
    def _codes(bits, vals):
        table, code, k = {}, 0, 0
        for length in range(1, 17):
            for _ in range(bits[length - 1]):
                table[vals[k]] = (code, length)
                code, k = code + 1, k + 1
            code <<= 1
        return table

    # ------------------------------------------------------------ encoding

    def _block(self, px, q, dc_t, ac_t, pred, out):
        """DCT + quantise + Huffman-code one 8x8 block (px: 64 level-shifted samples)."""
        C = self.COS
        rows = [[sum(C[u][x] * px[y * 8 + x] for x in range(8)) for u in range(8)] for y in range(8)]
        coef = [sum(C[v][y] * rows[y][u] for y in range(8)) for v in range(8) for u in range(8)]
        zz = [int(round(coef[self.ZIGZAG[k]] / q[k])) for k in range(64)]

        def put(table, sym, value, size):
            code, length = table[sym]
            out.append((code, length))
            if size:
                out.append((value if value >= 0 else value + (1 << size) - 1, size))

        diff = zz[0] - pred
        put(dc_t, diff and abs(diff).bit_length(), diff, abs(diff).bit_length())
        run = 0
        for k in range(1, 64):
            a = zz[k]
            if a == 0:
                run += 1
                continue
            while run > 15:
                put(ac_t, 0xF0, 0, 0)
                run -= 16
            size = abs(a).bit_length()
            put(ac_t, (run << 4) | size, a, size)
            run = 0
        if run:
            put(ac_t, 0x00, 0, 0)
        return zz[0]

    def _mcu(self, alpha, color):
        """Encode one MCU of `color` over the background with coverage `alpha` (mw*mh bytes)."""
        key = (alpha, color)
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        planes = ([], [], [])
        for a in alpha:
            t = a / 255.0
            r, g, b = (bg + (fg - bg) * t for bg, fg in zip(self.bg, color))
            planes[0].append(0.299 * r + 0.587 * g + 0.114 * b - 128)
            planes[1].append(-0.168736 * r - 0.331264 * g + 0.5 * b)
            planes[2].append(0.5 * r - 0.418688 * g - 0.081312 * b)
        out = []
        for ci, (h, v, sx, sy, q, dc_t, ac_t) in enumerate(self.plan):
            plane, pred, area = planes[min(ci, 2)], 0, sx * sy
            for by in range(v):
                for bx in range(h):
                    px = []
                    for y in range(8):
                        y0 = (by * 8 + y) * sy
                        for x in range(8):
                            x0 = (bx * 8 + x) * sx
                            px.append(sum(plane[(y0 + dy) * self.mw + x0 + dx]
                                          for dy in range(sy) for dx in range(sx)) / area)
                    pred = self._block(px, q, dc_t, ac_t, pred, out)
        acc = nbits = 0
        for code, length in out:
            acc, nbits = (acc << length) | code, nbits + length
        pad = -nbits % 8
        acc, nbits = (acc << pad) | ((1 << pad) - 1), nbits + pad
        data = acc.to_bytes(nbits // 8, "big").replace(b"\xff", b"\xff\x00")
        if len(self.cache) > 2048:
            self.cache.clear()
        self.cache[key] = data
        return data

    def _paint(self, mcus, x, y, w, alpha, color):
        """Replace the MCUs under a w x cell_h coverage map at (x, y)."""
        for my in range(0, self.cell_h, self.mh):
            for mx in range(0, w, self.mw):
                a = b"".join(alpha[(my + r) * w + mx:(my + r) * w + mx + self.mw] for r in range(self.mh))
                mcus[((y + my) // self.mh) * self.cols + (x + mx) // self.mw] = self._mcu(a, color)

    def frame(self, seconds, pulse=True):
        """The placeholder showing `seconds` waited, with the dot lit (pulse) or dim."""
        mcus = list(self.mcus)
        self._paint(mcus, self.dot_xy[0], self.dot_xy[1], self.cell_w, self.dot_mask,
                    self.dot_on if pulse else self.dot_off)
        s = min(int(seconds), 99 * 3600 + 59 * 60 + 59)
        text = "%02d:%02d:%02d" % (s // 3600, s // 60 % 60, s % 60)
        w, h = self.clock_w, self.cell_h
        strip = bytearray(w * h)
        x = 0
        for ch in text:
            gw, g = self.glyphs[ch]
            for r in range(h):
                n = min(gw, w - x)
                if n > 0:
                    strip[r * w + x:r * w + x + n] = g[r * gw:r * gw + n]
            x += gw
        self._paint(mcus, self.clock_xy[0], self.clock_xy[1], w, bytes(strip), self.fg)
        parts = [self.header]
        for k, m in enumerate(mcus):
            parts.append(m)
            parts.append(bytes((0xFF, 0xD0 + k % 8)) if k + 1 < len(mcus) else b"\xff\xd9")
        return b"".join(parts)


CAMERA_EVENTS_KEEP = 100
FPS_DIP_RATIO = 0.3      # camera delivering under this share of its own rate (auto exposure in
                         # a dim enclosure holds it at a third: 10 of 30 fps is normal)...
FPS_DIP_SECONDS = 4.0    # ...for at least this long counts as a dip
FPS_SETTLE = 5.0         # seconds after the camera (re)starts before its frame rate counts


def camera_events_path():
    d = os.environ.get("LBCAM_CAMERA_EVENTS")
    if d:
        return d
    if os.path.isdir(LBCAM_HOME) and os.access(LBCAM_HOME, os.W_OK):
        return os.path.join(LBCAM_HOME, "camera_events.json")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "camera_events.json")


def cpu_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read().strip()) / 1000.0, 1)
    except (OSError, ValueError):
        return None


class CameraEvents:
    """Camera drop-outs, kept across reboots.

    A drop-out is the camera leaving the streaming state on its own (unplugged, stalled,
    corrupt frames, errors) - not settings changes or idling. Each one records how long the
    camera had been up: if they bunch up late in long jobs, the camera is likely overheating.
    Frame rate dips (under half the camera's own rate for a few seconds) are logged too.
    """

    def __init__(self, path=None, clock=time.time, uptime=read_uptime, temp=cpu_temp, boot_id=read_boot_id):
        self.path = path or camera_events_path()
        self.clock, self._uptime, self._temp = clock, uptime, temp
        self.boot = (boot_id() or "")[:8]
        self.lock = threading.Lock()
        self.events = self._load()
        self.up_since = None    # camera streaming since (not reset by settings changes)
        self.down_since = None  # set while a drop-out lasts
        self.dip = None         # {"since", "min"} while the frame rate is low
        self.stream_since = None  # this stretch of streaming began (idle ends it)

    def _load(self):
        for p in (self.path, self.path + ".tmp"):
            try:
                with open(p) as f:
                    ev = json.load(f).get("events")
                if isinstance(ev, list):
                    return [e for e in ev if isinstance(e, dict)]
            except (OSError, ValueError, AttributeError):
                continue
        return []

    def _add(self, kind, **kw):
        e = {"kind": kind, "time": round(self.clock()), "uptime": self._uptime(), "boot": self.boot,
             "cpu_temp": self._temp()}
        e.update(kw)
        with self.lock:
            self.events.append(e)
            del self.events[:-CAMERA_EVENTS_KEEP]
            try:
                write_durable(self.path, json.dumps({"events": self.events}, separators=(",", ":")))
            except OSError as ex:
                log("camera events: can't save %s (%s)" % (self.path, ex))
        log("camera event:", kind, kw)

    @staticmethod
    def kind_of(state, message):
        m = (message or "").lower()
        if "unplugged" in m or "no usb camera" in m or "not plugged in" in m:
            return "unplugged"
        if "no frames" in m:
            return "stalled"
        if "corrupt" in m:
            return "corrupt"
        return "error"

    def state_change(self, old, new, message):
        now = self.clock()
        if new != "streaming":
            self.end_dip()  # idle or reopening: a dip can't run on through it
            self.stream_since = None
        elif old != "streaming":
            self.stream_since = now
        if new == "streaming":
            if self.down_since is not None:
                self._add("recovered", down_for=round(now - self.down_since, 1))
                self.down_since = None
            if self.up_since is None:
                self.up_since = now
        elif new in ("searching", "error"):
            if self.down_since is not None:
                return  # retries within the same drop-out
            self.end_dip()
            if self.up_since is None:  # never came up since boot
                self._add("missing", message=message)
            else:
                self._add(self.kind_of(new, message), message=message, ran_for=round(now - self.up_since, 1))
            self.down_since, self.up_since = now, None

    def fps_sample(self, raw_fps, camera_fps):
        """Called every couple of seconds while streaming."""
        if not camera_fps:
            return
        now = self.clock()
        if self.stream_since is not None and now - self.stream_since < FPS_SETTLE:
            return  # just started: exposure still settling
        if raw_fps < camera_fps * FPS_DIP_RATIO:
            if self.dip is None:
                self.dip = {"since": now, "min": raw_fps, "camera_fps": camera_fps}
            else:
                self.dip["min"] = min(self.dip["min"], raw_fps)
        else:
            self.end_dip()

    def end_dip(self):
        d, self.dip = self.dip, None
        if d and self.clock() - d["since"] >= FPS_DIP_SECONDS:
            ran = round(d["since"] - self.up_since, 1) if self.up_since is not None else None
            self._add("slow", min_fps=round(d["min"], 1), camera_fps=d["camera_fps"],
                      lasted=round(self.clock() - d["since"], 1), ran_for=ran)

    def summary(self):
        with self.lock:
            this_boot = [e for e in self.events if e.get("boot") == self.boot and e["kind"] != "recovered"]
            out = {"this_boot": len(this_boot), "logged": sum(1 for e in self.events if e["kind"] != "recovered")}
            if this_boot:
                out["last"] = this_boot[-1]
            if self.up_since is not None:
                out["up_for"] = round(self.clock() - self.up_since)
            return out

    def history(self):
        with self.lock:
            return list(self.events)


class Viewers:
    """Who is watching /stream, what each one gets, and a way to cut one off."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.items = {}
        self.next_id = 1
        self.blocks = {}  # ip -> until (time): disconnected from the dashboard, kept off for a while

    def add(self, ip, agent, fps, who, conn=None):
        now = self.clock()
        with self.lock:
            vid = self.next_id
            self.next_id += 1
            self.items[vid] = {"id": vid, "ip": ip, "agent": (agent or "")[:120], "who": (who or "")[:40],
                               "fps_limit": fps, "since": now, "frames": 0, "bytes": 0,
                               "_win": [(now, 0, 0)], "_conn": conn, "_kick": False}
            return vid

    def sent(self, vid, nbytes):
        now = self.clock()
        with self.lock:
            v = self.items.get(vid)
            if not v:
                return
            v["frames"] += 1
            v["bytes"] += nbytes
            if now - v["_win"][-1][0] >= 2.0:  # rate over the last ~10 s
                v["_win"].append((now, v["frames"], v["bytes"]))
                del v["_win"][:-6]

    def remove(self, vid):
        with self.lock:
            self.items.pop(vid, None)

    def kicked(self, vid):
        with self.lock:
            v = self.items.get(vid)
            return v is None or v["_kick"]

    def disconnect(self, vid, block_seconds=0):
        """Cut a viewer off. With block_seconds, its device can't reconnect for that long
        (LightBurn and the dashboard both reconnect on their own within seconds)."""
        with self.lock:
            v = self.items.get(vid)
            if not v:
                return False
            ip = v["ip"]
            if block_seconds:
                self.blocks[ip] = self.clock() + block_seconds
            victims = [x for x in self.items.values() if x is v or (block_seconds and x["ip"] == ip)]
            for x in victims:
                x["_kick"] = True
            conns = [x["_conn"] for x in victims]
        for conn in conns:
            if conn is not None:
                try:  # unblock a write stuck on a slow link
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        return True

    def blocked(self, ip):
        with self.lock:
            until = self.blocks.get(ip)
            if until is not None and until <= self.clock():
                del self.blocks[ip]
                until = None
            return until

    def unblock(self, ip):
        with self.lock:
            return self.blocks.pop(ip, None) is not None

    def block_list(self):
        now = self.clock()
        with self.lock:
            return [{"ip": ip, "for": round(u - now)} for ip, u in self.blocks.items() if u > now]

    def list(self):
        now = self.clock()
        out = []
        with self.lock:
            for v in self.items.values():
                t0, f0, b0 = v["_win"][0]
                dt = max(0.5, now - t0)
                out.append({"id": v["id"], "ip": v["ip"], "agent": v["agent"], "who": v["who"],
                            "fps_limit": v["fps_limit"], "connected_for": round(now - v["since"]),
                            "fps": round((v["frames"] - f0) / dt, 1),
                            "mbps": round((v["bytes"] - b0) * 8 / dt / 1e6, 2)})
        return sorted(out, key=lambda v: v["id"])


WIFI_SAMPLE_SECONDS = 10
WIFI_HISTORY = 360  # one hour


def read_wireless(iface=None):
    """{iface, quality (0-70), dbm} from /proc/net/wireless, or None (wired / not Linux)."""
    try:
        with open("/proc/net/wireless") as f:
            lines = f.read().splitlines()[2:]
    except OSError:
        return None
    for line in lines:
        name, _, rest = line.partition(":")
        name = name.strip()
        if iface and name != iface:
            continue
        parts = rest.split()
        try:
            return {"iface": name, "quality": int(float(parts[1])), "dbm": int(float(parts[2])),
                    "retries": int(parts[7])}
        except (IndexError, ValueError):
            return None
    return None


def read_bitrate(iface):
    """Link speed in Mbit/s from `iw` (None if it isn't installed or not connected)."""
    try:
        out = subprocess.run(["iw", "dev", iface, "link"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             universal_newlines=True, timeout=3).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    info = {}
    for line in out.splitlines():
        k, _, v = line.strip().partition(":")
        v = v.strip()
        if k == "tx bitrate":
            try:
                info["bitrate"] = float(v.split()[0])
            except (IndexError, ValueError):
                pass
        elif k == "SSID":
            info["ssid"] = v
        elif k == "freq":
            try:
                info["band"] = "5 GHz" if float(v.split()[0]) > 4000 else "2.4 GHz"
            except (IndexError, ValueError):
                pass
    return info


def read_tx_bytes(iface):
    try:
        with open("/sys/class/net/%s/statistics/tx_bytes" % iface) as f:
            return int(f.read())
    except (OSError, ValueError):
        return None


def signal_rating(dbm):
    if dbm is None:
        return None
    if dbm >= -55:
        return "excellent"
    if dbm >= -67:
        return "good"
    if dbm >= -75:
        return "fair"
    return "poor"


class WifiMonitor:
    """Samples the Bridge's WiFi every 10 s: signal, link speed, what it sends. In memory only."""

    def __init__(self, iface=None, wireless=read_wireless, bitrate=read_bitrate, tx=read_tx_bytes,
                 clock=time.time):
        self.iface = iface
        self._wireless, self._bitrate, self._tx, self.clock = wireless, bitrate, tx, clock
        self.lock = threading.Lock()
        self.samples = []
        self.last_tx = None
        self.last_retries = None
        self.info = {}

    def sample(self):
        w = self._wireless(self.iface)
        if not w:
            return None
        iface = w["iface"]
        now = self.clock()
        s = {"t": round(now), "dbm": w["dbm"], "quality": w["quality"]}
        b = self._bitrate(iface) or {}
        if "bitrate" in b:
            s["bitrate"] = b["bitrate"]
        tx = self._tx(iface)
        if tx is not None and self.last_tx is not None and now > self.last_tx[0]:
            s["sending"] = round((tx - self.last_tx[1]) * 8 / (now - self.last_tx[0]) / 1e6, 2)
        if tx is not None:
            self.last_tx = (now, tx)
        if self.last_retries is not None:
            s["retries"] = max(0, w["retries"] - self.last_retries)
        self.last_retries = w["retries"]
        with self.lock:
            self.info = {"iface": iface, "ssid": b.get("ssid"), "band": b.get("band")}
            self.samples.append(s)
            del self.samples[:-WIFI_HISTORY]
        return s

    def start(self):
        def run():
            while True:
                try:
                    self.sample()
                except Exception as e:  # noqa: BLE001
                    log("wifi monitor:", e)
                time.sleep(WIFI_SAMPLE_SECONDS)
        threading.Thread(target=run, daemon=True).start()

    def summary(self):
        with self.lock:
            if not self.samples:
                return None
            s = dict(self.samples[-1])
            hour = [x["dbm"] for x in self.samples]
            s.update(self.info)
            s["rating"] = signal_rating(s["dbm"])
            s["worst_dbm"] = min(hour)
            return s

    def history(self):
        with self.lock:
            return {"info": dict(self.info), "interval": WIFI_SAMPLE_SECONDS, "samples": list(self.samples)}


# ------------------------------------------------------------------ timelapse
# A camera on the laser head sees whatever is under the head, so a plain timed timelapse jumps
# all over the bed and every frame is smeared by the head's motion. Instead, frames are taken
# where an engraving line turns around at the job's left edge: the head is nearly still there
# (sharp picture) and always at the same X, so the video scrolls steadily down the job.
TL_TARGET_FRAMES = 200   # per job, spread over its progress
TL_MAX_FRAMES = 400      # then every other frame is dropped and the spacing doubles
TL_KEEP = 10             # timelapses kept (default; setting "timelapse_keep")
TL_DAYS = 30             # deleted after this many days (default; setting "timelapse_days", 0 = never)
TL_MAX_BYTES = 300 * 1024 * 1024
TL_MIN_FREE = 200 * 1024 * 1024  # keep this much of the SD card free: old timelapses go first
TL_TIMED_STEP = 3.0      # s between frames when the controller doesn't report progress
TL_CAMERA_LAG = 0.08     # s from the moment a frame shows to when it is published
TL_EDGE_TOL = 2000       # µm: a turnaround this close to the left edge counts as "at the edge"
TL_END_AFTER = 6.0       # s without position reads: the job is over
TL_ID_RE = re.compile(r"^\d{8}-\d{6}$")


def timelapse_dir():
    d = os.environ.get("LBCAM_TIMELAPSE_DIR")
    if d:
        return d
    return os.path.join(jobs_dir(), "timelapse")


def jpeg_size(data):
    """(width, height) from a JPEG's SOF segment, or None."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = struct.unpack(">H", data[i + 2:i + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        i += 2 + seg
    return None


def avi_mjpeg(paths, fps, size):
    """(length, chunks) of an MJPEG .avi made of the JPEG files in `paths` - plays in VLC,
    Windows and most editors. Built on the fly, nothing is stored."""
    w, h = size
    sizes = [os.path.getsize(p) for p in paths]
    n = len(paths)
    movi = 4 + sum(8 + s + (s & 1) for s in sizes)
    idx = 8 + 16 * n
    strh = struct.pack("<4s4sIHHIIIIIIiI4h", b"vids", b"MJPG", 0, 0, 0, 0, 1, int(fps), 0, n,
                       max(sizes or [0]), -1, 0, 0, 0, w, h)
    strf = struct.pack("<IiiHH4sIiiII", 40, w, h, 1, 24, b"MJPG", w * h * 3, 0, 0, 0, 0)
    strl = b"LIST" + struct.pack("<I", 4 + 8 + len(strh) + 8 + len(strf)) + b"strl" + \
        b"strh" + struct.pack("<I", len(strh)) + strh + b"strf" + struct.pack("<I", len(strf)) + strf
    avih = struct.pack("<IIIIIIIIII4I", int(1e6 / fps), max(sizes or [0]) * int(fps), 0, 0x10, n, 0, 1,
                       max(sizes or [0]), w, h, 0, 0, 0, 0)
    hdrl = b"LIST" + struct.pack("<I", 4 + 8 + len(avih) + len(strl)) + b"hdrl" + \
        b"avih" + struct.pack("<I", len(avih)) + avih + strl
    riff = 4 + len(hdrl) + 8 + movi + idx
    head = b"RIFF" + struct.pack("<I", riff) + b"AVI " + hdrl + b"LIST" + struct.pack("<I", movi) + b"movi"

    def chunks():
        yield head
        for p, sz in zip(paths, sizes):
            with open(p, "rb") as f:
                data = f.read(sz).ljust(sz, b"\0")  # a file can't change size under us
            yield b"00dc" + struct.pack("<I", sz) + data + (b"\0" if sz & 1 else b"")
        out, off = [b"idx1", struct.pack("<I", 16 * n)], 4
        for sz in sizes:
            out.append(b"00dc" + struct.pack("<III", 0x10, off, sz))
            off += 8 + sz + (sz & 1)
        yield b"".join(out)
    return 8 + riff, chunks()


def _spread(items, n):
    if len(items) <= n:
        return list(items)
    return [items[round(k * (len(items) - 1) / (n - 1))] for k in range(n)] if n > 1 else items[:1]


def job_snapshot_plan(path, target=TL_TARGET_FRAMES):
    """Where to take timelapse frames, worked out from the job before it runs.

    Engraving (many lines turning around at the same left edge): about `target` of those
    turnarounds, evenly down the job -> mode "edge". Anything else (cutting): points evenly
    spaced along the path -> mode "path" (followed by distance travelled, see SnapshotPlan).
    Returns (mode, [(x, y)] in job µm, in the order the head reaches them), or (None, [])."""
    pts = [(x, y) for x, y, _ in path]
    if len(pts) < 2:
        return None, []
    left, d = [], 0
    for i in range(1, len(pts)):
        dx = pts[i][0] - pts[i - 1][0]
        if dx:
            nd = 1 if dx > 0 else -1
            if d < 0 < nd:
                left.append(i - 1)
            d = nd
    xs = [p[0] for p in pts]
    if left:
        edge = min(pts[i][0] for i in left)
        tol = max(TL_EDGE_TOL, 0.02 * (max(xs) - min(xs)))
        at = [i for i in left if pts[i][0] - edge <= tol]
        if len(at) >= 20:
            return "edge", [pts[i] for i in _spread(at, target)]
    # cutting: points evenly spaced along the whole path; frames are picked by distance travelled
    pts = pts[1:]  # the first point is the decoder's 0,0 start, not where the head is
    cum, total = [0.0], 0.0
    for i in range(1, len(pts)):
        total += math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
        cum.append(total)
    if total < 1000:  # under 1 mm: nothing to follow
        return None, []
    n = int(min(target, total // 500))  # at least half a mm apart
    out, k = [], 1
    for j in range(1, n + 1):
        want = total * j / (n + 1)
        while cum[k] < want:
            k += 1
        f = (want - cum[k - 1]) / ((cum[k] - cum[k - 1]) or 1)
        out.append((int(pts[k - 1][0] + f * (pts[k][0] - pts[k - 1][0])),
                    int(pts[k - 1][1] + f * (pts[k][1] - pts[k - 1][1]))))
    return "path", out


class SnapshotPlan:
    """Follows a job_snapshot_plan during the job: says when the head reaches the next point."""

    WINDOW = 8          # planned points looked at ahead of the next one (some get missed)
    REACH = 3000        # µm: how close counts as "there"

    def __init__(self, mode, targets, offset=(0, 0), step=None):
        ox, oy = offset
        self.step = step       # path mode: µm of head travel between frames
        self.travel = 0.0
        self.cand = None       # path mode: (speed, t, x, y), the stillest read in this step
        self.mode = mode
        self.targets = [(x + ox, y + oy) for x, y in targets]
        self.i = 0
        self.armed = None  # (j, dist, t, x, y): best sample so far near target j
        self.searched = 0.0
        self.prev, self.dir, self.speed = None, 0, 0.0  # edge mode: last read, X direction, µm/s
        self.last_turn = None  # edge mode: Y of the last left turnaround
        # how close in Y: engraving lines are only a fraction of a mm apart
        self.ytol = []
        for j, (tx, ty) in enumerate(self.targets):
            gaps = [abs(ty - self.targets[k][1]) for k in (j - 1, j + 1) if 0 <= k < len(self.targets)]
            gaps = [g for g in gaps if g]
            self.ytol.append(max(300, 0.6 * min(gaps)) if gaps and mode == "edge" else self.REACH)

    def _match(self, x, y, lo, hi):
        best = None
        for j in range(lo, min(hi, len(self.targets))):
            tx, ty = self.targets[j]
            if abs(x - tx) <= self.REACH and abs(y - ty) <= self.ytol[j]:
                dist = abs(x - tx) + abs(y - ty)
                if best is None or dist < best[1]:
                    best = (j, dist)
        return best

    def feed(self, t, x, y):
        """Returns (t, x, y) of the moment to take a frame at, or None."""
        if self.i >= len(self.targets):
            return None
        if self.mode == "edge":
            return self._feed_edge(t, x, y)
        if self.mode == "path":
            return self._feed_path(t, x, y)
        m = self._match(x, y, self.i, self.i + self.WINDOW)
        if m is None and t - self.searched > 2.0:  # lost track: look through the rest of the plan
            self.searched = t
            m = self._match(x, y, self.i + self.WINDOW, len(self.targets))
        a, out = self.armed, None
        if m and a and m[0] == a[0]:
            if m[1] < a[1]:
                self.armed = (m[0], m[1], t, x, y)  # still closing in
            return None
        if a:  # moved away from the armed point (or on to the next): the best sample is the one
            out = a[2:]
            self.i = a[0] + 1
            self.armed = None
        if m and m[0] >= self.i:
            self.armed = (m[0], m[1], t, x, y)
        return out

    def _feed_path(self, t, x, y):
        """Cutting: a frame each `step` of head travel, from the stillest moment in that step
        (a corner or a pause between shapes), as the camera moves with the head and blurs."""
        prev, self.prev = self.prev, (t, x, y)
        if prev is None or not self.step:
            return None
        d = math.hypot(x - prev[1], y - prev[2])
        self.travel += d
        speed = d / (t - prev[0]) if t > prev[0] else 0.0
        c = self.cand
        if c is None or speed <= c[0] or t - c[1] > 1.2:  # the camera keeps ~2 s of frames
            self.cand = (speed, t, x, y)
        if self.travel < self.step * (self.i + 1):
            return None
        self.i += 1
        while self.i < len(self.targets) and self.travel >= self.step * (self.i + 1):
            self.i += 1  # a long move between shapes: nothing to see on the way
        out, self.cand = self.cand[1:], None
        return out

    def _feed_edge(self, t, x, y):
        """Edge plans: the head is at the edge for only a few ms each pass, far less than the
        time between position reads. So find each left turnaround from X changing direction
        and work out when it was there from the known edge X and the speed."""
        prev, self.prev = self.prev, (t, x, y)
        if prev is None:
            return None
        ta, xa, ya = prev
        dx = x - xa
        if abs(dx) < 50:
            return None  # still (or a Y step): direction unchanged
        d, last = (1 if dx > 0 else -1), self.dir
        self.dir = d
        if dx > 0 and t - ta > 0:
            self.speed = 0.7 * self.speed + 0.3 * dx / (t - ta) if self.speed else dx / (t - ta)
        if not (last == -1 and d == 1):
            return None
        ex = self.targets[self.i][0]
        way = (xa - ex) + (x - ex)  # distance travelled if it went right to the edge and back
        if xa < ex - self.REACH or x < ex - self.REACH:
            return None
        if self.speed and way > 2.5 * self.speed * (t - ta) + self.REACH:
            return None  # turned well right of the edge (another shape at this height)
        f = (xa - ex) / float(way) if way > 0 else 0.5
        f = min(1.0, max(0.0, f))
        tt, yy = ta + f * (t - ta), y  # Y steps at the turn: this read is on the new line
        step, self.last_turn = (yy - self.last_turn if self.last_turn is not None else 0), yy
        m = self._match(ex, yy, self.i, self.i + self.WINDOW)
        if m is None and tt - self.searched > 2.0:  # lost track: look through the rest of the plan
            self.searched = tt
            m = self._match(ex, yy, self.i + self.WINDOW, len(self.targets))
        if m is None:
            return None
        ty = self.targets[m[0]][1]
        if step and abs(step) < self.ytol[m[0]] and abs(yy - ty) > abs(step) / 2.0 + 20:
            return None  # another pass is closer to the planned height
        self.i = m[0] + 1
        return (tt, ex, yy)

    @property
    def done(self):
        return self.i >= len(self.targets)


class Timelapse:
    """Records a timelapse of each job from position reads (Ruida.on_position) and camera frames."""

    def __init__(self, cam, cfg, path=None, progress=None, job_info=None, stats=None, clock=time.time):
        self.cam, self.cfg = cam, cfg
        self.path = path or timelapse_dir()
        self._progress = progress or (lambda: None)  # -> % done or None
        self._job_info = job_info or (lambda: None)  # -> (job id or None, left edge in µm or None)
        self._stats = stats or (lambda: {})          # position read stats for the record
        self.clock = clock
        self.lock = threading.Lock()
        self.rec = None
        self.writes = queue.Queue()
        self.prune_lock = threading.Lock()
        self._writer = None

    # ---- feeding
    def on_position(self, t, x, y):
        if not self.cfg.get("timelapse"):
            return
        with self.lock:
            rec = self.rec or self._start(t)
            if rec is None:
                return
            rec["last_pos"] = t
            if t - rec.get("touched", 0) > 1.0:
                self.cam.touch()  # keep the camera on through the job even if nobody watches
                rec["touched"] = t
            if rec["plan"] is None and t - rec.get("plan_try", 0) > 5.0:
                rec["plan_try"] = t  # the job may still have been arriving at the start
                self._plan(rec)
            if rec["plan"] is not None:
                if t - rec["started"] < 0.5:
                    return  # camera ring still filling
                hit = rec["plan"].feed(t, x, y)
                if hit:
                    self._capture(rec, hit[0], hit[1], hit[2], rec["plan"].mode)
                return
            s = rec["samples"]
            s.append((t, x, y))
            del s[:-3]
            rec["minx"] = min(rec["minx"], x)
            rec["maxx"] = max(rec["maxx"], x)
            if t - rec["started"] < 0.5:
                return  # camera ring still filling
            due = self._due(rec, t)
            edge = rec["edge"] if rec["edge"] is not None else rec["minx"]
            tol = max(TL_EDGE_TOL, 0.02 * (rec["maxx"] - rec["minx"]))
            if len(s) == 3 and due >= 1:
                (t0, x0, _), (t1, x1, y1), (t2, x2, _) = s
                turned = x1 < x0 and x1 <= x2 and max(x0 - x1, x2 - x1) > 300  # left turnaround
                if turned and x1 - edge <= tol:
                    return self._capture(rec, t1, x1, y1, "edge")
            if due >= 2.5 and len(s) >= 2 and t - rec["t_last"] >= TL_TIMED_STEP:  # nothing at the edge for a while
                (ta, xa, ya), (tb, xb, yb) = s[-2], s[-1]
                slow = abs(xb - xa) + abs(yb - ya) < 400  # µm between reads: nearly still
                if slow or due >= 5:
                    return self._capture(rec, tb, xb, yb, "slow" if slow else "timed")

    def _due(self, rec, t):
        """How many frame spacings the job has moved on since the last frame."""
        p = self._progress()
        if p is not None:
            if rec["p_last"] is None:
                rec["p_last"] = p
            return (p - rec["p_last"]) / (100.0 / TL_TARGET_FRAMES * rec["step_mul"]) + \
                (1 if not rec["frames"] else 0)
        return (t - rec["t_last"]) / (TL_TIMED_STEP * rec["step_mul"]) if rec["frames"] else 1

    # ---- recording
    def _start(self, t):
        try:
            os.makedirs(self.path, exist_ok=True)
            if self._free() < TL_MIN_FREE:
                self.prune()  # make room from old timelapses first
            if self._free() < TL_MIN_FREE:
                if not getattr(self, "_full_logged", False):
                    log("timelapse: SD card nearly full - not recording")
                    self._full_logged = True
                return None
        except OSError as e:
            log("timelapse: can't use %s (%s)" % (self.path, e))
            return None
        rid = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock()))
        d = os.path.join(self.path, rid)
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as e:
            log("timelapse:", e)
            return None
        self.cam.ring = collections.deque(maxlen=60)  # ~2 s of every camera frame
        self.cam.touch()
        self.rec = {"id": rid, "dir": d, "started": t, "wall": round(self.clock()), "job": None, "edge": None,
                    "frames": [], "samples": [], "minx": float("inf"), "maxx": float("-inf"),
                    "p_last": None, "t_last": t, "step_mul": 1, "last_pos": t, "size": None,
                    "plan": None, "plan_try": t, "plan_note": None}
        self._plan(self.rec)
        log("timelapse: recording", rid, "- " + (self.rec["plan_note"] or ""))
        if self._writer is None:
            self._writer = threading.Thread(target=self._write_loop, daemon=True)
            self._writer.start()
            threading.Thread(target=self._watch, daemon=True).start()
        return self.rec

    def _plan(self, rec):
        """Work out the frames from the job file, if the job and where it sits on the bed are known."""
        try:
            info = self._job_info() or {}
        except Exception as e:  # noqa: BLE001
            log("timelapse: job info:", e)
            info = {}
        rec["job"] = info.get("job") or rec["job"]
        data, placement, ref = info.get("data"), info.get("placement"), info.get("ref")
        if info.get("job") == "live":
            rec["plan_note"] = "job still arriving, following the head for now"
            return
        if not data:
            rec["plan_note"] = "job file not captured: following the head"
            return
        rec["plan_try"] = float("inf")
        path = ruida_job_path(data)
        mode, targets = job_snapshot_plan(path)
        if not targets:
            rec["plan_note"] = "nothing to plan in the job file: following the head"
            return
        if placement == "absolute":
            offset = (0, 0)
        elif placement == "current" and ref:
            offset = tuple(ref)
        elif mode == "path":
            offset = (0, 0)  # only distances matter
        else:
            rec["plan_note"] = "job's position on the bed unknown (%s): following the head" % (placement or "?")
            return
        step = None
        if mode == "path":
            step = sum(math.hypot(path[i][0] - path[i - 1][0], path[i][1] - path[i - 1][1])
                       for i in range(2, len(path))) / (len(targets) + 1)  # path[0] is the 0,0 start
        rec["plan"] = SnapshotPlan(mode, targets, offset, step)
        if mode == "edge":
            rec["edge"] = targets[0][0] + offset[0]
        rec["plan_note"] = "planned %d frames from the job file (%s)" % (len(targets), mode)
        log("timelapse:", rec["plan_note"])

    def _capture(self, rec, t, x, y, kind):
        data = self.cam.frame_at(t + TL_CAMERA_LAG)
        if data is None:
            rec["no_frame"] = rec.get("no_frame", 0) + 1  # camera had nothing then (restarting?)
            return
        rec["n"] = rec.get("n", 0) + 1  # never reused, even after thinning
        name = "f%05d.jpg" % rec["n"]
        rec["frames"].append({"f": name, "t": round(t - rec["started"], 2), "x": round(x / 1000.0, 1),
                              "y": round(y / 1000.0, 1), "p": self._progress(), "kind": kind})
        rec["t_last"] = t
        p = self._progress()
        if p is not None:
            rec["p_last"] = p
        if rec["size"] is None:
            rec["size"] = jpeg_size(data)
        self.writes.put((os.path.join(rec["dir"], name), data))
        if len(rec["frames"]) >= TL_MAX_FRAMES:  # long job: keep every other frame, space them wider
            drop, keep = rec["frames"][1::2], rec["frames"][0::2]
            rec["frames"], rec["step_mul"] = keep, rec["step_mul"] * 2
            for f in drop:
                self.writes.put((os.path.join(rec["dir"], f["f"]), None))

    def _write_loop(self):
        while True:
            path, data = self.writes.get()
            try:
                if data is None:
                    os.remove(path)
                else:
                    with open(path, "wb") as f:
                        f.write(data)
            except OSError as e:
                log("timelapse: write failed:", e)

    def _watch(self):
        while True:
            time.sleep(1.0)
            with self.lock:
                rec = self.rec
                if rec and self.clock() - rec["last_pos"] > TL_END_AFTER:
                    self._finish(rec)

    def _finish(self, rec):
        self.rec = None
        self.cam.ring = None
        try:
            if rec["job"] in (None, "live"):
                info = self._job_info(rec["wall"]) or {}
                rec["job"] = info.get("job") or rec["job"]
        except Exception:  # noqa: BLE001
            pass
        meta = {"id": rec["id"], "started": rec["wall"], "seconds": round(rec["last_pos"] - rec["started"]),
                "job": rec["job"] if rec["job"] != "live" else None, "edge_mm": None if rec["edge"] is None else rec["edge"] / 1000.0,
                "size": rec["size"], "frames": rec["frames"], "reads": dict(self._stats() or {}),
                "plan": rec["plan_note"], "planned": len(rec["plan"].targets) if rec["plan"] else None,
                "no_frame": rec.get("no_frame", 0)}
        if not rec["frames"]:
            shutil.rmtree(rec["dir"], ignore_errors=True)
            log("timelapse: no frames (camera off?) - nothing kept")
            return
        self.writes.put((os.path.join(rec["dir"], "meta.json"), json.dumps(meta).encode()))
        log("timelapse: %s done, %d frames over %ds" % (rec["id"], len(rec["frames"]), meta["seconds"]))
        threading.Timer(2.0, self.prune).start()

    # ---- stored timelapses
    def _meta(self, rid):
        try:
            with open(os.path.join(self.path, rid, "meta.json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def list(self):
        out = []
        try:
            names = sorted((n for n in os.listdir(self.path) if TL_ID_RE.match(n)), reverse=True)
        except OSError:
            names = []
        for n in names:
            m = self._meta(n)
            if not m:
                continue
            d = os.path.join(self.path, n)
            size = sum(os.path.getsize(os.path.join(d, f["f"])) for f in m["frames"]
                       if os.path.exists(os.path.join(d, f["f"])))
            kinds = collections.Counter(f.get("kind") for f in m["frames"])
            out.append({"id": n, "started": m["started"], "seconds": m["seconds"], "job": m.get("job"),
                        "frames": len(m["frames"]), "bytes": size, "size": m.get("size"),
                        "at_edge": kinds.get("edge", 0), "reads": m.get("reads"), "plan": m.get("plan"),
                        "planned": m.get("planned")})
        return out

    def status(self):
        with self.lock:
            rec = self.rec
            cur = {"id": rec["id"], "frames": len(rec["frames"]), "job": rec["job"], "plan": rec["plan_note"],
                   "planned": len(rec["plan"].targets) if rec["plan"] else None} if rec else None
        items = self.list()
        keep, days = self._limits()
        return {"enabled": bool(self.cfg.get("timelapse")), "recording": cur, "items": items,
                "keep": keep, "days": days, "bytes": sum(i["bytes"] for i in items),
                "max_bytes": TL_MAX_BYTES, "free": self._free()}

    def frames(self, rid):
        if not TL_ID_RE.match(rid or ""):
            return None
        m = self._meta(rid)
        if not m:
            return None
        return m

    def frame_path(self, rid, name):
        if not TL_ID_RE.match(rid or "") or not re.match(r"^f\d{5}\.jpg$", name or ""):
            return None
        p = os.path.join(self.path, rid, name)
        return p if os.path.isfile(p) else None

    def avi(self, rid, fps=15):
        m = self.frames(rid)
        if not m or not m["frames"]:
            return None
        paths = [os.path.join(self.path, rid, f["f"]) for f in m["frames"]]
        paths = [p for p in paths if os.path.isfile(p)]
        if not paths:
            return None
        size = m.get("size")
        if not size:
            with open(paths[0], "rb") as f:
                size = jpeg_size(f.read(65536)) or (640, 480)
        return avi_mjpeg(paths, fps, tuple(size))

    def delete(self, rid):
        if not TL_ID_RE.match(rid or ""):
            return False
        with self.lock:
            if self.rec and self.rec["id"] == rid:
                raise RuntimeError("that timelapse is still recording")
        d = os.path.join(self.path, rid)
        if not os.path.isdir(d):
            return False
        shutil.rmtree(d, ignore_errors=True)
        return True

    def _free(self):
        try:
            st = os.statvfs(self.path)
            return st.f_bavail * st.f_frsize
        except OSError:
            return 0

    def _limits(self):
        keep, days = self.cfg.get("timelapse_keep"), self.cfg.get("timelapse_days")
        return (int(keep) if keep else TL_KEEP), (int(days) if days is not None else TL_DAYS)

    def prune(self):
        """Auto-delete: beyond the number kept, older than the days kept, over TL_MAX_BYTES in
        all, or while the SD card is short of space - oldest first. Never the one recording."""
        with self.prune_lock:
            keep, days = self._limits()
            now = time.time()
            items = self.list()  # newest first; the one recording has no meta.json yet
            total, gone = 0, []
            for i, it in enumerate(items):
                total += it["bytes"]
                old = days and it.get("started") and now - it["started"] > days * 86400
                if i >= keep or total > TL_MAX_BYTES or old:
                    gone.append(it)
            left = [it for it in items if it not in gone]
            while left and self._free() + sum(g["bytes"] for g in gone) < TL_MIN_FREE:
                gone.append(left.pop())  # SD card nearly full: the oldest of the rest
            for it in gone:
                shutil.rmtree(os.path.join(self.path, it["id"]), ignore_errors=True)
            if gone:
                log("timelapse: auto-deleted %d old timelapse%s (%.1f MB)" % (
                    len(gone), "" if len(gone) == 1 else "s", sum(g["bytes"] for g in gone) / 1048576.0))
            return len(gone)

    def run_cleanup(self, every=6 * 3600):
        """Auto-delete at start and every few hours, so the age limit applies without new jobs."""
        def loop():
            while True:
                try:
                    self.prune()
                except Exception as e:  # noqa: BLE001
                    log("timelapse: cleanup failed:", e)
                time.sleep(every)
        threading.Thread(target=loop, name="tl-cleanup", daemon=True).start()


class FrameCap:
    """Sends at most `fps` frames a second, whatever rate the camera itself runs at.

    Many cameras only offer 30 fps; at 1280x720 that is ~35 Mbit/s of MJPEG over the
    Bridge's WiFi.
    """

    def __init__(self, fps):
        self.dt = 1.0 / fps if fps and fps > 0 else 0.0
        self.due = None

    def allow(self, now):
        """Keeps a schedule of 1/fps slots rather than a minimum gap, so a 25 fps camera
        still gives 15 (not every other frame = 12.5)."""
        if not self.dt:
            return True
        if self.due is not None and now < self.due - 0.1 * self.dt:
            return False
        if self.due is None or now - self.due > self.dt:  # fell behind (slow camera): restart
            self.due = now
        self.due += self.dt
        return True


class CaptureStats:
    """Running counters for the open camera (reset on every open); autotune diffs them."""

    def __init__(self):
        self.raw = self.sent = self.sent_bytes = self.bad = 0
        self.max_gap = 0.0
        self.last = None

    def frame(self, now, sent_bytes=None):
        self.raw += 1
        if self.last is not None:
            self.max_gap = max(self.max_gap, now - self.last)
        self.last = now
        if sent_bytes is not None:
            self.sent += 1
            self.sent_bytes += sent_bytes

    def snap(self):
        return {"raw": self.raw, "sent": self.sent, "bytes": self.sent_bytes, "bad": self.bad}


# A viewer on slow WiFi can't take every frame. With the default (large, auto-growing) socket
# buffer, frames queue in the kernel and the picture falls seconds behind the laser head.
# A small buffer makes the write wait instead, and wait_frame then hands over the newest frame:
# the viewer gets fewer frames, but current ones. (Linux doubles this; ~1 frame at 720p.)
STREAM_SNDBUF = 64 * 1024

SPEEDTEST_CHUNK = os.urandom(65536)  # random: nothing on the way can compress it
TUNE_FPS = 15            # LightBurn gains nothing from more; less WiFi load and heat
TUNE_BUDGET_MBPS = 16.0  # what the Pi's WiFi sustains to a viewer with room to spare
TUNE_SECONDS = 5.0       # measured per resolution, after warm-up
TUNE_WARMUP = 2.0        # auto exposure settles, first frames are often slow
TUNE_MAX_GAP = 1.0       # a longer pause between frames looks like a freeze


def judge_mode(r, fps, budget_mbps):
    """Fill in ok / why for one measured resolution."""
    if r.get("error"):
        r["ok"], r["why"] = False, r["error"]
        return r
    want = min(fps, r.get("camera_fps") or fps)
    if r["fps"] < want * 0.7:
        r["ok"], r["why"] = False, "only %.1f fps (dim light? auto exposure slows some cameras)" % r["fps"]
    elif r["max_gap"] > TUNE_MAX_GAP:
        r["ok"], r["why"] = False, "stalled for %.1f s" % r["max_gap"]
    elif r["bad"]:
        r["ok"], r["why"] = False, "%d corrupt frames" % r["bad"]
    elif r["mbps"] > budget_mbps:
        r["ok"], r["why"], r["too_heavy"] = False, "%.1f Mbit/s - too much for WiFi" % r["mbps"], True
    else:
        r["ok"], r["why"] = True, "smooth"
    return r


def pick_mode(results):
    """Sharpest resolution that passed; ties go to the higher frame rate, then less bandwidth.

    If every smooth one is over the WiFi budget, the lightest of them is still better than
    keeping a setting that is heavier still: it's picked and marked over_budget."""
    good = [r for r in results if r.get("ok")]
    if good:
        return max(good, key=lambda r: (r["width"] * r["height"], round(r["fps"]), -r["mbps"]))
    smooth = [r for r in results if r.get("too_heavy")]
    if not smooth:
        return None
    best = min(smooth, key=lambda r: r["mbps"])
    best["over_budget"] = True
    return best


class Camera:
    """Owns the capture device. Publishes live frames, or the placeholder when no camera is usable."""

    def __init__(self, cfg, placeholder):
        self.cfg = cfg
        self.placeholder = placeholder
        self.animated = None  # LivePlaceholder: dot + timer so viewers see the Bridge is alive
        if placeholder:
            try:
                self.animated = LivePlaceholder(placeholder)
            except Exception as e:  # noqa: BLE001 - any odd image just stays static
                log("placeholder will not animate:", e)
        self.waiting_since = None  # when we started serving the placeholder
        self.state = "starting"  # starting | searching | streaming | idle | error
        self.message = ""
        self.info = {}
        self.cam_id = None
        self.fd = None
        self.fd_lock = threading.RLock()
        self.frame = None
        self.frame_id = 0
        self.live = False
        self.cond = threading.Condition()
        self.reopen = threading.Event()
        self.running = True
        self.fps_measured = 0.0
        self.clients = 0
        self.clients_lock = threading.Lock()
        self.started = time.time()
        self.last_error_time = None
        # pause the camera when nobody watches (0 disables)
        self.idle_after = float(os.environ.get("CAM_IDLE_SECONDS", "30"))
        self.last_use = time.time()
        self.wake = threading.Event()
        self.override = None  # {"width","height","fps"} tried by autotune instead of the saved ones
        self.stats = CaptureStats()
        self.tune = {"running": False}
        self.tune_lock = threading.Lock()
        self.events = None  # CameraEvents, set by main()
        self.ring = None  # deque of (time, jpeg) of every camera frame while a timelapse records

    # ------------------------------------------------------------ state

    def _set(self, state, message=""):
        old = self.state
        if state != self.state or message != self.message:
            log("state:", state, message)
            if state == "error":
                self.last_error_time = time.time()
        self.state, self.message = state, message
        if self.events and state != old:
            try:
                self.events.state_change(old, state, message)
            except Exception as e:  # noqa: BLE001 - logging must never stop the camera
                log("camera events:", e)

    def _publish(self, data, live):
        with self.cond:
            self.frame = data
            self.frame_id += 1
            self.live = live
            self.cond.notify_all()

    def touch(self):
        """Someone wants frames: keep the camera running / wake it up."""
        self.last_use = time.time()
        self.wake.set()

    def is_idle(self):
        return (self.idle_after > 0 and self.clients == 0
                and time.time() - self.last_use > self.idle_after)

    def latest_frame(self, timeout=5.0):
        """Current frame, waiting for a fresh one if the camera is just waking up."""
        self.touch()
        fid, frame = self.wait_frame(-1, 0)
        deadline = time.time() + timeout
        while frame is None and time.time() < deadline:
            fid, frame = self.wait_frame(fid, max(0.05, deadline - time.time()))
        return frame

    def wait_frame(self, last_id, timeout=5.0):
        with self.cond:
            if self.frame_id == last_id:
                self.cond.wait(timeout)
            return self.frame_id, self.frame

    def _placeholder_frame(self):
        """The "Camera not connected" image, with the timer/dot updated when it can animate."""
        if self.animated:
            waited = time.time() - self.waiting_since
            try:
                return self.animated.frame(waited, pulse=int(waited) % 2 == 0)
            except Exception as e:  # noqa: BLE001 - never let the animation stop the stream
                log("placeholder animation failed, serving it static:", e)
                self.animated = None
        return self.placeholder

    def _idle(self, seconds):
        """Sleep while serving the placeholder once a second; return early on reopen."""
        end = time.time() + seconds
        if self.waiting_since is None:
            self.waiting_since = time.time()
        while self.running and not self.reopen.is_set() and time.time() < end:
            if self.placeholder:
                self._publish(self._placeholder_frame(), False)
            tick = 1.0 - (time.time() - self.waiting_since) % 1.0  # on the timer's next second
            self.reopen.wait(min(tick, max(0.0, end - time.time())))

    # ------------------------------------------------------------ choose device

    def _pick(self):
        want = self.cfg.get("device")
        cams = list_cameras()
        usable = [c for c in cams if c.get("mjpeg")]
        if want and want != "auto":
            path = resolve_device(want)
            if path:
                return want, path, None
            if usable:
                c = usable[0]
                return c["id"], c["path"], "Saved camera not found - using %s instead" % c["name"]
            return None, None, "Saved camera is not plugged in"
        if usable:
            return usable[0]["id"], usable[0]["path"], None
        if cams:
            bad = cams[0]
            if bad.get("error"):
                return None, None, "%s is busy or not accessible (%s)" % (bad["path"], bad["error"])
            return None, None, "%s does not support MJPEG - use an MJPEG-capable UVC camera" % bad["name"]
        return None, None, "No USB camera detected"

    # ------------------------------------------------------------ open / close

    def _open(self, path, cam_id):
        w, h, fps = self._wanted()
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        maps = []
        try:
            cap, _ = querycap(fd)
            fmt = v4l2_format(type=BUF_TYPE_CAPTURE)
            fmt.fmt.pix.width, fmt.fmt.pix.height = w, h
            fmt.fmt.pix.pixelformat = PIX_FMT_MJPEG
            fcntl.ioctl(fd, VIDIOC_S_FMT, fmt)
            if fmt.fmt.pix.pixelformat not in (PIX_FMT_MJPEG, PIX_FMT_JPEG):
                raise RuntimeError("camera does not support MJPEG output (offers %s)" % fourcc_str(fmt.fmt.pix.pixelformat))

            parm = v4l2_streamparm(type=BUF_TYPE_CAPTURE)
            parm.parm.capture.timeperframe.numerator = 1
            parm.parm.capture.timeperframe.denominator = max(1, int(fps))
            try:
                fcntl.ioctl(fd, VIDIOC_S_PARM, parm)
            except OSError:
                pass

            self._apply_saved_controls(fd, cam_id)

            req = v4l2_requestbuffers(count=4, type=BUF_TYPE_CAPTURE, memory=MEMORY_MMAP)
            fcntl.ioctl(fd, VIDIOC_REQBUFS, req)
            if req.count < 2:
                raise RuntimeError("camera gave too few buffers")
            for i in range(req.count):
                buf = v4l2_buffer(index=i, type=BUF_TYPE_CAPTURE, memory=MEMORY_MMAP)
                fcntl.ioctl(fd, VIDIOC_QUERYBUF, buf)
                maps.append(mmap.mmap(fd, buf.length, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE,
                                      offset=buf.m.offset))
                fcntl.ioctl(fd, VIDIOC_QBUF, buf)
            fcntl.ioctl(fd, VIDIOC_STREAMON, ctypes.c_int(BUF_TYPE_CAPTURE))
        except Exception:
            self._close(fd, maps, streaming=False)
            raise

        tpf = parm.parm.capture.timeperframe
        actual = (fmt.fmt.pix.width, fmt.fmt.pix.height)
        self.info = {
            "device": path,
            "id": cam_id,
            "name": cap.card.decode(errors="ignore"),
            "bus": cap.bus_info.decode(errors="ignore"),
            "width": actual[0],
            "height": actual[1],
            "fps": round(tpf.denominator / tpf.numerator, 2) if tpf.numerator else None,
            "requested": {"width": w, "height": h, "fps": fps},
        }
        return fd, maps

    def _wanted(self):
        o = self.override
        if o:
            return o["width"], o["height"], o["fps"]
        return self.cfg.get("width"), self.cfg.get("height"), self.cfg.get("fps")

    def _apply_saved_controls(self, fd, cam_id):
        saved = self.cfg.controls_for(cam_id)
        if not saved:
            return
        # auto/mode switches (menus, booleans) first so the manual values they unlock stick
        try:
            kinds = {c["id"]: c["type"] for c in list_controls(fd)}
        except OSError:
            kinds = {}
        modes = [(c, v) for c, v in saved.items() if kinds.get(int(c)) in ("menu", "bool")]
        values = [(c, v) for c, v in saved.items() if kinds.get(int(c)) not in ("menu", "bool")]
        for cid, val in modes:
            try:
                set_control(fd, int(cid), val)
            except OSError as e:
                log("could not restore control", cid, "=", val, ":", e)
        # a manual value that its auto switch now overrides (exposure while auto exposure is on)
        # is refused by the camera: leave it saved for when manual mode comes back, don't set it
        try:
            inactive = {c["id"] for c in list_controls(fd) if c.get("inactive")}
        except OSError:
            inactive = set()
        for cid, val in values:
            if int(cid) in inactive:
                continue
            try:
                set_control(fd, int(cid), val)
            except OSError as e:
                log("could not restore control", cid, "=", val, ":", e)

    def _close(self, fd, maps, streaming=True):
        if streaming:
            try:
                fcntl.ioctl(fd, VIDIOC_STREAMOFF, ctypes.c_int(BUF_TYPE_CAPTURE))
            except OSError:
                pass
        for m in maps:
            try:
                m.close()
            except Exception:
                pass
        try:
            os.close(fd)
        except OSError:
            pass

    # ------------------------------------------------------------ main loop

    def run(self):
        while self.running:
            self.reopen.clear()
            cam_id, path, note = self._pick()
            if not path:
                self.info = {}
                self.cam_id = None
                self._set("searching", note)
                self._idle(2)
                continue
            try:
                fd, maps = self._open(path, cam_id)
            except Exception as e:
                msg = os.strerror(e.errno) if isinstance(e, OSError) and e.errno else str(e)
                if isinstance(e, OSError) and e.errno == errno.EBUSY:
                    msg = "%s is in use by another program" % path
                self._set("error", "Could not start camera: %s" % msg)
                self._idle(3)
                continue
            with self.fd_lock:
                self.fd, self.cam_id = fd, cam_id
            self._set("streaming", note or "")
            self.waiting_since = None
            log("streaming", self.info)
            went_idle = False
            try:
                went_idle = self._loop(fd, maps)
                if self.reopen.is_set():
                    self._set("starting", "Applying new settings")
            except Exception as e:
                gone = not os.path.exists(path)
                self._set("searching" if gone else "error",
                          "Camera unplugged" if gone else "Capture stopped: %s" % e)
            finally:
                with self.fd_lock:
                    self.fd = None
                    self._close(fd, maps)
                self.fps_measured = 0.0
            if went_idle:
                self._sleep_until_needed()
                continue
            if not self.reopen.is_set():
                self._idle(1)

    def _sleep_until_needed(self):
        """Camera closed because nobody is watching; reopen when a viewer/snapshot arrives."""
        self._set("idle", "Paused - nobody is watching (wakes up on the next viewer)")
        with self.cond:
            self.frame, self.live = None, False  # don't hand out a stale frame later
        while self.running and not self.reopen.is_set() and self.is_idle():
            self.wake.wait(1.0)
            self.wake.clear()
        self._set("starting", "Waking up")

    def _loop(self, fd, maps):
        """Capture until stopped. Returns True if it stopped because nobody is watching."""
        count, t0 = 0, time.time()
        bad = 0
        cap = FrameCap(self._wanted()[2])
        self.stats = stats = CaptureStats()
        raw0 = 0
        while self.running and not self.reopen.is_set():
            if self.is_idle():
                return True
            r, _, _ = select.select([fd], [], [], 3.0)
            if not r:
                raise RuntimeError("no frames from camera for 3 s")
            buf = v4l2_buffer(type=BUF_TYPE_CAPTURE, memory=MEMORY_MMAP)
            fcntl.ioctl(fd, VIDIOC_DQBUF, buf)
            data = maps[buf.index][: buf.bytesused]
            fcntl.ioctl(fd, VIDIOC_QBUF, buf)
            if len(data) < 128 or data[:2] != b"\xff\xd8":
                bad += 1
                stats.bad += 1
                if bad > 50:
                    raise RuntimeError("camera is sending corrupt frames")
                continue
            bad = 0
            now = time.time()
            ring = self.ring
            if ring is not None:
                ring.append((now, data))
            if not cap.allow(now):  # over the fps setting: skip, saves WiFi and CPU
                stats.frame(now)
                continue
            stats.frame(now, len(data))
            self._publish(data, True)
            count += 1
            if now - t0 >= 2.0:
                self.fps_measured = round(count / (now - t0), 1)
                if self.events:
                    self.events.fps_sample((stats.raw - raw0) / (now - t0), self.info.get("fps"))
                raw0 = stats.raw
                count, t0 = 0, now
        return False

    def frame_at(self, t, within=0.3):
        """The buffered camera frame taken closest to time t (needs self.ring)."""
        ring = self.ring
        if not ring:
            return None
        best = min(list(ring), key=lambda f: abs(f[0] - t))
        return best[1] if abs(best[0] - t) <= within else None

    # ------------------------------------------------------------ autotune

    def start_autotune(self, fps=TUNE_FPS, budget_mbps=TUNE_BUDGET_MBPS):
        """Try every resolution the camera offers, keep the best. Runs in the background."""
        with self.tune_lock:
            if self.tune.get("running"):
                raise RuntimeError("auto-tune is already running")
            if self.state != "streaming" and self.state != "idle":
                raise RuntimeError("no camera to tune (%s)" % (self.message or self.state))
            self.tune = {"running": True, "fps": fps, "budget_mbps": budget_mbps,
                         "results": [], "step": "starting", "best": None, "error": None}
        threading.Thread(target=self._autotune, args=(fps, budget_mbps), daemon=True).start()

    def _wait_streaming(self, w, h, timeout=10.0):
        end = time.time() + timeout
        time.sleep(0.3)  # let the capture thread notice the reopen
        while time.time() < end:
            self.touch()
            if self.state == "streaming" and not self.reopen.is_set() and self.info.get("width"):
                return True  # if the camera picked a different size, measure what it gives
            time.sleep(0.1)
        return False

    def measure(self, w, h, fps, warmup=TUNE_WARMUP, seconds=TUNE_SECONDS):
        """Open the camera at w x h and count what actually comes out."""
        self.override = {"width": w, "height": h, "fps": fps}
        self.reopen.set()
        r = {"width": w, "height": h}
        if not self._wait_streaming(w, h):
            r["error"] = self.message or "camera did not start"
            return r
        end = time.time() + warmup
        while time.time() < end:
            self.touch()
            time.sleep(0.1)
        st = self.stats
        a, t0 = st.snap(), time.time()
        st.max_gap = 0.0
        end = t0 + seconds
        while time.time() < end:
            self.touch()
            time.sleep(0.1)
            if self.stats is not st or self.state != "streaming":
                r["error"] = self.message or "camera stopped during the test"
                return r
        b, dt = st.snap(), time.time() - t0
        sent = b["sent"] - a["sent"]
        r.update({
            "width": self.info.get("width", w), "height": self.info.get("height", h),
            "camera_fps": self.info.get("fps"),
            "raw_fps": round((b["raw"] - a["raw"]) / dt, 1),
            "fps": round(sent / dt, 1),
            "frame_kb": round((b["bytes"] - a["bytes"]) / sent / 1024.0, 1) if sent else 0,
            "mbps": round((b["bytes"] - a["bytes"]) * 8 / dt / 1e6, 1),
            "max_gap": round(st.max_gap, 2),
            "bad": b["bad"] - a["bad"],
        })
        return r

    def _autotune(self, fps, budget_mbps):
        t = self.tune
        before = self._wanted()
        try:
            end = time.time() + 10
            while self.state != "streaming" and time.time() < end:  # wake it if paused
                self.touch()
                time.sleep(0.1)
            modes = self.modes()
            sizes = []
            for m in modes:
                if (m["width"], m["height"]) not in sizes:
                    sizes.append((m["width"], m["height"]))
            if not sizes:
                raise RuntimeError("the camera did not list any MJPEG resolutions")
            for i, (w, h) in enumerate(sizes):
                if not self.running:
                    return
                t["step"] = "testing %dx%d (%d of %d)" % (w, h, i + 1, len(sizes))
                r = judge_mode(self.measure(w, h, fps), fps, budget_mbps)
                log("autotune:", r)
                t["results"].append(r)
            best = pick_mode(t["results"])
            if best is None:
                raise RuntimeError("no resolution ran smoothly - kept the old settings. "
                                   "Check the camera's cable and power, or the light level")
            t["best"] = best
            self.cfg.update(width=best["width"], height=best["height"], fps=fps)
            t["step"] = "done"
            log("autotune picked %dx%d at %d fps" % (best["width"], best["height"], fps))
        except Exception as e:  # noqa: BLE001 - report it, keep the old settings
            t["error"] = str(e)
            t["step"] = "failed"
            log("autotune failed:", e)
        finally:
            self.override = None
            if not t.get("best"):
                self.cfg.update(width=before[0], height=before[1], fps=before[2])
            self.reopen.set()
            t["running"] = False

    # ------------------------------------------------------------ controls

    def controls(self):
        with self.fd_lock:
            if self.fd is None:
                return []
            return list_controls(self.fd)

    def modes(self, dev_id=None):
        """Supported MJPEG modes for a camera (current one if streaming and dev_id matches)."""
        with self.fd_lock:
            if self.fd is not None and (dev_id is None or dev_id == self.cam_id):
                return enum_modes(self.fd)
        path = resolve_device(dev_id) if dev_id else None
        if not path:
            return []
        try:
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        except OSError:
            return []
        try:
            return enum_modes(fd)
        finally:
            os.close(fd)

    def set_control(self, cid, value):
        with self.fd_lock:
            if self.fd is None:
                raise RuntimeError("camera is not streaming")
            set_control(self.fd, cid, value)
            actual = get_control(self.fd, cid)
            cam_id = self.cam_id
        self.cfg.set_control(cam_id, cid, value)
        return actual

    def reset_controls(self):
        with self.fd_lock:
            if self.fd is None:
                raise RuntimeError("camera is not streaming")
            ctrls = list_controls(self.fd)
            for c in sorted(ctrls, key=lambda c: 0 if c["type"] in ("menu", "bool") else 1):
                if not c["readonly"]:
                    try:
                        set_control(self.fd, c["id"], c["default"])
                    except OSError:
                        pass
            cam_id = self.cam_id
        self.cfg.clear_controls(cam_id)

    def client(self, delta):
        with self.clients_lock:
            self.clients += delta
        self.touch()


# ======================================================================== HTTP

BOUNDARY = "lbcamframe"


def local_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return ips


def host_allowed(host_header, extra=None):
    """
    Accept only requests addressed to this device: an IP, localhost, a .local name, or this
    host's name. Blocks DNS-rebinding (evil.example resolving to the Bridge's IP).
    """
    import ipaddress
    if not host_header:
        return True  # HTTP/1.0 clients without Host
    h = host_header.strip().lower()
    if h.startswith("["):  # [IPv6]:port
        h = h[1:h.find("]")] if "]" in h else h
    elif h.count(":") == 1:
        h = h.split(":")[0]
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        pass
    me = socket.gethostname().lower()
    allowed = {"localhost", me, me + ".local"}
    allowed.update(x.strip().lower() for x in (extra or os.environ.get("CAM_ALLOWED_HOSTS", "")).split(",") if x.strip())
    return h in allowed or h.endswith(".local")


def make_handler(cam, cfg, dashboard, updater, net=None, laser=None, ruida=None, jobs=None, power=None,
                 wifi=None, viewers=None, timelapse=None):
    viewers = viewers or Viewers()
    health_cache = {"t": 0.0, "v": {}}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"
        server_version = "lbcam/" + VERSION

        def log_message(self, fmt, *args):
            pass

        # ---------------------------------------------------- utils
        def _send(self, code, ctype, body, head=False):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, "application/json", json.dumps(obj).encode())

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 65536:
                return {}
            try:
                return json.loads(self.rfile.read(n).decode() or "{}")
            except ValueError:
                return None

        def _guard(self, changing):
            """None if the request may proceed, else an error message (sent as 403)."""
            if not host_allowed(self.headers.get("Host")):
                return "Host not allowed"
            if changing:
                # Custom header => browsers need a CORS preflight for cross-site requests,
                # which this server never approves. Blocks CSRF from other websites.
                if self.headers.get("X-LBCam") != "1":
                    return "Missing X-LBCam header (requests must come from the dashboard)"
                origin = self.headers.get("Origin")
                if origin and origin != "null":
                    if urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
                        return "Cross-site request blocked"
            return None

        # ---------------------------------------------------- routes
        def do_OPTIONS(self):
            self._send(403, "text/plain", b"cross-origin requests are not allowed")

        def do_HEAD(self):
            self._route(head=True)

        def do_GET(self):
            self._route(head=False)

        def _route(self, head):
            err = self._guard(False)
            if err:
                return self._send(403, "text/plain", err.encode(), head)
            u = urlparse(self.path)
            p = u.path.rstrip("/") or "/"
            if p in ("/", "/index.html", "/monitor", "/control"):  # one page, three views
                return self._send(200, "text/html; charset=utf-8", dashboard, head)
            if p in ("/stream", "/stream.mjpg", "/video", "/mjpeg", "/snapshot", "/snapshot.jpg", "/image.jpg", "/jpg") \
                    and viewers.blocked(self.client_address[0]):
                return self._json({"error": "camera disconnected for this device from the dashboard"}, 403)
            if p in ("/stream", "/stream.mjpg", "/video", "/mjpeg"):
                if head:
                    return self._send(200, "multipart/x-mixed-replace; boundary=" + BOUNDARY, b"", True)
                qs = parse_qs(u.query)
                try:
                    fps = float((qs.get("fps") or ["0"])[0])
                except ValueError:
                    fps = 0.0
                return self._stream(max(0.0, min(fps, 60.0)), (qs.get("who") or [""])[0])
            if p in ("/snapshot", "/snapshot.jpg", "/image.jpg", "/jpg"):
                if head:  # URL checks (LightBurn) shouldn't wake the camera or ever fail
                    return self._send(200, "image/jpeg", b"", True)
                frame = cam.latest_frame(5)
                if frame is None:
                    return self._send(503, "text/plain", b"camera starting", head)
                return self._send(200, "image/jpeg", frame, head)
            if p == "/status":
                return self._json(self._status())
            if p == "/api/state":
                return self._json(self._state())
            if p == "/api/autotune":
                return self._json(cam.tune)
            if p == "/api/speedtest":  # auto-tune times this download to size the WiFi budget
                try:
                    mb = min(8, max(1, int((parse_qs(u.query).get("mb") or ["2"])[0])))
                except ValueError:
                    mb = 2
                chunks = mb * 16  # 64 KiB each
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(chunks * len(SPEEDTEST_CHUNK)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if not head:
                    try:
                        for _ in range(chunks):
                            self.wfile.write(SPEEDTEST_CHUNK)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                return
            if p == "/api/cameras":
                return self._json(cameras_cached())
            if p == "/api/modes":
                dev = (parse_qs(u.query).get("device") or [None])[0]
                return self._json(cam.modes(dev if dev and dev != "auto" else None))
            if p == "/api/controls":
                return self._json(cam.controls())
            if p == "/api/update":
                return self._json(updater.info())
            if p == "/api/network":
                return self._json(net.info() if net else {"available": False, "error": "disabled"})
            if p == "/api/laser":
                if not laser:
                    return self._json({"state": "unknown", "message": "Laser check not available"})
                out = dict(laser.check(fresh="fresh" in parse_qs(u.query)))
                if ruida:
                    ruida.want()
                    out["controller"] = ruida.status()
                return self._json(out)
            if p == "/api/jobs":
                if not jobs:
                    return self._json({"capture": {"state": "not available"}, "jobs": [], "live": None,
                                       "running": None})
                live_start, live = jobs.asm.live()
                return self._json({"capture": jobs.status(), "jobs": jobs.store.list(),
                                   "live": {"start": live_start, "bytes": len(live)} if live else None,
                                   "running": jobs.running_job()})
            if p == "/api/laser/record":
                if not jobs:
                    return self._json({"error": "not available"}, 409)
                return self._json(dict(jobs.rec.status(), capture=jobs.status()["state"]))
            if p.startswith("/api/jobs/") and p.endswith(".rd"):
                jid = p[len("/api/jobs/"):-3]
                data = None
                if jobs and jid == "live":
                    data = jobs.asm.live()[1]
                elif jobs:
                    data = jobs.store.read(jid)
                if data is None:
                    return self._json({"error": "no such job"}, 404)
                return self._send(200, "application/octet-stream", data, head)
            if p == "/api/health":
                if time.time() - health_cache["t"] > 5:
                    h = pi_health()
                    if power:
                        h["boots"] = power.summary()
                    if cam.events:
                        h["camera_events"] = cam.events.summary()
                    if wifi:
                        h["wifi"] = wifi.summary()
                    health_cache["v"], health_cache["t"] = h, time.time()
                return self._json(health_cache["v"])
            if p == "/api/timelapses":
                return self._json(timelapse.status() if timelapse else {"enabled": False, "items": []})
            if p.startswith("/api/timelapses/") and timelapse:
                rest = p[len("/api/timelapses/"):]
                if rest.endswith(".json"):
                    m = timelapse.frames(rest[:-5])
                    return self._json(m) if m else self._json({"error": "no such timelapse"}, 404)
                if rest.endswith(".avi"):
                    try:
                        fps = max(1, min(60, int((parse_qs(u.query).get("fps") or ["15"])[0])))
                    except ValueError:
                        fps = 15
                    out = timelapse.avi(rest[:-4], fps)
                    if not out:
                        return self._json({"error": "no such timelapse"}, 404)
                    length, chunks = out
                    self.send_response(200)
                    self.send_header("Content-Type", "video/x-msvideo")
                    self.send_header("Content-Length", str(length))
                    self.send_header("Content-Disposition", 'attachment; filename="timelapse-%s.avi"' % rest[:-4])
                    self.end_headers()
                    if not head:
                        try:
                            for c in chunks:
                                self.wfile.write(c)
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                    return
                rid, _, name = rest.partition("/")
                fp = timelapse.frame_path(rid, name)
                if not fp:
                    return self._json({"error": "no such frame"}, 404)
                with open(fp, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "max-age=86400")  # frames never change
                self.end_headers()
                if not head:
                    self.wfile.write(data)
                return
            if p == "/api/wifi":
                return self._json(wifi.history() if wifi else {"samples": []})
            if p == "/api/viewers":
                return self._json({"viewers": viewers.list(), "blocked": viewers.block_list(),
                                   "you": self.client_address[0]})
            if p == "/api/camera/events":
                return self._json({"events": cam.events.history() if cam.events else []})
            if p == "/api/power":
                return self._json({"boots": power.history() if power else []})
            if p == "/api/logs":
                try:
                    n = int((parse_qs(u.query).get("n") or ["300"])[0])
                except ValueError:
                    n = 300
                return self._json(recent_log(n))
            self._send(404, "text/plain", b"not found", head)

        def do_POST(self):
            err = self._guard(True)
            if err:
                return self._json({"error": err}, 403)
            p = urlparse(self.path).path.rstrip("/")
            if p == "/api/update":
                return self._upload()
            body = self._body()
            if body is None:
                return self._json({"error": "invalid JSON"}, 400)
            try:
                if p == "/api/laser/command":
                    if not ruida:
                        return self._json({"error": "laser control isn't available"}, 409)
                    name = str(body.get("cmd") or "")
                    if name == "resume":
                        # Resume makes the laser fire again, maybe with nobody at the machine: it
                        # needs the update password when one is set (Pause/Stop never do).
                        if updater.password_set() and not body.get("password"):
                            raise PermissionError("Resume needs the Bridge password")
                        updater.check_password(body.get("password"))
                    try:
                        ruida.command(name, who=self.client_address[0])
                    except RuidaCommandError as e:
                        return self._json({"error": "Couldn't %s: %s" % (name, e)}, 409)
                    return self._json({"ok": True, "cmd": name})
                if p in ("/api/laser/origin", "/api/laser/frame", "/api/laser/home", "/api/laser/jog"):
                    if not ruida:
                        return self._json({"error": "laser control isn't available"}, 409)
                    who = self.client_address[0]
                    try:
                        if p == "/api/laser/origin":
                            return self._json(dict(ok=True, **ruida.go_to_origin(who=who)))
                        if p == "/api/laser/home":
                            return self._json(dict(ok=True, **ruida.home(who=who)))
                        if p == "/api/laser/jog":  # {"dx","dy"} or {"x","y"} in mm, optional "speed" mm/s
                            num = lambda k: None if body.get(k) is None else float(body[k])
                            return self._json(dict(ok=True, **ruida.jog(
                                dx=num("dx") or 0.0, dy=num("dy") or 0.0, x=num("x"), y=num("y"),
                                speed=num("speed") or FRAME_SPEED, who=who)))
                        kind = str(body.get("kind") or "box")
                        data = jobs.store.read(str(body.get("job") or "")) if jobs else None
                        if data is None:
                            raise RuidaCommandError("that job isn't stored on the Bridge")
                        geo = ruida_job_geometry(data)
                        outline = frame_outline(geo, kind)
                        return self._json(dict(ok=True, points=len(outline), **ruida.frame(
                            outline, who=who, label=kind + " frame", from_head=geo["placement"] == "current")))
                    except RuidaCommandError as e:
                        what = {"/api/laser/origin": "go to origin", "/api/laser/home": "home",
                                "/api/laser/jog": "move"}.get(p, "frame")
                        return self._json({"error": "Couldn't %s: %s" % (what, e)}, 409)
                if p == "/api/laser/scan":  # POST, so the X-LBCam/Origin checks apply
                    if not ruida:
                        return self._json({"error": "not available"}, 409)
                    start, count = (int(str(body.get(k, d)), 0) for k, d in (("start", "0x200"), ("count", "256")))
                    try:
                        return self._json(ruida.scan(start, count, who=self.client_address[0]))
                    except RuidaCommandError as e:
                        return self._json({"error": str(e)}, 409)
                if p == "/api/laser/record":
                    if not jobs or not jobs.enabled:
                        return self._json({"error": "packet capture is off"}, 409)
                    secs = jobs.rec.start(body.get("seconds", 30))
                    log("recording laser traffic for %ds (from %s)" % (secs, self.client_address[0]))
                    return self._json({"ok": True, "seconds": secs})
                if p == "/api/jobs/clear":
                    if jobs:
                        jobs.store.clear()
                        log("job history cleared from %s" % self.client_address[0])
                    return self._json({"ok": True})
                if p == "/api/network":
                    return self._json(dict(ok=True, **net.apply(body)))
                if p == "/api/network/confirm":
                    net.confirm()
                    return self._json({"ok": True})
                if p == "/api/network/revert":
                    net.revert("reverted from dashboard")
                    return self._json({"ok": True})
                if p == "/api/update/password":
                    updater.set_password(str(body.get("new") or ""), body.get("current"))
                    return self._json({"ok": True})
                if p == "/api/update/rollback":
                    v = updater.rollback(body.get("password"))
                    return self._json({"ok": True, "version": v, "restarting": True})
                if p == "/api/viewers/disconnect":
                    minutes = float(body.get("block_minutes", 10))
                    if not (0 <= minutes <= 24 * 60):
                        raise ValueError("block_minutes 0-1440")
                    if not viewers.disconnect(int(body["id"]), minutes * 60):
                        return self._json({"error": "no such viewer"}, 404)
                    return self._json({"ok": True})
                if p == "/api/timelapses/delete":
                    if not timelapse or not timelapse.delete(str(body.get("id") or "")):
                        return self._json({"error": "no such timelapse"}, 404)
                    return self._json({"ok": True})
                if p == "/api/viewers/allow":
                    viewers.unblock(str(body["ip"]))
                    return self._json({"ok": True})
                if p == "/api/autotune":
                    fps = int(body.get("fps", TUNE_FPS))
                    budget = float(body.get("budget_mbps", TUNE_BUDGET_MBPS))
                    if not (1 <= fps <= 60) or not (1 <= budget <= 200):
                        raise ValueError("fps 1-60, budget_mbps 1-200")
                    cam.start_autotune(fps, budget)
                    return self._json({"ok": True, "tune": cam.tune})
                if p == "/api/config":
                    if cam.tune.get("running"):
                        raise RuntimeError("auto-tune is running - wait for it to finish")
                    upd = {}
                    if "device" in body:
                        upd["device"] = str(body["device"]) or "auto"
                    for k in ("width", "height", "fps"):
                        if k in body:
                            v = int(body[k])
                            if not (1 <= v <= 10000):
                                raise ValueError("%s out of range" % k)
                            upd[k] = v
                    for k in ("flip_x", "flip_y", "timelapse"):
                        if k in body:
                            if not isinstance(body[k], bool):
                                raise ValueError("%s must be true or false" % k)
                            upd[k] = body[k]
                    for k, lo, hi in (("timelapse_keep", 1, 100), ("timelapse_days", 0, 3650)):
                        if k in body:
                            v = body[k]
                            if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
                                raise ValueError("%s must be a whole number %d-%d" % (k, lo, hi))
                            upd[k] = v
                    cfg.update(**upd)
                    if timelapse and ({"timelapse_keep", "timelapse_days"} & set(upd)):
                        threading.Thread(target=timelapse.prune, daemon=True).start()
                    if set(upd) - {"flip_x", "flip_y", "timelapse", "timelapse_keep", "timelapse_days"}:
                        cam.reopen.set()  # only camera settings need the camera reopened
                    return self._json({"ok": True, "config": cfg.public()})
                if p == "/api/control":
                    actual = cam.set_control(int(body["id"]), int(body["value"]))
                    return self._json({"ok": True, "value": actual, "controls": cam.controls()})
                if p == "/api/controls/reset":
                    cam.reset_controls()
                    return self._json({"ok": True, "controls": cam.controls()})
                if p == "/api/restart":
                    cam.reopen.set()
                    return self._json({"ok": True})
            except (UpdateError, NetError) as e:
                return self._json({"error": str(e)}, 400)
            except PermissionError as e:
                return self._json({"error": str(e)}, 403)
            except (KeyError, ValueError, TypeError) as e:
                return self._json({"error": "bad request: %s" % e}, 400)
            except OSError as e:
                return self._json({"error": "camera rejected it: %s" % os.strerror(e.errno or 0)}, 409)
            except RuntimeError as e:
                return self._json({"error": str(e)}, 409)
            self._json({"error": "not found"}, 404)

        def _upload(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0:
                return self._json({"error": "no file received"}, 400)
            if n > MAX_UPDATE_BYTES:
                return self._json({"error": "update file is too large"}, 413)
            blob = b""
            while len(blob) < n:
                chunk = self.rfile.read(min(65536, n - len(blob)))
                if not chunk:
                    break
                blob += chunk
            if len(blob) != n:
                return self._json({"error": "upload was cut off"}, 400)
            try:
                v = updater.install(blob, self.headers.get("X-Password"), self.headers.get("X-Sha256"))
            except PermissionError as e:
                return self._json({"error": str(e)}, 403)
            except UpdateError as e:
                return self._json({"error": str(e)}, 400)
            except OSError as e:
                return self._json({"error": "could not install: %s" % e}, 500)
            digest = hashlib.sha256(blob).hexdigest()
            log("installed update", v, "sha256", digest)
            self._json({"ok": True, "version": v, "sha256": digest, "restarting": True})

        # ---------------------------------------------------- payloads
        def _status(self):
            return {"version": VERSION, "state": cam.state, "message": cam.message, "live": cam.live, "camera": cam.info,
                    "fps": cam.fps_measured, "clients": cam.clients}

        def _state(self):
            s = self._status()
            s.update({
                "version": VERSION,
                "config": cfg.public(),
                "cameras": cameras_cached(),
                "uptime": int(time.time() - cam.started),
                "ips": local_ips(),
                "hostname": socket.gethostname(),
                "placeholder": bool(cam.placeholder),
            })
            return s

        def _stream(self, fps=0.0, who=""):
            """MJPEG to one viewer. fps > 0 sends at most that many frames a second (?fps=5),
            e.g. a dashboard preview that shouldn't take WiFi from LightBurn."""
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=" + BOUNDARY)
            self.send_header("Cache-Control", "no-cache, no-store, private")
            self.send_header("Pragma", "no-cache")
            self.end_headers()
            try:  # see STREAM_SNDBUF
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, STREAM_SNDBUF)
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            cam.client(+1)
            vid = viewers.add(self.client_address[0], self.headers.get("User-Agent"), fps or None, who,
                              self.connection)
            log("client connected", self.client_address[0], ("(%s fps)" % fps) if fps else "")
            cap = FrameCap(fps) if fps else None
            last = 0
            try:
                while not viewers.kicked(vid):
                    fid, frame = cam.wait_frame(last, 2.0)
                    if frame is None or fid == last:
                        continue
                    last = fid
                    if cap and not cap.allow(time.time()):
                        continue
                    self.wfile.write(
                        b"--" + BOUNDARY.encode() + b"\r\nContent-Type: image/jpeg\r\nContent-Length: "
                        + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
                    self.wfile.flush()
                    viewers.sent(vid, len(frame))
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                if viewers.kicked(vid):
                    log("client disconnected from the dashboard", self.client_address[0])
                    self.close_connection = True
                viewers.remove(vid)
                cam.client(-1)
                log("client left", self.client_address[0])

    return Handler


def selftest():
    """Run by the updater on the Bridge before switching to this version."""
    problems = []
    expect = {v4l2_capability: 104, v4l2_requestbuffers: 20, v4l2_queryctrl: 68, v4l2_querymenu: 44,
              v4l2_control: 8, v4l2_fmtdesc: 64, v4l2_frmsizeenum: 44, v4l2_frmivalenum: 52}
    for st, size in expect.items():
        if ctypes.sizeof(st) != size:
            problems.append("%s is %d bytes, expected %d" % (st.__name__, ctypes.sizeof(st), size))
    if ctypes.sizeof(v4l2_buffer) not in (68, 88):
        problems.append("v4l2_buffer has unexpected size %d" % ctypes.sizeof(v4l2_buffer))
    if ctypes.sizeof(v4l2_format) not in (204, 208):
        problems.append("v4l2_format has unexpected size %d" % ctypes.sizeof(v4l2_format))
    here = os.path.dirname(os.path.abspath(__file__))
    for name in ("dashboard.html", "placeholder.jpg"):
        if not os.path.isfile(os.path.join(here, name)):
            problems.append("missing " + name)
    make_handler(None, None, b"", None)  # builds the request handler class
    if problems:
        print("selftest FAILED:", "; ".join(problems))
        return 1
    print("selftest ok", VERSION)
    return 0


def main():
    if "--selftest" in sys.argv:
        return selftest()
    port = int(os.environ.get("CAM_PORT", "8080"))
    if os.environ.get("CAM_CONFIG"):
        cfg_path = os.environ["CAM_CONFIG"]
    elif os.path.isdir("/boot/overlays"):  # Raspberry Pi: FAT boot partition, editable from any computer
        cfg_path = "/boot/lbcam.json"
    elif os.path.isdir(LBCAM_HOME):  # survives updates (release dirs are replaced)
        cfg_path = os.path.join(LBCAM_HOME, "lbcam.json")
    else:
        cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lbcam.json")
    cfg = Config(cfg_path)
    placeholder = read_asset("placeholder.jpg")
    if not placeholder:
        log("warning: placeholder.jpg not found - stream will pause while no camera is connected")
    dashboard = read_asset("dashboard.html", b"<h1>lbcam</h1><p>dashboard.html missing</p><img src='/stream'>")

    cam = Camera(cfg, placeholder)
    cam.events = CameraEvents()
    updater = Updater(cfg)
    net = Network()
    laser = Laser(iface=os.environ.get("LBCAM_LASER_IFACE", "eth0"))
    ruida = Ruida(laser)
    jobs = None
    try:
        jobs = JobCapture(laser, ruida, JobStore(jobs_dir()))
        jobs.start()  # from the main thread: Ruida's own thread moves into a network namespace
    except OSError as e:
        log("job capture off: can't use %s (%s)" % (jobs_dir(), e))
    def tl_job_info(start=None):
        """The running job for the timelapse: its id, file, placement and where the head started."""
        if not jobs:
            return None
        jid = jobs.store.match(start) if start is not None else jobs.running_job()
        out = {"job": jid}
        if jid and jid != "live":
            data = jobs.store.read(jid)
            geo = ruida_job_geometry(data) if data else None
            if geo:
                ref = (ruida.job or {}).get("ref")
                out.update(data=data, placement="absolute" if geo["absolute"] else geo["placement"], ref=ref)
        return out
    timelapse = Timelapse(cam, cfg, progress=lambda: (ruida.job or {}).get("progress"),
                          job_info=tl_job_info, stats=lambda: dict(ruida.pos_stats))
    ruida.on_position = timelapse.on_position
    timelapse.run_cleanup()
    ruida.start()
    power = PowerLog()
    power.start()
    wifi = WifiMonitor()
    wifi.start()
    threading.Thread(target=cam.run, daemon=True).start()

    srv = None
    for attempt in range(30):
        try:
            srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(cam, cfg, dashboard, updater, net, laser, ruida, jobs, power, wifi,
                                                                   timelapse=timelapse))
            break
        except OSError as e:
            log("port %d unavailable (%s), retrying..." % (port, e))
            time.sleep(2)
    if srv is None:
        log("giving up: port %d stays busy" % port)
        return 1
    srv.daemon_threads = True

    def on_term(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)  # systemd stop -> write batched settings first

    log("lbcam %s on port %d, settings: %s" % (VERSION, port, cfg_path))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    cam.running = False
    cfg.flush()
    power.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
