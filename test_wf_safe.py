import json
import os
import pytest

import wf_safe
import wf_pull_client as wpc
from test_data7_name_reuse import _make_seg, CH


def seg(n):
    return _make_seg([[n] * CH], started_at=1700000000 + n * 180, seg_seq=n)


def _install_crash(st):
    orig = st._save_state
    state = {"n": 0}

    def wrapper(*a, **kw):
        state["n"] += 1
        if state["n"] == 1:
            return orig(*a, **kw)
        raise KeyboardInterrupt

    st._save_state = wrapper


def test_crash_between_data_and_receipt_no_duplicate(tmp_path):
    path = str(tmp_path / "запись с пробелом.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("seg_00001.aswf", seg(1))
    size1 = os.path.getsize(path)

    _install_crash(st)
    with pytest.raises(KeyboardInterrupt):
        st.append_segment("seg_00002.aswf", seg(2))

    assert os.path.getsize(path) > size1

    st2 = wpc.Stitcher(path)
    assert os.path.getsize(path) == size1
    assert st2.state["rows"] == 1
    assert "pending" not in st2.state

    st2.append_segment("seg_00002.aswf", seg(2))
    assert st2.state["rows"] == 2

    hdr, prefix, payload = wpc.parse_aswf(open(path, "rb").read(), "x")
    assert len(payload) == 2 * hdr["row_stride"]


def test_crash_on_first_segment_file_set_aside(tmp_path):
    path = str(tmp_path / "rec.aswf")
    st = wpc.Stitcher(path)

    _install_crash(st)
    with pytest.raises(KeyboardInterrupt):
        st.append_segment("seg_00001.aswf", seg(1))

    st2 = wpc.Stitcher(path)
    assert os.path.exists(path) is False

    bad_files = [f for f in os.listdir(tmp_path) if ".bad-" in f]
    assert len(bad_files) >= 1

    st2.append_segment("seg_00001.aswf", seg(1))
    assert st2.state["rows"] == 1


def test_corrupt_state_set_aside_not_crash(tmp_path):
    path = str(tmp_path / "rec.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("seg_00001.aswf", seg(1))

    with open(st.state_path, "wb") as f:
        f.write(b"\x00\x00\x00")

    st2 = wpc.Stitcher(path)
    assert st2.state["rows"] == 0

    bad_files = [f for f in os.listdir(tmp_path) if ".bad-" in f]
    assert len(bad_files) >= 2


def test_tiny_file_set_aside(tmp_path):
    path = str(tmp_path / "tiny.aswf")
    with open(path, "wb") as f:
        f.write(b"abc")

    st = wpc.Stitcher(path)
    st.append_segment("seg_00001.aswf", seg(1))
    assert st.state["rows"] == 1


def test_old_state_without_pending_untouched(tmp_path):
    path = str(tmp_path / "rec.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("seg_00001.aswf", seg(1))
    st.append_segment("seg_00002.aswf", seg(2))
    size = os.path.getsize(path)

    st2 = wpc.Stitcher(path)
    assert os.path.getsize(path) == size
    assert st2.state["rows"] == 2


def test_second_lock_refused_then_free(tmp_path):
    path = str(tmp_path / "lock")
    a = wf_safe.FileLock(path)
    b = wf_safe.FileLock(path)
    assert a.acquire() is True
    assert b.acquire() is False
    a.release()
    assert b.acquire() is True
    b.release()


def test_gate_network_error_always_stops():
    g = wf_safe.OrderGate()
    for _ in range(20):
        assert g.stop_here("s", "error:get:timeout") is True


def test_gate_bad_segment_skipped_after_limit():
    g = wf_safe.OrderGate(limit=3)
    results = [g.stop_here("s", "sizemismatch") for _ in range(3)]
    assert results == [True, True, False]


def test_gate_ingested_statuses_do_not_stop():
    g = wf_safe.OrderGate()
    for status in ("ok", "held:crc_bad", "error:del:x", "error:del-status"):
        assert g.stop_here("s", status) is False


def test_pass_stops_at_failed_segment(tmp_path, monkeypatch):
    path = str(tmp_path / "rec.aswf")
    monkeypatch.setattr(wpc, "get_csrf", lambda h: "t")
    monkeypatch.setattr(
        wpc,
        "list_segments",
        lambda h: [
            {"name": "seg_00001.aswf", "idx": 1, "finalized": True, "bytes": 1},
            {"name": "seg_00002.aswf", "idx": 2, "finalized": True, "bytes": 1},
        ],
    )
    calls = []

    def _fake_fetch(host, stitcher, seg, token):
        calls.append(seg["name"])
        return ("error:get:timeout", 0, None, None)

    monkeypatch.setattr(wpc, "fetch_one_stitch", _fake_fetch)
    monkeypatch.setattr(wpc, "_cli_gate", wf_safe.OrderGate())

    st = wpc.Stitcher(path)
    monkeypatch.setattr(st, "log_temps", lambda h: None)

    wpc.one_pass("h", str(tmp_path), st)
    assert calls == ["seg_00001.aswf"]
