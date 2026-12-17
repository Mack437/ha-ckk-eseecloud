# CKK eSeeCloud Camera Bridge

Brings the cameras from a CKK / eSeeCloud Wi-Fi NVR kit (such as the
W1108-4xC102-1TB) into Home Assistant as local live streams.

Everything stays on your home network. The add-on talks directly to your
NVR — no eSeeCloud cloud account is used, and no video leaves your house.
Under the hood it runs [go2rtc](https://github.com/AlexxIT/go2rtc), which
speaks the local streaming protocols these NVRs use.

## Before you start

- Your NVR must be plugged into your router with an Ethernet cable (the
  cameras connect to the NVR over Wi-Fi; the NVR itself needs the cable).
- You need the NVR's IP address. You can find it in your router's device
  list, or on the NVR's own screen under network settings. Giving the NVR
  a fixed/reserved IP in your router is strongly recommended so the
  address never changes.
- You need the NVR's admin username and password — the same login you use
  on the NVR's screen or in the CKK/eSeeCloud app's device settings.

## Configuration

| Option | What it means |
| --- | --- |
| `nvr_host` | Your NVR's IP address, for example `192.168.0.50` |
| `username` | NVR admin username (usually `admin`) |
| `password` | NVR admin password |
| `channels` | How many cameras to expose (your kit has 4) |
| `quality` | `main` = full quality only, `sub` = low-bandwidth only, `both` = a stream of each |
| `protocol` | `auto` probes the NVR and picks what works; leave it on `auto` unless troubleshooting |
| `api_port` | Port for the built-in web UI and snapshots (keep `1985` for the sidebar panel) |
| `rtsp_port` | Port Home Assistant uses to pull the streams |
| `webrtc_port` | Port for low-latency WebRTC viewing |

Your password is stored only in this add-on's configuration on your own
Home Assistant. It is used to log in to your NVR on your local network and
is never sent anywhere else.

## How it works

On every start the add-on probes your NVR and checks which of these local
routes it answers:

1. **eseecloud** — the NVR's `/livestream/` HTTP streams
2. **bubble** — the dvr163 "bubble" protocol on port 80
3. **rtsp** — direct RTSP, on firmwares that expose it

The probe result is printed in the add-on log. Each camera channel becomes
a go2rtc stream (`ckk_ch1`, `ckk_ch2`, ... plus `ckk_ch1_sub` etc. when
quality is `both`), with the working routes as fallbacks for each other.

## Adding the cameras to Home Assistant

For each camera, add a **Generic Camera** integration
(Settings → Devices & services → Add integration → Generic Camera):

- **Stream source:** `rtsp://<your-home-assistant-ip>:8556/ckk_ch1`
  (change `ckk_ch1` per camera; use the `_sub` streams for low bandwidth)
- **Still image:** `http://<your-home-assistant-ip>:1985/api/frame.jpeg?src=ckk_ch1`

Replace `<your-home-assistant-ip>` with the IP address of the machine
running Home Assistant, and use the ports from your add-on configuration if
you changed them.

You can also open the **CKK Cameras** panel in the Home Assistant sidebar
to preview every stream and check stream health in the go2rtc web UI.

## Troubleshooting

- **Check the add-on log first.** It prints the probe result for each
  route and the exact stream URLs it created.
- **All routes "not available":** the NVR is unreachable from Home
  Assistant. Confirm the IP address, make sure the NVR is on the same
  network (not a guest network), and confirm the admin login works on the
  NVR's own screen.
- **Streams load forever:** try setting `protocol` to `bubble` or
  `eseecloud` explicitly — some firmwares answer the probe but stream
  better over one specific route.
- **Only some channels work:** these NVRs cap how many streams they serve
  at once. Prefer the `_sub` streams for dashboard tiles and keep main
  streams for full-screen viewing.
- **Picture is green or garbled in some players:** the cameras send
  H.265. Home Assistant's built-in player handles it; if a third-party
  player struggles, use the `_sub` stream (usually H.264) there.

## Notes

- PTZ movement is not controlled by this add-on; use the CKK/eSeeCloud app
  or the NVR screen to move the cameras. The streams here follow wherever
  the cameras point.
- Recordings stay on the NVR's hard drive as before. This add-on only
  provides live streams and snapshots to Home Assistant.

## Recorded playback

v1.2.0 probe-first playback service (v1.1.0 added it) (`playback_enabled`, `playback_port`
1986, `kp2p_port` 10000). It reuses the NVR login above, probes which recording route
your firmware answers — netsdk/FLV over HTTP, then KP2P settings-JSON
record-search candidates over one read-only session — and logs the
result (`netsdk-flv`, `flv-hourly`, `kp2p-search`, or `none`). Browse clips in HA's Media browser via the
companion `ckk_playback` custom component (see repo README). Footage
stays on the NVR and streams on demand; keep port 1986 LAN-only.
