# -*- mode: python ; coding: utf-8 -*-
# 精简版: 只含 paramiko + tkinter (标准库)
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = [
    'paramiko',
    'cryptography',
    'cryptography.hazmat.primitives.ciphers.algorithms',
    'cryptography.hazmat.backends',
    'nacl',
    'nacl.public',
    'bcrypt',
    'pycparser',
    'cffi',
    '_cffi_backend',
]
hiddenimports += collect_submodules('paramiko')
hiddenimports += collect_submodules('cryptography')


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # 精简版不需要
        'PIL', 'PIL.Image',
        'session_store',
        'compare_dirs',
        'pandas', 'numpy', 'psutil',
        'PyQt5', 'PyQt6', 'PySide2', 'PySide6',
        'matplotlib', 'scipy', 'skimage', 'imageio',
        'IPython', 'notebook',
    ],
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
    name='slim_tool',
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
