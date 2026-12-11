"""Цепочка записей: якорь и агрегация целостности."""
import json
import os
import re


def base_root(path):
    """(dir, root, ext) — снять хвостовой суффикс __s…/__c… от имени."""
    directory = os.path.dirname(path)
    filename = os.path.basename(path)
    base, dot, ext = filename.rpartition(".")
    if not dot:
        base = filename
        ext = ""
    else:
        ext = dot + ext
    m = re.search(r"(__s\d+)?(__c[0-9a-f]{8})?$", base)
    root = base[:m.start()] if m else base
    return (directory, root, ext)


def _siblings(path):
    """Список (путь к state-файлу, dict) соседних записей в той же директории."""
    directory, root, ext = base_root(path)
    if directory == "":
        directory = "."
    pattern = (
        re.escape(root)
        + r"(__s\d+)?(__c[0-9a-f]{8})?"
        + re.escape(ext)
        + r"\.state\.json"
    )
    regex = re.compile(pattern)
    own_name = os.path.normcase(os.path.basename(path) + ".state.json")
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    results = []
    for name in names:
        if not regex.fullmatch(name):
            continue
        if os.path.normcase(name) == own_name:
            continue
        data_file = os.path.join(directory, name[: -len(".state.json")])
        if not os.path.exists(data_file):
            continue
        state_file = os.path.join(directory, name)
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        results.append((state_file, data))
    return results


def sibling_states(path):
    """Список dict из _siblings."""
    return [d for (_, d) in _siblings(path)]


def _is_empty(state):
    """Пустая запись: нет last_seg_seq и нет rows."""
    return "last_seg_seq" not in state and not state.get("rows")


def _mtime(p):
    """mtime файла или 0.0."""
    try:
        return os.path.getmtime(p)
    except OSError:
        return 0.0


def _usable(state):
    """Все числовые поля — int/float (не bool) либо отсутствуют/None."""
    keys = ("last_seg_seq", "last_total_at_open", "last_sum_bins", "last_end", "chain_n")
    for k in keys:
        if k not in state:
            continue
        v = state[k]
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return False
    return True


def chain_anchor(current_state, path):
    """State файла, принявшего сегмент последним в цепочке."""
    if _is_empty(current_state):
        return current_state

    def _key(st, sf):
        cn = st.get("chain_n")
        if isinstance(cn, bool) or not isinstance(cn, (int, float)):
            cn = 0
        return (cn, _mtime(sf))

    best = current_state
    best_key = _key(current_state, path + ".state.json")

    for sf, st in _siblings(path):
        if not _usable(st) or _is_empty(st):
            continue
        k = _key(st, sf)
        if k > best_key:
            best = st
            best_key = k
    return best


def latest_with_key(current_state, path, key):
    """#V6: state самого свежего файла цепочки, где есть key (в т.ч. пустой текущий)."""
    def _cn(st):
        cn = st.get("chain_n")
        return 0 if isinstance(cn, bool) or not isinstance(cn, (int, float)) else cn
    best = current_state if key in current_state else None
    for _sf, st in _siblings(path):
        if key in st and (best is None or _cn(st) > _cn(best)):
            best = st
    return best if best is not None else current_state


def integrity_totals(current_state, path):
    """Сумма CRC/gaps/seq-наказаний по цепочке."""
    keys = ("crc_checked_total", "crc_bad_total", "seg_gaps_total", "seq_back_total",
            "rows_missing_total", "rows_board_lost_total", "row_dups_total",
            "row_conflicts_total", "row_reorders_total", "unconfirmed_total")
    totals = {k: 0 for k in keys}

    def _add(st):
        for k in keys:
            v = st.get(k)
            if isinstance(v, int) and not isinstance(v, bool):
                totals[k] += v

    _add(current_state)
    if not _is_empty(current_state):
        for st in sibling_states(path):
            _add(st)
    return totals
