import pytest

import wf_pull_client as wpc
import wf_recorder_app as app
import wf_chain

from test_data7_name_reuse import _make_seg, CH


def seg(n, **kw):
    return _make_seg([[n] * CH], started_at=1700000000 + n * 180, seg_seq=n, **kw)


def _make_path(tmp_path):
    return str(tmp_path / "запись.aswf")


def _prepare_base_and_firmware(path):
    """Append seg(1), seg(2) default, then seg(3, stride=16418), seg(4, stride=16418)."""
    st = wpc.Stitcher(path)
    st.append_segment("s1", seg(1))
    st.append_segment("s2", seg(2))
    st.append_segment("s3", seg(3, stride=16418))
    st.append_segment("s4", seg(4, stride=16418))


def test_no_false_gap_after_restart(tmp_path):
    path = _make_path(tmp_path)
    _prepare_base_and_firmware(path)

    st2 = wpc.Stitcher(path)
    rows, gap, diag = st2.append_segment("s5", seg(5, stride=16418))

    assert diag["seq_gap"] == 0
    assert gap is None
    assert st2.state.get("seg_gaps_total", 0) == 0


def test_real_gap_after_restart_is_counted_once(tmp_path):
    path = _make_path(tmp_path)
    _prepare_base_and_firmware(path)

    st2 = wpc.Stitcher(path)
    rows, gap, diag = st2.append_segment("s7", seg(7, stride=16418))

    assert diag["seq_gap"] == 2
    assert st2.state["seg_gaps_total"] == 2


def test_return_to_old_format_after_restart(tmp_path):
    path = _make_path(tmp_path)
    _prepare_base_and_firmware(path)

    st2 = wpc.Stitcher(path)
    rows, gap, diag = st2.append_segment("s5", seg(5))

    assert diag["seq_gap"] == 0
    assert gap is None


def test_alarm_in_continuation_file_survives_restart(tmp_path):
    path = _make_path(tmp_path)

    st = wpc.Stitcher(path)
    st.append_segment("s1", seg(1))
    st.append_segment("s2", seg(2, stride=16418))
    st.append_segment("s5", seg(5, stride=16418))

    core = app.RecorderCore("http://x", path, 60)
    assert core.seg_gaps == 2
    assert core.integrity_ok is False


def test_unrelated_files_are_ignored(tmp_path):
    path = _make_path(tmp_path)

    st = wpc.Stitcher(path)
    st.append_segment("s1", seg(1))

    other_path = str(tmp_path / "запись-2.aswf")
    st2 = wpc.Stitcher(other_path)
    st2.append_segment("s100", seg(100))

    assert wf_chain.sibling_states(path) == []


def test_number_reset_still_reported(tmp_path):
    path = _make_path(tmp_path)

    st = wpc.Stitcher(path)
    st.append_segment("s10", seg(10))

    st2 = wpc.Stitcher(path)
    rows, gap, diag = st2.append_segment("s3", seg(3))

    assert diag["seq_gap"] < 0
