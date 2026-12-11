import os

import wf_pull_client as wpc
from test_wf_chain2 import feed, rec


def test_order_survives_touched_file_times(tmp_path):
    """Синхронизация диска поменяла время старого файла: порядок берётся из chain_n."""
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    feed(st, 1)
    feed(st, 2)
    feed(st, 3, 16418)
    feed(st, 4, 16418)
    os.utime(p + ".state.json", (4_000_000_000, 4_000_000_000))
    assert feed(wpc.Stitcher(p), 5, 16418)[2]["seq_gap"] == 0
