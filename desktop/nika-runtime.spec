import os

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

DESKTOP_DIR = os.path.abspath(SPECPATH)
REPO_DIR = os.path.dirname(DESKTOP_DIR)

datas = [
    (os.path.join(REPO_DIR, "specialists"), "specialists"),
    (os.path.join(REPO_DIR, "skills"), "skills"),
]
datas += collect_data_files("nika")
hiddenimports = collect_submodules("nika") + collect_submodules("nextloop")

a = Analysis(
    [os.path.join(DESKTOP_DIR, "runtime.py")],
    pathex=[os.path.join(REPO_DIR, "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="nika-runtime",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="nika-runtime",
)
