# Playback protocol research (2026-12-16)

Question: can HA browse/play the months of recordings on a CKK W1108
(Juan / ESeeCloud / dvr163 family) NVR, locally, with the stored admin login?

## Findings

- **go2rtc `bubble` / `eseecloud` sources are live-only.** Docs show only
  `/bubble/live?ch=&stream=` and `/livestream/<ch><stream>`; no playback
  path or time parameter exists.
  https://pkg.go.dev/github.com/AlexxIT/go2rtc@v1.9.13-cui.7
  https://community.home-assistant.io/t/support-for-security-camera-system-via-nvr-eseecloud-dvr163/35502?page=7
- **No ONVIF (incl. Profile G) on this family.** Community reports: no RTSP,
  no ONVIF; newer firmware may enable RTSP live (`rtsp://…:80/ch0_0.264`)
  but no documented RTSP playback/time-range form.
  https://community.home-assistant.io/t/local-rtsp-from-hiseeu-eseecloud-wi-fi-nvr-kits-no-cloud-works-with-frigate/1036278
  https://community.home-assistant.io/t/support-for-security-camera-system-via-nvr-eseecloud-dvr163/35502?page=10
- **XMeye/DVRIP (`OPFileQuery`/`OPPlayBack`, TCP 34567) is a different
  vendor family** (Xiongmai), not Juan/ESeeCloud. Probed for presence only.
  https://github.com/moxnatiy/hass-xmeye/blob/HEAD/docs/protocol.md
- **Newer Juan NVRs expose a `netsdk` HTTP API on port 80**, e.g.
  `/netsdk/Channel/IPCamInfo` for the camera list (ioBroker adapter,
  tested W-NVR K8210-3WS fw 3.6.2.22M), and live video via KP2P
  WebSocket port 10000 on those firmwares.
  https://npm.io/package/iobroker.eseecloud-local
- **netsdk recording search + FLV window download** are documented by a
  third-party client: `POST /netsdk/R.SearchRecord` (full date-time
  strings, boolean Channel array, Type {Timing,Motion,Alarm,Manual};
  items `{Channel:"0", TimeStart, TimeEnd, Type bitmask}`) and
  `GET /cgi-bin/flv.cgi?u=&p=&mode=time&chn=<0-based>&begin=&end=` → FLV.
  Caveat: on that author's unit search returned 0 items and flv.cgi 404'd
  (playback was IE/OCX-only). So this route is plausible, not proven —
  firmware-dependent.
  https://github.com/aimsise/go2rtc-viewer/blob/HEAD/recordings/README.md
- Vendor playback today = NVR screen, ESeeCloud app/PC client (cloud/P2P),
  or USB backup. https://www.hiseeu.com/a/help/article/27625

Deliberately not used: unauthenticated/cloud-relay research PoCs against
this platform. This feature only uses the owner's stored admin login on
the LAN.

## Chosen route: probe-first, netsdk/FLV with hourly fallback

`ckk_eseecloud/playback.py` probes at startup (and `GET /api/probe`):
netsdk search, IPCamInfo, flv.cgi (60 s window, head sampled),
`/bubble/playback` guess, ONVIF device path, and TCP presence of
KP2P 10000 / DVRIP 34567 / RTSP 554. Logs carry status/content-type/
byte counts only — never credentials or credentialed URLs. Full result
saved to `/data/playback_probe.json`, route logged as one of
`netsdk-flv`, `flv-hourly`, `none`.

- Search works → real segments in the media browser.
- Search empty but FLV streams → synthetic hourly segments per day
  (continuous recording), each played as an flv.cgi time window.
- FLV 404 → playback API still serves browse; play returns an MP4 stream
  that ends immediately and the probe log says why. Next step then is a
  KP2P playback reverse-engineering pass or vendor app — do not guess
  further endpoints blindly.

Playback = ffmpeg remux (stream copy) FLV → fragmented MP4, on demand.
Footage stays on the NVR; nothing is copied except the clip being watched.
Seek = pick a segment/hour; in-player seeking is limited (fragmented MP4
stream, no index). One playback at a time recommended — NVR session caps
also affect live streams.
