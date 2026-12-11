import json
import struct
import zlib
import base64
import hashlib

# --- Константы флагов и масок ---
BIT_SAT = 0
BIT_GAP_BEFORE = 4
BIT_SESSION_FIRST = 5
BIT_CLOCK_UNSYNCED = 6
BIT_REBOOT_BEFORE = 7
BIT_DEVICE_RESET = 15
GAP_CAUSE_MASK = 0x3F00
GAP_CAUSES_CLEARED = 1 << 14
FIN_ERR_UNCONFIRMED = 0x0F   # #V6-D1: биты 0-3 (по SPEC), не 0,1,3

_TRAILER_FMT = "<4sHHIIIIII4sIIIII4sI"
assert struct.calcsize(_TRAILER_FMT) == 64


def crc32(data):
    """Вычислить CRC32 данных."""
    return zlib.crc32(data) & 0xFFFFFFFF


def parse_header(blob, name=""):
    """Разобрать шапку ASWF v6, вернуть dict с hdr, hlen, P, warnings."""
    if blob[:4] != b"ASWF":
        raise ValueError(f"{name}: bad magic")
    if len(blob) < 8:
        raise ValueError(f"{name}: too short")
    hlen = struct.unpack_from("<I", blob, 4)[0]
    if 8 + hlen > len(blob):
        raise ValueError(f"{name}: hlen exceeds blob")
    text = blob[8:8 + hlen].decode("utf-8")
    lead = len(text) - len(text.lstrip())
    obj, end_idx = json.JSONDecoder().raw_decode(text, lead)
    if not isinstance(obj, dict):
        raise ValueError(f"{name}: header not a dict")
    warnings = []
    rest = text[end_idx:]
    if any(ch not in " \t\n\r\x00" for ch in rest):
        warnings.append(f"{name}: после JSON шапки непробельный остаток")
    B = 0
    bl = obj.get("baseline")
    if isinstance(bl, dict):
        n = bl.get("channels", bl.get("count", 0))
        B = int(n) * 4
    P = 8 + hlen + B
    return {"hdr": obj, "hlen": hlen, "P": P, "warnings": warnings}


def hdr_crc_check(blob, hlen, hdr):
    """Проверить CRC32 шапки; вернуть True/False/None."""
    raw = blob[8:8 + hlen]
    try:   # #V6-D3: ищем внутри самого JSON-объекта, не во всём резерве шапки
        text = raw.decode("utf-8")
        _, end = json.JSONDecoder().raw_decode(text, len(text) - len(text.lstrip()))
        raw = raw[:len(text[:end].encode("utf-8"))]
    except (ValueError, UnicodeDecodeError):
        pass
    pos = raw.rfind(b',"hdr_crc32":')
    if "hdr_crc32" not in hdr:
        if has_field(hdr, "row_seq"):
            return False
        return None
    if pos < 0:
        return False
    return crc32(blob[0:8 + pos]) == int(hdr["hdr_crc32"])


def has_field(hdr, name):
    """Проверить наличие поля в row_fields."""
    return any(f.get("name") == name for f in hdr.get("row_fields", []))


def field_offsets(hdr):
    """Вернуть dict name->offset из row_fields."""
    return {f["name"]: f["offset"] for f in hdr.get("row_fields", [])}


def baseline_crc_check(blob, hdr, hlen, P):
    """Проверить CRC32 базовой линии; вернуть True/False/None."""
    if hdr.get("kind") != "segment" or "baseline_crc32" not in hdr:
        return None
    return crc32(blob[8 + hlen:P]) == int(hdr["baseline_crc32"])


def parse_trailer(blob, P, S):
    """Разобрать трейлер; вернуть info-dict."""
    if len(blob) <= P:
        R, rem = 0, 0
    else:
        R = (len(blob) - P) // S
        rem = (len(blob) - P) % S
    raw = blob[-64:] if rem == 64 else None
    fields = None
    crc_ok = False
    if raw is not None:
        vals = struct.unpack(_TRAILER_FMT, raw)
        fields = {
            "magic": vals[0],
            "trailer_ver": vals[1],
            "trailer_len": vals[2],
            "rows": vals[3],
            "row_seq_first": vals[4],
            "row_seq_last": vals[5],
            "seg_seq": vals[6],
            "rec_session": vals[7],
            "hdr_crc32": vals[8],
            "sat_rows": vals[10],
            "sat_lost_total": vals[11],
            "rows_lost_in": vals[12],
            "seg_flags": vals[13],
            "saved_at": vals[14],
            "trailer_crc32": vals[16],
        }
        crc_ok = (fields["magic"] == b"ASWT" and fields["trailer_crc32"] == crc32(raw[:60]))
    return {"R": R, "rem": rem, "raw": raw, "fields": fields, "crc_ok": crc_ok}


def trailer_valid(info, hdr, last_row_seq):
    """Проверить валидность трейлера; вернуть bool."""
    try:
        if info["raw"] is None:
            return False
        if not info["crc_ok"]:
            return False
        f = info["fields"]
        if f["trailer_ver"] != 1:
            return False
        if f["trailer_len"] != 64:
            return False
        if int(f["rows"]) != info["R"]:
            return False
        if int(f["rec_session"]) != int(hdr.get("rec_session", 0)):
            return False
        if int(f["hdr_crc32"]) != int(hdr["hdr_crc32"]):
            return False
        if hdr.get("kind") == "segment":
            if int(f["seg_seq"]) != int(hdr["seg_seq"]):
                return False
        else:
            if int(f["seg_seq"]) != 0:
                return False
        if info["R"] != 0 and int(f["row_seq_last"]) != int(last_row_seq):
            return False
        return True
    except (KeyError, TypeError):
        return False


def row_meta(row, offs):
    """Извлечь метаданные строки по офсетам."""
    out = {}
    for k in ("rec_session", "row_seq", "row_flags", "timestamp", "duration"):
        if k in offs:
            fmt = {"rec_session": "<I", "row_seq": "<I", "row_flags": "<H",
                   "timestamp": "<I", "duration": "<H"}[k]
            out[k] = struct.unpack_from(fmt, row, offs[k])[0]
        else:
            out[k] = None
    return out


def row_content(row, offs):
    """Вернуть тело строки без row_flags и crc32."""
    if "crc32" not in offs:
        return row
    c = offs["crc32"]
    if "row_flags" not in offs:
        return row[:c]
    f = offs["row_flags"]
    return row[:f] + row[f + 2:c]


def row_crc_ok(row, hdr):
    """Проверить CRC строки; вернуть True/False/None."""
    entry = None
    for f in hdr.get("row_fields", []):
        if f.get("name") == "crc32":
            entry = f
            break
    if entry is None:
        return None
    off = entry["offset"]
    covers = entry.get("covers", off)
    stored = struct.unpack_from("<I", row, off)[0]
    return stored == crc32(row[:covers])


def scan_rows(rows_bytes, S, hdr):
    """Просканировать все строки; вернуть metas, crc, joints, seq_errors."""
    n = len(rows_bytes) // S
    metas = []
    crc_list = []
    for i in range(n):
        row = rows_bytes[i * S:(i + 1) * S]
        offs = field_offsets(hdr)
        metas.append(row_meta(row, offs))
        crc_list.append(row_crc_ok(row, hdr))
    # joints
    joints = []
    if has_field(hdr, "row_seq"):
        offs = field_offsets(hdr)
        for i in range(1, n):
            if crc_list[i] is False or crc_list[i - 1] is False:
                continue
            m_i = metas[i]
            m_prev = metas[i - 1]
            hit = False
            if m_i["rec_session"] is not None and m_prev["rec_session"] is not None:
                if m_i["rec_session"] != m_prev["rec_session"]:
                    hit = True
            if m_i["row_seq"] is not None and m_prev["row_seq"] is not None:
                if m_i["row_seq"] != (m_prev["row_seq"] + 1) & 0xFFFFFFFF:
                    hit = True
            if m_i["row_flags"] is not None and (m_i["row_flags"] & (0x10 | 0x20 | 0x80)):
                hit = True
            if hit:
                joints.append(i)
    # seq_errors
    seq_errors = []
    if hdr.get("kind") == "segment":
        if "row_seq_first" in hdr and n > 0 and metas[0]["row_seq"] is not None:
            if metas[0]["row_seq"] != hdr["row_seq_first"]:
                seq_errors.append(f"row 0 row_seq {metas[0]['row_seq']} != hdr row_seq_first {hdr['row_seq_first']}")
        for i in range(n):
            if crc_list[i] is False:
                continue
            if metas[i]["rec_session"] is not None and hdr.get("rec_session") is not None:
                if metas[i]["rec_session"] != hdr["rec_session"]:
                    seq_errors.append(f"row {i} rec_session {metas[i]['rec_session']} != hdr {hdr['rec_session']}")
            if i > 0 and metas[i]["row_flags"] is not None and (metas[i]["row_flags"] & (1 << 4)):
                seq_errors.append(f"row {i} has BIT_GAP_BEFORE but not row 0")
    return {"metas": metas, "crc": crc_list, "joints": joints, "seq_errors": seq_errors}


def stitched_header_bytes(seg_blob):
    """Построить шапку зашитого файла из первого сегмента."""
    info = parse_header(seg_blob)
    hdr = dict(info["hdr"])  # порядок сохраняется
    for k in ("rec_session", "row_seq_first", "prev_rec_session", "prev_seg_seq",
              "prev_fin_err", "gap_causes", "rows_lost_before", "prev_session_rows_lost",
              "cleared_seq_min", "cleared_seq_max", "seg_seq", "total_at_open",
              "baseline_crc32", "hdr_crc32"):
        hdr.pop(k, None)
    hdr["kind"] = "stitched"
    body = json.dumps(hdr, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert body.endswith(b"}")
    head = body[:-1]
    hlen = info["hlen"]
    prefix = b"ASWF" + struct.pack("<I", hlen) + head
    c = crc32(prefix)
    json_bytes = head + b',"hdr_crc32":' + str(c).encode() + b"}"
    if len(json_bytes) > hlen:
        raise ValueError("stitched header does not fit")
    json_bytes += b" " * (hlen - len(json_bytes))
    return b"ASWF" + struct.pack("<I", hlen) + json_bytes + seg_blob[8 + hlen:info["P"]]


def jsonl_record(name, blob, info, tinfo, confirmed, file_row_index, rows_written, baseline_b64):
    """Собрать dict записи JSONL в фиксированном порядке ключей."""
    hdr = info["hdr"]
    rec = {}
    rec["seg_seq"] = hdr.get("seg_seq")
    rec["name"] = name
    rec["rec_session"] = hdr.get("rec_session")
    rec["file_row_index"] = file_row_index
    rec["rows"] = rows_written
    rec["hdr"] = hdr
    rec["hdr_crc_ok"] = hdr_crc_check(blob, info["hlen"], hdr)
    rec["trailer"] = tinfo["raw"].hex() if tinfo["raw"] else None
    rec["confirmed"] = bool(confirmed)
    rec["sha256"] = hashlib.sha256(blob).hexdigest()
    rec["baseline_crc32"] = hdr.get("baseline_crc32")
    if baseline_b64 is not None:
        rec["baseline_b64"] = baseline_b64
    return rec


def baseline_b64(blob, info):
    """Вернуть base64-строку базовой линии."""
    return base64.b64encode(blob[8 + info["hlen"]:info["P"]]).decode("ascii")


def is_v6(hdr):
    """Проверить, является ли шапка форматом v6."""
    return has_field(hdr, "row_seq") or "kind" in hdr or "hdr_crc32" in hdr or "rec_session" in hdr   # #V6-D4


def layout(channels):
    """Вернуть (dict офсетов, S) для заданного числа каналов."""
    off = {}
    pos = 0
    off["spectrum"] = pos; pos += channels * 2
    off["duration"] = pos; pos += 2
    off["timestamp"] = pos; pos += 4
    off["latitude"] = pos; pos += 4
    off["longitude"] = pos; pos += 4
    off["dose_rate"] = pos; pos += 4
    off["temperature"] = pos; pos += 4
    off["rec_session"] = pos; pos += 4
    off["row_seq"] = pos; pos += 4
    off["row_flags"] = pos; pos += 2
    off["sat_ch"] = pos; pos += 2
    off["sat_lost"] = pos; pos += 4
    off["crc32"] = pos; pos += 4
    S = pos
    if channels == 8192:
        assert S == 16426
        assert off["crc32"] == 16422
    return off, S


def build_segment(rows, *, rec_session=7, row_seq_first=0, seg_seq=1,
                  kind="segment", trailer=True, flags=None, extra_hdr=None,
                  channels=16, hlen=4096, baseline=None, timestamps=None,
                  durations=None):
    """Построить синтетический v6-файл из списка строк спектра."""
    off, S = layout(channels)
    crc_off = off["crc32"]
    fl = []
    fl.append({"name": "spectrum", "dtype": "uint16", "offset": 0, "channels": channels})
    fl.append({"name": "duration", "dtype": "uint16", "offset": off["duration"]})
    fl.append({"name": "timestamp", "dtype": "uint32", "offset": off["timestamp"], "meaning": "row_end"})
    fl.append({"name": "latitude", "dtype": "float32", "offset": off["latitude"]})
    fl.append({"name": "longitude", "dtype": "float32", "offset": off["longitude"]})
    fl.append({"name": "dose_rate", "dtype": "float32", "offset": off["dose_rate"]})
    fl.append({"name": "temperature", "dtype": "float32", "offset": off["temperature"]})
    fl.append({"name": "rec_session", "dtype": "uint32", "offset": off["rec_session"]})
    fl.append({"name": "row_seq", "dtype": "uint32", "offset": off["row_seq"]})
    fl.append({"name": "row_flags", "dtype": "uint16", "offset": off["row_flags"]})
    fl.append({"name": "sat_ch", "dtype": "uint16", "offset": off["sat_ch"]})
    fl.append({"name": "sat_lost", "dtype": "uint32", "offset": off["sat_lost"]})
    fl.append({"name": "crc32", "dtype": "uint32", "offset": crc_off, "covers": crc_off})

    is_seg = (kind == "segment")
    hdr = {}
    hdr["saved_rows"] = 0
    hdr["saved_at"] = 0
    hdr["format"] = "atomspectra-waterfall"
    hdr["version"] = 6
    hdr["channels"] = channels
    hdr["dtype"] = "uint16"
    hdr["byte_order"] = "little"
    hdr["row_stride"] = S
    hdr["row_fields"] = fl
    if is_seg:
        hdr["baseline"] = {"dtype": "uint32", "channels": channels, "byte_order": "little"}
    hdr["compressed"] = False
    if is_seg:
        hdr["seg_seq"] = seg_seq
    hdr["total_at_open"] = 0
    hdr["interval_sec"] = 60
    hdr["started_at"] = 1790000000
    hdr["calibration"] = [0.0, 3.0, 0.0]
    if extra_hdr:
        for k, v in extra_hdr.items():
            hdr[k] = v
    hdr["kind"] = kind
    hdr["rec_session"] = rec_session
    if is_seg:
        hdr["row_seq_first"] = row_seq_first
    hdr["sat_policy"] = "clip"

    # baseline
    if is_seg:
        bl_bytes = baseline if baseline is not None else bytes(channels * 4)
        bl_crc = crc32(bl_bytes)
    else:
        bl_bytes = b""
        bl_crc = None
    if is_seg:
        hdr["baseline_crc32"] = bl_crc

    # hdr_crc32
    body = json.dumps(hdr, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    head = body[:-1]  # без закрывающей }
    prefix = b"ASWF" + struct.pack("<I", hlen) + head
    c = crc32(prefix)
    json_bytes = head + b',"hdr_crc32":' + str(c).encode() + b"}"
    if len(json_bytes) > hlen:
        raise ValueError("header does not fit in hlen")
    json_bytes += b" " * (hlen - len(json_bytes))

    # строки
    nan_f = struct.pack("<f", float("nan"))
    row_bufs = []
    for i, spec in enumerate(rows):
        buf = bytearray()
        buf += struct.pack(f"<{channels}H", *spec)
        dur = durations[i] if durations else 60
        buf += struct.pack("<H", dur)
        ts = timestamps[i] if timestamps else 1790000000 + 60 * (i + 1)
        buf += struct.pack("<I", ts)
        buf += nan_f  # latitude
        buf += nan_f  # longitude
        buf += nan_f  # dose_rate
        buf += nan_f  # temperature
        buf += struct.pack("<I", rec_session)
        buf += struct.pack("<I", (row_seq_first + i) & 0xFFFFFFFF)
        if flags is not None:
            rf = flags[i]
        else:
            rf = (1 << 5) if (i == 0 and row_seq_first == 0) else 0
        buf += struct.pack("<H", rf)
        buf += struct.pack("<H", 0)  # sat_ch
        buf += struct.pack("<I", 0)  # sat_lost
        buf += struct.pack("<I", crc32(bytes(buf[:crc_off])))
        assert len(buf) == S
        row_bufs.append(bytes(buf))

    rows_bytes = b"".join(row_bufs)

    # трейлер
    trailer_bytes = b""
    if trailer:
        row_seq_last = (row_seq_first + len(rows) - 1) & 0xFFFFFFFF if rows else row_seq_first
        sat_rows = 0
        for i in range(len(rows)):
            if flags is not None:
                rf = flags[i]
            else:
                rf = (1 << 5) if (i == 0 and row_seq_first == 0) else 0
            if rf & 1:
                sat_rows += 1
        seg_seq_val = seg_seq if is_seg else 0
        fmt60 = "<4sHHIIIIII4sIIIII4s"
        assert struct.calcsize(fmt60) == 60
        raw60 = struct.pack(fmt60, b"ASWT", 1, 64, len(rows),
                            row_seq_first, row_seq_last, seg_seq_val,
                            rec_session, c, b"\x00" * 4,
                            sat_rows, 0, 0, 0, 0, b"\x00" * 4)
        tc = zlib.crc32(raw60) & 0xFFFFFFFF
        trailer_bytes = raw60 + struct.pack("<I", tc)

    return b"ASWF" + struct.pack("<I", hlen) + json_bytes + bl_bytes + rows_bytes + trailer_bytes
