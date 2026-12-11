import base64
import json
import os
import struct
import zlib

import pytest

import wf_v6
import wf_ledger
import wf_pull_client as wpc
import wf_chain

CH = 16


def rows_n(n, base=0):
    return [[(base + i) % 60000] + [1] * (CH - 1) for i in range(n)]


def rec(tmp_path):
    return str(tmp_path / "запись 1.aswf")


def file_rows(path):
    with open(path, "rb") as f:
        data = f.read()
    info = wf_v6.parse_header(data)
    P = info["P"]
    S = info["hdr"]["row_stride"]
    return (len(data) - P) // S


def flip_flags(blob, row_index, new_flags):
    info = wf_v6.parse_header(blob)
    hdr = info["hdr"]
    P = info["P"]
    S = hdr["row_stride"]
    offsets = wf_v6.field_offsets(hdr)
    flags_off = offsets["row_flags"]
    crc_off = offsets["crc32"]
    row_start = P + row_index * S
    buf = bytearray(blob)
    struct.pack_into("<H", buf, row_start + flags_off, new_flags)
    row_data = bytes(buf[row_start: row_start + crc_off])
    crc = zlib.crc32(row_data) & 0xFFFFFFFF
    struct.pack_into("<I", buf, row_start + crc_off, crc)
    return bytes(buf)


# ─────────────────────────────────────────────────────────────────────────────


def test_net_lozhnogo_hvosta(tmp_path, capsys):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob = wf_v6.build_segment(rows_n(3), seg_seq=1)
    st.append_segment("seg1", blob)
    out = capsys.readouterr().out
    assert "некратный хвост" not in out, "Стандартный вывод содержит «некратный хвост»"
    assert "ASWT" not in out, "Стандартный вывод содержит «ASWT»"
    assert st.state["rows"] == 3, "Ожидалось 3 строки в state"
    assert file_rows(p) == 3, "В файле должно быть 3 строки"
    assert st.state.get("unconfirmed_total", 0) == 0, "Не должно быть неподтверждённых"


def test_shapka_stitched(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob = wf_v6.build_segment(rows_n(2), rec_session=7, seg_seq=5)
    st.append_segment("seg5", blob)
    with open(p, "rb") as f:
        data = f.read()
    info = wf_v6.parse_header(data)
    hdr = info["hdr"]
    hlen = info["hlen"]
    assert hdr["kind"] == "stitched", "kind должен быть «stitched»"
    for k in ("rec_session", "row_seq_first", "prev_seg_seq", "seg_seq",
              "total_at_open", "baseline_crc32"):
        assert k not in hdr, f"Ключ {k} не должен присутствовать в заголовке"
    assert wf_v6.hdr_crc_check(data, hlen, hdr) is True, "CRC заголовка должен пройти"
    assert "baseline" in hdr, "baseline должен сохраняться в заголовке"
    assert hlen == 4096, "hlen должен быть 4096"


def test_dubl_po_soderzhimomu_ne_po_crc(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob_a = wf_v6.build_segment(rows_n(3), seg_seq=1)
    blob_b = wf_v6.build_segment(rows_n(3), seg_seq=2, row_seq_first=0)
    blob_b = flip_flags(blob_b, 2, 1 << 4)
    st.append_segment("A", blob_a)
    st.append_segment("B", blob_b)
    assert file_rows(p) == 3, "Файл должен содержать ровно 3 строки"
    assert st.state["row_dups_total"] == 3, "Ожидалось 3 дубликата"
    assert st.state.get("row_conflicts_total", 0) == 0, "Конфликтов быть не должно"


def test_konflikt_sohranyaet_obe(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob_a = wf_v6.build_segment(rows_n(3), seg_seq=1)
    blob_b = wf_v6.build_segment(rows_n(3, base=100), seg_seq=2, row_seq_first=0)
    st.append_segment("A", blob_a)
    st.append_segment("B", blob_b)
    assert file_rows(p) == 6, "Конфликт: обе копии сохраняются → 6 строк"
    assert st.state["row_conflicts_total"] == 3, "Ожидалось 3 конфликта"
    assert st.state.get("row_dups_total", 0) == 0, "Дубликатов быть не должно"


def test_poterya_po_row_seq(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob_a = wf_v6.build_segment(rows_n(3), seg_seq=1)
    blob_b = wf_v6.build_segment(rows_n(2, base=50), seg_seq=2, row_seq_first=5)
    st.append_segment("A", blob_a)
    st.append_segment("B", blob_b)
    assert st.state["rows_missing_total"] == 2, "Ожидалось 2 недостающие строки"
    assert st.state.get("rows_board_lost_total", 0) == 0, "Потерь на плате быть не должно"
    assert file_rows(p) == 5, "В файле 5 строк (3+2)"


def test_poterya_platy_bit4(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob_a = wf_v6.build_segment(rows_n(3), seg_seq=1)
    blob_b = wf_v6.build_segment(
        rows_n(2, base=50), seg_seq=2, row_seq_first=5,
        flags=[1 << 4, 0], extra_hdr={"rows_lost_before": 2},
    )
    st.append_segment("A", blob_a)
    st.append_segment("B", blob_b)
    assert st.state["rows_board_lost_total"] == 2, "Ожидалось 2 потери на плате"
    assert st.state["rows_missing_total"] == 0, "Общих недостающих быть не должно"


def test_prev_seg_seq_bez_lozhnogo_propuska(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob_a = wf_v6.build_segment(rows_n(2), seg_seq=1)
    blob_b = wf_v6.build_segment(
        rows_n(2, base=20), seg_seq=3, row_seq_first=2,
        extra_hdr={"prev_seg_seq": 1},
    )
    st.append_segment("A", blob_a)
    _, _, diag_b = st.append_segment("B", blob_b)
    assert diag_b["seq_gap"] == 0, "При prev_seg_seq=1 пропуск не должен считаться"
    assert st.state.get("seg_gaps_total", 0) == 0, "seg_gaps_total должен быть 0"


def test_clear_ne_poterya(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob_a = wf_v6.build_segment(rows_n(2), rec_session=7, seg_seq=1)
    blob_b = wf_v6.build_segment(
        rows_n(2, base=100), rec_session=9, seg_seq=6, row_seq_first=0,
        extra_hdr={
            "prev_seg_seq": 5,
            "gap_causes": 1 << 14,
            "cleared_seq_min": 2,
            "cleared_seq_max": 5,
        },
    )
    st.append_segment("A", blob_a)
    _, _, diag_b = st.append_segment("B", blob_b)
    assert diag_b["seq_gap"] == 0, "Очищенный диапазон не является потерей"


def test_propushchen_segment_po_prev(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob_a = wf_v6.build_segment(rows_n(2), seg_seq=1)
    blob_b = wf_v6.build_segment(
        rows_n(2, base=40), seg_seq=3, row_seq_first=4,
        extra_hdr={"prev_seg_seq": 2},
    )
    st.append_segment("A", blob_a)
    _, _, diag_b = st.append_segment("B", blob_b)
    assert diag_b["seq_gap"] == 1, "Пропущенный сегмент 2 должен дать seq_gap=1"


def test_jsonl_baseline_kazhdoi_sessii(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    bl1 = bytes([1]) * (CH * 4)
    bl2 = bytes([2]) * (CH * 4)
    blob_a = wf_v6.build_segment(rows_n(2, base=0), rec_session=7, seg_seq=1, row_seq_first=0, baseline=bl1)
    st.append_segment("A", blob_a)
    blob_b = wf_v6.build_segment(rows_n(2, base=100), rec_session=7, seg_seq=2, row_seq_first=2, baseline=bl1)
    st.append_segment("B", blob_b)
    blob_c = wf_v6.build_segment(rows_n(2, base=200), rec_session=9, seg_seq=3, row_seq_first=0, baseline=bl2)
    st.append_segment("C", blob_c)

    jp = st._jsonl_path()
    with open(jp, encoding="utf-8") as f:
        lines = [json.loads(l) for l in f if l.strip()]

    assert len(lines) == 3, "Ожидалось 3 строки в jsonl"
    assert [l["seg_seq"] for l in lines] == [1, 2, 3], "Порядок seg_seq: [1,2,3]"
    assert "baseline_b64" in lines[0], "baseline_b64 в первой строке"
    assert "baseline_b64" not in lines[1], "baseline_b64 НЕ во второй (та же сессия)"
    assert "baseline_b64" in lines[2], "baseline_b64 в третьей (новая сессия)"
    assert base64.b64decode(lines[2]["baseline_b64"]) == bl2, "b64 декодирование baseline"
    assert lines[1]["file_row_index"] == 2, "file_row_index[1] == 2"
    for l in lines:
        assert l["confirmed"] is True, "confirmed True"
        assert l["hdr_crc_ok"] is True, "hdr_crc_ok True"
        assert len(l["sha256"]) == 64, "sha256 длина 64"


def test_bitaya_shapka_ne_stiraet_na_plate(tmp_path, monkeypatch):
    blob = wf_v6.build_segment(rows_n(2), seg_seq=1)
    blob = blob.replace(b"3.0", b"4.0", 1)
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    ack_calls = []
    monkeypatch.setattr(wpc, "http_get", lambda *a, **kw: blob)
    monkeypatch.setattr(wpc, "ack_delete",
                        lambda *a, **kw: (ack_calls.append((a, kw)), True)[1])
    status, rows, gap, diag = wpc.fetch_one_stitch(
        "192.168.1.1", st, {"name": "seg.aswf", "bytes": len(blob)}, "tok"
    )
    assert status.startswith("error:stitch"), f"Статус: {status}"
    assert not ack_calls, "ack_delete не должен был вызываться"
    assert not os.path.exists(st.path), "Файл шитья не должен существовать"


def test_bityi_baseline_ne_stiraet(tmp_path, monkeypatch):
    blob = wf_v6.build_segment(rows_n(2), baseline=bytes(CH * 4))
    info = wf_v6.parse_header(blob)
    P = info["P"]
    blob = bytearray(blob)
    blob[P - 1] ^= 0xFF
    blob = bytes(blob)
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    ack_calls = []
    monkeypatch.setattr(wpc, "http_get", lambda *a, **kw: blob)
    monkeypatch.setattr(wpc, "ack_delete",
                        lambda *a, **kw: (ack_calls.append((a, kw)), True)[1])
    status, rows, gap, diag = wpc.fetch_one_stitch(
        "192.168.1.1", st, {"name": "seg.aswf", "bytes": len(blob)}, "tok"
    )
    assert status.startswith("error:stitch"), f"Статус: {status}"
    assert not ack_calls, "ack_delete не должен был вызываться"
    assert not os.path.exists(st.path), "Файл шитья не должен существовать"


def test_bez_treilera_nepodtverzhden(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob = wf_v6.build_segment(rows_n(2), seg_seq=1, trailer=False)
    st.append_segment("seg", blob)
    assert st.state["unconfirmed_total"] == 1, "Сегмент без трейлера → 1 неподтверждён"
    assert file_rows(p) == 2, "2 строки в файле"


def test_treiler_s_chuzhim_chislom_strok(tmp_path):
    blob = bytearray(wf_v6.build_segment(rows_n(2), seg_seq=1))
    t = len(blob) - 64
    struct.pack_into("<I", blob, t + 8, 3)   # rows в трейлере ≠ R
    struct.pack_into("<I", blob, t + 60, zlib.crc32(bytes(blob[t:t + 60])) & 0xFFFFFFFF)
    st = wpc.Stitcher(rec(tmp_path))
    st.append_segment("seg", bytes(blob))
    assert st.state["unconfirmed_total"] == 1, "трейлер с чужим rows принят как верный"
    assert file_rows(st.path) == 2, "строки сегмента должны быть записаны"


def test_restart_bez_lozhnyh_poter(tmp_path):
    p = rec(tmp_path)
    st1 = wpc.Stitcher(p)
    blob_a = wf_v6.build_segment(rows_n(3), seg_seq=1)
    st1.append_segment("A", blob_a)

    st2 = wpc.Stitcher(p)
    blob_b = wf_v6.build_segment(
        rows_n(2, base=30), seg_seq=2, row_seq_first=3,
        extra_hdr={"prev_seg_seq": 1},
    )
    st2.append_segment("B", blob_b)
    assert st2.state.get("rows_missing_total", 0) == 0, "Ложных потерь быть не должно"
    assert st2.state.get("seg_gaps_total", 0) == 0, "Ложных seg_gaps не должно быть"
    assert st2.state.get("row_dups_total", 0) == 0, "Ложных дублей не должно быть"


def test_rotaciya_kalibrovki_bez_lozhnoi_poteri(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob_a = wf_v6.build_segment(rows_n(2), seg_seq=1)
    st.append_segment("A", blob_a)
    blob_b = wf_v6.build_segment(
        rows_n(2, base=10), seg_seq=2, row_seq_first=2,
        extra_hdr={"calibration": [0.0, 3.5, 0.0]},
    )
    st.append_segment("B", blob_b)
    assert st.path != p, "Путь должен ротироваться при смене калибровки"
    assert st.state.get("rows_missing_total", 0) == 0, "Ложных потерь не ожидается"
    totals = wf_chain.integrity_totals(st.state, st.path)
    assert totals["rows_missing_total"] == 0, "integrity_totals: потерь не ожидается"


def test_v5_kak_ranshe(tmp_path):
    from test_data7_name_reuse import _make_seg, CH as CH5
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob1 = _make_seg([[1] * CH5], seg_seq=1)
    r1 = st.append_segment("v5_1", blob1)
    blob2 = _make_seg([[1] * CH5], seg_seq=2)
    r2 = st.append_segment("v5_2", blob2)
    assert r1[0] == 1, "Первый v5 сегмент: 1 строка"
    assert r2[0] == 1, "Второй v5 сегмент: 1 строка"
    assert not os.path.exists(st._jsonl_path()), "jsonl для v5 не создаётся"
    assert "v6" not in st.state, "Ключ v6 не должен присутствовать в state"


def test_nastoyashchie_v5_s_platy(tmp_path):
    # каталог настоящих сегментов v5 с платы (#SA-3a); вне репозитория, задаётся окружением
    D = os.environ.get("WF_V5_SEGMENTS_DIR", "")
    names = ["seg_00058.aswf", "seg_00060.aswf", "seg_00062.aswf", "seg_00063.aswf"]
    paths = [os.path.join(D, n) for n in names]
    if not all(os.path.exists(pth) for pth in paths):
        pytest.skip("Файлы v5 не найдены на плате")
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    total_rows = 0
    first_P = None
    for pth in paths:
        with open(pth, "rb") as f:
            blob = f.read()
        info = wf_v6.parse_header(blob)
        P = info["P"]
        if first_P is None:
            first_P = P
        nrows = (len(blob) - P) // 16410
        added, gap, diag = st.append_segment(os.path.basename(pth), blob)
        total_rows += added

    with open(p, "rb") as f:
        stitched_size = os.path.getsize(p)
    assert stitched_size == first_P + total_rows * 16410, "Размер зашитого файла не сходится"
    assert not os.path.exists(st._jsonl_path()), "jsonl для v5 не создаётся"
    assert st.state.get("crc_bad_total", 0) == 0, "Битых CRC не ожидается"


def test_obryv_posle_jsonl_otkatyvaetsya(tmp_path, monkeypatch):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    rows_a = rows_n(3)
    blob_a = wf_v6.build_segment(rows_a, seg_seq=1)
    st.append_segment("A", blob_a)

    orig_save = wpc.Stitcher._save_state
    calls = [0]

    def flaky(self):
        calls[0] += 1
        if calls[0] == 2:   # 1-й вызов — _mark_pending, 2-й — расписка после записи строк и jsonl
            raise OSError("disk full (test)")
        return orig_save(self)

    monkeypatch.setattr(wpc.Stitcher, "_save_state", flaky)

    blob_b = wf_v6.build_segment(rows_n(3, base=10), seg_seq=2, row_seq_first=3)
    with pytest.raises(OSError, match="disk full"):
        st.append_segment("B", blob_b)

    jp = st._jsonl_path()
    with open(jp, encoding="utf-8") as f:
        jl_lines = [l for l in f if l.strip()]
    assert len(jl_lines) == 1, "jsonl откатился до 1 строки"
    assert file_rows(p) == 3, "Файл откатился до 3 строк (только A)"

    monkeypatch.setattr(wpc.Stitcher, "_save_state", orig_save)

    st2 = wpc.Stitcher(p)
    st2.append_segment("B", blob_b)
    with open(jp, encoding="utf-8") as f:
        jl_lines = [l for l in f if l.strip()]
    assert len(jl_lines) == 2, "jsonl: 2 строки после успешного добавления B"
    assert file_rows(p) == 6, "Файл: 6 строк (A+B)"


def test_kill_mezhdu_jsonl_i_raspiskoi(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    rows_a = rows_n(2)
    blob_a = wf_v6.build_segment(rows_a, seg_seq=1)
    st.append_segment("A", blob_a)

    state_path = p + ".state.json"
    with open(state_path) as f:
        state = json.load(f)
    state["pending"] = {
        "size_before": os.path.getsize(p),
        "jsonl_before": os.path.getsize(st._jsonl_path()),
    }
    with open(state_path, "w") as f:
        json.dump(state, f)

    info = wf_v6.parse_header(open(p, "rb").read())
    S = info["hdr"]["row_stride"]
    with open(p, "ab") as f:
        f.write(b"x" * S)
    with open(st._jsonl_path(), "a") as f:
        f.write('{"seg_seq": 99}\n')

    st2 = wpc.Stitcher(p)
    jp = st2._jsonl_path()
    with open(jp, encoding="utf-8") as f:
        jl_lines = [l for l in f if l.strip()]
    assert len(jl_lines) == 1, "jsonl восстановлен до 1 строки"
    assert file_rows(p) == 2, "Файл восстановлен до 2 строк"


def test_n1_ne_oserror_ne_ostavlyaet_raspisku_v_pamyati(tmp_path, monkeypatch):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    st.append_segment("A", wf_v6.build_segment(rows_n(3), seg_seq=1))
    orig_save = wpc.Stitcher._save_state
    calls = [0]

    def flaky(self):
        calls[0] += 1
        if calls[0] == 2:
            raise TypeError("bad state (test)")
        return orig_save(self)

    monkeypatch.setattr(wpc.Stitcher, "_save_state", flaky)
    blob_b = wf_v6.build_segment(rows_n(3, base=10), seg_seq=2, row_seq_first=3)
    with pytest.raises(TypeError):
        st.append_segment("B", blob_b)
    assert file_rows(p) == 3, "файл откатился"
    assert "B" not in st.state["ingested"], "расписки B нет в памяти"
    assert not st.ingest_confirmed("B", wpc.seg_digest(blob_b))


@pytest.mark.parametrize("mode", ["crc_pole", "bait_dannyh"])
def test_n4_bitaya_kopiya_na_diske_ne_dubl(tmp_path, mode):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob = wf_v6.build_segment(rows_n(3), seg_seq=1)
    st.append_segment("A", blob)

    with open(p, "rb") as f:
        data = f.read()
    info = wf_v6.parse_header(data)
    S = info["hdr"]["row_stride"]
    P = info["P"]

    if mode == "crc_pole":
        off = P + S + wf_v6.field_offsets(info["hdr"])["crc32"]
        with open(p, "r+b") as f:
            f.seek(off)
            f.write(b"\x00" * 4)
    else:
        off = P + S + 2
        with open(p, "r+b") as f:
            f.seek(off)
            b = f.read(1)
            f.seek(off)
            f.write(bytes([b[0] ^ 0xFF]))

    with open(p, "rb") as f:
        data2 = f.read()
    info2 = wf_v6.parse_header(data2)
    row1 = data2[P + S : P + 2 * S]
    assert wf_v6.row_crc_ok(row1, info2["hdr"]) is False

    st2 = wpc.Stitcher(p)
    n, gap, diag = st2.append_segment("A2", blob)

    # порча поля CRC: содержимое совпало, копия битая -> repairs; порча данных: содержимое иное -> conflicts
    assert diag["v6"]["repairs"] == (1 if mode == "crc_pole" else 0)
    assert diag["v6"]["conflicts"] == (0 if mode == "crc_pole" else 1)
    assert diag["v6"]["dups"] == 2
    assert n == 1
    assert file_rows(p) == 4

    with open(p, "rb") as f:
        data3 = f.read()
    info3 = wf_v6.parse_header(data3)
    S3 = info3["hdr"]["row_stride"]
    last_row = data3[-S3:]
    assert wf_v6.row_crc_ok(last_row, info3["hdr"]) is True

    info_blob = wf_v6.parse_header(blob)
    Sb = info_blob["hdr"]["row_stride"]
    Pb = info_blob["P"]
    intact_row1 = blob[Pb + Sb : Pb + 2 * Sb]
    assert last_row == intact_row1


def test_n4_tseluyu_kopiyu_po_prezhnemu_schitaem_dublem(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob = wf_v6.build_segment(rows_n(3), seg_seq=1)
    st.append_segment("A", blob)

    st2 = wpc.Stitcher(p)
    n, gap, diag = st2.append_segment("A2", blob)

    assert diag["v6"] is None   # #V6-D9: повтор того же seg_seq+hdr_crc32 под другим именем — без пересчёта
    assert n == 0
    assert file_rows(p) == 3


def test_n4a_povtor_bez_ack_cheres_raspisku_proveryaet_disk(tmp_path, monkeypatch):
    p = rec(tmp_path)
    blob = wf_v6.build_segment(rows_n(3), seg_seq=1)
    seg = {"name": "seg_00001", "bytes": len(blob)}

    acks = []
    ack_ok = [False]

    monkeypatch.setattr(wpc, "http_get", lambda url, *a, **k: blob)

    def _fake_ack_delete(host, name, token):
        acks.append((host, name, token))
        return ack_ok[0]

    monkeypatch.setattr(wpc, "ack_delete", _fake_ack_delete)

    r1 = wpc.fetch_one_stitch("http://x", wpc.Stitcher(p), seg, "t")
    assert r1[0] != "ok"
    assert len(acks) == 1

    data = open(p, "rb").read()
    hdr_info = wf_v6.parse_header(data)
    S = hdr_info["hdr"]["row_stride"]
    P = hdr_info["P"]
    off = wf_v6.field_offsets(hdr_info["hdr"])["crc32"]
    corrupt_at = P + 1 * S + off
    data = bytearray(data)
    data[corrupt_at:corrupt_at + 4] = b"\x00\x00\x00\x00"
    with open(p, "wb") as f:
        f.write(data)

    row_bytes = open(p, "rb").read()[P + S: P + 2 * S]
    assert wf_v6.row_crc_ok(row_bytes, hdr_info["hdr"]) is False

    ack_ok[0] = True
    r2 = wpc.fetch_one_stitch("http://x", wpc.Stitcher(p), seg, "t")
    assert r2[0] == "held:disk_copy_bad"
    assert len(acks) == 1
    assert file_rows(p) == 3

    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    p2 = str(ok_dir / "запись.aswf")
    ack_ok[0] = True
    r3 = wpc.fetch_one_stitch("http://x", wpc.Stitcher(p2), seg, "t")
    r4 = wpc.fetch_one_stitch("http://x", wpc.Stitcher(p2), seg, "t")
    assert r3[0] == "ok"
    assert r4[0] == "ok"
    assert file_rows(p2) == 3


@pytest.mark.parametrize("bit", [0, 1, 2, 3])
def test_d1_prev_fin_err_bit2_ne_podtverzhdaet(bit):
    blob = wf_v6.build_segment(rows_n(1), seg_seq=2, extra_hdr={"prev_seg_seq": 1, "prev_fin_err": 1 << bit})
    hdr = wf_v6.parse_header(blob)["hdr"]
    r = wf_ledger.chain_check(hdr, 1)
    assert r["unconfirmed_prev"] is True


def test_d1_prev_fin_err_nol_podtverzhdaet():
    blob = wf_v6.build_segment(rows_n(1), seg_seq=2, extra_hdr={"prev_seg_seq": 1, "prev_fin_err": 0})
    hdr = wf_v6.parse_header(blob)["hdr"]
    r = wf_ledger.chain_check(hdr, 1)
    assert r["unconfirmed_prev"] is False


def test_d2_nepustoi_ostatok_rezerva_shapki():
    blob = bytearray(wf_v6.build_segment(rows_n(2), seg_seq=1))
    hlen = struct.unpack_from("<I", blob, 4)[0]
    blob[8 + hlen - 4: 8 + hlen] = b"zzzz"
    hdr, prefix, payload = wpc.parse_aswf(bytes(blob), "t")
    assert hdr["kind"] == "segment"


def test_d3_hdr_crc_ishetsya_vnutri_obekta():
    blob = bytearray(wf_v6.build_segment(rows_n(2), seg_seq=1))
    info = wf_v6.parse_header(bytes(blob))
    hlen = info["hlen"]
    ok0 = wf_v6.hdr_crc_check(bytes(blob), hlen, info["hdr"])
    assert ok0 is True
    blob[8 + hlen - 40: 8 + hlen] = b',"hdr_crc32":0'.ljust(40)
    assert wf_v6.hdr_crc_check(bytes(blob), hlen, info["hdr"]) is True


def _m(rs, q, fl=0, ts=1000):
    return {"rec_session": rs, "row_seq": q, "row_flags": fl, "timestamp": ts, "duration": 60}


def test_d4_is_v6_po_hdr_crc32():
    assert wf_v6.is_v6({"hdr_crc32": 1}) is True
    assert wf_v6.is_v6({"rec_session": 3}) is True
    assert wf_v6.is_v6({"version": 5}) is False


def test_d5_row_stride_ne_ravno_crc_plus_4(tmp_path):
    blob = wf_v6.build_segment(rows_n(1))
    hdr, _, _ = wpc.parse_aswf(blob, "t")
    st = wpc.Stitcher(rec(tmp_path))
    assert st._v6_prepare("t", blob, hdr, hdr["row_stride"]) is not None
    with pytest.raises(ValueError):
        st._v6_prepare("t", blob, hdr, hdr["row_stride"] + 2)


def test_d6_chuzhaya_sessiya_ne_dayet_lozhnyh_poter():
    metas = [_m(7, 0), _m(9, 5), _m(7, 1)]
    _, rep = wf_ledger.plan_rows(
        wf_ledger.empty_ledger(), metas, [True] * 3, [b"x"] * 3,
        lambda b: b, "f", 0, lambda fn, i: None, hdr_session=7,
    )
    assert rep["foreign"] == 1
    assert rep["missing"] == 0
    assert rep["board_lost"] == 0
    assert rep["keep"] == [0, 1, 2]
    _, rep2 = wf_ledger.plan_rows(
        wf_ledger.empty_ledger(), metas, [True] * 3, [b"x"] * 3,
        lambda b: b, "f", 0, lambda fn, i: None,
    )
    assert rep2["missing"] == 5


def test_d10_bit4_razbivka_poter():
    _, rep = wf_ledger.plan_rows(
        wf_ledger.empty_ledger(), [_m(7, 5, fl=1 << 4)], [True], [b"x"],
        lambda b: b, "f", 0, lambda fn, i: None, rows_lost_before=2,
    )
    assert rep["board_lost"] == 2
    assert rep["missing"] == 3

    _, rep = wf_ledger.plan_rows(
        wf_ledger.empty_ledger(), [_m(7, 5, fl=1 << 5)], [True], [b"x"],
        lambda b: b, "f", 0, lambda fn, i: None, rows_lost_before=2,
    )
    assert rep["board_lost"] == 5
    assert rep["missing"] == 0

    _, rep = wf_ledger.plan_rows(
        wf_ledger.empty_ledger(), [_m(7, 5)], [True], [b"x"],
        lambda b: b, "f", 0, lambda fn, i: None, rows_lost_before=2,
    )
    assert rep["board_lost"] == 0
    assert rep["missing"] == 5


def test_d11_razryv_delitsya_po_rows_lost_before():
    led, _ = wf_ledger.plan_rows(
        wf_ledger.empty_ledger(),
        [_m(7, 0), _m(7, 1), _m(7, 2), _m(7, 3)],
        [True] * 4, [b"x"] * 4,
        lambda b: b, "f", 0, lambda fn, i: None,
    )
    _, rep = wf_ledger.plan_rows(
        led, [_m(7, 10, fl=1 << 4)], [True], [b"x"],
        lambda b: b, "f", 0, lambda fn, i: None, rows_lost_before=2,
    )
    assert rep["board_lost"] == 2
    assert rep["missing"] == 4

    led2, _ = wf_ledger.plan_rows(
        wf_ledger.empty_ledger(),
        [_m(7, 0), _m(7, 1), _m(7, 2), _m(7, 3)],
        [True] * 4, [b"x"] * 4,
        lambda b: b, "f", 0, lambda fn, i: None,
    )
    _, rep2 = wf_ledger.plan_rows(
        led2, [_m(7, 10)], [True], [b"x"],
        lambda b: b, "f", 0, lambda fn, i: None, rows_lost_before=2,
    )
    assert rep2["board_lost"] == 0
    assert rep2["missing"] == 6


def test_d8_confirm_update_v_jsonl(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    st.append_segment("A", wf_v6.build_segment(rows_n(2), seg_seq=1))
    st.append_segment("B", wf_v6.build_segment(
        rows_n(2, base=10), seg_seq=2, row_seq_first=2,
        extra_hdr={"prev_seg_seq": 1, "prev_fin_err": 4},
    ))
    with open(st._jsonl_path()) as f:
        records = [json.loads(l) for l in f if l.strip()]
    assert any(
        r.get("kind") == "confirm_update"
        and r.get("seg_seq") == 1
        and r.get("confirmed") is False
        and r.get("by_seg_seq") == 2
        for r in records
    )

    c = tmp_path / "c"
    c.mkdir()
    p2 = rec(c)
    st2 = wpc.Stitcher(p2)
    st2.append_segment("A", wf_v6.build_segment(rows_n(2), seg_seq=1))
    st2.append_segment("B", wf_v6.build_segment(
        rows_n(2, base=10), seg_seq=2, row_seq_first=2,
        extra_hdr={"prev_seg_seq": 1, "prev_fin_err": 0},
    ))
    with open(st2._jsonl_path()) as f:
        records2 = [json.loads(l) for l in f if l.strip()]
    assert not any(r.get("kind") == "confirm_update" for r in records2)


def test_d9_povtor_pod_drugim_imenem_bez_schetchikov(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob_a = wf_v6.build_segment(rows_n(2), seg_seq=1)
    blob_b = wf_v6.build_segment(
        rows_n(2, base=10), seg_seq=2, row_seq_first=2,
        extra_hdr={"prev_seg_seq": 1, "prev_fin_err": 1},
    )
    st.append_segment("A", blob_a)
    st.append_segment("B", blob_b)
    u = st.state.get("unconfirmed_total", 0)
    sb = st.state.get("seq_back_total", 0)
    with open(st._jsonl_path()) as f:
        n_lines = sum(1 for l in f if l.strip())

    n, gap, diag = wpc.Stitcher(p).append_segment("B_copy", blob_b)
    assert n == 0

    st_re = wpc.Stitcher(p)
    assert st_re.state.get("unconfirmed_total", 0) == u
    assert st_re.state.get("seq_back_total", 0) == sb
    with open(st_re._jsonl_path()) as f:
        n_lines2 = sum(1 for l in f if l.strip())
    assert n_lines2 == n_lines
    assert file_rows(p) == 4


@pytest.mark.parametrize("bit", [15, 2, 12, None])
def test_d13_recon_ne_schitaetsya_posle_bita_15(tmp_path, bit):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    flags_a = [1 << bit, 0] if bit is not None else None
    blobA = wf_v6.build_segment(
        rows_n(2), seg_seq=1, flags=flags_a, extra_hdr={"total_at_open": 100},
    )
    blobB = wf_v6.build_segment(
        rows_n(2, base=10), seg_seq=2, row_seq_first=2,
        extra_hdr={"total_at_open": 5000, "prev_seg_seq": 1, "prev_fin_err": 0},
    )
    st.append_segment("A", blobA)
    n, gap, diag = st.append_segment("B", blobB)
    if bit is not None:
        assert diag["recon"] is None
    else:
        assert diag["recon"] is not None


def test_d_real_v6_segmenty_s_platy(tmp_path):
    import os
    import glob
    d = os.environ.get("WF_V6_SEGMENTS_DIR")
    if d is None:
        pytest.skip("WF_V6_SEGMENTS_DIR not set")
    files = []
    for fp in sorted(glob.glob(os.path.join(d, "seg_*.aswf"))):
        with open(fp, "rb") as f:
            data = f.read()
        try:
            hdr = wf_v6.parse_header(data)["hdr"]
        except Exception:
            continue
        if hdr.get("version") == 6:
            files.append(fp)
    if not files:
        pytest.skip("no v6 segments found")
    st = wpc.Stitcher(rec(tmp_path))
    for fp in files:
        name = os.path.basename(fp)
        with open(fp, "rb") as f:
            blob = f.read()
        n, gap, diag = st.append_segment(name, blob)
        assert diag["v6"]["confirmed"] is True
        assert diag["v6"]["missing"] == 0
        assert diag["v6"]["board_lost"] == 0
        assert diag["v6"]["conflicts"] == 0


def test_f5_chuzhaya_stroka_povtor_eto_dubl():
    store = {}
    read_row = lambda fn, i: store.get(i)
    led = wf_ledger.empty_ledger()
    led, rep = wf_ledger.plan_rows(
        led, [_m(9, 5)], [True], [b"A"], lambda b: b, "f", 0, read_row, hdr_session=7,
    )
    assert rep["foreign"] == 1
    assert rep["missing"] == 0
    assert rep["keep"] == [0]
    store[0] = b"A"
    led, rep = wf_ledger.plan_rows(
        led, [_m(9, 5)], [True], [b"A"], lambda b: b, "f", 1, read_row, hdr_session=7,
    )
    assert rep["dups"] == 1
    assert rep["keep"] == []
    assert rep["foreign"] == 1


def test_f7_konflikt_povtor_eto_dubl():
    store = {0: b"A"}
    read_row = lambda fn, i: store.get(i)
    led = wf_ledger.empty_ledger()
    led, rep = wf_ledger.plan_rows(
        led, [_m(7, 0)], [True], [b"A"], lambda b: b, "f", 1, read_row, hdr_session=7,
    )
    led, rep = wf_ledger.plan_rows(
        led, [_m(7, 0)], [True], [b"B"], lambda b: b, "f", 1, read_row, hdr_session=7,
    )
    assert rep["conflicts"] == 1
    assert rep["keep"] == [0]
    store[1] = b"B"
    led, rep = wf_ledger.plan_rows(
        led, [_m(7, 0)], [True], [b"B"], lambda b: b, "f", 2, read_row, hdr_session=7,
    )
    assert rep["conflicts"] == 0
    assert rep["dups"] == 1
    assert rep["keep"] == []


def test_f1_perestanovka_snimaet_missing(tmp_path):
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    s0 = wf_v6.build_segment(rows_n(2, base=0), seg_seq=1, row_seq_first=0)
    s1 = wf_v6.build_segment(rows_n(2, base=2), seg_seq=2, row_seq_first=2)
    s2 = wf_v6.build_segment(rows_n(2, base=4), seg_seq=3, row_seq_first=4)
    st.append_segment("S0", s0)
    st.append_segment("S2", s2)
    assert st.state.get("rows_missing_total", 0) == 2
    st.append_segment("S1", s1)
    assert st.state.get("rows_missing_total", 0) == 0


def test_f5_segment_s_chuzhoi_strokoi_ne_derzhitsya_vechno(tmp_path):
    import struct
    p = rec(tmp_path)
    st = wpc.Stitcher(p)
    blob = bytearray(wf_v6.build_segment(rows_n(2), seg_seq=1))
    info = wf_v6.parse_header(bytes(blob))
    S = info["hdr"]["row_stride"]
    P = info["P"]
    off = wf_v6.field_offsets(info["hdr"])["rec_session"]
    struct.pack_into("<I", blob, P + S + off, 99)
    crc_off = wf_v6.field_offsets(info["hdr"])["crc32"]
    row = bytes(blob[P + S : P + 2 * S])
    struct.pack_into("<I", blob, P + S + crc_off, wf_v6.crc32(row[:crc_off]))
    st.append_segment("A", bytes(blob))
    assert st._confirmed_intact("A", bytes(blob)) is True
