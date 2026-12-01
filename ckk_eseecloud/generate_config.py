#!/usr/bin/env python3
"""Generate a go2rtc config for a CKK / eSeeCloud (dvr163-family) NVR.

Reads Home Assistant add-on options from /data/options.json, probes the NVR
to see which local streaming routes it supports, and writes /data/go2rtc.yaml.

Supported routes (all local, NVR on the same network):
  - eseecloud://  go2rtc's EseeCloud source, HTTP /livestream/<ch><stream>
  - bubble://     go2rtc's Bubble source, HTTP /bubble/live?ch=<n>&stream=<s>
  - rtsp://       direct RTSP where the NVR firmware exposes it

The probe only decides the order of fallback sources in each stream and
prints a summary to the add-on log. It never changes anything on the NVR.
"""

import base64
import json
import os
import socket
import sys
from urllib.parse import quote

OPTIONS_PATH = os.environ.get("OPTIONS_PATH", "/data/options.json")
OUTPUT_PATH = os.environ.get("OUTPUT_PATH", "/data/go2rtc.yaml")
PROBE_PATH = os.environ.get("PROBE_PATH", "/data/last_probe.json")

TIMEOUT = 4.0


def log(msg):
    print(f"[ckk] {msg}", flush=True)


def load_options():
    try:
        with open(OPTIONS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        log(f"Options file not found at {OPTIONS_PATH}; using defaults.")
        return {}
    except json.JSONDecodeError as e:
        log(f"Options file is not valid JSON ({e}); using defaults.")
        return {}


def tcp_open(host, port, timeout=TIMEOUT):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def http_probe(host, port, path, username, password):
    """Send one HTTP GET and return (status_line, bytes_read)."""
    auth = base64.b64encode(f"{username}:{password}".encode()).decode()
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        f"Authorization: Basic {auth}\r\n"
        f"User-Agent: ckk-eseecloud-bridge/1.0\r\n"
        f"Connection: close\r\n\r\n"
    )
    data = b""
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT) as s:
            s.settimeout(TIMEOUT)
            s.sendall(req.encode())
            while len(data) < 8192:
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                data += chunk
                if b"\r\n\r\n" in data and len(data) > 1024:
                    break
    except OSError:
        return None, b""
    status = None
    if data:
        first = data.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        status = first.strip()
    return status, data


def probe_eseecloud(host, username, password):
    status, data = http_probe(host, 80, "/livestream/11", username, password)
    if status and " 200" in status and len(data) > 64:
        return True, f"HTTP 200, {len(data)} bytes received"
    if status:
        return False, f"responded: {status}"
    return False, "no response on port 80"


def probe_bubble(host, username, password):
    status, data = http_probe(host, 80, "/bubble/live?ch=0&stream=0", username, password)
    if data and (b"\xaa" in data[:64] or b"<" in data[:2048]):
        return True, "bubble handshake data received"
    if status and " 200" in status:
        return True, "HTTP 200 from /bubble/live"
    if status:
        return False, f"responded: {status}"
    return False, "no response on port 80"


def rtsp_describe(host, port, path):
    req = (
        f"DESCRIBE rtsp://{host}:{port}{path} RTSP/1.0\r\n"
        f"CSeq: 1\r\n"
        f"User-Agent: ckk-eseecloud-bridge/1.0\r\n"
        f"Accept: application/sdp\r\n\r\n"
    )
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT) as s:
            s.settimeout(TIMEOUT)
            s.sendall(req.encode())
            data = s.recv(4096)
    except OSError:
        return None
    if not data:
        return None
    return data.split(b"\r\n", 1)[0].decode("latin-1", "replace").strip()


def probe_rtsp(host):
    for port in (554, 80):
        if not tcp_open(host, port):
            continue
        status = rtsp_describe(host, port, "/ch0_0.264")
        if status and status.startswith("RTSP/1.0"):
            return True, f"RTSP server on port {port} ({status})", port
    return False, "no RTSP server answered on 554 or 80", 554


def build_sources(host, username, password, channel, sub, order, rtsp_port):
    """Return go2rtc source URLs for one channel (channel is 1-based)."""
    user = quote(username, safe="")
    pw = quote(password, safe="")
    cred = f"{user}:{pw}@" if (username or password) else ""
    ch0 = channel - 1
    stream_idx = 1 if sub else 0
    live_idx = 2 if sub else 1
    by_proto = {
        "eseecloud": f"eseecloud://{cred}{host}:80/livestream/{channel}{live_idx}",
        "bubble": f"bubble://{cred}{host}:80/bubble/live?ch={ch0}&stream={stream_idx}",
        "rtsp": f"rtsp://{cred}{host}:{rtsp_port}/ch{ch0}_{stream_idx}.264",
    }
    return [by_proto[p] for p in order]


def yaml_quote(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def write_config(path, api_port, rtsp_port, webrtc_port, streams):
    lines = [
        "# Generated by the CKK eSeeCloud Camera Bridge add-on.",
        "# Regenerated on every add-on start from the add-on options.",
        "api:",
        f'  listen: ":{api_port}"',
        "rtsp:",
        f'  listen: ":{rtsp_port}"',
        "webrtc:",
        f'  listen: ":{webrtc_port}"',
        "log:",
        "  level: info",
    ]
    if streams:
        lines.append("streams:")
        for name, sources in streams:
            lines.append(f"  {name}:")
            for src in sources:
                lines.append(f"    - {yaml_quote(src)}")
    else:
        lines.append("streams: {}")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    opts = load_options()
    host = str(opts.get("nvr_host", "")).strip()
    username = str(opts.get("username", "admin"))
    password = str(opts.get("password", ""))
    channels = int(opts.get("channels", 4))
    quality = str(opts.get("quality", "both")).lower()
    protocol = str(opts.get("protocol", "auto")).lower()
    api_port = int(opts.get("api_port", 1985))
    rtsp_port = int(opts.get("rtsp_port", 8556))
    webrtc_port = int(opts.get("webrtc_port", 8557))

    if not host:
        log("ERROR: nvr_host is empty. Open the add-on Configuration tab,")
        log("enter your NVR's IP address and its admin login, save, and restart.")
        write_config(OUTPUT_PATH, api_port, rtsp_port, webrtc_port, [])
        return 0

    log(f"Probing NVR at {host} ...")
    results = {}

    ok, detail = probe_eseecloud(host, username, password)
    results["eseecloud"] = {"ok": ok, "detail": detail}
    log(f"  eseecloud (/livestream): {'OK' if ok else 'not available'} - {detail}")

    ok, detail = probe_bubble(host, username, password)
    results["bubble"] = {"ok": ok, "detail": detail}
    log(f"  bubble (/bubble/live):   {'OK' if ok else 'not available'} - {detail}")

    ok, detail, found_rtsp_port = probe_rtsp(host)
    results["rtsp"] = {"ok": ok, "detail": detail, "port": found_rtsp_port}
    log(f"  rtsp:                    {'OK' if ok else 'not available'} - {detail}")

    try:
        with open(PROBE_PATH, "w", encoding="utf-8") as f:
            json.dump({"host": host, "results": results}, f, indent=2)
    except OSError:
        pass

    if protocol in ("eseecloud", "bubble", "rtsp"):
        order = [protocol]
        log(f"Protocol forced to '{protocol}' by add-on options.")
    else:
        order = [p for p in ("eseecloud", "bubble", "rtsp") if results[p]["ok"]]
        if not order:
            order = ["eseecloud", "bubble", "rtsp"]
            log("WARNING: no route answered the probe. The NVR may be offline,")
            log("the IP may be wrong, or the login may be rejected. All routes")
            log("were still configured; go2rtc will keep retrying on demand.")
        else:
            log(f"Using routes in this order: {', '.join(order)}")

    streams = []
    for ch in range(1, channels + 1):
        if quality in ("main", "both"):
            streams.append((f"ckk_ch{ch}", build_sources(host, username, password, ch, False, order, found_rtsp_port)))
        if quality == "sub":
            streams.append((f"ckk_ch{ch}", build_sources(host, username, password, ch, True, order, found_rtsp_port)))
        elif quality == "both":
            streams.append((f"ckk_ch{ch}_sub", build_sources(host, username, password, ch, True, order, found_rtsp_port)))

    write_config(OUTPUT_PATH, api_port, rtsp_port, webrtc_port, streams)

    log(f"Wrote {len(streams)} stream(s) to {OUTPUT_PATH}:")
    for name, _ in streams:
        log(f"  rtsp://<home-assistant-ip>:{rtsp_port}/{name}")
    log(f"Web UI / snapshots: http://<home-assistant-ip>:{api_port}/")
    log("Snapshot URL for Generic Camera still image:")
    log(f"  http://<home-assistant-ip>:{api_port}/api/frame.jpeg?src=ckk_ch1")
    return 0


if __name__ == "__main__":
    sys.exit(main())
