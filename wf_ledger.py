"""Бухгалтерия потерь, дублей и перестановок строк спектрограммы."""

import copy

BIT_GAP_BEFORE = 4
BIT_SESSION_FIRST = 5
GAP_CAUSES_CLEARED = 1 << 14
FIN_ERR_UNCONFIRMED = 0x0F   # #V6-D1: биты 0-3 (по SPEC), не 0,1,3
MAX_SESSIONS = 64


def empty_ledger():
    """Пустая ведомость."""
    return {"sessions": {}, "totals": {"dups": 0, "conflicts": 0, "reorders": 0, "clock_back": 0}}


def normalize(led):
    """Глубокая копия с заполнением недостающих ключей totals."""
    if isinstance(led, dict) and isinstance(led.get("sessions"), dict) and isinstance(led.get("totals"), dict):
        result = copy.deepcopy(led)
        for k in ("dups", "conflicts", "reorders", "clock_back"):
            if k not in result["totals"]:
                result["totals"][k] = 0
        return result
    return empty_ledger()


def plan_rows(led, metas, crc_ok, rows, content, file_name, file_rows_now, read_row, rows_lost_before=None,
              stored_ok=None, hdr_session=None):
    """Обработка строк: дубли, конфликты, перестановки, разрывы, часы. Возвращает (new_led, report)."""
    new_led = normalize(led)
    keep = []
    pending = {}
    warnings = []
    dups = 0
    conflicts = 0
    repairs = 0
    reorders = 0
    missing_new = 0
    missing_delta = 0
    board_lost_new = 0
    clock_back = 0
    clock_warned = False
    foreign = 0
    foreign_warned = False
    sessions = new_led["sessions"]
    prev_clock = {}  # key -> (timestamp, flags) последней нормальной строки

    def lookup(sess, q):
        for r in sess["ranges"]:
            f, l, fi, fn = r
            if f <= q <= l:
                idx = fi + (q - f)
                if fn == file_name and idx in pending:
                    return pending[idx]
                return read_row(fn, idx)
        return None

    def add_range(sess, q, idx):
        ranges = sess["ranges"]
        if ranges:
            r = ranges[-1]
            if r[3] == file_name and r[1] + 1 == q and r[2] + (r[1] - r[0]) + 1 == idx:
                r[1] = q
                return
        ranges.append([q, q, idx, file_name])

    for i in range(len(metas)):
        m = metas[i]

        # Чужая сессия — проходит обычный путь ведомости
        is_foreign = (hdr_session is not None and m.get("rec_session") is not None and m["rec_session"] != hdr_session)
        if is_foreign:
            foreign += 1
            if not foreign_warned:
                warnings.append(
                    f"строка {i}: rec_session {m['rec_session']} не равен шапке {hdr_session} — не учтена в ведомости"
                )
                foreign_warned = True

        # Быстрое сохранение без учёта в ведомости
        if crc_ok[i] is False or m.get("rec_session") is None or m.get("row_seq") is None:
            idx = file_rows_now + len(keep)
            keep.append(i)
            pending[idx] = rows[i]
            continue

        key = str(m["rec_session"])
        q = m["row_seq"]
        flags = m["row_flags"] or 0

        if key not in sessions:
            if is_foreign:
                sessions[key] = {"last": q - 1, "missing": 0, "board_lost": 0, "ranges": []}
            else:
                sessions[key] = {"last": -1, "missing": 0, "board_lost": 0, "ranges": []}
                sess = sessions[key]
                if q > 0:
                    if flags & (1 << BIT_SESSION_FIRST):
                        sess["board_lost"] += q
                        board_lost_new += q
                        warnings.append(
                            f"сессия {key}: первая полученная строка row_seq={q}, "
                            f"{q} строк сессии не получено (плата не записала)"
                        )
                    elif flags & (1 << BIT_GAP_BEFORE):
                        if i == 0 and isinstance(rows_lost_before, int):
                            bl = min(q, rows_lost_before)
                        else:
                            bl = q
                        sess["board_lost"] += bl
                        board_lost_new += bl
                        rem = q - bl
                        if rem > 0:
                            sess["missing"] += rem
                            missing_new += rem
                            missing_delta += rem
                        warnings.append(
                            f"сессия {key}: первая полученная строка row_seq={q}, "
                            f"{q} строк сессии не получено (плата не записала)"
                        )
                    else:
                        sess["missing"] += q
                        missing_new += q
                        missing_delta += q
                        warnings.append(
                            f"сессия {key}: первая полученная строка row_seq={q}, "
                            f"{q} строк сессии не получено"
                        )
            sess = sessions[key]
        else:
            sess = sessions[key]
            L = sess["last"]

            if q == L + 1:
                pass
            elif q > L + 1:
                gap = q - L - 1
                if flags & (1 << BIT_GAP_BEFORE):
                    if i == 0 and isinstance(rows_lost_before, int):
                        bl = min(gap, rows_lost_before)
                    else:
                        bl = gap
                    sess["board_lost"] += bl
                    board_lost_new += bl
                    rem = gap - bl
                    if rem > 0:
                        sess["missing"] += rem
                        missing_new += rem
                        missing_delta += rem
                else:
                    sess["missing"] += gap
                    missing_new += gap
                    missing_delta += gap
                warnings.append(f"сессия {key}: разрыв row_seq {L}→{q}, не хватает {gap}")
                if i == 0 and rows_lost_before is not None and gap < rows_lost_before:
                    warnings.append(f"сессия {key}: разрыв {gap} меньше rows_lost_before={rows_lost_before}")
            elif q <= L:
                stored = lookup(sess, q)
                if stored is not None:
                    if content(stored) == content(rows[i]):
                        if stored_ok is not None and stored_ok(stored) is False:
                            # #V6-N4: копия на диске не проходит CRC — входная строка не дубль,
                            # дописываем целую копию и ставим её первой в ведомости
                            repairs += 1
                            idx = file_rows_now + len(keep)
                            keep.append(i)
                            pending[idx] = rows[i]
                            sess["ranges"].insert(0, [q, q, idx, file_name])
                            warnings.append(
                                f"сессия {key} row_seq {q}: копия на диске не проходит CRC — дописана целая копия"
                            )
                            continue
                        dups += 1
                        continue
                    else:
                        conflicts += 1
                        idx = file_rows_now + len(keep)
                        keep.append(i)
                        pending[idx] = rows[i]
                        sess["ranges"].insert(0, [q, q, idx, file_name])
                        warnings.append(
                            f"сессия {key} row_seq {q}: конфликт — тот же ключ, другое содержимое; сохранены обе"
                        )
                        continue
                else:
                    reorders += 1
                    if sess["missing"] > 0:
                        sess["missing"] -= 1
                        missing_delta -= 1
                    idx = file_rows_now + len(keep)
                    keep.append(i)
                    pending[idx] = rows[i]
                    add_range(sess, q, idx)
                    warnings.append(f"сессия {key} row_seq {q}: перестановка")
                    continue

        # Нормальная строка (q == L+1 или gap)
        idx = file_rows_now + len(keep)
        keep.append(i)
        pending[idx] = rows[i]
        add_range(sess, q, idx)
        sess["last"] = max(sess["last"], q)

        # Проверка часов
        ts = m.get("timestamp")
        prev = prev_clock.get(key)
        if ts is not None and (flags & (1 << 6)) == 0 and prev is not None:
            t_prev, fl_prev = prev
            if t_prev is not None and (fl_prev & (1 << 6)) == 0 and ts <= t_prev:
                clock_back += 1
                if not clock_warned:
                    warnings.append("часы переставлены")
                    clock_warned = True
        prev_clock[key] = (ts, flags)

    # Счётчики в totals
    new_led["totals"]["dups"] += dups
    new_led["totals"]["conflicts"] += conflicts
    new_led["totals"]["reorders"] += reorders
    new_led["totals"]["clock_back"] += clock_back

    # Обрезка сессий
    if len(sessions) > MAX_SESSIONS:
        keys = list(sessions.keys())
        for k in keys[: len(keys) - MAX_SESSIONS]:
            del sessions[k]

    report = {
        "keep": keep,
        "dups": dups,
        "conflicts": conflicts,
        "repairs": repairs,
        "reorders": reorders,
        "missing": missing_delta,
        "board_lost": board_lost_new,
        "clock_back": clock_back,
        "foreign": foreign,
        "warnings": warnings,
    }
    return new_led, report
def chain_check(hdr, last_seg_seq):
    """Проверка цепочки сегментов по заголовку v6."""
    result = {
        "seq_gap": None,
        "cleared": None,
        "unconfirmed_prev": False,
        "prev_session_rows_lost": None,
        "warnings": [],
    }
    warnings = result["warnings"]

    seq = hdr.get("seg_seq")
    prev = hdr.get("prev_seg_seq")

    # cleared
    gap_causes = int(hdr.get("gap_causes") or 0)
    if gap_causes & GAP_CAUSES_CLEARED and "cleared_seq_min" in hdr and "cleared_seq_max" in hdr:
        cmin = hdr["cleared_seq_min"]
        cmax = hdr["cleared_seq_max"]
        result["cleared"] = [cmin, cmax]
        warnings.append(f"Clear: оператор стёр сегменты {cmin}..{cmax}")
    cleared = result["cleared"]

    # seq_gap
    if seq is not None and last_seg_seq is not None:
        if prev is not None:
            if prev == last_seg_seq:
                result["seq_gap"] = 0
            elif prev > last_seg_seq:
                total = prev - last_seg_seq
                if cleared:
                    cmin, cmax = cleared
                    in_cleared = sum(1 for n in range(last_seg_seq + 1, prev + 1) if cmin <= n <= cmax)
                    result["seq_gap"] = total - in_cleared
                else:
                    result["seq_gap"] = total
            else:
                result["seq_gap"] = seq - last_seg_seq - 1
        else:
            raw = seq - last_seg_seq - 1
            if cleared and raw >= 0:
                cmin, cmax = cleared
                in_cleared = sum(1 for n in range(last_seg_seq + 1, seq) if cmin <= n <= cmax)
                result["seq_gap"] = max(raw - in_cleared, 0)
            else:
                result["seq_gap"] = raw

    # unconfirmed_prev
    if "prev_fin_err" in hdr:
        val = int(hdr["prev_fin_err"])
        if val & FIN_ERR_UNCONFIRMED:
            result["unconfirmed_prev"] = True
            warnings.append(f"предыдущий сегмент {prev} не подтверждён платой (prev_fin_err={val})")

    # prev_session_rows_lost
    n = hdr.get("prev_session_rows_lost")
    result["prev_session_rows_lost"] = n
    if isinstance(n, int) and n > 0:
        warnings.append(f"прошлая сессия {hdr.get('prev_rec_session')}: плата не дописала {n} строк")

    return result
