# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = ['paramiko', 'cryptography', 'cryptography.hazmat.primitives.ciphers.algorithms', 'cryptography.hazmat.backends', 'nacl', 'nacl.public', 'bcrypt', 'pycparser', 'cffi', 'PIL', 'PIL.Image', '_cffi_backend', 'session_store', 'sqlite3', 'download_tabs', 'pymysql', 'pymysql.charset', 'pymysql.connections']
hiddenimports += collect_submodules('paramiko')
hiddenimports += collect_submodules('cryptography')
hiddenimports += collect_submodules('pymysql')


a = Analysis(
    ['file_compare_tool.py'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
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
    name='file_compare_tool',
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
)
