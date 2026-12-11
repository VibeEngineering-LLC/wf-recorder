import json
import os
import time

import pytest

import wf_extras as wfx
import wf_recorder_app as app


def test_dated_name():
    now = time.struct_time((2026, 12, 11, 9, 5, 0, 4, 345, 0))
    assert wfx.dated_name(now) == "spectrogram 11-12-2026 09-05.aswf"


def test_dated_path_does_not_overwrite(tmp_path):
    now = time.struct_time((2026, 12, 11, 9, 5, 0, 4, 345, 0))
    p1 = wfx.dated_path(str(tmp_path), now)
    with open(p1, "wb") as f:
        f.write(b"x")
    p2 = wfx.dated_path(str(tmp_path), now)
    assert p2 != p1
    assert os.path.basename(p2) == "spectrogram 11-12-2026 09-05 (2).aswf"


def test_settings_roundtrip(tmp_path, monkeypatch):
    settings_path = str(tmp_path / "п" / "settings.json")
    monkeypatch.setattr(wfx, "SETTINGS_PATH", settings_path)
    assert wfx.load_settings() == {}
    assert wfx.save_settings("http://192.168.0.119", "C:\\x\\запись.aswf", 60) is True
    assert wfx.load_settings() == {
        "host": "http://192.168.0.119",
        "stitch": "C:\\x\\запись.aswf",
        "interval": 60,
    }


def test_broken_settings_file(tmp_path, monkeypatch):
    settings_path = str(tmp_path / "settings.json")
    monkeypatch.setattr(wfx, "SETTINGS_PATH", settings_path)
    with open(settings_path, "wb") as f:
        f.write(b"\x00\x00")
    assert wfx.load_settings() == {}


def test_find_boards_sorted_by_number():
    found = wfx.find_boards(
        ["192.168.0."],
        probe_fn=lambda u: u in ("http://192.168.0.146", "http://192.168.0.9", "http://192.168.0.119"),
    )
    assert found == ["http://192.168.0.9", "http://192.168.0.119", "http://192.168.0.146"]


def test_local_prefixes_only_lan():
    assert wfx.local_prefixes(
        ["192.168.0.5", "8.8.8.8", "127.0.0.1", "10.1.2.3", "192.168.0.7"]
    ) == ["192.168.0.", "10.1.2."]


def test_set_aside_keeps_all_data(tmp_path):
    base = str(tmp_path / "запись 1.aswf")
    files = [
        base,
        base + ".state.json",
        base + ".temps.csv",
        str(tmp_path / "запись 1__s16418.aswf"),
    ]
    outsider = str(tmp_path / "другая.aswf")

    payloads = []
    for i, path in enumerate(files):
        data = bytes([i + 1]) * (i + 3)  # unique content per file
        payloads.append(data)
        with open(path, "wb") as f:
            f.write(data)

    outsider_data = b"OUTSIDER"
    with open(outsider, "wb") as f:
        f.write(outsider_data)

    moved = app.set_aside_recording(base)

    assert len(moved) == 4
    assert os.path.exists(base) is False
    assert os.path.exists(outsider) is True
    assert {open(p, "rb").read() for p in moved} == set(payloads)


def test_launch_command_has_autostart_flag():
    cmd = wfx.launch_command("C:\\a b\\wf_recorder_app.py")
    assert "--autostart" in cmd
    assert '"C:\\a b\\wf_recorder_app.py"' in cmd
