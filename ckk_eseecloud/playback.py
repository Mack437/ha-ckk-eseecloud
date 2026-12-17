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
        self.kp2p_port = int(opts.get("kp2p_port", 10000))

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


# ---------- KP2P settings-command probe (v1.2.0) ----------
#
# KP2P (Juan/ESeeCloud, WebSocket port 10000) is the protocol the
# EseeCloud app speaks. Open-source prior art (dooxlait/hiseeu-kp2p MIT,
# levvy0g/hiseeu-c90-unchained MIT, ioBroker.eseecloud-local) implements
# live (API cmd 30->31), PTZ (20->21) and settings JSON (SETUP 80->81,
# SETUP2 150->151) only -- no playback. The settings envelope the app
# uses for an NVR is {DEV:"XVR", Version:"1.0.0", API:"<path>",
# Method:"Get"/"Set", Parameter:{...}, Authorization:{UserName,
# Type:"Basic", Digest:base64("<path>:<user>:<pass>")}} with paths like
# "$.Stream.Ircut" / "G.xxx"; the netsdk HTTP API names the recording
# search "R.SearchRecord". This probe tries a bounded, evidence-based
# candidate list of record-search paths in that envelope over ONE
# authenticated session. It never requests live video, never writes
# settings (Method Get only), and stops on auth/session refusal so it
# cannot fight go2rtc's live sessions for slots.

import hashlib
import struct

KP2P_ARQ_OPEN = bytes.fromhex("d9ffcc028c38eed2d199ac6026947fae")
KP2P_ARQ_OPEN_RES = bytes.fromhex("96d5390d12fcbe8f4790d932ccd849f3")
KP2P_ARQ_PREFIX = bytes.fromhex("cefaeffe")
KP2P_IOT_MAGIC = bytes.fromhex("abbccdde")
KP2P_API_MAGIC = 0x4B503250
KP2P_IOT = {"PING": 17, "PONG": 18, "DATA": 19, "OPEN_REQ": 20,
            "OPEN_RES": 21, "DATA_PRIOR": 43}
KP2P_CMD = {"AUTH_REQ": 10, "AUTH_RSP": 11, "SETUP_REQ": 80,
            "SETUP_RSP": 81, "SETUP2_REQ": 150, "SETUP2_RSP": 151}
# Fixed firmware key encrypting KP2P login fields (same on every device;
# published in dooxlait/hiseeu-kp2p). Not a user credential.
_KP2P_AES_KEY = b"~!JUAN*&Vision-="


def _aes_sbox():
    # Generate the AES S-box (GF(2^8) inverse + affine transform).
    p = q = 1
    sbox = [0] * 256
    while True:
        p = p ^ ((p << 1) & 0xFF) ^ (0x1B if p & 0x80 else 0)
        q ^= q << 1
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        q ^= 0x09 if q & 0x80 else 0
        x = q
        s = q
        for _ in range(4):
            x = ((x << 1) | (x >> 7)) & 0xFF
            s ^= x
        sbox[p] = (s ^ 0x63) & 0xFF
        if p == 1:
            break
    sbox[0] = 0x63
    return sbox


_AES_SBOX = _aes_sbox()
_AES_RCON = [1, 2, 4, 8, 16, 32, 64, 128, 27, 54]


def aes128_ecb_encrypt(key, data):
    """Pure-Python AES-128 ECB encrypt (stdlib has no AES; login only)."""
    assert len(key) == 16 and len(data) % 16 == 0
    # Key expansion to 44 words.
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        t = list(w[i - 1])
        if i % 4 == 0:
            t = [_AES_SBOX[t[1]] ^ _AES_RCON[i // 4 - 1],
                 _AES_SBOX[t[2]], _AES_SBOX[t[3]], _AES_SBOX[t[0]]]
        w.append([w[i - 4][j] ^ t[j] for j in range(4)])

    def xtime(a):
        return ((a << 1) ^ (0x1B if a & 0x80 else 0)) & 0xFF

    out = bytearray()
    for off in range(0, len(data), 16):
        s = [[data[off + c * 4 + r] for c in range(4)] for r in range(4)]
        def add_round(rnd):
            for c in range(4):
                for r in range(4):
                    s[r][c] ^= w[rnd * 4 + c][r]
        add_round(0)
        for rnd in range(1, 11):
            s = [[_AES_SBOX[s[r][c]] for c in range(4)] for r in range(4)]
            s = [s[r][r:] + s[r][:r] for r in range(4)]  # ShiftRows
            if rnd < 10:  # MixColumns
                for c in range(4):
                    a = [s[r][c] for r in range(4)]
                    s[0][c] = xtime(a[0]) ^ xtime(a[1]) ^ a[1] ^ a[2] ^ a[3]
                    s[1][c] = a[0] ^ xtime(a[1]) ^ xtime(a[2]) ^ a[2] ^ a[3]
                    s[2][c] = a[0] ^ a[1] ^ xtime(a[2]) ^ xtime(a[3]) ^ a[3]
                    s[3][c] = xtime(a[0]) ^ a[0] ^ a[1] ^ a[2] ^ xtime(a[3])
            add_round(rnd)
        for c in range(4):
            for r in range(4):
                out.append(s[r][c])
    return bytes(out)


def kp2p_aes_field(text):
    """Login field: 32-byte zero-padded, AES-128-ECB, no padding."""
    plain = str(text).encode()[:31].ljust(32, b"\x00")
    return aes128_ecb_encrypt(_KP2P_AES_KEY, plain)


# --- minimal WebSocket (RFC 6455) client framing, stdlib only ---

def ws_encode_frame(payload, opcode=2, mask_key=None):
    """Encode one WS frame. Clients must mask; servers must not."""
    header = bytearray([0x80 | opcode])
    mask_bit = 0x80 if mask_key else 0
    n = len(payload)
    if n < 126:
        header.append(mask_bit | n)
    elif n < 65536:
        header.append(mask_bit | 126)
        header += struct.pack(">H", n)
    else:
        header.append(mask_bit | 127)
        header += struct.pack(">Q", n)
    if mask_key:
        header += mask_key
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + payload


def ws_parse_frame(buf):
    """Parse one WS frame -> (fin, opcode, payload, consumed) or None."""
    if len(buf) < 2:
        return None
    fin = bool(buf[0] & 0x80)
    opcode = buf[0] & 0x0F
    masked = bool(buf[1] & 0x80)
    n = buf[1] & 0x7F
    pos = 2
    if n == 126:
        if len(buf) < pos + 2:
            return None
        n = struct.unpack(">H", buf[pos:pos + 2])[0]
        pos += 2
    elif n == 127:
        if len(buf) < pos + 8:
            return None
        n = struct.unpack(">Q", buf[pos:pos + 8])[0]
        pos += 8
    mask = None
    if masked:
        if len(buf) < pos + 4:
            return None
        mask = buf[pos:pos + 4]
        pos += 4
    if len(buf) < pos + n:
        return None
    payload = bytes(buf[pos:pos + n])
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return fin, opcode, payload, pos + n


def kp2p_iot_packet(cmd, sid, payload=b""):
    h = bytearray(32)
    h[0:4] = KP2P_IOT_MAGIC
    h[4] = cmd
    h[11] = 1
    struct.pack_into("<I", h, 16, sid)
    struct.pack_into("<I", h, 28, len(payload))
    return bytes(h) + payload


def kp2p_api_packet(cmd, tick, payload, result=0):
    h = bytearray(24)
    struct.pack_into("<IIIIII", h, 0, KP2P_API_MAGIC, 1, tick, cmd,
                     result & 0xFFFFFFFF, len(payload))
    return bytes(h) + payload


def kp2p_setup_payload(cmd, text):
    """SETUP (80): u32 len + JSON in a 2052-byte block.
    SETUP2 (150): 36-byte header, len at offset 32, then JSON."""
    body = text.encode()
    if cmd == KP2P_CMD["SETUP_REQ"]:
        p = bytearray(2052)
        struct.pack_into("<I", p, 0, min(len(body), 2047))
        p[4:4 + min(len(body), 2047)] = body[:2047]
        return bytes(p)
    p = bytearray(36)
    struct.pack_into("<I", p, 32, len(body))
    return bytes(p) + body


def kp2p_setup_response_text(cmd, payload):
    off = 4 if cmd == KP2P_CMD["SETUP_RSP"] else 36
    if len(payload) < off:
        return ""
    n = struct.unpack_from("<I", payload, off - 4)[0]
    return payload[off:off + n].decode("utf-8", "replace").rstrip("\x00")


def kp2p_envelope(nvr, api_path, parameter=None, method="Get", auth=True):
    """EseeCloud-app settings envelope (dooxlait --setup format)."""
    req = {"DEV": "XVR", "Version": "1.0.0", "API": api_path,
           "Method": method}
    if parameter is not None:
        req["Parameter"] = parameter
    if auth:
        digest = base64.b64encode(
            f"{api_path}:{nvr.username}:{nvr.password}".encode()).decode()
        req["Authorization"] = {"UserName": nvr.username, "Type": "Basic",
                                "Digest": digest}
    return req


def kp2p_candidates(nvr, begin_dt, end_dt):
    """Bounded record-search candidates (name, api_cmd, request dict).

    Naming evidence: netsdk "R.SearchRecord"; app paths "$.Stream.Ircut",
    "G.*"; V2 keys "R/LightManCtrl". Parameter = the documented aimsise
    SearchRecord Parameter (channel 1, yesterday window) or a simple
    channel/time shape. Sanity candidate first: a documented read path
    proving the settings channel itself answers.
    """
    aimsise = json.loads(search_body_variant(
        "aimsise", 1, begin_dt, end_dt))["Parameter"]
    simple = {"Channel": 0, "BeginTime": _fmt(begin_dt),
              "EndTime": _fmt(end_dt)}
    S, S2 = KP2P_CMD["SETUP_REQ"], KP2P_CMD["SETUP2_REQ"]
    cands = [
        ("sanity_stream_ircut", S,
         kp2p_envelope(nvr, "$.Stream.Ircut")),
        ("r_searchrecord", S,
         kp2p_envelope(nvr, "R.SearchRecord", aimsise)),
        ("r_searchrecord_simple", S,
         kp2p_envelope(nvr, "R.SearchRecord", simple)),
        ("record_searchrecord", S,
         kp2p_envelope(nvr, "$.Record.SearchRecord", aimsise)),
        ("playback_searchrecord", S,
         kp2p_envelope(nvr, "$.Playback.SearchRecord", aimsise)),
        ("r_slash_searchrecord", S,
         kp2p_envelope(nvr, "R/SearchRecord", aimsise)),
        ("record_search", S,
         kp2p_envelope(nvr, "$.Record.Search", simple)),
        ("storage_searchrecord", S,
         kp2p_envelope(nvr, "$.Storage.SearchRecord", aimsise)),
        ("r_recordsearch", S,
         kp2p_envelope(nvr, "R.RecordSearch", aimsise)),
        ("r_searchrecord_setup2", S2,
         kp2p_envelope(nvr, "R.SearchRecord", aimsise)),
        ("r_searchrecord_noauth", S,
         kp2p_envelope(nvr, "R.SearchRecord", aimsise, auth=False)),
    ]
    return cands[:20]  # hard cap, no fuzzing


def parse_kp2p_segments(text, channel_1based=None):
    """Segments from a settings JSON reply, tolerant of nesting/shapes."""
    segs = parse_search_record(text, channel_1based)
    if segs:
        for s in segs:
            s["source"] = "kp2p"
        return segs
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return []
    found = []

    def ts(v):
        if isinstance(v, (int, float)) and v > 1_000_000_000:
            return int(v // 1000) if v > 10_000_000_000 else int(v)
        if isinstance(v, str):
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
                try:
                    return int(datetime.strptime(v, fmt).timestamp())
                except ValueError:
                    pass
        return 0

    def walk(o):
        if isinstance(o, dict):
            begin = end = 0
            for k, v in o.items():
                lk = str(k).lower()
                if any(t in lk for t in ("begin", "start")):
                    begin = begin or ts(v)
                elif "end" in lk:
                    end = end or ts(v)
            if begin and end > begin:
                ch = o.get("Channel", o.get("channel", 0))
                try:
                    ch = int(ch) + 1
                except (TypeError, ValueError):
                    ch = channel_1based or 1
                if not channel_1based or ch == channel_1based:
                    found.append({"channel": ch, "begin": begin, "end": end,
                                  "type": "record", "source": "kp2p"})
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    found.sort(key=lambda s: s["begin"])
    return found


class Kp2pError(Exception):
    pass


class Kp2pSession:
    """One KP2P session: WS upgrade, ARQ handshake, IOT open, AES login.

    Short timeouts throughout; caller bounds total probe time. Raises
    Kp2pError with a credential-free message on any refusal.
    """

    def __init__(self, host, port, username, password, timeout=5.0):
        self.host, self.port = host, port
        self.username, self.password = username, password
        self.timeout = timeout
        self.sid = 1 + (int(time.time() * 1000) % 9999)
        self.tick = 0
        self.sock = None
        self.buf = b""
        self.frag = None

    def _send_ws(self, payload):
        self.sock.sendall(ws_encode_frame(payload, mask_key=os.urandom(4)))

    def _send_raw(self, buf):
        # ARQ framing: prefix message, then payload message.
        pre = KP2P_ARQ_PREFIX + struct.pack("<I", len(buf))
        self._send_ws(pre)
        self._send_ws(buf)

    def _iot(self, cmd, payload=b""):
        self._send_raw(kp2p_iot_packet(cmd, self.sid, payload))

    def api(self, cmd, payload):
        self.tick += 1
        self._iot(KP2P_IOT["DATA"], kp2p_api_packet(cmd, self.tick, payload))

    def _recv_ws(self, deadline):
        """Next complete WS message payload, or None on timeout/close."""
        while True:
            parsed = ws_parse_frame(self.buf)
            if parsed:
                fin, opcode, payload, used = parsed
                self.buf = self.buf[used:]
                if opcode == 8:
                    return None
                if opcode == 9:  # WS ping -> pong
                    self.sock.sendall(ws_encode_frame(
                        payload, opcode=10, mask_key=os.urandom(4)))
                    continue
                if opcode in (1, 2):
                    if fin:
                        return payload
                    self.frag = bytearray(payload)
                    continue
                if opcode == 0 and self.frag is not None:
                    self.frag += payload
                    if fin:
                        out = bytes(self.frag)
                        self.frag = None
                        return out
                    continue
                continue
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            self.sock.settimeout(min(remaining, self.timeout))
            try:
                chunk = self.sock.recv(65536)
            except (socket.timeout, TimeoutError):
                return None
            if not chunk:
                return None
            self.buf += chunk

    def _recv_iot(self, deadline):
        """Next (iot_cmd, ecode, body); skips ARQ prefixes, answers pings."""
        while time.time() < deadline:
            msg = self._recv_ws(deadline)
            if msg is None:
                return None
            if msg[:4] == KP2P_ARQ_PREFIX:
                continue
            if len(msg) < 32 or msg[:4] != KP2P_IOT_MAGIC:
                continue
            cmd = struct.unpack_from("<I", msg, 4)[0]
            ecode = struct.unpack_from("<i", msg, 24)[0]
            if cmd == KP2P_IOT["PING"]:
                self._iot(KP2P_IOT["PONG"], bytes(96))
                continue
            return cmd, ecode, msg[32:]
        return None

    def connect(self):
        deadline = time.time() + self.timeout * 3
        self.sock = socket.create_connection(
            (self.host, self.port), timeout=self.timeout)
        # Title-Case headers: this firmware's upgrade parser is
        # case-sensitive (levvy0g/hiseeu-c90-unchained).
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET / HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        self.sock.settimeout(self.timeout)
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 8192:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        if b" 101" not in head.split(b"\r\n", 1)[0]:
            raise Kp2pError("websocket upgrade refused")
        self.buf = rest
        # ARQ open -> expect ARQ_OPEN_RES as first message.
        self._send_ws(KP2P_ARQ_OPEN + struct.pack("<I", self.sid))
        msg = self._recv_ws(deadline)
        if not msg or msg[:16] != KP2P_ARQ_OPEN_RES:
            raise Kp2pError("kp2p handshake unexpected answer")
        self._iot(KP2P_IOT["OPEN_REQ"],
                  struct.pack("<I", self.sid) + bytes(4))
        got = self._recv_iot(deadline)
        if not got or got[0] != KP2P_IOT["OPEN_RES"]:
            raise Kp2pError("kp2p session open timeout")
        if got[1] != 0:
            raise Kp2pError(f"kp2p session refused code={got[1]}")
        # AES login; a refusal here stops the probe (session caps).
        self.api(KP2P_CMD["AUTH_REQ"],
                 kp2p_aes_field(self.username)
                 + kp2p_aes_field(self.password))
        result = self.wait_api(KP2P_CMD["AUTH_RSP"], deadline)
        if result is None:
            raise Kp2pError("kp2p login timeout")
        if result[0] != 0:
            raise Kp2pError(f"kp2p login refused code={result[0]}")

    def wait_api(self, want_cmd, deadline):
        """Wait for an API reply -> (result, payload) or None."""
        while time.time() < deadline:
            got = self._recv_iot(deadline)
            if got is None:
                return None
            _iot_cmd, _ecode, body = got
            if len(body) < 24:
                continue
            magic, _v, _tick, cmd, result, plen = struct.unpack_from(
                "<IIIIiI", body, 0)
            if magic != KP2P_API_MAGIC:
                continue  # media/other frame; probe never requests live
            if cmd == want_cmd:
                return result, body[24:24 + plen]
        return None

    def setup(self, cmd, request_obj, timeout=4.0):
        """One settings request -> (result, response_text) or (None, '')."""
        text = json.dumps(request_obj)
        self.api(cmd, kp2p_setup_payload(cmd, text))
        want = (KP2P_CMD["SETUP_RSP"] if cmd == KP2P_CMD["SETUP_REQ"]
                else KP2P_CMD["SETUP2_RSP"])
        got = self.wait_api(want, time.time() + timeout)
        if got is None:
            return None, ""
        result, payload = got
        return result, kp2p_setup_response_text(want, payload)

    def close(self):
        try:
            if self.sock:
                self.sock.sendall(ws_encode_frame(
                    b"", opcode=8, mask_key=os.urandom(4)))
                self.sock.close()
        except OSError:
            pass
        self.sock = None


# Winning KP2P candidate from the last probe, for /api/recordings.
KP2P_WINNER = None


def run_kp2p_probe(nvr):
    """Bounded KP2P settings probe. Returns summary dict (redacted)."""
    global KP2P_WINNER
    KP2P_WINNER = None
    now = datetime.now()
    yday0 = now.replace(hour=0, minute=0, second=0,
                        microsecond=0) - timedelta(days=1)
    begin, end = yday0, yday0 + timedelta(days=1) - timedelta(seconds=1)
    summary = {"port": nvr.kp2p_port, "window": f"{begin:%Y-%m-%d} (yesterday)",
               "candidates": {}, "winner": None, "segments_found": 0}
    session = Kp2pSession(nvr.host, nvr.kp2p_port, nvr.username,
                          nvr.password)
    try:
        session.connect()
    except (Kp2pError, OSError) as e:
        summary["error"] = str(e)
        log(f"probe kp2p: {summary}")
        session.close()
        return summary
    summary["login"] = "ok"
    deadline = time.time() + 60  # hard bound for the whole candidate list
    try:
        for name, cmd, req in kp2p_candidates(nvr, begin, end):
            if time.time() > deadline:
                summary["candidates"][name] = {"skipped": "deadline"}
                continue
            result, text = session.setup(cmd, req)
            segs = parse_kp2p_segments(text, 1) if text else []
            info = {"cmd": cmd, "api": req.get("API"), "result": result,
                    "bytes": len(text.encode()), "segments_found": len(segs)}
            info.update(summarize_json(text) if text else {"json": False})
            summary["candidates"][name] = info
            log(f"probe kp2p_{name}: {info}")
            if segs and name != "sanity_stream_ircut":
                summary["winner"] = name
                summary["segments_found"] = len(segs)
                KP2P_WINNER = (name, cmd, req.get("API"))
                break
    finally:
        session.close()
    log(f"probe kp2p: winner={summary['winner']} "
        f"segments={summary['segments_found']}")
    return summary


def kp2p_recordings(nvr, channel, day):
    """Segments for a day via the winning KP2P candidate, or []."""
    if not KP2P_WINNER:
        return []
    _name, cmd, api_path = KP2P_WINNER
    begin = datetime(day.year, day.month, day.day)
    end = begin + timedelta(days=1) - timedelta(seconds=1)
    param = json.loads(search_body_variant(
        "aimsise", channel, begin, end))["Parameter"]
    session = Kp2pSession(nvr.host, nvr.kp2p_port, nvr.username,
                          nvr.password)
    try:
        session.connect()
        _result, text = session.setup(
            cmd, kp2p_envelope(nvr, api_path, param))
        return parse_kp2p_segments(text, channel)
    except (Kp2pError, OSError):
        return []
    finally:
        session.close()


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

    kp2p = run_kp2p_probe(nvr)
    results["kp2p"] = kp2p

    flv_ok = any(results[k].get("looks_like_flv") or (
        results[k].get("status") == 200
        and results[k].get("bytes_sampled", 0) > 1024)
        for k in ("flv_cgi", "flv_cgi_chn1", "flv_cgi_root"))
    if best and flv_ok:
        route = "netsdk-flv"
    elif flv_ok:
        route = "flv-hourly"
    elif kp2p.get("winner"):
        route = "kp2p-search"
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
    kp2p_segs = kp2p_recordings(nvr, channel, day)
    if kp2p_segs:
        return kp2p_segs, "kp2p"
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
