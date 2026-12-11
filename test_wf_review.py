import glob
import json
import os
import struct

import pytest

import wf_safe
import wf_pull_client as wpc
import wf_recorder_app as app

from test_data7_name_reuse import _make_seg, CH


def seg(n, **kw):
    return _make_seg([[n] * CH], started_at=1700000000 + n * 180, seg_seq=n, **kw)


def break_final_save(st):
    orig = st._save_state

    def patched(*args, **kwargs):
        if "pending" not in st.state:
            raise PermissionError("disk full")
        return orig(*args, **kwargs)

    st._save_state = patched


# ---------------------------------------------------------------------------
# 1
# ---------------------------------------------------------------------------
def test_failed_receipt_means_not_ingested(tmp_path):
    path = str(tmp_path / "запись 1.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("s1", seg(1))
    size1 = os.path.getsize(path)

    blob2 = seg(2)
    break_final_save(st)
    with pytest.raises(OSError):
        st.append_segment("s2", blob2)

    assert not st.ingest_confirmed("s2", wpc.seg_digest(blob2))
    assert os.path.getsize(path) == size1
    assert st.state["rows"] == 1

    st2 = wpc.Stitcher(path)
    assert os.path.getsize(path) == size1
    assert st2.state["rows"] == 1
    st2.append_segment("s2", seg(2))
    assert st2.state["rows"] == 2


# ---------------------------------------------------------------------------
# 2
# ---------------------------------------------------------------------------
def test_failed_receipt_on_first_segment(tmp_path):
    path = str(tmp_path / "rec.aswf")
    st = wpc.Stitcher(path)
    break_final_save(st)

    with pytest.raises(OSError):
        st.append_segment("s1", seg(1))

    assert os.path.exists(path) is False
    bad_files = [f for f in os.listdir(str(tmp_path)) if ".bad-" in f]
    assert bad_files, "expected a .bad- file in tmp_path"

    st2 = wpc.Stitcher(path)
    st2.append_segment("s1", seg(1))
    assert st2.state["rows"] == 1


# ---------------------------------------------------------------------------
# 3
# ---------------------------------------------------------------------------
def test_recover_keeps_cut_tail(tmp_path):
    path = str(tmp_path / "rec.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("s1", seg(1))
    size1 = os.path.getsize(path)

    # Mark the known-good size in the state file
    with open(st.state_path, "r", encoding="utf-8") as fh:
        state = json.load(fh)
    state["pending"] = {"size_before": size1}
    with open(st.state_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh)

    # Append garbage to the data file
    with open(path, "ab") as fh:
        fh.write(b"X" * 100)

    st2 = wpc.Stitcher(path)
    assert os.path.getsize(path) == size1

    cut_files = glob.glob(glob.escape(path) + ".cut-*")
    assert cut_files, "expected at least one .cut- file"
    with open(cut_files[0], "rb") as fh:
        assert fh.read() == b"X" * 100


# ---------------------------------------------------------------------------
# 4
# ---------------------------------------------------------------------------
def test_broken_header_set_aside(tmp_path):
    path = str(tmp_path / "rec.aswf")
    with open(path, "wb") as fh:
        fh.write(b"\x00" * 5000)

    st = wpc.Stitcher(path)  # must not raise
    st.append_segment("s1", seg(1))
    assert st.state["rows"] == 1

    bad_files = [f for f in os.listdir(str(tmp_path)) if ".bad-" in f]
    assert bad_files, "expected a .bad- file"


# ---------------------------------------------------------------------------
# 5
# ---------------------------------------------------------------------------
def test_http_error_on_one_segment_does_not_block_forever():
    g = wf_safe.OrderGate(limit=3)
    err = "error:get:HTTP Error 404: Not Found"
    results = [g.stop_here("s", err) for _ in range(3)]
    assert results == [True, True, False]


# ---------------------------------------------------------------------------
# 6
# ---------------------------------------------------------------------------
def test_busy_and_disk_errors_wait_forever():
    g = wf_safe.OrderGate(limit=2)
    errors = [
        "error:get:HTTP Error 503: Busy",
        "error:get:<urlopen error timed out>",
        "error:stitch:[Errno 13] Permission denied",
        "error:stitch:[WinError 32] занят",
    ]
    for err in errors:
        for _ in range(10):
            assert g.stop_here("s", err) is True


# ---------------------------------------------------------------------------
# 7
# ---------------------------------------------------------------------------
def test_calibration_never_mixed(tmp_path):
    path = str(tmp_path / "rec.aswf")
    A = [0.0, 3.0, 0.0]
    B = [0.0, 2.5, 0.0]

    st = wpc.Stitcher(path)
    st.append_segment("s1", seg(1, calibration=A))
    st.append_segment("s2", seg(2, calibration=A, stride=16418))
    st.append_segment("s3", seg(3, calibration=B))
    st.append_segment("s4", seg(4, calibration=B, stride=16418))

    total_rows = 0
    for f in glob.glob(str(tmp_path / "*.aswf")):
        raw = open(f, "rb").read()
        hdr, _prefix, payload = wpc.parse_aswf(raw, f)
        stride = hdr["row_stride"]
        rows = [payload[i : i + stride] for i in range(0, len(payload), stride)]
        ns = [struct.unpack_from("<H", r, 0)[0] for r in rows]
        total_rows += len(ns)

        if hdr.get("calibration") == A:
            assert set(ns) <= {1, 2}, f"{f}: calibration A but found ns={ns}"
        elif hdr.get("calibration") == B:
            assert set(ns) <= {3, 4}, f"{f}: calibration B but found ns={ns}"

    assert total_rows == 4


# ---------------------------------------------------------------------------
# 8
# ---------------------------------------------------------------------------
def test_set_aside_ignores_foreign_files(tmp_path):
    base = str(tmp_path / "run.aswf")
    foreign = [
        base,
        str(tmp_path / "run__s16418.aswf"),
        str(tmp_path / "run__s16418__c0a1b2c3d.aswf"),
        str(tmp_path / "run__other_experiment.aswf"),
        str(tmp_path / "run__sample.aswf"),
    ]
    for p in foreign:
        with open(p, "wb") as fh:
            fh.write(b"\x00")

    app.set_aside_recording(base)

    assert not os.path.exists(base)
    assert not os.path.exists(foreign[1])
    assert not os.path.exists(foreign[2])
    assert os.path.exists(foreign[3])
    assert os.path.exists(foreign[4])


# ---------------------------------------------------------------------------
# 9
# ---------------------------------------------------------------------------
def test_old_state_checked_not_less_than_bad(tmp_path):
    path = str(tmp_path / "rec.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("s1", seg(1))

    with open(st.state_path, "r", encoding="utf-8") as fh:
        state = json.load(fh)
    state["crc_bad_total"] = 3
    state.pop("crc_checked_total", None)
    with open(st.state_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh)

    core = app.RecorderCore("http://127.0.0.1:1", path, 60)
    assert core.crc_checked == 3
    assert core.integrity_ok is False
