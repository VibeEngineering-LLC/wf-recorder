import builtins
import glob
import os

import pytest

import wf_pull_client as wpc
from test_data7_name_reuse import _make_seg, CH


def seg(n, **kw):
    return _make_seg([[n] * CH], started_at=1700000000 + n * 180, seg_seq=n, **kw)


@pytest.mark.parametrize("garbage", [b"", b"ASWF\x00\x10"])
def test_empty_continuation_file_after_crash_does_not_stop_intake(tmp_path, garbage):
    path = str(tmp_path / "запись.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("s1", seg(1))

    cont = st._rotated_path(16418, None)
    with open(cont, "wb") as f:
        f.write(garbage)

    st2 = wpc.Stitcher(path)
    st2.append_segment("s2", seg(2, stride=16418))  # не бросает
    assert st2.state["rows"] == 1
    assert st2.path == cont


def test_failed_undo_does_not_duplicate_rows(tmp_path, monkeypatch):
    path = str(tmp_path / "запись.aswf")
    st = wpc.Stitcher(path)
    st.append_segment("s1", seg(1))
    size1 = os.path.getsize(path)

    # Срываем финальную запись расписки
    orig_save = st._save_state

    def bad_save():
        if "pending" not in st.state:
            raise PermissionError("simulated receipt-write failure")
        orig_save()

    monkeypatch.setattr(st, "_save_state", bad_save)

    # Срываем откат (открытие на дописывание r+b)
    real_open = builtins.open

    def bad_open(file, mode="r", *a, **k):
        if str(file) == path and mode == "r+b":
            raise PermissionError("simulated undo-open failure")
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr(builtins, "open", bad_open)

    with pytest.raises(OSError):
        st.append_segment("s2", seg(2))

    assert os.path.getsize(path) > size1

    # Восстанавливаем и дописываем
    monkeypatch.undo()
    st.append_segment("s2", seg(2))

    assert st.state["rows"] == 2

    hdr, prefix, payload = wpc.parse_aswf(open(path, "rb").read(), "x")
    assert len(payload) == 2 * hdr["row_stride"]
