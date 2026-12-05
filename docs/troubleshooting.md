# Troubleshooting

| Dashboard says | Fix |
|---|---|
| No USB camera detected | Plug in a UVC camera; try another cable/port; avoid unpowered hubs. |
| … does not support MJPEG | The camera is YUYV-only; use an MJPEG-capable camera. |
| … is in use by another program | Restart camera, or reboot the Bridge. |
| No frames from camera for 3 s | Usually power or cable. Retries automatically. |
| Camera drop-outs (Health / Camera panel) | Each one says how long the camera had been running. If they only happen late in long jobs, the camera is likely overheating: add airflow or a small heat sink, keep it out of the exhaust. If they happen at random, check the cable and USB port. |
| Picture freezes or lags in LightBurn | Too much data for the WiFi. Check *Viewers* (each one takes its own share) and *WiFi signal* in the Bridge panel; set dashboard previews to *Light* or *Off*, press *Auto-tune*, or lower the resolution or frame rate. Signal below about -70 dBm: move the router or the Bridge's antenna out of the laser's metal case. |
| Paused | Nobody is watching; it wakes on the next request. Not an error. |
| Camera chose W×H | The camera doesn't support the requested size; pick one from the list. |
| Last boot: Ended abruptly · ⚠ under-voltage | The Bridge reset from a power dip (the stream "freezes" and comes back a minute later). Use a stronger supply, or power the camera from a powered USB hub; check cables that flex with the head. *Ended abruptly* without under-voltage is normal after switching the laser off. History: `GET /api/power`. |

| Monitor says | Fix |
|---|---|
| No cable | Ethernet from the Bridge to the controller is unplugged, or the laser is off. |
| Not answering | Link is up but nothing answers at the laser IP. The controller's IP (set on the laser's panel) must match the Bridge's laser IP, 10.0.3.3 by default. |
| Relay stopped / Relay error | LightBurn's relay service. Restart the Bridge; the message shows what it reported. |
| Controller status: … | The status reader couldn't start or get replies; the text says why. |



Still stuck? Open an [issue](https://github.com/Agame7k/BridgeDeck/issues/new/choose) with the Bridge's log (the log viewer on the Setup page) and, for laser problems, a **Record laser traffic** capture.

---

[← Back to README](../README.md)
