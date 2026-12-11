import json
import os

import wf_pull_client as wpc
import wf_chain
from test_data7_name_reuse import _make_seg, CH


def seg(n, **kw):
    return _make_seg([[n % 60000] * CH], started_at=1700000000 + n * 180, seg_seq=n, **kw)


def rec(tmp_path):
    return str(tmp_path / "запись.aswf")


def feed(st, n, stride=None):
    blob = seg(n) if stride is None else seg(n, stride=stride)
    return st.append_segment("s%d" % n, blob)


def test_board_number_reset_is_not_hidden(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    feed(st, 1)
    feed(st, 2)
    feed(st, 3, 16418)
    feed(st, 4, 16418)
    st2 = wpc.Stitcher(p)
    rows, gap, diag = st2.append_segment(
        "after-reset",
        _make_seg([[7] * CH], started_at=1700009999, seg_seq=3, stride=16418),
    )
    assert diag["seq_gap"] < 0


def test_real_gap_not_hidden_by_stale_sibling(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    feed(st, 49)
    feed(st, 50, 16418)
    st = wpc.Stitcher(p)
    feed(st, 40)
    diag = feed(st, 51)[2]
    assert diag["seq_gap"] == 10


def test_late_segment_is_order_violation_not_gap(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    feed(st, 1)
    feed(st, 2, 16418)
    feed(st, 3, 16418)
    feed(st, 6, 16418)
    feed(st, 7, 16418)
    diag = feed(st, 5, 16418)[2]
    assert diag["seq_gap"] < 0


def test_pause_uses_latest_file(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    feed(st, 1)
    feed(st, 20, 16418)
    feed(st, 21, 16418)
    st2 = wpc.Stitcher(p)
    rows, gap, diag = feed(st2, 22)
    assert gap is None
    assert diag["seq_gap"] == 0


def test_leftover_continuation_ignored_for_new_recording(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    feed(st, 1)
    feed(st, 2, 16418)
    feed(st, 5, 16418)
    os.remove(p)
    os.remove(p + ".state.json")
    st2 = wpc.Stitcher(p)
    diag = feed(st2, 100)[2]
    assert diag["seq_gap"] is None
    other = str(tmp_path / "другая.aswf")
    assert (
        wf_chain.integrity_totals(wpc.Stitcher(other).state, other)["seg_gaps_total"] == 0
    )


def test_legacy_states_ordered_by_file_time(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    feed(st, 1)
    feed(st, 2)
    feed(st, 3, 16418)
    feed(st, 4, 16418)
    for sp in (p + ".state.json", st.path + ".state.json"):
        with open(sp, "r", encoding="utf-8") as f:
            data = json.load(f)
        data.pop("chain_n", None)
        with open(sp, "w", encoding="utf-8") as f:
            json.dump(data, f)
    os.utime(p + ".state.json", (1000, 1000))
    os.utime(st.path + ".state.json", (2000, 2000))
    st2 = wpc.Stitcher(p)
    diag = feed(st2, 5, 16418)[2]
    assert diag["seq_gap"] == 0


def test_broken_sibling_value_does_not_stop_intake(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    feed(st, 1)
    feed(st, 2, 16418)
    sp = st.path + ".state.json"
    with open(sp, "r", encoding="utf-8") as f:
        data = json.load(f)
    data["last_total_at_open"] = "x"
    with open(sp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    st2 = wpc.Stitcher(p)
    rows = feed(st2, 3)[0]
    assert rows == 1
