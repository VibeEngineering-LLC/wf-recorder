#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
#REC-12: рекордер спектрограмм AtomSpectra — программа с UI поверх pull-клиента.

Окно (tkinter, stdlib, зависимостей нет): адрес платы, файл записи, интервал
опроса, Старт/Стоп, счётчики (строк в файле, длительность, температура,
сегментов на плате) и журнал. Логика забора/шва — целиком из wf_pull_client.py
(та же, что доказана на железе): сегменты платы -> единый .aswf + temps.csv,
delete на плате только после fsync на диск.

Запуск: wf_recorder.bat (двойной клик) или
  python wf_recorder_app.py [--host http://IP] [--stitch FILE] [--interval 60]

Служебные флаги самопроверки (без UI-кликов):
  --autostart          сразу запустить опрос
  --exit-after N       выйти через N секунд (для smoke-теста)
"""
import argparse
import contextlib
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8")
if sys.stderr is not None:
    sys.stderr.reconfigure(encoding="utf-8")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import glob  # noqa: E402
import re  # noqa: E402
import wf_chain
import wf_safe  # noqa: E402
import wf_extras as wfx  # noqa: E402
import wf_pull_client as wpc  # noqa: E402  (Stitcher, get_csrf, list_segments, ...)

DEF_HOST = "http://atomspectra.local"
DEF_INTERVAL = 60

# --- идентичность сборки (#WF-1, норма Д-6): версия видна в имени exe и в окне ---
try:
    from _version import __version__ as VERSION
except Exception:
    VERSION = "0.0.0"
VERSION_LINE = "wf-recorder v" + VERSION


class RecorderCore:
    """Фоновый поток опроса. UI читает события из self.events (queue)."""

    def __init__(self, host, stitch_path, interval):
        self.host = host.rstrip("/")
        self.interval = interval
        self.stitcher = wpc.Stitcher(stitch_path)
        self.gate = wf_safe.OrderGate()
        self.lock = None          # замок файла, берётся в toggle() ДО открытия шва
        self.events = queue.Queue()
        self._stop = threading.Event()
        self._thread = None
        self.last_temp = None
        self.board = {}          # последний /api/waterfall/status
        self.last_pass = None    # время последнего успешного прохода
        # --- контроль целостности v4 (#REC-13) ---
        self.crc_checked = 0     # всего строк проверено CRC32 (#DATA-1a)
        self.crc_bad = 0         # строк с несовпавшим CRC32 = порча
        self.seg_gaps = 0        # пропущено сегментов по разрыву seg_seq (#DATA-1b)
        # #DATA-2: recon (#DATA-1c) — справочная метрика, в вердикт целостности не входит
        self.integrity_ok = True    # False при порче CRC32 или разрыве seq
        self.seq_back = 0
        self.link_error = False     # последний проход не дошёл до платы
        self._load_integrity()

    def _load_integrity(self):
        """#WF-STICKY: тревога по этому файлу переживает перезапуск программы."""
        # #WF-CHAIN: тревога могла записаться в файл-продолжение — суммируем всю запись
        st = wf_chain.integrity_totals(self.stitcher.state, self.stitcher.path)
        self.crc_checked = st.get("crc_checked_total", 0)
        self.crc_bad = st.get("crc_bad_total", 0)
        self.crc_checked = max(self.crc_checked, self.crc_bad)   # state от версий до 0.5
        self.seg_gaps = st.get("seg_gaps_total", 0)
        self.seq_back = st.get("seq_back_total", 0)
        # v6: потери и конфликты строк по (rec_session, row_seq), п. 9.4
        self.rows_lost = st.get("rows_missing_total", 0) + st.get("rows_board_lost_total", 0)
        self.row_conflicts = st.get("row_conflicts_total", 0)
        self.integrity_ok = not (self.crc_bad or self.seg_gaps or self.seq_back
                                 or self.rows_lost or self.row_conflicts)

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self, timeout=3.0):
        """#DATA-9: остановить поток и ДОЖДАТЬСЯ его реального завершения (join),
        не только выставить флаг. Без этого Stop→Start мог создать ВТОРОЕ ядро
        поверх ещё живого первого — оба независимо пишут в один файл шва.

        threading.Event.wait() внутри _loop() прерывается мгновенно при set(),
        так что join(timeout) не обязан ждать полный self.interval.

        Возвращает True, если поток гарантированно мёртв к моменту возврата;
        False — не уложился в timeout, вызывающий не должен считать запись
        остановленной (и не должен запускать новую поверх этой)."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
            return not self._thread.is_alive()
        return True

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def _log(self, msg):
        self.events.put(("log", time.strftime("%H:%M:%S") + "  " + msg))

    def _loop(self):
        self._log(f"старт: плата {self.host}, файл {self.stitcher.path}, "
                  f"интервал {self.interval} с")
        # быстрый prefetch температуры и статуса платы до первого полного прохода
        try:
            t = self.stitcher.log_temps(self.host)
            if t:
                self.last_temp = t
            self.board = json.loads(wpc.http_get(self.host + "/api/waterfall/status"))
            self.events.put(("status", None))
        except Exception:
            pass
        wpc.ack_wait = self._stop.wait   # #WF-503: «Стоп» прерывает паузу перед повтором
        while not self._stop.is_set():
            try:
                self._one_pass()
                self.link_error = False
            except Exception as e:  # сеть/плата недоступны — ждём следующий проход
                self._log(f"проход не удался: {e}")
                self.board = {}   # сбросить устаревший статус платы → UI покажет «нет связи»
                self.link_error = True
            self.events.put(("status", None))
            self._stop.wait(self.interval)
        if self.lock:
            self.lock.release()
        self._log("остановлено")
        self.events.put(("status", None))

    def _one_pass(self):
        token = wpc.get_csrf(self.host)
        t = self.stitcher.log_temps(self.host)
        if t:
            self.last_temp = t
        try:
            self.board = json.loads(wpc.http_get(self.host + "/api/waterfall/status"))
        except Exception:
            self.board = {}
        segs = wpc.list_segments(self.host)
        pending = sorted([s for s in segs if s.get("finalized")],
                         key=lambda s: int(s["idx"]))
        new_rows = dup_ack = 0      # #DATA-7: чем закончился проход на самом деле
        for seg in pending:
            if self._stop.is_set():
                return
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):   # предупреждения клиента -> журнал
                r, rows, gap, diag = wpc.fetch_one_stitch(
                    self.host, self.stitcher, seg, token)
            for line in buf.getvalue().splitlines():
                self._log(line.strip())
            if r == "ok" and rows:
                new_rows += rows
                self._log(f"✓ {seg['name']} +{rows} строк, стёрт на плате")
            elif r == "ok":
                dup_ack += 1
                self._log(f"✓ {seg['name']} уже был вшит (отпечаток сошёлся), только ack")
            elif r == "sizemismatch":
                self._log(f"~ {seg['name']} размер не сошёлся, повтор позже")
            else:
                self._log(f"✗ {seg['name']} {r}")
            if gap is not None:
                self._log(f"⚠ пауза платы перед {seg['name']}: {gap:+.0f} с")
            self._account_integrity(seg, diag)
            if self.gate.stop_here(seg["name"], r):
                self._log("… следующие сегменты — в другой проход, чтобы не нарушить порядок")
                break
        # #DATA-7: проход, где плата отдала сегменты, а в шов не легло ни строки, —
        # аномалия, и раньше она выглядела как норма: diag=None у каждого сегмента,
        # _account_integrity выходил первой строкой, индикатор оставался зелёным.
        # Ровно так молча ушли 66 сегментов. Теперь это видно в журнале.
        if dup_ack and not new_rows:
            self._log(f"⚠ проход: {dup_ack} сегм. подтверждено и стёрто на плате, "
                      f"в шов добавлено 0 строк — все опознаны как уже вшитые ранее")
        self.last_pass = time.time()

    def _account_integrity(self, seg, diag):
        """#REC-13: учесть и вывести v4-контроль целостности одного сегмента."""
        if not diag:
            return
        cb, cc = diag["crc_bad"], diag["crc_checked"]
        self.crc_checked += cc
        self.crc_bad += cb
        if cc:
            if cb:
                self.integrity_ok = False
                self._log(f"  ✗ CRC32 ПОРЧА: {cb}/{cc} строк битые в {seg['name']}")
            else:
                self._log(f"  CRC32: {cc}/{cc} OK")
        else:
            # сегмент без поля crc32 = прошивка до v4 (#DATA-1a) — целостность не гарантируется
            self._log(f"  ⚠ {seg['name']}: нет CRC32 (формат < v4) — целостность не проверена")

        sg = diag["seq_gap"]
        if sg is not None and sg > 0:
            self.seg_gaps += sg
            self.integrity_ok = False
            self._log(f"  ✗ #DATA-1b: пропуск {sg} сегм. — в файле их нет (плата вытеснила "
                      f"или не записала)")
        elif sg is not None and sg < 0:
            self.seq_back += 1
            self.integrity_ok = False
            self._log(f"  ✗ #DATA-1b: seg_seq откат {sg} (дубль или нарушен порядок)")

        rc = diag["recon"]
        if rc is not None:
            dev, sb, d = rc   # d = прибор_Δ − Σbins
            # #DATA-2 (решение оператора 2026-07-09): recon — СПРАВОЧНО, не вердикт.
            # Колебания d — граничное перетекание отсчётов между сегментами
            # (< пуассон-шума). Вердикт целостности = CRC32 + seq + фикс-размер;
            # входная потеря детектор→плата = счётчик hist_drop платы.
            self._log(f"  recon (справочно): прибор Δ={dev}, Σbins={sb}, d={d:+d}")

        v6 = diag.get("v6")
        if v6:
            lost = v6["missing"] + v6["board_lost"]
            if lost or v6["conflicts"]:
                self.rows_lost = getattr(self, "rows_lost", 0) + lost
                self.row_conflicts = getattr(self, "row_conflicts", 0) + v6["conflicts"]
                self.integrity_ok = False
                self._log(f"  ✗ v6: не получено строк {v6['missing']}, потеряно платой "
                          f"{v6['board_lost']}, конфликтов {v6['conflicts']}")
            if v6.get("repairs"):
                self._log(f"  ✗ v6: копия на диске не проходила CRC у {v6['repairs']} строк — дописаны целые копии")
            if v6["dups"]:
                self._log(f"  v6: дублей строк {v6['dups']} — не записаны повторно")
            if not v6["confirmed"]:
                self._log(f"  ⚠ {seg['name']}: сегмент неподтверждён (нет верного трейлера), строки под CRC")


class RecorderUI:
    def __init__(self, root, args):
        self.root = root
        root.title(VERSION_LINE + " — запись спектрограммы AtomSpectra")
        root.minsize(640, 420)

        frm = ttk.Frame(root, padding=8)
        frm.pack(fill="both", expand=True)

        # --- параметры ---
        row = ttk.Frame(frm)
        row.pack(fill="x")
        ttk.Label(row, text="Плата:").pack(side="left")
        self.host_var = tk.StringVar(value=args.host)
        self.host_box = ttk.Combobox(row, textvariable=self.host_var, width=28)
        self.host_box.pack(side="left", padx=4)
        ttk.Label(row, text="Опрос, с:").pack(side="left", padx=(12, 0))
        self.int_var = tk.StringVar(value=str(args.interval))
        ttk.Entry(row, textvariable=self.int_var, width=5).pack(side="left", padx=4)

        row2 = ttk.Frame(frm)
        row2.pack(fill="x", pady=(6, 0))
        ttk.Label(row2, text="Файл:").pack(side="left")
        self.file_var = tk.StringVar(value=args.stitch)
        ttk.Entry(row2, textvariable=self.file_var).pack(side="left", padx=4,
                                                         fill="x", expand=True)
        ttk.Button(row2, text="Выбрать…", command=self.pick_file).pack(side="left")

        # --- кнопки ---
        row3 = ttk.Frame(frm)
        row3.pack(fill="x", pady=8)
        self.btn = ttk.Button(row3, text="▶ Старт", command=self.toggle)
        self.btn.pack(side="left")
        ttk.Button(row3, text="Новый файл…",
                   command=self.new_file).pack(side="left", padx=8)
        ttk.Button(row3, text="Открыть папку",
                   command=self.open_folder).pack(side="left", padx=8)
        self.state_lbl = ttk.Label(row3, text="ожидание", foreground="gray")
        self.state_lbl.pack(side="left", padx=12)

        # --- счётчики ---
        self.stats = ttk.Label(frm, text="", justify="left")
        self.stats.pack(fill="x", pady=(0, 6))

        # --- журнал ---
        self.log = scrolledtext.ScrolledText(frm, height=14, state="disabled",
                                             font=("Consolas", 9))
        self.log.pack(fill="both", expand=True)

        # --- версия на экране (#WF-3): видна в окне, клик → «О программе» ---
        ver = ttk.Label(frm, text=VERSION_LINE, foreground="gray", cursor="hand2")
        ver.pack(anchor="e", pady=(2, 0))
        ver.bind("<Button-1>", lambda e: messagebox.showinfo(
            "О программе",
            "wf-recorder — рекордер спектрограммы AtomSpectra\n\n"
            "Версия: " + VERSION + "\n\nMIT © VibeEngineering LLC"))

        self.core = None
        wfx.attach(self, row, row3, os.path.abspath(__file__))
        # после обновления программы автозапуск должен указывать на новый exe
        if getattr(sys, "frozen", False) and wfx.autostart_enabled():
            try:
                wfx.set_autostart(True, wfx.launch_command(os.path.abspath(__file__)))
            except OSError as e:
                self._log_ui(f"⚠ не удалось обновить автозапуск: {e}")
        icon = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))),
                            "wf_recorder.ico")
        if os.path.exists(icon):
            try:
                root.iconbitmap(default=icon)
            except tk.TclError:
                pass
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.after(300, self.tick)
        self.autostart_pending = bool(args.autostart)
        if args.autostart:
            self.toggle()
        if args.exit_after:
            self.root.after(args.exit_after * 1000, self.root.destroy)

    # -------------------------------------------------------------- действия
    def _start_failed(self, msg):
        self._log_ui(msg)
        if self.autostart_pending:
            self._log_ui("автозапуск: повторю через минуту")
            self.root.after(60000, self._retry_autostart)

    def _retry_autostart(self):
        if self.autostart_pending and not (self.core and self.core.running):
            self.toggle()

    def on_close(self):
        if self.core and self.core.running:
            if not messagebox.askyesno("Выход", "Идёт запись. Остановить и закрыть программу?"):
                return
            self.core.stop(timeout=10.0)
        self.root.destroy()

    def pick_file(self):
        p = filedialog.asksaveasfilename(
            defaultextension=".aswf", filetypes=[("AtomSpectra waterfall", "*.aswf")],
            initialfile=os.path.basename(self.file_var.get()),
            initialdir=os.path.dirname(self.file_var.get()) or ".")
        if p:
            self.file_var.set(p)

    def new_file(self):
        """Начать запись в новый файл. Прежние данные под этим именем не стираются,
        а переименовываются."""
        if self.core and self.core.running:
            if not self.core.stop(timeout=10.0):
                self._log_ui("⚠ запись ещё не остановилась — повторите через несколько секунд")
                return
            self.btn.config(text="▶ Старт")
        p = filedialog.asksaveasfilename(
            title="Новый файл спектрограммы",
            defaultextension=".aswf", filetypes=[("AtomSpectra waterfall", "*.aswf")],
            initialfile=wfx.dated_name(),
            initialdir=os.path.dirname(self.file_var.get()) or ".")
        if not p:
            return
        lock = wf_safe.FileLock(p)
        if not lock.acquire():
            messagebox.showerror("Новый файл", "Этот файл уже пишет другая копия программы.")
            return
        try:
            moved = set_aside_recording(p)
        except OSError as e:
            messagebox.showerror("Новый файл", f"Не удалось переименовать старые данные:\n{e}")
            return
        finally:
            lock.release()
        for dst in moved:
            self._log_ui("прежние данные сохранены: " + dst)
        self.file_var.set(p)
        self.core = None
        self.stats.config(text="")
        self.log.config(state="normal")
        self.log.insert("end", time.strftime("%H:%M:%S")
                        + f"  новый файл: {p} (жми Старт)\n")
        self.log.see("end")
        self.log.config(state="disabled")

    def open_folder(self):
        d = os.path.dirname(os.path.abspath(self.file_var.get()))
        if os.path.isdir(d):
            subprocess.Popen(["explorer", d])

    def _log_ui(self, msg):
        """#DATA-9: запись в журнал GUI напрямую, минуя core.events — нужна и
        когда self.core ещё None/уже не running."""
        self.log.config(state="normal")
        self.log.insert("end", time.strftime("%H:%M:%S") + "  " + msg + "\n")
        self.log.see("end")
        self.log.config(state="disabled")

    def toggle(self):
        # #DATA-9 (Codeaudit): вся гарантия «двух ядер не бывает» держится на
        # негласном инварианте «toggle зовётся только из UI-потока» (кнопка,
        # --autostart) — нигде в коде это не закреплено. Один вызов toggle() из
        # фонового потока тихо снял бы инвариант: два вызова конкурентно пройдут
        # проверку is_alive() до создания ядра. Дёшево закрыть явно, а не
        # полагаться на то, что через полгода кто-то об этом вспомнит.
        assert threading.current_thread() is threading.main_thread(), (
            "#DATA-9: toggle() вызван не из UI-потока — инвариант защиты от "
            "второго ядра нарушен")
        if self.core and self.core.running:
            ok = self.core.stop(timeout=3.0)
            if not ok:
                self._log_ui("⚠ #DATA-9: поток записи не остановился за 3 с — "
                             "новый Старт заблокирован, дождитесь остановки")
                self.btn.config(text="⏳ Останавливается…")
                return
            self.btn.config(text="▶ Старт")
            return
        # #DATA-9: даже при running=False поток мог быть ещё физически жив —
        # не полагаться на running, проверить факт напрямую.
        if self.core and self.core._thread and self.core._thread.is_alive():
            self._log_ui("⚠ #DATA-9: предыдущий поток ещё не завершился — Старт "
                         "заблокирован, чтобы не создать второе ядро на файле")
            return
        try:
            interval = max(5, int(self.int_var.get()))
        except ValueError:
            interval = DEF_INTERVAL
        path = os.path.abspath(self.file_var.get())
        lock = wf_safe.FileLock(path)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            got = lock.acquire()
        except OSError as e:
            self._start_failed(f"⚠ файл записи недоступен: {e}")
            return
        if not got:
            self._log_ui("⚠ этот файл уже пишет другая копия программы — Старт отменён")
            return
        try:
            self.core = RecorderCore(self.host_var.get(), path, interval)
        except Exception as e:
            lock.release()
            self._start_failed(f"⚠ не удалось открыть файл записи: {e}")
            return
        self.autostart_pending = False
        self.core.lock = lock
        wfx.save_settings(self.host_var.get(), path, interval)
        self.core.start()
        self.btn.config(text="⏸ Стоп")

    # -------------------------------------------------------------- обновление
    def tick(self):
        if self.core:
            try:
                while True:
                    kind, payload = self.core.events.get_nowait()
                    if kind == "log":
                        self.log.config(state="normal")
                        self.log.insert("end", payload + "\n")
                        self.log.see("end")
                        self.log.config(state="disabled")
            except queue.Empty:
                pass
            self.refresh_stats()
        self.root.after(500, self.tick)

    def refresh_stats(self):
        c = self.core
        st = c.stitcher.state
        rows = st.get("rows", 0)
        dur_h = st.get("dur_sum", 0) / 3600.0
        temp = f"{c.last_temp[0]}°C" if c.last_temp else "—"
        b = c.board
        board_txt = (f"запись {'ВКЛ' if b.get('recording') else 'выкл'}, "
                     f"сегментов {b.get('seg_count', '—')}, "
                     f"вытеснено {b.get('seg_evicted', '—')}, "
                     f"потеряно {b.get('seg_lost', '—')}") if b else "нет связи"
        lp = time.strftime("%H:%M:%S", time.localtime(c.last_pass)) if c.last_pass else "—"
        # --- строка целостности v4 (#REC-13) ---
        if c.crc_checked or c.seg_gaps or c.seq_back:
            if c.integrity_ok:
                integ = (f"Целостность: OK  (CRC32 {c.crc_checked}/{c.crc_checked}, "
                         f"пропусков сегм. 0)")
            else:
                integ = (f"⚠ ЦЕЛОСТНОСТЬ НАРУШЕНА: CRC-порча {c.crc_bad}/{c.crc_checked} строк, "
                         f"пропущено сегм. {c.seg_gaps}, нарушений порядка {c.seq_back}")
        else:
            integ = "Целостность: (ещё нет вшитых сегментов)"
        self.stats.config(text=(f"В файле: {rows} строк ({dur_h:.2f} ч)   "
                                f"Температура: {temp}\n"
                                f"Плата: {board_txt}   Последний проход: {lp}\n"
                                f"{integ}"))
        # приоритет алярма целостности над состоянием записи
        if c.running and c.link_error:
            self.state_lbl.config(text="⚠ НЕТ СВЯЗИ С ПЛАТОЙ", foreground="red")
        elif not c.integrity_ok:
            self.state_lbl.config(text="⚠ НАРУШЕНА ЦЕЛОСТНОСТЬ", foreground="red")
        elif c.running:
            self.state_lbl.config(text="ИДЁТ ЗАПИСЬ", foreground="green")
        else:
            self.state_lbl.config(text="остановлено", foreground="gray")


def set_aside_recording(path):
    """Переименовать прежнюю запись под этим именем: файл, state, temps и файлы-продолжения
    (<имя>__*.aswf). Ничего не удаляет. Возвращает список новых имён."""
    root, ext = os.path.splitext(path)
    continuations = glob.glob(glob.escape(root) + "__s*" + glob.escape(ext))
    mains = [path] + sorted(
        c for c in continuations
        if re.fullmatch(r"__s\d+(__c\w{8})?", c[len(root):len(c) - len(ext)]))
    moved = []
    for main_file in mains:
        for suffix in ("", ".state.json", ".temps.csv"):
            fp = main_file + suffix
            if os.path.exists(fp):
                moved.append(wf_safe.quarantine(fp))
    return moved


def _default_output_path():
    """Дефолтный путь для .aswf. При запуске из .py — рядом в ../received/;
    при frozen exe (PyInstaller) — в подкаталоге received/ рядом с exe."""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
        return os.path.abspath(os.path.join(base, "received", "spectrogram.aswf"))
    return os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "..", "received", "spectrogram.aswf"))


def main():
    ap = argparse.ArgumentParser(description=VERSION_LINE + " — рекордер спектрограмм AtomSpectra")
    ap.add_argument("--version", action="version", version=VERSION_LINE)
    saved = wfx.load_settings()
    default_out = saved.get("stitch") or wfx.dated_path(os.path.dirname(_default_output_path()))
    ap.add_argument("--host", default=saved.get("host") or DEF_HOST)
    ap.add_argument("--stitch", default=default_out)
    ap.add_argument("--interval", type=int, default=saved.get("interval") or DEF_INTERVAL)
    ap.add_argument("--autostart", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--exit-after", type=int, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args()

    root = tk.Tk()
    RecorderUI(root, args)
    root.mainloop()


if __name__ == "__main__":
    main()
