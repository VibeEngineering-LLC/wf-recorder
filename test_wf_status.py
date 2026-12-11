# test_wf_status.py
import http.server
import json
import os
import threading
import urllib.request

import pytest

import wf_pull_client as wpc
import wf_recorder_app as app
from test_data7_name_reuse import _make_seg, CH


def seg(n):
    return _make_seg([[1] * CH], started_at=1700000000 + n * 180, seg_seq=n)


def test_gap_alarm_survives_restart(tmp_path):
    path = str(tmp_path / "запись 1.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("s", seg(1))
    st.append_segment("s", seg(4))

    core = app.RecorderCore("http://127.0.0.1:1", path, 60)
    assert core.seg_gaps == 2
    assert core.integrity_ok is False
    assert core.crc_checked == 2


def test_backward_seq_alarm_survives_restart(tmp_path):
    path = str(tmp_path / "запись 1.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("s", seg(5))
    st.append_segment("s", seg(3))

    core = app.RecorderCore("http://127.0.0.1:1", path, 60)
    assert core.seq_back == 1
    assert core.integrity_ok is False


def test_clean_file_stays_green(tmp_path):
    path = str(tmp_path / "запись 1.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("s", seg(1))
    st.append_segment("s", seg(2))
    st.append_segment("s", seg(3))

    core = app.RecorderCore("http://127.0.0.1:1", path, 60)
    assert core.integrity_ok is True
    assert core.seg_gaps == 0
    assert core.seq_back == 0
    assert core.crc_checked == 3


def test_old_state_without_totals_is_green(tmp_path):
    path = str(tmp_path / "запись 1.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("s", seg(1))

    with open(st.state_path, "r", encoding="utf-8") as f:
        state = json.load(f)
    state.pop("crc_checked_total", None)
    state.pop("crc_bad_total", None)
    with open(st.state_path, "w", encoding="utf-8") as f:
        json.dump(state, f)

    core = app.RecorderCore("http://127.0.0.1:1", path, 60)
    assert core.integrity_ok is True


def test_backward_seq_in_running_core_raises_alarm(tmp_path):
    path = str(tmp_path / "запись 1.aswf")
    core = app.RecorderCore("http://127.0.0.1:1", path, 60)
    core._account_integrity(
        {"name": "s"},
        {"crc_bad": 0, "crc_checked": 1, "seq_gap": -2, "recon": None},
    )
    assert core.integrity_ok is False
    assert core.seq_back == 1


def test_busy_temps_file_does_not_stop_recording(tmp_path, monkeypatch):
    path = str(tmp_path / "запись 1.aswf")
    st = wpc.Stitcher(path)
    os.mkdir(st.temps_path)

    monkeypatch.setattr(
        wpc, "http_get", lambda url: json.dumps({"t1": 20, "t2": 21, "t3": 22})
    )
    result = st.log_temps("http://x")
    assert result == (20, 21, 22)


def test_system_proxy_ignored(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        body = wpc.http_get(f"http://127.0.0.1:{port}/x")
        if isinstance(body, bytes):
            body = body.decode()
        assert body == "ok"
    finally:
        server.shutdown()
