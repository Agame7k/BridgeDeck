# Changelog

Versions are the `VERSION` in `lbcam_stream.py` and the name of the update file
(`lbcam-update-<version>.tar.gz`). Newest first.

## 3.12 (2026-12-05)

- **Timelapse auto-delete settings** on the Monitor page: keep the last N (default 10) and
  delete after N days (default 30, or never). Checked after every job, at start and every 6
  hours. If the SD card gets short of space (under 200 MB free), the oldest timelapses are
  deleted to make room instead of the next job not being recorded. Shows the space used and
  free. Settings `timelapse_keep` and `timelapse_days` in `POST /api/config`.
- **Timelapses of cuts**: instead of only the sharp corners (a curvy design had 14), frames are
  spread evenly along the whole path - about 200 - by distance the head has travelled, each from
  the stillest moment in its stretch so it is the least blurred. Works whatever the job's origin.
- Camera drop-out log: a frame rate held at a third of the camera's rate (auto exposure in a
  dim enclosure) is no longer logged as a dip, the first seconds after the camera starts are
  ignored, and a dip no longer runs on through time the camera spent idle.

## 3.11 (2026-12-04)

- **Job timelapse**: every job is recorded as a timelapse automatically (switch it off on the
  Monitor page). Frames are planned from the job file LightBurn sent: for an engraving, about
  200 of the left-edge turnarounds spread evenly down the job, so the head is in the same
  place in every frame and only the picture moves down; for cuts, corners spread along the
  path. During the job the Bridge reads the head position from the controller about 15 times
  a second and takes the camera frame from the moment the head turned at the edge (worked out
  from the change of direction, as the head is there for only a few milliseconds). Jobs it
  can't plan (unknown origin) fall back to frames at the left edge it sees, or every few
  seconds. Play, scrub and download as video (AVI) on the Monitor page; the last 10 are kept
  (300 MB at most). `GET /api/timelapses`.
- The controller is polled quickly as soon as LightBurn starts sending a job, so its start isn't
  missed.

## 3.10.1 (2026-12-04)

- WiFi indicator in the top bar on every page (green good, amber fair, red poor), showing the
  signal in dBm; click it for the details in the Bridge panel.

## 3.10 (2026-12-04)

- **WiFi health** in the Bridge panel: signal (dBm, rated excellent to poor), link speed, band,
  how much the Bridge is sending and retries, with the last hour as a small graph. Sampled
  every 10 s, kept in memory only. `GET /api/wifi`.
- **Preview on this device**: each phone or computer picks its own dashboard preview -
  Live, Light (5 fps), Slow (1 fps), a snapshot every 5 s, or Off - so a preview doesn't take
  WiFi from LightBurn. Remembered per browser. Previews also stop in hidden tabs.
  Any viewer can ask for a lower rate with `/stream?fps=N`.
- **Viewers** panel: everything watching the camera with the frame rate and WiFi each one
  gets, and *Disconnect*, which keeps that device off the camera for 10 minutes (LightBurn
  would reconnect at once otherwise). *Allow again* lifts it.

## 3.9 (2026-12-04)

- **Camera drop-out log**: every time the camera disconnects, stops sending frames, sends
  corrupt frames or its frame rate falls below half for a few seconds, the Bridge records it
  with how long the camera had been running, how long it was gone and the Bridge's
  temperature. Kept across reboots (last 100, `/opt/lbcam/camera_events.json`). Shown in
  Health and under *Camera drop-outs* in the Camera panel; `GET /api/camera/events`.
  Drop-outs that bunch up late in long jobs point to an overheating camera.
- A saved manual exposure is no longer pushed to the camera while auto exposure is on (the
  camera refuses it, which logged "could not restore control ... Broken pipe" on every start).

## 3.8.3 (2026-12-04)

- No more growing delay on slow WiFi: each viewer's send buffer is about one frame, so a
  viewer that can't take every frame gets the newest one instead of a queue of old ones.
  Before, a picture could fall several seconds behind the laser head.
- The frame rate menu always offers 5, 10, 15 and 20 fps. Many cameras only list 30, which left
  no way to lower it at higher resolutions.
- Auto-tune: the WiFi test pauses the page's own preview so it isn't measuring against it, and
  if every resolution is over the WiFi budget it takes the lightest smooth one instead of
  giving up.

## 3.8.2 (2026-12-04)

- Auto-tune: some cameras send a black picture in manual exposure. It now compares the result
  with the camera's own auto exposure and keeps auto exposure when manual looks worse, and it
  tests resolutions with auto exposure on, so a dark picture can't fake a low bandwidth.

## 3.8.1 (2026-12-04)

- Frame rate limit: a camera running at an odd rate (e.g. 25 fps in dim light) now gives the
  full 15 fps, not every other frame (12.5).

## 3.8 (2026-12-04)

- **Auto-tune** button (Camera panel): measures the WiFi speed to your browser, tries every
  resolution the camera offers and keeps the sharpest one that runs smoothly at 15 fps within
  half that speed, then switches to manual exposure and sets it (and gain, if the light is
  dim) so the picture sits at mid-grey without blown highlights. Manual exposure also stops
  dim light from slowing the frame rate. Results per resolution are listed with the reason
  each was or wasn't picked.
- The frame rate setting now limits what is sent, not just what the camera is asked for.
  Many cameras only run at 30 fps; a 15 fps setting now really sends 15, halving the WiFi load.

- The Bridge now remembers its power flags across reboots. The Pi clears them on every boot, so
  an under-voltage dip that reset it used to leave no trace. They are checked every second and
  written to the SD card (`/opt/lbcam/power_log.json`, last 20 boots) the moment they change.
  The dashboard shows how the last boot ended (shut down or abruptly), how long it ran and
  whether it saw under-voltage, and warns once if it did. Full history at `GET /api/power`.

## 3.7 (2026-11-27)

The Bridge is powered from the laser, so switching the laser off cuts its power with no
shutdown. Saving is now safe against that at any moment:

- Captured jobs are written to the SD card before the job list points at them. If power goes
  before the list is saved, the job is added back on the next start (without its run history).
  A missing or damaged job list is rebuilt from the job files.
- Settings on `/boot` (camera, image controls, update password) are recovered from the last
  complete save if power is cut while that save is replacing the old file.
- Updates: the new release is fully on disk before the Bridge switches to it, and a power cut
  in the middle of an automatic rollback no longer makes the next start roll back one version
  too far.
  (The rollback fix is in `launcher.py`, which an uploaded update never changes: it takes
  effect after `upgrade_over_ssh.sh` or a fresh image. Everything else arrives with the upload.)

## 3.6 (2026-11-27)

- The *Camera not connected* image is now live: a status bar with a pulsing dot and a timer
  counting how long the Bridge has been waiting, updated every second. A frozen image now means
  the Bridge (or the network) has stopped, not just that the camera is missing. Done without
  any image library: only the dot and timer blocks of the JPEG are re-encoded.
  `make_placeholder.py` rebuilds the image if it ever needs changing.

## 3.5 (2026-11-27)

- The project is now called **BridgeDeck**. Page titles and the header say so; nothing else
  changes (the service, files and update files are still `lbcam`, so updating from 3.4 works
  as usual).
- New README with a quick start; the detailed docs moved to `docs/`. Added CONTRIBUTING,
  SECURITY and GitHub issue templates.

## 3.4 (2026-11-27)

- **Current Position jobs** (LightBurn's *Start From: Current Position*) can be framed: the
  outline is placed from where the head is when you press Frame, like LightBurn does, and refused
  if any of it would leave the bed. The drawing says "starts where the head is", the head marker
  sits on the job's origin, and while the job runs it moves relative to where the head started.
- The Bridge reads how a job is placed from the file itself (`D8 10` absolute, `D8 12` current
  position, `D8 11` user origin). User Origin jobs are drawn but can't be framed yet.
- Fixed: negative coordinates in job files (LightBurn writes them as 32-bit numbers) were read as
  huge positive ones, so Current Position jobs drew wrong. Jobs captured by older versions are
  re-checked when the Bridge starts.

## 3.3 (2026-11-27)

- **Every page shows when the Bridge is offline.** A red bar across the top: how long since it
  last answered, a Retry button, and a reminder that a job already on the laser keeps going. The
  page is greyed out with its buttons disabled (no more stale "Running" that looks live), the
  Laser pill goes grey, the tab title starts with "⚠ Offline", and a notice pops up. "Bridge back
  online" when it returns.
- Says "No network on this device" instead when it's the phone or computer that lost its
  connection, and "Bridge restarting…" during an update.
- Status checks give up after 5 s, so a Bridge that hangs is noticed as well as one that's off.
  Shown after about 6 s without an answer and two failed checks, so one dropped request doesn't
  trigger it. Checks again as soon as the page comes back to the front.

## 3.2 (2026-11-27)

- **"Machine protected" is shown.** With the door open or a water fault, an RDC6442G takes the
  job but holds it ("Machine protected, work paused" on its panel). It doesn't report the alarm
  anywhere readable: the status shows the same bits as a jog (`0x10603`), just with the head
  still. After 3 s like that (and no move of the Bridge's own), the state is **Held**, with a
  banner on the monitor page, a notification and a note on the Control page. Stop works while
  held. Before, this showed as "Moving".
- Checked on hardware: the door and water inputs are not in the controller's memory
  (`0x0000`–`0x3FFF`), not sent to LightBurn and not announced; only the hold shows.

## 3.1 (2026-11-27)

- **Flip X / Flip Y** on the Setup page (*Machine direction*), for machines whose X or Y runs the
  other way. Saved on the Bridge, so every phone and computer follows it: the job drawing, the
  head marker and the Control page's jog arrows all react within a couple of seconds. Replaces the
  per-browser Mirror / Flip buttons on the job drawing. Changing it doesn't restart the camera.

## 3.0 (2026-11-27)

### New: Control page (`/control`)

A page for driving the laser from a phone standing next to the machine.

- Big status (Idle / Running / Paused / Moving), progress, elapsed time, head X/Y and the bed size.
- **Jog pad** with diagonals, like LightBurn's Move window: distance presets (0.1 / 1 / 10 / 50 /
  100 mm) or any value, and a jog speed (1–300 mm/s). Both are remembered on the device.
  Quick taps add up while the head is still moving.
- **Move to** X/Y, **Home** and **Go to origin** (in the middle of the jog pad).
- The job drawing with **Frame** / **Outline frame**, and the recent jobs.
- **Stop** and **Pause / Resume** always at the bottom of the screen. Stop vibrates the phone
  where supported.
- Phone details: large touch targets, no double-tap zoom, polls every second while visible and
  not at all while hidden, an optional camera (off by default, to save data), keeps the screen on
  during a job where the browser allows it, and can be added to the home screen.
- New **Control** tab in the header. The header fits small phones.

### New: Home, jog and move to

- **Home**: LightBurn's own Home, recorded on an RDC6442G and sent byte for byte.
- **Jog / Move to** (`POST /api/laser/jog`): laser-off moves, power forced to 0, at the chosen
  speed. Never outside the bed: jogs stop at the edge, a Move to outside it is refused.
- The bed size is read from the controller's axis settings (X travel `0x0026`, Y travel `0x0036`)
  and shown in the status.

## 2.19 (not released; folded into 3.0)

- **Stop now really stops a frame or move.** The controller keeps running moves it already has
  after Stop, so moves are now handed over a few at a time while watching the head (at most two
  ahead, long sides split into 50 mm pieces). Stop ends a frame within about 100 mm. The head
  marker moves live during frames.
- Stop pressed just after Frame, before it started, cancels the frame instead of being refused
  or followed by the whole frame.
- **No more false "Laser isn't firing" warnings.** An RDC6442G doesn't update its laser-on counter
  during a job. The warning only turns on once the counter has been seen to tick during a job, and
  then waits at least twice the longest gap between ticks.
- Home button (LightBurn's recorded bytes).

## 2.18 (2026-11-27)

- **Go to origin**: reads the origin stored in the controller (`0x0224`/`0x0234`, with a second
  copy at `0x0229`/`0x0239` that must agree) and moves there like LightBurn.
- **Frame** and **Outline frame** for a captured job: its bounding box or the outline around its
  cuts (like LightBurn's rubber-band frame), laser-off at 100 mm/s, then back to where the head
  was. Only for jobs placed with *Start From: Absolute Coords*.
- **Stop** also shows while the head is moving.
- Capture diagnostics in `/api/jobs`: frames and UDP flows seen, the laser and own address,
  capture errors (logged instead of stopping the capture).

## 2.17 (2026-11-27)

- Fixed: job capture never saw what LightBurn sends. A packet socket bound to IPv4 only doesn't
  get frames the Bridge itself sends, so it now listens to all protocols and filters IPv4 itself.
- Capture status counts the laser's replies too.

## 2.16 (2026-11-27)

- **Job file view** on the monitor page: jobs LightBurn sends through the Bridge are captured
  (passively, from `eth0`; nothing is sent to the laser) and drawn in their layer colours. The done
  part is shown solid and the laser head marked while a job runs. The last 10 jobs are kept,
  with how each run ended. Mirror / Flip to match the machine, Download raw, Clear history.
- Jobs started later from the laser's panel are linked to the file sent within 10 minutes before.
- **Record laser traffic** (setup page): records and decodes what LightBurn and the controller
  send each other for 30 s. Used to work out Home, Go to origin and both frame types.
- Laser commands: a command that may already have been sent is never reported as failed (the
  result is "unknown, check the machine" instead). Stop no longer waits behind status reads or a
  memory scan.
- The memory scan is a `POST` (so other websites can't start it), at most 512 addresses, and stops
  when the laser gets busy.
- **Resume** asks for confirmation, and needs the update password when one is set. Pause and
  Stop never do.

## 2.15 (2026-11-20)

- Laser buttons: **Pause / Resume / Stop** from the monitor page (`POST /api/laser/command`).
- Diagnostic read of a range of controller memory.
- "Moving" state when the head is jogged from the panel. "Laser isn't firing" warning.

## 2.9 (2026-11-20)

- Laser controller monitoring: connection, relay status, and Ruida status read from a separate
  network namespace (job state, progress, head position, counters, model). Bridge health
  (temperature, power, load).

## 2.6 (2026-11-20)

- Updates carry a SHA-256 checksum (`.sha256` file), checked on install.

## 2.5 (2026-11-20)

- CI, unit tests, update package builder.

## 2.4 (2026-11-20)

- Static IP settings, with automatic revert if the Bridge can't be reached.

## 2.2 (2026-11-20)

- First release: a USB camera on a LightBurn Bridge as a LightBurn network camera (MJPEG stream
  and snapshot), setup page, camera settings, software updates with rollback.
