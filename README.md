# CKK eSeeCloud Camera Bridge — Home Assistant add-on

Local live streams from a CKK / eSeeCloud Wi-Fi NVR kit (W1108 and other
dvr163-family NVRs) into Home Assistant. No cloud account, no video
leaving your network — the add-on talks straight to your NVR and serves
each camera channel as an RTSP/WebRTC stream through
[go2rtc](https://github.com/AlexxIT/go2rtc).

## Install

1. In Home Assistant, go to **Settings → Add-ons → Add-on Store**, open
   the **⋮** menu (top right), choose **Repositories**, and add:

   ```
   https://github.com/Mack437/ha-ckk-eseecloud
   ```

2. Install **CKK eSeeCloud Camera Bridge** from the store.
3. Open the add-on's **Configuration** tab and enter:
   - `nvr_host` — your NVR's IP address (reserve it in your router)
   - `username` / `password` — the NVR's admin login
   - `channels` — number of cameras (4 for the W1108-4xC102 kit)
4. Start the add-on and check its **Log** — it probes the NVR and prints
   the stream URLs it created.
5. Add each camera in Home Assistant with the **Generic Camera**
   integration:
   - Stream: `rtsp://<home-assistant-ip>:8556/ckk_ch1`
   - Still image: `http://<home-assistant-ip>:1985/api/frame.jpeg?src=ckk_ch1`

Full details are in the add-on's Documentation tab
([DOCS.md](ckk_eseecloud/DOCS.md)).

## How it works

CKK/eSeeCloud NVRs don't offer ONVIF and usually don't advertise RTSP,
but on the local network they answer one or more of:

- `/livestream/<channel><stream>` HTTP streams (go2rtc `eseecloud` source)
- the dvr163 "bubble" protocol on port 80 (go2rtc `bubble` source)
- plain RTSP (`/ch<n>_<s>.264`) on firmwares that enable it

The add-on probes all three at startup, logs what answered, and builds a
go2rtc stream per channel with the working routes as fallbacks.

## Alternative: use your existing go2rtc

If you already run the go2rtc add-on, you can skip this add-on and add
streams like these to your `go2rtc.yaml` directly:

```yaml
streams:
  ckk_ch1:
    - eseecloud://admin:YOUR_PASSWORD@192.168.0.50:80/livestream/11
    - bubble://admin:YOUR_PASSWORD@192.168.0.50:80/bubble/live?ch=0&stream=0
  ckk_ch1_sub:
    - eseecloud://admin:YOUR_PASSWORD@192.168.0.50:80/livestream/12
    - bubble://admin:YOUR_PASSWORD@192.168.0.50:80/bubble/live?ch=0&stream=1
```

Repeat per channel (channel 2 = `livestream/21` and `ch=1`, and so on).

## License

MIT. go2rtc is by [AlexxIT](https://github.com/AlexxIT/go2rtc) (MIT).
