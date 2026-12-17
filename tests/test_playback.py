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
    body = json.loads(pb.search_record_body(
        3, datetime(2026, 12, 16), datetime(2026, 12, 16, 23, 59, 59)))
    param = body["Parameter"]
    assert param["Channel"][2] is True and sum(param["Channel"]) == 1
    assert param["BeginTime"] == "2026-12-16 00:00:00"
    assert "Reload" not in body["Parameter"]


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


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok {name}")
    print("all playback tests passed")
