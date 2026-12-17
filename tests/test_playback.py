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


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok {name}")
    print("all playback tests passed")
