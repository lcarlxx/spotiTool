# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build spec for SpotiTool v2.0.

Builds TWO executables from the same codebase:

  dist/SpotiTool.exe       — the desktop GUI app (no console window)
  dist/spotitool-cli.exe   — the CLI tool (console output, for scripting)

Build with:
    pyinstaller spotiTool.spec --noconfirm

Both are single-file executables. User data (accounts, Spotify token cache)
is stored in a `user_data` folder next to the executable, so the app can be
moved anywhere and still keep its settings.
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

PROJECT_ROOT = Path(SPECPATH).resolve()
PACKAGE_DIR = PROJECT_ROOT / "spotifyProject"

# ── Bundled data files & native binaries ──────────────────────────────────────
datas = []
binaries = []
hiddenimports = []

# CustomTkinter ships themes + fonts as data files
try:
    datas += collect_data_files("customtkinter")
except Exception:
    pass

# Brand logo & multi-size Windows icon assets (loaded from RESOURCE_DIR / "assets")
assets_dir = PACKAGE_DIR / "assets"
if assets_dir.is_dir():
    for asset in sorted(assets_dir.iterdir()):
        if asset.is_file():
            datas.append((str(asset), "spotifyProject/assets"))

_app_icon_path = assets_dir / "spotitool.ico"
APP_ICON = str(_app_icon_path) if _app_icon_path.is_file() else None

# Packages with dynamic plugins, native PortAudio/Rust/FFmpeg/Node binaries, or runtime data
for pkg in (
    "yt_dlp",
    "yt_dlp_ejs",
    "pytubefix",
    "ytmusicapi",
    "nodejs_wheel",
    "sounddevice",
    "_sounddevice_data",
    "shazamio",
    "shazamio_core",
    "imageio_ffmpeg",
):
    try:
        _d, _b, _h = collect_all(pkg)
        datas += _d
        binaries += _b
        hiddenimports += _h
    except Exception:
        pass

# ── Hidden imports ────────────────────────────────────────────────────────────
for package in ("mutagen", "spotipy", "PIL", "spotifyProject"):
    try:
        hiddenimports += collect_submodules(package)
    except Exception:
        pass

hiddenimports += [
    "spotifyProject",
    "spotifyProject.cli",
    "spotifyProject.config",
    "spotifyProject.logging_setup",
    "spotifyProject.auth",
    "spotifyProject.homepage",
    "spotifyProject.main",
    "spotifyProject.theme",
    "spotifyProject.audio_capture",
    "spotifyProject.ui_helpers",
    "spotifyProject.music_recognition",
    "spotifyProject.spotify_auth",
    "spotifyProject.spotify_downloader",
    "spotifyProject.spotify_stats",
    "tkinter",
    "tkinter.messagebox",
    "tkinter.filedialog",
]
hiddenimports = list(dict.fromkeys(hiddenimports))

# Exclude heavy/unused libraries to keep the bundle smaller
excludes = [
    "matplotlib", "pandas", "scipy",
    "PyQt5", "PyQt6", "PySide2", "PySide6", "wx", "IPython", "pytest",
    "setuptools._distutils",
]

block_cipher = None


def make_analysis(entry_script: str) -> Analysis:
    return Analysis(
        [str(PROJECT_ROOT / entry_script)],
        pathex=[str(PROJECT_ROOT)],
        binaries=binaries,
        datas=datas,
        hiddenimports=hiddenimports,
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[],
        excludes=excludes,
        noarchive=False,
        cipher=block_cipher,
    )


# ── GUI build (windowed) ──────────────────────────────────────────────────────
gui_analysis = make_analysis("run.py")
gui_pyz = PYZ(gui_analysis.pure, gui_analysis.zipped_data, cipher=block_cipher)

gui_exe = EXE(
    gui_pyz,
    gui_analysis.scripts,
    gui_analysis.binaries,
    gui_analysis.zipfiles,
    gui_analysis.datas,
    [],
    name="SpotiTool",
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
    icon=APP_ICON,
)

# ── CLI build (console) ───────────────────────────────────────────────────────
cli_analysis = make_analysis("run_cli.py")
cli_pyz = PYZ(cli_analysis.pure, cli_analysis.zipped_data, cipher=block_cipher)

cli_exe = EXE(
    cli_pyz,
    cli_analysis.scripts,
    cli_analysis.binaries,
    cli_analysis.zipfiles,
    cli_analysis.datas,
    [],
    name="spotitool-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=APP_ICON,
)
