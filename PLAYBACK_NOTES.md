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

## v1.1.1 probe iteration (2026-12-16, after W1108 probe)

On-device v1.1.0 result: `R.SearchRecord` 200 JSON, 0 segments;
`Channel/IPCamInfo` 200 JSON (5,203 B); flv.cgi / bubble / ONVIF 404;
KP2P 10000 open; DVRIP/RTSP closed. Route `none`, live unaffected.

Deeper research corrections:

- **The documented SearchRecord body differs from v1.1.0's.** The only
  public client (aimsise/go2rtc-viewer `download-cli.js`, Tsukamoto XVR
  FW 3.2.2.6F — note: not Juan, same API naming) sends Channel as
  `"True"/"False"` strings (9 entries), Type as a name array
  `["Timing","Motion","Alarm","Manual"]`, `PageSize:"1000"`,
  `CurrentPage:"1"`, wrapped in `{DEV:"XVR", VER:"1.0",
  API:"R.SearchRecord"}`. v1.1.0 sent JSON booleans + a Type dict and
  no envelope — a plausible cause of 200-with-0-items. Even the
  documented shape returns `ReadCnt:"0"`, `DataBasePath:"$"` on that
  XVR despite a full HDD, so 0 may also be firmware behavior.
- **flv.cgi full params** include `audio=54&mute=false&rnd=<random>`
  on top of `u/p/mode=time/chn/begin/end`; still 404 on the XVR
  (playback there is IE/OCX `dvr_ocx.OpenStream` only).
- **Juan netsdk is REST-ish GETs** (ioBroker.eseecloud-local source):
  `/netsdk/Channel/IPCamInfo`, `/netsdk/Channel`, `/netsdk/Stat`,
  `/netsdk/Stat/IPC`, `/netsdk/Stream`, `/netsdk/Stream/Encode`,
  `/netsdk/Channel/PTZ`. No recording/playback endpoint in that client.
  Status endpoints from the XVR client: `POST /netsdk/Stat`,
  `/netsdk/GetChannelDetail`, `/netsdk/R.SEARCH.Ipc`, `/login`.
- **KP2P playback: no open-source prior art.** dooxlait/hiseeu-kp2p
  (MIT) + ioBroker adapter implement live (cmd 30→31) and PTZ (20→21)
  only; README: "Live view only: no playback of the NVR's recordings."
  Protocol notes show settings JSON commands 80→81 / 150→151 ("same
  JSON API as the EseeCloud app") — an unexplored surface where a
  record-search command may exist, but no documented payload. RE scope
  if HTTP stays dead: capture app↔NVR KP2P playback session on LAN
  (owner's device/app), diff against live command set, implement
  search+stream; days-scale, session-cap risk.
- Esee CGI stills exist on some models:
  `/cgi-bin/snapshot.cgi?chn=0&u=&p=` (iSpyConnect Esee list) — probe
  uses it to tell "no cgi-bin at all" from "flv.cgi specifically absent".

v1.1.1 probe: 9 SearchRecord variants (aimsise all/ch1/ch2 today,
all yesterday, DEV=NVR, no-envelope strings, v1.1.0 bool-dict baseline,
int-channel, unix-times), each logging status + segment count +
redacted response structure (keys, RetCode/RetDetail/ReadCnt/
DataBasePath; serial/UID/password-shaped values and non-LAN IPs
redacted). Plus Juan REST reads, `/netsdk/` root, a bogus
`/netsdk/R.DoesNotExistXYZ` control (catch-all-200 check),
GetChannelDetail / R.SEARCH.Ipc / login, snapshot.cgi, and flv.cgi
full-param chn0/chn1 + root-path variants. A variant finding segments
becomes the recordings search shape; route can now be
`netsdk-search-only` (segments browsable, play still needs FLV/KP2P).

## v1.2.0 KP2P settings-command probe (2026-12-17)

W1108 on-device v1.1.1 result: all 9 SearchRecord variants
`RetCode:"-1"`, `RetDetail:"Search Failed!"`, `DataBasePath:"$"`;
flv.cgi 404. HTTP route conclusively dead on this firmware. Owner
approved probing KP2P settings commands.

Protocol (open-source prior art, all MIT): KP2P = WebSocket :10000
(Title-Case upgrade headers — parser is case-sensitive), ARQ prefix
framing (`cefaeffe` + len), IOT header (magic `abbccdde`, PING 17 /
PONG 18 / DATA 19 / OPEN 20->21 / DATA_PRIOR 43), API header (magic
`KP2P`, tick, cmd, result, payload len). Login cmd 10->11: username +
password as 32-byte zero-padded AES-128-ECB fields under the fixed
firmware key. Live 30->31, PTZ 20->21, settings SETUP 80->81 (u32 len
+ JSON in 2052-byte block) / SETUP2 150->151 (36-byte header, len at
32). App settings envelope for an NVR: `{DEV:"XVR", Version:"1.0.0",
API:"<path>", Method:"Get"/"Set", Parameter:{...},
Authorization:{UserName, Type:"Basic",
Digest:base64("<path>:<user>:<pass>")}}`, paths like `$.Stream.Ircut`,
`G.*` (dooxlait/hiseeu-kp2p `--setup`). Standalone-camera V2 form uses
`R/LightManCtrl`-style keys (levvy0g/hiseeu-c90-unchained); its
AUTH3/salted-MD5 login is for monopoly=1 cameras, not NVR kits.
No prior art for record search/playback over KP2P anywhere.

v1.2.0 probe (`run_kp2p_probe` in playback.py, stdlib socket + WS
framing + pure-Python AES): ONE session, login with stored creds,
Method-Get only, hard caps (11 candidates, 4 s each, 60 s total),
stop on session/login refusal, no live request, clean disconnect.
Candidates: sanity `$.Stream.Ircut` (documented read; proves the
settings channel answers), then record-search paths from documented
naming — `R.SearchRecord` (aimsise Parameter, simple Parameter,
SETUP2 transport, no-Authorization), `$.Record.SearchRecord`,
`$.Playback.SearchRecord`, `R/SearchRecord`, `$.Record.Search`,
`$.Storage.SearchRecord`, `R.RecordSearch` — channel 1, yesterday
window. Each logs cmd/api/result/bytes/segments + redacted structure.
Segments found -> route `kp2p-search`, winner wired into
`/api/recordings`; play stream still needs a playback command
(unknown — not guessed). All-unknown/error -> route stays `none`;
next step is capture-based RE: LAN capture of an EseeCloud-app
playback session against the owner's NVR, diff API cmds/JSON vs the
live/settings set, implement search+stream. Days-scale; session-cap
risk; app may relay via cloud even on LAN (observed on standalone
cameras), which would make capture harder.
