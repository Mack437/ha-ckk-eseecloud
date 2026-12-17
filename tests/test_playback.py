#!/usr/bin/env python3
"""Standalone tests for playback.py shaping (no HA / NVR needed)."""
import json
import os
import sys
from datetime import date, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ckk_eseecloud"))
import playback as pb  # noqa: E402

FIXTURE = {
    "Item": [
        {"Channel": "0", "TimeStart": 1765900000, "TimeEnd": 1765903600,
         "Type": 1},
        {"Channel": "0", "TimeStart": 1765903600, "TimeEnd": 1765907200,
         "Type": 3},
        {"Channel": "1", "TimeStart": 1765900000, "TimeEnd": 1765903600,
         "Type": 2},
        {"Channel": "0", "TimeStart": 0, "TimeEnd": 0, "Type": 1},
    ],
    "ReadCnt": "4",
}


def test_parse():
    segs = pb.parse_search_record(json.dumps(FIXTURE), channel_1based=1)
    assert len(segs) == 2, segs
    assert segs[0]["channel"] == 1 and segs[0]["type"] == "timing"
    assert segs[1]["type"] == "timing,motion"
    assert pb.parse_search_record(b"not json") == []
    assert pb.parse_search_record({"Parameter": FIXTURE}, 2)[0]["channel"] == 2


def test_search_body():
    # Default = aimsise documented shape: string booleans, Type name
    # array, DEV/VER/API envelope, PageSize/CurrentPage strings.
    body = json.loads(pb.search_record_body(
        3, datetime(2026, 12, 16), datetime(2026, 12, 16, 23, 59, 59)))
    param = body["Parameter"]
    assert body["API"] == "R.SearchRecord" and body["VER"] == "1.0"
    assert param["Channel"][2] == "True"
    assert param["Channel"].count("True") == 1
    assert len(param["Channel"]) == 9
    assert param["Type"] == ["Timing", "Motion", "Alarm", "Manual"]
    assert param["PageSize"] == "1000" and param["CurrentPage"] == "1"
    assert param["BeginTime"] == "2026-12-16 00:00:00"
    assert "Reload" not in param


def test_search_variants():
    b, e = datetime(2026, 12, 16), datetime(2026, 12, 16, 23, 59, 59)
    allch = json.loads(pb.search_body_variant("aimsise", None, b, e))
    assert allch["Parameter"]["Channel"].count("True") == 9
    assert json.loads(pb.search_body_variant(
        "aimsise-nvr", 1, b, e))["DEV"] == "NVR"
    assert "DEV" not in json.loads(pb.search_body_variant(
        "strings-noenvelope", 1, b, e))
    old = json.loads(pb.search_body_variant("bool-dict", 1, b, e))
    assert old["Parameter"]["Channel"][0] is True
    assert old["Parameter"]["Type"]["Timing"] is True
    assert json.loads(pb.search_body_variant(
        "int-channel", 2, b, e))["Parameter"]["Channel"] == 1
    unix = json.loads(pb.search_body_variant("unix-times", None, b, e))
    assert isinstance(unix["Parameter"]["BeginTime"], int)


def test_summarize_redacts():
    payload = json.dumps({
        "RetCode": "0", "RetDetail": "Search Success!", "ReadCnt": "0",
        "DataBasePath": "$", "SerialNumber": "ABCDEF0123456789ABCDEF01",
        "Password": "hunter2", "Item": [],
        "CamIP": "192.168.0.31", "CloudIP": "203.0.113.9"})
    out = json.dumps(pb.summarize_json(payload))
    assert "Search Success!" in out and "ReadCnt" in out
    assert "hunter2" not in out and "ABCDEF0123456789" not in out
    assert "192.168.0.31" in out and "203.0.113.9" not in out
    assert pb.summarize_json(b"<html>") == {"json": False}


def test_flv_url():
    nvr = pb.Nvr({"nvr_host": "192.0.2.10", "username": "admin",
                  "password": "p@ss word", "channels": 4})
    url = pb.flv_url(nvr, 2, 100, 200)
    assert "chn=1" in url and "begin=100" in url and "end=200" in url
    assert "p%40ss%20word" in url  # creds quoted, never raw


def test_hourly():
    segs = pb.hourly_segments(1, date(2026, 12, 16))
    assert len(segs) == 24
    assert all(s["end"] - s["begin"] == 3600 for s in segs)
    assert segs[0]["source"] == "synthetic-hourly"


def test_classify():
    info = pb.classify(200, {"Content-Type": "video/x-flv"}, b"FLV\x01\x05")
    assert info["looks_like_flv"] and info["content_type"] == "video/x-flv"
    assert pb.classify(404, {}, b"")["status"] == 404




# ---------- KP2P (v1.2.0) ----------

def test_aes_vector():
    # FIPS-197 AES-128 example.
    key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    pt = bytes.fromhex("00112233445566778899aabbccddeeff")
    assert pb.aes128_ecb_encrypt(key, pt).hex() == \
        "69c4e0d86a7b0430d8cdb78070b4c55a"
    assert len(pb.kp2p_aes_field("admin")) == 32


def test_ws_framing():
    for payload in (b"", b"hello", b"x" * 300, b"y" * 70000):
        frame = pb.ws_encode_frame(payload, mask_key=b"\x01\x02\x03\x04")
        fin, opcode, out, used = pb.ws_parse_frame(frame)
        assert fin and opcode == 2 and out == payload and used == len(frame)
    assert pb.ws_parse_frame(b"\x82") is None  # incomplete


def test_kp2p_candidates_bounded_and_redacted():
    nvr = pb.Nvr({"nvr_host": "192.0.2.10", "username": "admin",
                  "password": "hunter2secret", "channels": 4})
    cands = pb.kp2p_candidates(nvr, datetime(2026, 12, 16),
                               datetime(2026, 12, 16, 23, 59, 59))
    assert 0 < len(cands) <= 20
    blob = json.dumps([c[2] for c in cands])
    assert "hunter2secret" not in blob  # digest only, never plaintext
    assert all(c[2]["Method"] == "Get" for c in cands)  # read-only
    assert cands[0][0] == "sanity_stream_ircut"


def test_parse_kp2p_segments():
    text = json.dumps({"Parameter": {"Item": [
        {"Channel": "0", "TimeStart": 1765900000,
         "TimeEnd": 1765903600, "Type": 1}]}})
    segs = pb.parse_kp2p_segments(text, 1)
    assert len(segs) == 1 and segs[0]["source"] == "kp2p"
    generic = json.dumps({"Data": [{"BeginTime": "2026-12-16 01:00:00",
                                    "EndTime": "2026-12-16 02:00:00",
                                    "Channel": 0}]})
    assert len(pb.parse_kp2p_segments(generic, 1)) == 1
    assert pb.parse_kp2p_segments("not json") == []


def _mock_kp2p_server(port_holder, segment_reply=True):
    """One-session mock NVR: WS upgrade, ARQ, IOT open, auth, setup."""
    import socket as _s
    import struct as _st
    import threading as _t

    srv = _s.socket()
    srv.setsockopt(_s.SOL_SOCKET, _s.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port_holder.append(srv.getsockname()[1])

    def serve():
        conn, _ = srv.accept()
        conn.settimeout(10)
        data = b""
        while b"\r\n\r\n" not in data:
            data += conn.recv(4096)
        conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\n"
                     b"Upgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        buf = data.split(b"\r\n\r\n", 1)[1]
        sid = 7

        def recv_msg():
            nonlocal buf
            while True:
                parsed = pb.ws_parse_frame(buf)
                if parsed:
                    _fin, _op, payload, used = parsed
                    buf = buf[used:]
                    return payload
                chunk = conn.recv(65536)
                if not chunk:
                    return None
                buf += chunk

        def send_msg(payload):
            conn.sendall(pb.ws_encode_frame(payload))

        def send_iot(cmd, body=b"", ecode=0):
            pkt = bytearray(pb.kp2p_iot_packet(cmd, sid, body))
            _st.pack_into("<i", pkt, 24, ecode)
            send_msg(pb.KP2P_ARQ_PREFIX + _st.pack("<I", len(pkt)))
            send_msg(bytes(pkt))

        while True:
            msg = recv_msg()
            if msg is None or msg[:4] == pb.KP2P_ARQ_PREFIX:
                if msg is None:
                    break
                continue
            if msg[:16] == pb.KP2P_ARQ_OPEN:
                send_msg(pb.KP2P_ARQ_OPEN_RES + bytes(4))
                continue
            if len(msg) < 32 or msg[:4] != pb.KP2P_IOT_MAGIC:
                continue
            iot_cmd = _st.unpack_from("<I", msg, 4)[0]
            body = msg[32:]
            if iot_cmd == pb.KP2P_IOT["OPEN_REQ"]:
                send_iot(pb.KP2P_IOT["OPEN_RES"])
                continue
            if iot_cmd != pb.KP2P_IOT["DATA"] or len(body) < 24:
                continue
            _magic, _v, _tick, cmd, _res, plen = _st.unpack_from(
                "<IIIIiI", body, 0)
            payload = body[24:24 + plen]
            if cmd == pb.KP2P_CMD["AUTH_REQ"]:
                assert len(payload) == 64  # two AES fields
                send_iot(pb.KP2P_IOT["DATA"], pb.kp2p_api_packet(
                    pb.KP2P_CMD["AUTH_RSP"], 1, b"", result=0))
            elif cmd in (pb.KP2P_CMD["SETUP_REQ"],
                         pb.KP2P_CMD["SETUP2_REQ"]):
                req_text = pb.kp2p_setup_response_text(
                    pb.KP2P_CMD["SETUP_RSP"] if cmd == 80
                    else pb.KP2P_CMD["SETUP2_RSP"], payload)
                req = json.loads(req_text)
                if segment_reply and "SearchRecord" in req.get("API", ""):
                    reply = json.dumps({"Parameter": {"Item": [
                        {"Channel": "0", "TimeStart": 1765900000,
                         "TimeEnd": 1765903600, "Type": 1}],
                        "ReadCnt": "1"}})
                    result = 0
                elif req.get("API") == "$.Stream.Ircut":
                    reply, result = json.dumps({"RetCode": "0"}), 0
                else:
                    reply, result = json.dumps(
                        {"RetCode": "-1", "RetDetail": "unknown"}), -1
                rsp = (pb.KP2P_CMD["SETUP_RSP"] if cmd == 80
                       else pb.KP2P_CMD["SETUP2_RSP"])
                send_iot(pb.KP2P_IOT["DATA"], pb.kp2p_api_packet(
                    rsp, 2, pb.kp2p_setup_payload(cmd, reply),
                    result=result))
        conn.close()
        srv.close()

    _t.Thread(target=serve, daemon=True).start()


def test_kp2p_probe_mock_server():
    holder = []
    _mock_kp2p_server(holder)
    nvr = pb.Nvr({"nvr_host": "127.0.0.1", "username": "admin",
                  "password": "hunter2secret", "channels": 4,
                  "kp2p_port": holder[0]})
    summary = pb.run_kp2p_probe(nvr)
    assert summary["login"] == "ok", summary
    assert summary["winner"] == "r_searchrecord", summary
    assert summary["segments_found"] == 1
    assert "hunter2secret" not in json.dumps(summary)
    assert pb.KP2P_WINNER[2] == "R.SearchRecord"


def test_kp2p_probe_refused_login_stops():
    # Nothing listening: probe reports error, no candidates attempted.
    nvr = pb.Nvr({"nvr_host": "127.0.0.1", "username": "admin",
                  "password": "x", "channels": 4, "kp2p_port": 1})
    summary = pb.run_kp2p_probe(nvr)
    assert "error" in summary and summary["candidates"] == {}
    assert summary["winner"] is None


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok {name}")
    print("all playback tests passed")
