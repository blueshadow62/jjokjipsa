# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['C:/Users/USER/Documents/Vibe Coding/coolmsg-todo/app/main.py'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=['pystray._win32', 'PIL._tkinter_finder'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='Jjokjipsa',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='C:/Users/USER/Documents/Vibe Coding/coolmsg-todo/build/assets/version_info.txt',
    icon=['C:/Users/USER/Documents/Vibe Coding/coolmsg-todo/build/assets/jjokjipsa.ico'],
)
