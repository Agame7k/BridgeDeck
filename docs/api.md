# HTTP API

Everything the web pages do goes through this JSON API on port 8080, so it can be scripted too.

| | |
|---|---|
| `GET /stream` | MJPEG stream |
| `GET /snapshot.jpg` | single JPEG |
| `GET /status` | version, state, message, camera, fps, viewers |
| `GET /api/state` | everything the dashboard shows |
| `GET /api/cameras` | detected cameras |
| `GET /api/modes?device=<id>` | MJPEG resolutions + frame rates |
| `GET /api/controls` | image controls with ranges and current values |
| `POST /api/config` | `{"device","width","height","fps"}`: saves and restarts the camera. Also `flip_x`, `flip_y`, `timelapse` (true/false), `timelapse_keep` (1–100) and `timelapse_days` (0–3650, 0 = never), which don't restart it |
| `POST /api/control` | `{"id","value"}` |
| `POST /api/controls/reset` | camera defaults, clears saved values |
| `POST /api/restart` | reopen the camera |
| `GET /api/update` | version, previous version, installed file's SHA-256, last update result |
| `POST /api/update` | update file as the body (`X-Password` if a password is set, optional `X-Sha256`) |
| `POST /api/update/rollback` | `{"password"}` |
| `POST /api/update/password` | `{"current","new"}`. An empty `new` removes the password |
| `GET /api/network` | WiFi connection, address, mode, pending change |
| `POST /api/network` | `{"mode":"dhcp"}` or `{"mode":"static","address","prefix","gateway","dns"}` |
| `POST /api/network/confirm` | keep a pending change |
| `POST /api/network/revert` | undo a pending change now |
| `GET /api/logs?n=200` | recent log lines |
| `GET /api/laser` | laser connection check plus controller status under `controller` (`?fresh=1` skips the 5 s cache) |
| `GET /api/jobs` | captured jobs (newest first, with their runs), the job being received (`live`), the job running now (`running`) and the capture state |
| `GET /api/jobs/<id>.rd` | a captured job as plain (unswizzled) Ruida bytes; `live.rd` is the one still being received |
| `POST /api/jobs/clear` | delete all captured jobs |
| `POST /api/laser/record` | `{"seconds": 30}` (5–120): record LightBurn ↔ laser traffic, decoded (diagnostics) |
| `GET /api/laser/record` | the recording: packets with time, direction and commands; status polls and ACKs only counted |
| `POST /api/autotune` | `{"fps": 15, "budget_mbps": 16}` (both optional): try every MJPEG resolution for ~7 s each and save the sharpest that delivers the frame rate without stalls or corrupt frames inside the bandwidth budget. Old settings are kept if none passes |
| `GET /api/autotune` | progress and per-resolution results: `fps`, `raw_fps`, `mbps`, `frame_kb`, `max_gap`, `ok`, `why`, plus `best` |
| `GET /api/speedtest?mb=4` | 1–8 MB of random bytes; the dashboard times it to size the auto-tune budget |
| `GET /api/health` | Bridge CPU temperature, power/throttling flags, load, uptime, and `boots`: the previous boot (how long it ran, whether it ended with a shutdown, power flags it saw) plus counts over the last 20 boots |
| `GET /stream?fps=5&who=setup` | `fps` sends this viewer at most that rate (others unaffected); `who` labels it in the viewers list |
| `GET /api/viewers` | who is watching: `ip`, `agent`, `who`, `fps`, `mbps`, `fps_limit`, `connected_for`; `blocked` devices and `you` (the caller's IP) |
| `POST /api/viewers/disconnect` | `{"id", "block_minutes": 10}`: end that viewer's stream; with `block_minutes` its device gets 403 for the camera until then (0 = just disconnect) |
| `POST /api/viewers/allow` | `{"ip"}`: lift a block |
| `GET /api/wifi` | the last hour of WiFi samples every 10 s: `dbm`, `quality`, `bitrate` (link, Mbit/s), `sending` (Mbit/s out), `retries`. `/api/health` has the latest under `wifi` with a `rating` |
| `GET /api/camera/events` | the last 100 camera drop-outs, oldest first: `kind` (`unplugged`, `stalled`, `corrupt`, `error`, `missing` at start, `slow` frame rate, `recovered`), `time`, `uptime`, `ran_for` (seconds the camera had been up), `down_for`, `min_fps`, `cpu_temp`. `/api/health` has a summary under `camera_events` |
| `GET /api/timelapses` | `enabled`, auto-delete settings `keep` and `days`, `bytes` used of `max_bytes`, SD card `free`, the recording in progress (`frames`, `planned`, `plan`) and saved timelapses, newest first: `id`, `started`, `seconds`, `job`, `frames`, `bytes`, `planned` |
| `GET /api/timelapses/<id>.json` | one timelapse: every frame's `f` (file), `t` (seconds into the job), `x`, `y` (mm), `p` (% done), `kind` (`edge` turnaround, `path` for cuts, or `slow` / `timed` when there was no plan), plus `plan`, `planned`, `no_frame` and the position read stats |
| `GET /api/timelapses/<id>.avi?fps=15` | the timelapse as an MJPEG AVI video |
| `GET /api/timelapses/<id>/f00001.jpg` | one frame |
| `POST /api/timelapses/delete` | `{"id"}` |
| `GET /api/power` | the last 20 boots, oldest first: `uptime`, `ended` (`shutdown` or `power lost or crash`), `power_issues`, `under_voltage`, `current` |
| `POST /api/laser/scan` | `{"start": "0x200", "count": 256}`. Diagnostic: reads a range of controller memory (idle only, read-only, at most 512 addresses; stops early if the laser gets busy) |
| `POST /api/laser/home` | LightBurn's Home, byte for byte (laser off, head to 0, 0; idle only) |
| `POST /api/laser/jog` | `{"dx","dy"}` (relative) or `{"x","y"}` (absolute) in mm, optional `"speed"` mm/s (1–300): laser-off move inside the bed; jogs stop at the edge |
| `POST /api/laser/origin` | move the head to the origin stored in the controller (laser off; idle only) |
| `POST /api/laser/frame` | `{"job": "<id>", "kind": "box" \| "outline"}`: trace a captured job's bounding box or outline (laser off; idle only; absolute-placed jobs only), then return |
| `POST /api/laser/command` | `{"cmd": "pause" \| "resume" \| "stop"}`. `resume` also needs `"password"` when the update password is set |

Every `POST` needs the header `X-LBCam: 1`, and an `Origin` header (if sent) must match the
Bridge's address. That stops other websites from changing settings through your browser.
Requests must use the Bridge's IP, `localhost` or a `.local` name; add other names to
`CAM_ALLOWED_HOSTS` (comma-separated) in `/boot/lbcam.env`.

```
curl -X POST -H 'X-LBCam: 1' http://lightburnbridge.local:8080/api/restart
```

---

[← Back to README](../README.md)
