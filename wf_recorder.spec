# -*- mode: python ; coding: utf-8 -*-
# #WF-1/#WF-2: имя exe = wf-recorder-v<версия> (версия из единого _version.py).
import os
import importlib.util as _il
_s = _il.spec_from_file_location("_version", os.path.join(SPECPATH, "_version.py"))
_v = _il.module_from_spec(_s)
_s.loader.exec_module(_v)
_EXE_NAME = "wf-recorder-v" + _v.__version__


a = Analysis(
    ['wf_recorder_app.py'],
    pathex=['.'],
    binaries=[],
    datas=[('wf_recorder.ico', '.'), ('THIRD_PARTY_NOTICES.md', '.')],
    hiddenimports=['wf_pull_client', 'wf_safe', 'wf_extras', 'wf_chain', 'wf_v6', 'wf_ledger', '_version'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

# #WF-AV: onedir (без распаковки во %TEMP%), без UPX, с паспортом версии - меньше ложных срабатываний антивируса.
from PyInstaller.utils.win32.versioninfo import (VSVersionInfo, FixedFileInfo, StringFileInfo,
    StringTable, StringStruct, VarFileInfo, VarStruct)
_t = tuple(int(x) for x in (_v.__version__.split('.') + ['0'] * 4)[:4])
_VER = VSVersionInfo(ffi=FixedFileInfo(filevers=_t, prodvers=_t),
    kids=[StringFileInfo([StringTable('041904B0', [
        StringStruct('CompanyName', 'VibeEngineering-LLC'),
        StringStruct('FileDescription', 'wf-recorder: AtomSpectra waterfall recorder'),
        StringStruct('FileVersion', _v.__version__), StringStruct('ProductName', 'wf-recorder'),
        StringStruct('ProductVersion', _v.__version__), StringStruct('OriginalFilename', _EXE_NAME + '.exe')])]),
        VarFileInfo([VarStruct('Translation', [0x0419, 1200])])])

exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=_EXE_NAME, debug=False,
    bootloader_ignore_signals=False, strip=False, upx=False, console=False,
    icon='wf_recorder.ico', version=_VER, disable_windowed_traceback=False)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name=_EXE_NAME)
