#!/usr/bin/env python3
"""Recorded-video playback service for CKK / eSeeCloud (Juan/dvr163) NVRs.

Runs inside the bridge add-on next to go2rtc. Credentials come only from the
add-on options (/data/options.json) and are never logged or returned.

Protocol reality (see PLAYBACK_NOTES.md): go2rtc's bubble/eseecloud sources
are live-only and this NVR family has no documented playback API. The most
promising documented-shaped route is the Juan "netsdk" HTTP API that newer
ESeeCloud NVRs expose on port 80:

  POST /netsdk/R.SearchRecord          -> recording segment list (JSON)
  GET  /cgi-bin/flv.cgi?mode=time&...  -> FLV stream for a time window

Both are unverified on W1108 firmware, so this service is probe-first:
on start (and on GET /api/probe) it tests candidate endpoints with the
stored login and logs only status/content-type/byte-counts. Playback then
uses whichever route answered:

  1. netsdk search + flv.cgi window stream, remuxed FLV -> MP4 by ffmpeg
  2. if search returns nothing but flv.cgi streams, synthetic hourly
     segments for the requested day (the NVR records continuously)
  3. otherwise a clear 502 JSON explaining the probe result

HTTP API (playback_port, default 1986, LAN only):
  GET /api/health
  GET /api/probe                       re-run probe, return summary
  GET /api/channels                    [{channel, name}]
  GET /api/recordings?ch=1&date=2026-12-16
                                       {segments:[{begin,end,type,source}]}
  GET /api/play.mp4?ch=1&begin=<unix>&end=<unix>
                                       fragmented MP4 stream (ffmpeg remux)
"""

import base64
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

OPTIONS_PATH = os.environ.get("OPTIONS_PATH", "/data/options.json")
PROBE_PATH = os.environ.get("PLAYBACK_PROBE_PATH", "/data/playback_probe.json")
TIMEOUT = 6.0
MAX_WINDOW = 2 * 3600  # refuse absurd single-clip windows


def log(msg):
    print(f"[ckk-playback] {msg}", flush=True)


def load_options():
    try:
        with open(OPTIONS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


class Nvr:
    def __init__(self, opts):
        self.host = str(opts.get("nvr_host", "")).strip()
        self.username = str(opts.get("username", "admin"))
        self.password = str(opts.get("password", ""))
        self.channels = int(opts.get("channels", 4))
        self.http_port = int(opts.get("nvr_http_port", 80))

    def auth_header(self):
        token = base64.b64encode(
            f"{self.username}:{self.password}".encode()).decode()
        return f"Basic {token}"

    def request(self, method, path, body=None, timeout=TIMEOUT, read_limit=262144):
        """Return (status, headers dict, body bytes). Never raises."""
        url = f"http://{self.host}:{self.http_port}{path}"
        data = body.encode() if isinstance(body, str) else body
        req = Request(url, data=data, method=method, headers={
            "Authorization": self.auth_header(),
            "User-Agent": "ckk-eseecloud-bridge/playback",
            "Content-Type": "application/json",
        })
        try:
            with urlopen(req, timeout=timeout) as resp:
                return resp.status, dict(resp.headers), resp.read(read_limit)
        except HTTPError as e:
            try:
                return e.code, dict(e.headers or {}), e.read(read_limit)
            except Exception:
                return e.code, {}, b""
        except (URLError, OSError, ValueError):
            return None, {}, b""


# ---------- netsdk request/response shaping (unit-tested) ----------

RECORD_TYPES = ["Timing", "Motion", "Alarm", "Manual"]


def _fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def search_body_variant(variant, channel_1based, begin_dt, end_dt,
                        max_channels=10):
    """Build an R.SearchRecord body in one of the documented shapes.

    v1.1.0 sent boolean Channel + dict Type and got 200/0 segments on the
    W1108. The only public client documenting this API
    (aimsise/go2rtc-viewer, Tsukamoto XVR) uses "True"/"False" strings,
    Type as a name array, PageSize/CurrentPage strings, and a
    DEV/VER/API envelope -- so probe every plausible combination.
    channel_1based=None means all channels.
    """
    n = max_channels
    idx = None if channel_1based is None else channel_1based - 1
    if variant in ("aimsise", "aimsise-nvr", "strings-noenvelope"):
        channel = ["True" if idx is None or i == idx else "False"
                   for i in range(9)]
        param = {"Channel": channel, "Type": RECORD_TYPES[:],
                 "BeginTime": _fmt(begin_dt), "EndTime": _fmt(end_dt),
                 "PageSize": "1000", "CurrentPage": "1"}
        if variant == "strings-noenvelope":
            return json.dumps({"Parameter": param})
        return json.dumps({
            "DEV": "NVR" if variant == "aimsise-nvr" else "XVR",
            "VER": "1.0", "API": "R.SearchRecord", "Parameter": param})
    if variant == "bool-dict":  # v1.1.0 shape, kept as baseline
        channel = [idx is None or i == idx for i in range(n)]
        return json.dumps({"Parameter": {
            "Channel": channel, "BeginTime": _fmt(begin_dt),
            "EndTime": _fmt(end_dt),
            "Type": {t: True for t in RECORD_TYPES}}})
    if variant == "int-channel":
        return json.dumps({"Parameter": {
            "Channel": 0 if idx is None else idx,
            "BeginTime": _fmt(begin_dt), "EndTime": _fmt(end_dt),
            "Type": 15, "PageSize": 1000, "CurrentPage": 1}})
    if variant == "unix-times":
        channel = ["True" if idx is None or i == idx else "False"
                   for i in range(9)]
        return json.dumps({"DEV": "XVR", "VER": "1.0",
                           "API": "R.SearchRecord", "Parameter": {
                               "Channel": channel, "Type": RECORD_TYPES[:],
                               "BeginTime": int(begin_dt.timestamp()),
                               "EndTime": int(end_dt.timestamp()),
                               "PageSize": "1000", "CurrentPage": "1"}})
    raise ValueError(f"unknown search variant {variant}")


# Winning variant from the last probe; recordings use it directly.
SEARCH_VARIANT = "aimsise"


def search_record_body(channel_1based, begin_dt, end_dt, max_channels=10):
    return search_body_variant(SEARCH_VARIANT, channel_1based,
                               begin_dt, end_dt, max_channels)


TYPE_NAMES = {1: "timing", 2: "motion", 4: "alarm", 8: "manual"}


def parse_search_record(payload, channel_1based=None):
    """Parse R.SearchRecord JSON into segment dicts. Tolerant of shapes."""
    if isinstance(payload, (bytes, str)):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            return []
    items = []
    if isinstance(payload, dict):
        for key in ("Item", "Items", "items", "Record", "Records"):
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
        else:
            # nested {"Parameter": {"Item": [...]}}
            param = payload.get("Parameter")
            if isinstance(param, dict) and isinstance(param.get("Item"), list):
                items = param["Item"]
    segments = []
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            ch = int(it.get("Channel", 0)) + 1  # device is 0-based
            begin = int(it.get("TimeStart") or it.get("BeginTime") or 0)
            end = int(it.get("TimeEnd") or it.get("EndTime") or 0)
        except (TypeError, ValueError):
            continue
        if begin <= 0 or end <= begin:
            continue
        if channel_1based and ch != channel_1based:
            continue
        raw_type = it.get("Type", 0)
        try:
            raw_type = int(raw_type)
        except (TypeError, ValueError):
            raw_type = 0
        kinds = [name for bit, name in TYPE_NAMES.items() if raw_type & bit]
        segments.append({
            "channel": ch, "begin": begin, "end": end,
            "type": ",".join(kinds) or "record",
            "source": "netsdk",
        })
    segments.sort(key=lambda s: s["begin"])
    return segments


def flv_url(nvr, channel_1based, begin_unix, end_unix):
    """cgi-bin/flv.cgi time-window URL. Creds in query per vendor shape;
    callers must never log the returned URL."""
    return (
        f"http://{nvr.host}:{nvr.http_port}/cgi-bin/flv.cgi"
        f"?u={quote(nvr.username, safe='')}&p={quote(nvr.password, safe='')}"
        f"&mode=time&chn={channel_1based - 1}"
        f"&begin={int(begin_unix)}&end={int(end_unix)}"
        f"&audio=54&mute=false&rnd=123456789"
    )


def hourly_segments(channel_1based, day):
    """Synthetic hourly segments for a date (continuous recording)."""
    start = datetime(day.year, day.month, day.day)
    out = []
    for h in range(24):
        b = start + timedelta(hours=h)
        out.append({
            "channel": channel_1based,
            "begin": int(b.timestamp()),
            "end": int((b + timedelta(hours=1)).timestamp()),
            "type": "hour",
            "source": "synthetic-hourly",
        })
    return out



# ---------- response structure summary (safe to log) ----------

_SENSITIVE_KEY = re.compile(
    r"(pass|pwd|token|secret|serial|uid|mac|uuid|cloud.?id|auth)", re.I)
_LONG_HEX = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _redact(value):
    """Short non-sensitive excerpt of a scalar; redact serial-like data."""
    text = str(value)[:80]
    text = _LONG_HEX.sub("<hex>", text)
    # Keep LAN IPs (useful, already known); redact anything else.
    def _ip(m):
        ip = m.group(0)
        return ip if ip.startswith(("192.168.", "10.", "172.")) else "<ip>"
    return _IPV4.sub(_ip, text)


def summarize_json(data, depth=0):
    """Structure of a JSON response: keys, counts, safe scalar excerpts.

    Never includes values of sensitive-looking keys. Dates/counts/result
    strings are kept -- they are what distinguishes a real search reply
    (RetCode/ReadCnt/DataBasePath) from a generic success stub.
    """
    try:
        obj = json.loads(data) if isinstance(data, (bytes, str)) else data
    except (ValueError, TypeError):
        return {"json": False}
    def walk(o, d):
        if isinstance(o, dict):
            out = {}
            for k, v in list(o.items())[:24]:
                if _SENSITIVE_KEY.search(str(k)):
                    out[str(k)] = "<redacted>"
                elif isinstance(v, (dict, list)) and d < 2:
                    out[str(k)] = walk(v, d + 1)
                elif isinstance(v, list):
                    out[str(k)] = f"<list {len(v)}>"
                elif isinstance(v, dict):
                    out[str(k)] = f"<dict {len(v)} keys>"
                else:
                    out[str(k)] = _redact(v)
            return out
        if isinstance(o, list):
            return {"_list_len": len(o),
                    "_first": walk(o[0], d + 1) if o and d < 2 else None}
        return _redact(o)
    return {"json": True, "shape": walk(obj, depth)}


# ---------- probe ----------

def tcp_open(host, port, timeout=3.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def classify(status, headers, body):
    ctype = (headers.get("Content-Type") or headers.get("content-type") or "")
    return {
        "status": status,
        "content_type": ctype.split(";")[0].strip(),
        "bytes_sampled": len(body),
        "looks_like_flv": body[:3] == b"FLV",
        "looks_like_json": body[:1] in (b"{", b"["),
    }


def _probe_search(nvr, name, variant, channel, begin, end):
    body = search_body_variant(variant, channel, begin, end,
                               max(10, nvr.channels))
    status, headers, data = nvr.request(
        "POST", "/netsdk/R.SearchRecord", body=body)
    info = classify(status, headers, data)
    info["variant"] = variant
    info["channel"] = channel
    info["window"] = f"{begin:%Y-%m-%d %H:%M}..{end:%Y-%m-%d %H:%M}"
    info["segments_found"] = len(parse_search_record(data))
    info.update(summarize_json(data))
    return info


def run_probe(nvr):
    """Test candidate playback endpoints. Logs no credentials/URLs with creds.

    v1.1.1: SearchRecord body variants (the v1.1.0 boolean/dict shape got
    200 + 0 segments), today+yesterday, all-channel + ch1/ch2, a bogus
    netsdk control path (is every /netsdk/* a generic 200 stub?), the
    Juan REST netsdk reads, snapshot/view CGI presence, and flv.cgi
    parameter variants. Each result carries status + segment count +
    redacted response structure.
    """
    global SEARCH_VARIANT
    now = datetime.now()
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yday0 = today0 - timedelta(days=1)
    results = {}

    searches = [
        ("search_aimsise_all_today", "aimsise", None, today0, now),
        ("search_aimsise_ch1_today", "aimsise", 1, today0, now),
        ("search_aimsise_ch2_today", "aimsise", 2, today0, now),
        ("search_aimsise_all_yesterday", "aimsise", None,
         yday0, yday0 + timedelta(days=1) - timedelta(seconds=1)),
        ("search_aimsise_nvr_all_today", "aimsise-nvr", None, today0, now),
        ("search_strings_noenvelope", "strings-noenvelope", None,
         today0, now),
        ("search_bool_dict_baseline", "bool-dict", 1, today0, now),
        ("search_int_channel", "int-channel", 1, today0, now),
        ("search_unix_times", "unix-times", None, today0, now),
    ]
    best = None
    for name, variant, ch, begin, end in searches:
        info = _probe_search(nvr, name, variant, ch, begin, end)
        results[name] = info
        if info["segments_found"] and (
                best is None
                or info["segments_found"] > best[1]["segments_found"]):
            best = (variant, info)
        if best and variant == "aimsise" and info["segments_found"]:
            break  # documented shape works; stop hammering variants
    if best:
        SEARCH_VARIANT = best[0]
    results["search_winner"] = {
        "variant": SEARCH_VARIANT if best else None,
        "segments_found": best[1]["segments_found"] if best else 0}

    # Juan REST netsdk reads + controls. Bogus path distinguishes a real
    # API from a catch-all 200 handler.
    for name, method, path in (
        ("netsdk_ipcaminfo", "GET", "/netsdk/Channel/IPCamInfo"),
        ("netsdk_channel", "GET", "/netsdk/Channel"),
        ("netsdk_stat", "GET", "/netsdk/Stat"),
        ("netsdk_stat_ipc", "GET", "/netsdk/Stat/IPC"),
        ("netsdk_stream", "GET", "/netsdk/Stream"),
        ("netsdk_getchanneldetail", "POST", "/netsdk/GetChannelDetail"),
        ("netsdk_r_search_ipc", "POST", "/netsdk/R.SEARCH.Ipc"),
        ("netsdk_root", "GET", "/netsdk/"),
        ("netsdk_bogus_control", "GET", "/netsdk/R.DoesNotExistXYZ"),
        ("login_page", "GET", "/login"),
    ):
        status, headers, data = nvr.request(
            method, path, body="{}" if method == "POST" else None,
            read_limit=65536)
        info = classify(status, headers, data)
        info.update(summarize_json(data))
        results[name] = info

    # CGI presence + flv variants. Creds in query per vendor shape;
    # paths are never logged.
    b = int((now - timedelta(hours=1)).timestamp())
    u = quote(nvr.username, safe="")
    pw = quote(nvr.password, safe="")
    cgi = [
        ("snapshot_cgi",
         f"/cgi-bin/snapshot.cgi?chn=0&u={u}&p={pw}"),
        ("flv_cgi",  # aimsise full parameter set
         f"/cgi-bin/flv.cgi?u={u}&p={pw}&mode=time&chn=0"
         f"&begin={b}&end={b + 60}&audio=54&mute=false&rnd=123456789"),
        ("flv_cgi_chn1",
         f"/cgi-bin/flv.cgi?u={u}&p={pw}&mode=time&chn=1"
         f"&begin={b}&end={b + 60}&audio=54&mute=false&rnd=123456789"),
        ("flv_cgi_root",
         f"/flv.cgi?u={u}&p={pw}&mode=time&chn=0"
         f"&begin={b}&end={b + 60}"),
        ("bubble_playback", f"/bubble/playback?ch=0&begin={b}&end={b + 60}"),
        ("onvif_device", "/onvif/device_service"),
    ]
    for name, path in cgi:
        status, headers, data = nvr.request("GET", path, read_limit=65536)
        info = classify(status, headers, data)
        info["looks_like_jpeg"] = data[:2] == b"\xff\xd8"
        results[name] = info

    for name, port in (("kp2p_10000", 10000), ("dvrip_34567", 34567),
                       ("rtsp_554", 554)):
        results[name] = {"tcp_open": tcp_open(nvr.host, port)}

    flv_ok = any(results[k].get("looks_like_flv") or (
        results[k].get("status") == 200
        and results[k].get("bytes_sampled", 0) > 1024)
        for k in ("flv_cgi", "flv_cgi_chn1", "flv_cgi_root"))
    if best and flv_ok:
        route = "netsdk-flv"
    elif flv_ok:
        route = "flv-hourly"
    elif best:
        route = "netsdk-search-only"
    else:
        route = "none"
    summary = {"host": nvr.host, "probed_at": int(time.time()),
               "route": route, "search_variant": SEARCH_VARIANT,
               "results": results}
    for name, info in results.items():
        log(f"probe {name}: {info}")
    log(f"playback route: {route} (search variant: {SEARCH_VARIANT})")
    try:
        with open(PROBE_PATH, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
    except OSError:
        pass
    return summary


# ---------- playback ----------

def recordings_for_day(nvr, channel, day):
    begin = datetime(day.year, day.month, day.day)
    end = begin + timedelta(days=1) - timedelta(seconds=1)
    body = search_record_body(channel, begin, end, max(10, nvr.channels))
    status, _h, data = nvr.request("POST", "/netsdk/R.SearchRecord", body=body)
    segments = parse_search_record(data, channel) if status == 200 else []
    if segments:
        return segments, "netsdk"
    # Search empty/broken on some firmwares even with footage present;
    # hourly windows still play via flv.cgi if that route works.
    return hourly_segments(channel, day), "synthetic-hourly"


def ffmpeg_cmd(url):
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", url,
        "-c", "copy",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
        "-f", "mp4", "pipe:1",
    ]


class Handler(BaseHTTPRequestHandler):
    nvr = None
    probe_summary = None
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep creds out of logs
        log(f"{self.command} {urlparse(self.path).path}")

    def send_json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        nvr = self.nvr
        if parsed.path == "/api/health":
            return self.send_json(200, {
                "ok": bool(nvr.host), "channels": nvr.channels,
                "route": (self.probe_summary or {}).get("route", "unknown"),
            })
        if parsed.path == "/api/probe":
            Handler.probe_summary = run_probe(nvr)
            return self.send_json(200, Handler.probe_summary)
        if parsed.path == "/api/channels":
            return self.send_json(200, [
                {"channel": i, "name": f"Camera {i}"}
                for i in range(1, nvr.channels + 1)])
        if parsed.path == "/api/recordings":
            try:
                ch = int(qs.get("ch", "1"))
                day = datetime.strptime(qs["date"], "%Y-%m-%d").date()
            except (KeyError, ValueError):
                return self.send_json(400, {"error": "need ch and date=YYYY-MM-DD"})
            if not 1 <= ch <= nvr.channels:
                return self.send_json(400, {"error": "channel out of range"})
            segments, source = recordings_for_day(nvr, ch, day)
            return self.send_json(200, {
                "channel": ch, "date": str(day), "source": source,
                "segments": segments,
            })
        if parsed.path == "/api/play.mp4":
            return self.play(qs)
        return self.send_json(404, {"error": "not found"})

    def play(self, qs):
        nvr = self.nvr
        try:
            ch = int(qs["ch"]); begin = int(qs["begin"]); end = int(qs["end"])
        except (KeyError, ValueError):
            return self.send_json(400, {"error": "need ch, begin, end (unix)"})
        if not 1 <= ch <= nvr.channels or end <= begin \
                or end - begin > MAX_WINDOW:
            return self.send_json(400, {"error": "bad channel or window"})
        url = flv_url(nvr, ch, begin, end)
        try:
            proc = subprocess.Popen(
                ffmpeg_cmd(url), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
        except OSError as e:
            return self.send_json(500, {"error": f"ffmpeg unavailable: {e}"})
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()  # chunked via connection close semantics
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            proc.kill()
        finally:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def main():
    opts = load_options()
    if not opts.get("playback_enabled", True):
        log("playback_enabled is false; not starting.")
        return 0
    nvr = Nvr(opts)
    port = int(opts.get("playback_port", 1986))
    Handler.nvr = nvr
    if nvr.host:
        threading.Thread(target=lambda: setattr(
            Handler, "probe_summary", run_probe(nvr)), daemon=True).start()
    else:
        log("nvr_host empty; playback API up but probe skipped.")
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    log(f"playback API on :{port} (LAN only — do not port-forward)")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
