# -*- coding: utf-8 -*-
"""Вспомогательные функции и UI-вставка для wf-recorder (Windows, stdlib+tkinter)."""

import concurrent.futures
import ipaddress
import json
import os
import queue
import socket
import sys
import threading
import time
import urllib.request
import winreg
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

# --- Константы ---
SETTINGS_PATH = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "wf-recorder", "settings.json")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "wf-recorder"
LAN_NETS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
]


# --- Имена файлов ---
def dated_name(now=None):
    """Возвращает имя 'spectrogram DD-MM-YYYY HH-MM.aswf'."""
    if now is None:
        now = time.localtime()
    return f"spectrogram {now.tm_mday:02d}-{now.tm_mon:02d}-{now.tm_year} {now.tm_hour:02d}-{now.tm_min:02d}.aswf"


def dated_path(folder, now=None):
    """Путь folder/имя; при коллизии добавляет ' (2)', ' (3)' и т. д."""
    if now is None:
        now = time.localtime()
    name = dated_name(now)
    base, ext = os.path.splitext(name)
    path = os.path.join(folder, name)
    n = 2
    while os.path.exists(path):
        path = os.path.join(folder, f"{base} ({n}){ext}")
        n += 1
    return path


# --- Настройки ---
def load_settings():
    """Читает JSON-настройки; при любой ошибке возвращает {}."""
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return {}


def save_settings(host, stitch, interval):
    """Атомарно пишет настройки. True при успехе, False при OSError."""
    data = {"host": host, "stitch": stitch, "interval": int(interval)}
    try:
        d = os.path.dirname(SETTINGS_PATH)
        os.makedirs(d, exist_ok=True)
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, SETTINGS_PATH)
        return True
    except OSError:
        return False


# --- Поиск плат в сети ---
def local_ips():
    """Список локальных IPv4-адресов (без повторов)."""
    ips = []
    try:
        ips.extend(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.0.1", 9))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    seen, out = set(), []
    for ip in ips:
        if ip not in seen:
            seen.add(ip)
            out.append(ip)
    return out


def local_prefixes(ips):
    """Префиксы /24 (вид '192.168.1.') для IP, попадающих в LAN_NETS."""
    seen, out = set(), []
    for ip_str in ips:
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        for net in LAN_NETS:
            if ip in net:
                prefix = ".".join(ip_str.split(".")[:3]) + "."
                if prefix not in seen:
                    seen.add(prefix)
                    out.append(prefix)
                break
    return out


def probe(base_url, timeout=1.5):
    """True, если base_url отдаёт JSON с ключом seg_count или recording."""
    try:
        url = base_url + "/api/waterfall/status"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return isinstance(data, dict) and ("seg_count" in data or "recording" in data)
    except Exception:
        return False


def find_boards(prefixes=None, probe_fn=probe):
    """Параллельно опрашивает prefix+1..254; возвращает отсортированные URL."""
    if prefixes is None:
        prefixes = local_prefixes(local_ips())
    urls = []
    for p in prefixes:
        for n in range(1, 255):
            urls.append(f"http://{p}{n}")
    found = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=192) as ex:
        futs = {ex.submit(probe_fn, u): u for u in urls}
        for fut in concurrent.futures.as_completed(futs):
            try:
                if fut.result():
                    found.append(futs[fut])
            except Exception:
                pass

    def _ip_key(u):
        ip = u.split("://", 1)[1].split("/", 1)[0]
        return tuple(int(x) for x in ip.split("."))

    found.sort(key=_ip_key)
    return found


# --- Автозапуск (HKCU\...\Run) ---
def launch_command(app_script):
    """Командная строка автозапуска."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --autostart'
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return f'"{pythonw}" "{os.path.abspath(app_script)}" --autostart'


def autostart_enabled():
    """True, если запись RUN_NAME присутствует в ветке RUN_KEY."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
        return True
    except OSError:
        return False


def set_autostart(enabled, command=""):
    """Включает/выключает автозапуск. Удаление отсутствующего значения — не ошибка."""
    if enabled:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, command)
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, RUN_NAME)
        except OSError:
            pass


# --- Сохранение лога ---
def write_log(path, text):
    """Записывает text в файл (utf-8-sig)."""
    with open(path, "w", encoding="utf-8-sig") as f:
        f.write(text)


# --- Подключение к окну ---
def attach(ui, host_row, button_row, app_script):
    """Добавляет кнопки поиска/лога и чекбокс автозапуска."""

    # 1) Кнопка «Найти платы» + фоновый поиск
    search_btn = ttk.Button(host_row, text="Найти платы")
    search_btn.pack(side="left", padx=(8, 0))

    q = queue.Queue()
    busy = [False]

    def _do_search():
        if busy[0]:
            return
        busy[0] = True
        search_btn.config(state="disabled")
        ui._log_ui("поиск плат в сети…")

        def _bg():
            try:
                result = find_boards()
            except Exception:
                result = []
            q.put(result)

        threading.Thread(target=_bg, daemon=True).start()

        def _poll():
            try:
                result = q.get_nowait()
            except queue.Empty:
                ui.root.after(200, _poll)
                return
            busy[0] = False
            search_btn.config(state="normal")
            ui.host_box["values"] = result
            if result:
                ui._log_ui("найдены платы: " + ", ".join(result))
            else:
                ui._log_ui("платы не найдены")

        ui.root.after(200, _poll)

    search_btn.config(command=_do_search)

    # 2) Немедленный первичный поиск
    ui.root.after(100, _do_search)

    # 3) Кнопка «Сохранить лог…»
    def _save_log():
        text = ui.log.get("1.0", "end-1c")
        path = filedialog.asksaveasfilename(
            title="Сохранить лог",
            defaultextension=".txt",
            filetypes=[("Текст", "*.txt")],
            initialfile="wf-log " + time.strftime("%d-%m-%Y %H-%M") + ".txt",
        )
        if not path:
            return
        try:
            write_log(path, text)
            ui._log_ui("лог сохранён: " + path)
        except OSError as e:
            messagebox.showerror("Сохранить лог", str(e))

    save_btn = ttk.Button(button_row, text="Сохранить лог…")
    save_btn.pack(side="left")
    save_btn.config(command=_save_log)

    # 4) Чекбокс автозапуска
    row = ttk.Frame(button_row.master)
    row.pack(fill="x", after=button_row)

    var = tk.BooleanVar(value=autostart_enabled())

    def _toggle():
        try:
            set_autostart(var.get(), launch_command(app_script))
            ui._log_ui("автозапуск включён" if var.get() else "автозапуск выключен")
        except OSError as e:
            messagebox.showerror("Автозапуск", str(e))
            var.set(autostart_enabled())

    ttk.Checkbutton(row, text="Запускать запись при входе в Windows", variable=var, command=_toggle).pack(side="left")
    ui._autostart_var = var
