# -*- coding: utf-8 -*-
"""Модуль безопасных файловых операций для Windows (только stdlib)."""

import json
import msvcrt
import os
import time


def quarantine(path):
    """Переименовать файл в .bad-<timestamp>, не удаляя."""
    root, ext = os.path.splitext(path)
    ts = time.strftime("%Y%m%d-%H%M%S")
    new = root + ".bad-" + ts + ext
    n = 2
    while os.path.exists(new):
        new = root + ".bad-" + ts + "-" + str(n) + ext
        n += 1
    os.rename(path, new)
    print(f"  ⚠ {os.path.basename(path)} отложен как {os.path.basename(new)}")
    return new


def recover(path, state_path):
    """Восстановить целостность данных и состояния перед загрузкой."""
    state = {}
    write_back = True

    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                state = {}
                write_back = False
            else:
                state = data
        except ValueError:
            quarantine(state_path)
            if os.path.exists(path):
                quarantine(path)
            return

    if os.path.exists(path) and not _header_ok(path):
        quarantine(path)
        if os.path.exists(state_path):
            quarantine(state_path)
        return

    pending = state.get("pending")
    if not isinstance(pending, dict) or not isinstance(pending.get("size_before"), int):
        return

    if os.path.exists(path):
        size_before = pending["size_before"]
        if size_before <= 0:
            quarantine(path)
        elif os.path.getsize(path) > size_before:
            # отрезаемое не уничтожается, а откладывается рядом
            with open(path, "rb") as src:
                src.seek(size_before)
                tail = src.read()
            with open(f"{path}.cut-{time.strftime('%Y%m%d-%H%M%S')}", "ab") as dst:
                dst.write(tail)
                dst.flush()
                os.fsync(dst.fileno())
            with open(path, "r+b") as f:
                f.truncate(size_before)
                f.flush()
                os.fsync(f.fileno())
            print(f"  ⚠ недописанный приём отменён (обрезка до {size_before} байт)")

    if write_back:
        del state["pending"]
        tmp = state_path + ".part"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, state_path)


def _header_ok(path):
    """Файл начинается с читаемой шапки: 4 байта магии, uint32 длина, JSON-объект."""
    if os.path.getsize(path) < 8:
        return False
    with open(path, "rb") as f:
        head = f.read(8)
        hlen = int.from_bytes(head[4:8], "little")
        if not 2 <= hlen <= 1 << 20:
            return False
        raw = f.read(hlen)
    try:
        return isinstance(json.loads(raw.decode("utf-8").rstrip("\x00 \r\n")), dict)
    except ValueError:
        return False


class FileLock:
    """Блокировка файла от второй копии программы (msvcrt)."""

    def __init__(self, path):
        """Инициализация; lock_path = path + '.lock'."""
        self.lock_path = path + ".lock"
        self._f = None

    def acquire(self):
        """Захватить блокировку; True при успехе."""
        if self._f is not None:
            return True
        os.makedirs(os.path.dirname(os.path.abspath(self.lock_path)), exist_ok=True)
        f = open(self.lock_path, "a+b")
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            f.close()
            return False
        self._f = f
        return True

    def release(self):
        """Отпустить блокировку; повторный вызов безопасен."""
        if self._f is not None:
            self._f.seek(0)
            try:
                msvcrt.locking(self._f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self._f.close()
            self._f = None


class OrderGate:
    """Не даёт вшить следующий сегмент раньше несвшитого."""

    def __init__(self, limit=5):
        """limit — порог повторных неудач перед пропуском."""
        self.limit = limit
        self.fails = {}

    def stop_here(self, name, status):
        """True — остановиться на сегменте; False — пропустить и идти дальше."""
        http_error = status.startswith("error:get:") and "HTTP Error" in status \
            and "HTTP Error 503" not in status
        # нет связи, плата занята, не пишется диск — ждать, сколько потребуется
        if status.startswith("error:get:") and not http_error:
            return True
        if status.startswith("error:stitch:["):
            return True
        if http_error or status == "sizemismatch" or status.startswith("error:stitch:"):
            self.fails[name] = self.fails.get(name, 0) + 1
            if self.fails[name] < self.limit:
                return True
            n = self.fails[name]
            print(
                f"  ❗ {name} не принимается {n} раз подряд"
                f" — пропускаю, чтобы не потерять следующие; он остаётся на плате"
            )
            return False
        self.fails.pop(name, None)
        return False
