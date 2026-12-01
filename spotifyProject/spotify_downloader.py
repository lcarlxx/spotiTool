from __future__ import annotations

import base64
import glob
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Callable

import customtkinter as ctk
import requests
import spotipy
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TIT2, TPE1, TPOS, TRCK
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE
from PIL import Image
from yt_dlp import YoutubeDL

try:
    from pytubefix import Search as PyTubeSearch, YouTube as PyTubeYouTube
except Exception:  # pragma: no cover - optional fallback
    PyTubeSearch = None  # type: ignore[assignment]
    PyTubeYouTube = None  # type: ignore[assignment]

try:
    from ytmusicapi import YTMusic
except Exception:  # pragma: no cover - optional fallback
    YTMusic = None  # type: ignore[assignment]

_ORIG_YTDL = YoutubeDL

from . import theme
from .config import (
    BASE_DIR,
    DEFAULT_DOWNLOADS_FOLDER_NAME,
    PROJECT_ROOT,
    RESOURCE_DIR,
    get_temp_dir,
    resolve_download_dir,
    set_configured_download_dir,
)
from .spotify_auth import get_public_spotify_client, parse_spotify_resource
from .ui_helpers import (
    UiDispatcher,
    attach_entry_context_menu,
    bind_escape_navigation,
    get_clipboard_text,
    validate_spotify_link,
)

logger = logging.getLogger(__name__)

_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_MIN_AUDIO_BYTES = 1024
_DEEZER_SESSION = requests.Session()
_DEEZER_SESSION.headers.update({
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json",
})

DEFAULT_OUTPUT_FOLDER_NAME = DEFAULT_DOWNLOADS_FOLDER_NAME

FORMAT_OPTIONS = [
    "FLAC (Lossless)",
    "MP3",
    "M4A / AAC",
    "WAV",
    "Opus (.opus)",
    "OGG Vorbis (.ogg)",
]

BITRATE_OPTIONS = [
    "128 kbps  –  Compact  (~1 MB / min)",
    "192 kbps  –  Balanced quality  (~1.4 MB / min)",
    "256 kbps  –  Streaming quality  (~2 MB / min)",
    "320 kbps  –  Maximum quality  (~2.4 MB / min)",
]

EXISTING_POLICY_LABELS = {
    "Auto-rename  (Song (1).ext)": "auto_rename",
    "Overwrite existing file": "overwrite",
    "Skip existing file": "skip",
}


class DownloadCancelledError(Exception):
    """Raised when the user cancels an active download or transcode."""


class FFmpegMissingError(RuntimeError):
    """Raised when FFmpeg cannot be located on the system or in bundled packages."""


def find_ffmpeg() -> str | None:
    """Locate an executable ``ffmpeg`` binary from env, bundle, PATH, WinGet, or imageio-ffmpeg."""
    env_loc = (os.getenv("SPOTITOOL_FFMPEG_LOCATION") or "").strip()
    if env_loc:
        p = Path(env_loc)
        if p.is_file():
            return str(p)
        exe = p / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if exe.is_file():
            return str(exe)

    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    for folder in (BASE_DIR, RESOURCE_DIR, PROJECT_ROOT, BASE_DIR / "bin", PROJECT_ROOT / "bin"):
        cand = folder / exe_name
        if cand.is_file():
            return str(cand)

    on_path = shutil.which("ffmpeg")
    if on_path:
        return on_path

    if os.name == "nt":
        home = Path.home()
        local_app = Path(os.getenv("LOCALAPPDATA") or (home / "AppData" / "Local"))
        patterns = [
            str(home / "Documents" / "ffmpeg*" / "bin" / "ffmpeg.exe"),
            str(home / "Downloads" / "ffmpeg*" / "bin" / "ffmpeg.exe"),
            str(local_app / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"),
            str(local_app / "Microsoft" / "WinGet" / "Packages" / "*ffmpeg*" / "**" / "ffmpeg.exe"),
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\ProgramData\chocolatey\bin\ffmpeg.exe",
            str(home / "scoop" / "shims" / "ffmpeg.exe"),
        ]
        for pat in patterns:
            try:
                hits = glob.glob(pat, recursive=True)
                for hit in hits:
                    if os.path.isfile(hit):
                        return hit
            except OSError:
                continue

    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]

        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and os.path.isfile(bundled):
            return bundled
    except Exception:
        pass

    return None


def require_ffmpeg() -> str:
    """Return path to ``ffmpeg`` or raise ``FFmpegMissingError`` with clear setup instructions."""
    ffmpeg_path = find_ffmpeg()
    if ffmpeg_path:
        return ffmpeg_path
    msg = (
        "FFmpeg was not found on your system.\n\n"
        "SpotiTool requires FFmpeg to convert audio into MP3, FLAC, M4A, WAV, OGG, and Opus.\n"
        "Fix by running one of:\n"
        "  • winget install Gyan.FFmpeg\n"
        "  • pip install imageio-ffmpeg\n"
        "Or set SPOTITOOL_FFMPEG_LOCATION to the folder containing ffmpeg.exe."
    )
    logger.error("FFmpeg missing: %s", msg.replace("\n", " "))
    raise FFmpegMissingError(msg)


def _detect_js_runtimes() -> dict[str, dict]:
    """Detect installed JS runtimes (node, bun, deno, or bundled nodejs_wheel) for yt-dlp."""
    runtimes: dict[str, dict] = {}
    for rt in ("deno", "node", "bun"):
        path = shutil.which(rt)
        if not path and os.name == "nt" and rt == "bun":
            cand = Path.home() / ".bun" / "bin" / "bun.exe"
            if cand.is_file():
                path = str(cand)
        if path:
            runtimes[rt] = {"path": path}
    if "node" not in runtimes:
        try:
            import nodejs_wheel.executable as _nwe  # type: ignore[import-not-found]

            root_dir = Path(getattr(_nwe, "ROOT_DIR", ""))
            for rel in ("node.exe", "bin/node.exe", "bin/node", "node"):
                cand = root_dir / rel
                if cand.is_file():
                    runtimes["node"] = {"path": str(cand)}
                    break
        except Exception:
            pass
    return runtimes


class ConversionTool:
    def __init__(self, root, sp: spotipy.Spotify, on_back=None):
        self.root = root
        self.sp = sp
        self._on_back = on_back
        self.downloading = False
        self._closed = False
        self._pending_url: str | None = None
        self._cancel_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._ui = UiDispatcher(self.root)

        self.root.title("SpotiTool — Audio Downloader")
        self.root.geometry("720x660")
        self.root.configure(fg_color=theme.BG_APP)
        self.root.resizable(True, True)
        self.root.minsize(640, 620)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        theme.apply_window_icon(self.root)
        bind_escape_navigation(self.root, self.go_back_to_home)

        self.build_ui()

    def go_back_to_home(self):
        if callable(self._on_back):
            self._on_back()
        else:
            self.close()

    def close(self):
        self._closed = True
        self.downloading = False
        self._cancel_event.set()
        self._ui.close()
        try:
            if self.root.winfo_exists():
                self.root.destroy()
        except Exception:
            pass

    def build_ui(self):
        # Clean Top Bar
        topbar = ctk.CTkFrame(self.root, fg_color=theme.BG_SURFACE, corner_radius=0)
        topbar.pack(fill="x")

        header_row = ctk.CTkFrame(topbar, fg_color="transparent")
        header_row.pack(fill="x", padx=theme.SPACE_LG, pady=12)

        header_left = ctk.CTkFrame(header_row, fg_color="transparent")
        header_left.pack(side="left")

        back_ic = theme.get_icon("arrow_left", size=theme.ICON_SIZE)
        self.back_btn = ctk.CTkButton(
            header_left,
            text="Back",
            image=back_ic,
            compound="left",
            font=theme.font_caption(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=76,
            height=32,
            corner_radius=theme.RADIUS_SM,
            command=self.go_back_to_home,
        )
        self.back_btn.pack(side="left", padx=(0, theme.SPACE_MD))

        title_stack = ctk.CTkFrame(header_left, fg_color="transparent")
        title_stack.pack(side="left")
        ctk.CTkLabel(
            title_stack,
            text="Audio Downloader",
            font=theme.font_title(),
            text_color=theme.TEXT_PRIMARY,
        ).pack(anchor="w")

        ffmpeg_path = find_ffmpeg()
        sub_text = (
            "FLAC, MP3, M4A, WAV, Opus, and OGG with metadata and cover art"
            if ffmpeg_path
            else "FFmpeg not detected — install FFmpeg before downloading"
        )
        sub_color = theme.TEXT_SECONDARY if ffmpeg_path else theme.WARNING
        self.subtitle_label = ctk.CTkLabel(
            title_stack,
            text=sub_text,
            font=theme.font_caption(),
            text_color=sub_color,
        )
        self.subtitle_label.pack(anchor="w")

        folder_ic = theme.get_icon("folder", size=theme.ICON_SIZE)
        ctk.CTkButton(
            header_row,
            text="Output folder",
            image=folder_ic,
            compound="left",
            font=theme.font_caption(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=124,
            height=32,
            corner_radius=theme.RADIUS_SM,
            command=self.open_output_folder,
        ).pack(side="right")

        theme.make_divider(self.root).pack(fill="x")

        container = ctk.CTkFrame(self.root, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=theme.SPACE_LG, pady=theme.SPACE_MD)

        # Unified Workspace Surface (hairline dividers replace boxed card stack)
        panel = ctk.CTkFrame(
            container,
            fg_color=theme.BG_SURFACE,
            corner_radius=theme.RADIUS_MD,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
        )
        panel.pack(fill="both", expand=True)

        # Section 1: Spotify link
        link_section = ctk.CTkFrame(panel, fg_color="transparent")
        link_section.pack(fill="x", padx=20, pady=(theme.SPACE_MD, theme.SPACE_MD))

        ctk.CTkLabel(
            link_section,
            text="Spotify link",
            font=theme.font_section(),
            text_color=theme.TEXT_PRIMARY,
        ).pack(anchor="w", pady=(0, theme.SPACE_SM))

        link_row = ctk.CTkFrame(link_section, fg_color="transparent")
        link_row.pack(fill="x")

        self.url_var = ctk.StringVar()
        self.url_entry = ctk.CTkEntry(
            link_row,
            textvariable=self.url_var,
            placeholder_text="https://open.spotify.com/track/…",
            font=theme.font_body(),
            height=40,
            corner_radius=theme.RADIUS_SM,
            fg_color=theme.BG_INPUT,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
            text_color=theme.TEXT_PRIMARY,
        )
        self.url_entry.pack(side="left", fill="x", expand=True, padx=(0, theme.SPACE_SM))
        self.url_entry.bind("<Return>", lambda _e: self.start_download())
        attach_entry_context_menu(
            self.url_entry, trim_on_paste=True, on_change=self._on_url_entry_change
        )

        paste_ic = theme.get_icon("paste", size=theme.ICON_SIZE)
        ctk.CTkButton(
            link_row,
            text="Paste",
            image=paste_ic,
            compound="left",
            font=theme.font_body(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=92,
            height=40,
            corner_radius=theme.RADIUS_SM,
            command=self.paste_from_clipboard,
        ).pack(side="left")

        self.link_display = ctk.CTkLabel(
            link_section,
            text="Paste a track, album, or playlist URL (right-click, Ctrl+V, or Shift+Insert).",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
            wraplength=620,
            anchor="w",
        )
        self.link_display.pack(anchor="w", pady=(theme.SPACE_SM, 0))

        theme.make_divider(panel).pack(fill="x", padx=20)

        # Section 2: Output settings
        settings_section = ctk.CTkFrame(panel, fg_color="transparent")
        settings_section.pack(fill="x", padx=20, pady=(theme.SPACE_MD, theme.SPACE_MD))

        ctk.CTkLabel(
            settings_section,
            text="Output",
            font=theme.font_section(),
            text_color=theme.TEXT_PRIMARY,
        ).pack(anchor="w", pady=(0, theme.SPACE_SM))

        combo_style = dict(
            font=theme.font_body(),
            height=36,
            corner_radius=theme.RADIUS_SM,
            fg_color=theme.BG_INPUT,
            border_color=theme.BORDER_SUBTLE,
            button_color=theme.BTN_SECONDARY,
            button_hover_color=theme.BTN_SECONDARY_HOVER,
            dropdown_fg_color=theme.BG_SURFACE,
            text_color=theme.TEXT_PRIMARY,
        )

        # Output Format Row
        self.format_frame = ctk.CTkFrame(settings_section, fg_color="transparent")
        self.format_frame.pack(fill="x", pady=theme.SPACE_XS)

        ctk.CTkLabel(
            self.format_frame,
            text="Format",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
            width=116,
            anchor="w",
        ).pack(side="left")

        self.format_var = ctk.StringVar(value="FLAC (Lossless)")
        self.format_dropdown = ctk.CTkComboBox(
            self.format_frame,
            variable=self.format_var,
            values=FORMAT_OPTIONS,
            width=360,
            command=self.on_format_change,
            **combo_style,
        )
        self.format_dropdown.pack(side="left", fill="x", expand=True)

        # Lossy Bitrate Row (shown dynamically for MP3 / M4A / Opus / OGG)
        self.bitrate_frame = ctk.CTkFrame(settings_section, fg_color="transparent")
        self.bitrate_label = ctk.CTkLabel(
            self.bitrate_frame,
            text="Bitrate",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
            width=116,
            anchor="w",
        )
        self.bitrate_var = ctk.StringVar(value=BITRATE_OPTIONS[-1])
        self.bitrate_dropdown = ctk.CTkComboBox(
            self.bitrate_frame,
            variable=self.bitrate_var,
            values=BITRATE_OPTIONS,
            width=360,
            **combo_style,
        )
        self.bitrate_frame.pack_forget()

        # Existing-file conflict policy Row
        self.policy_frame = ctk.CTkFrame(settings_section, fg_color="transparent")
        self.policy_frame.pack(fill="x", pady=theme.SPACE_XS)

        ctk.CTkLabel(
            self.policy_frame,
            text="If file exists",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
            width=116,
            anchor="w",
        ).pack(side="left")

        self.policy_var = ctk.StringVar(value=next(iter(EXISTING_POLICY_LABELS.keys())))
        self.policy_dropdown = ctk.CTkComboBox(
            self.policy_frame,
            variable=self.policy_var,
            values=list(EXISTING_POLICY_LABELS.keys()),
            width=360,
            **combo_style,
        )
        self.policy_dropdown.pack(side="left", fill="x", expand=True)

        # Save Location Row (anchored to project/exe dir, user-changeable & persisted)
        self.folder_frame = ctk.CTkFrame(settings_section, fg_color="transparent")
        self.folder_frame.pack(fill="x", pady=(theme.SPACE_SM, 0))

        ctk.CTkLabel(
            self.folder_frame,
            text="Save folder",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
            width=116,
            anchor="w",
        ).pack(side="left")

        resolved_dir, fallback_notice = self._resolve_output_dir_safe()
        self._dir_notice = fallback_notice
        self.output_dir_label = ctk.CTkLabel(
            self.folder_frame,
            text=str(resolved_dir),
            font=theme.font_caption(),
            text_color=theme.TEXT_PRIMARY,
            anchor="w",
        )
        self.output_dir_label.pack(side="left", fill="x", expand=True, padx=(0, theme.SPACE_SM))

        self.change_folder_btn = ctk.CTkButton(
            self.folder_frame,
            text="Change…",
            font=theme.font_caption(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=84,
            height=32,
            corner_radius=theme.RADIUS_SM,
            command=self.change_output_folder,
        )
        self.change_folder_btn.pack(side="right")

        self.folder_notice_label = ctk.CTkLabel(
            settings_section,
            text=fallback_notice or "",
            font=theme.font_caption(),
            text_color=theme.WARNING,
            wraplength=620,
            anchor="w",
            justify="left",
        )
        if fallback_notice:
            self.folder_notice_label.pack(anchor="w", pady=(theme.SPACE_SM, 0))

        theme.make_divider(panel).pack(fill="x", padx=20)

        # Section 3: Progress & Actions
        progress_section = ctk.CTkFrame(panel, fg_color="transparent")
        progress_section.pack(fill="both", expand=True, padx=20, pady=(theme.SPACE_MD, 20))

        self.status_label = ctk.CTkLabel(
            progress_section,
            text="Paste a Spotify link to begin.",
            font=theme.font_body_bold(),
            text_color=theme.TEXT_PRIMARY,
            wraplength=620,
            anchor="w",
        )
        self.status_label.pack(anchor="w", pady=(0, theme.SPACE_XS))

        self.track_label = ctk.CTkLabel(
            progress_section,
            text="",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
            wraplength=620,
            anchor="w",
        )
        self.track_label.pack(anchor="w", pady=(0, 12))

        self.progress = ctk.CTkProgressBar(
            progress_section,
            orientation="horizontal",
            height=6,
            corner_radius=3,
            progress_color=theme.ACCENT,
            fg_color=theme.BG_CARD,
        )
        self.progress.set(0)
        self.progress.pack(fill="x", pady=(0, theme.SPACE_MD))

        btn_row = ctk.CTkFrame(progress_section, fg_color="transparent")
        btn_row.pack(anchor="w")

        play_ic = theme.get_icon(
            "play", size=theme.ICON_SIZE, light_color="#FFFFFF", dark_color="#06140B"
        )
        stop_ic = theme.get_icon(
            "stop", size=theme.ICON_SIZE, light_color="#FFFFFF", dark_color="#FFFFFF"
        )

        self.start_btn = ctk.CTkButton(
            btn_row,
            text="Start download",
            image=play_ic,
            compound="left",
            font=theme.font_body_bold(),
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.TEXT_ON_ACCENT,
            width=176,
            height=40,
            corner_radius=theme.RADIUS_SM,
            command=self.start_download,
        )
        self.start_btn.pack(side="left", padx=(0, theme.SPACE_SM))

        self.stop_btn = ctk.CTkButton(
            btn_row,
            text="Cancel",
            image=stop_ic,
            compound="left",
            font=theme.font_body(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.DANGER_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=108,
            height=40,
            corner_radius=theme.RADIUS_SM,
            command=self.stop_download,
            state="disabled",
        )
        self.stop_btn.pack(side="left")

    def on_format_change(self, selected_value=None):
        selected = str(selected_value or self.format_dropdown.get() or "").lower()
        fmt = _extension_for(selected)
        if fmt in ("mp3", "m4a", "opus", "ogg"):
            labels = {
                "mp3": "MP3 bitrate",
                "m4a": "AAC bitrate",
                "opus": "Opus bitrate",
                "ogg": "OGG bitrate",
            }
            self.bitrate_label.configure(text=labels[fmt])
            self.bitrate_label.pack(side="left")
            self.bitrate_dropdown.pack(side="left", fill="x", expand=True)
            self.bitrate_frame.pack(after=self.format_frame, fill="x", pady=theme.SPACE_XS)
        else:
            self.bitrate_frame.pack_forget()
            self.bitrate_label.pack_forget()
            self.bitrate_dropdown.pack_forget()

    def _on_url_entry_change(self, raw_value: str | None = None):
        text = (raw_value if raw_value is not None else self.url_entry.get()).strip()
        if not text:
            self._pending_url = None
            self.link_display.configure(
                text="Paste a track, album, or playlist URL (right-click, Ctrl+V, or Shift+Insert).",
                text_color=theme.TEXT_SECONDARY,
            )
            return
        ok, msg, _ = validate_spotify_link(
            text, allowed_kinds=("track", "album", "playlist"), default_type=None
        )
        if ok:
            self._pending_url = text
            self.link_display.configure(text=msg, text_color=theme.SUCCESS)
        else:
            self._pending_url = None
            self.link_display.configure(text=msg, text_color=theme.WARNING)

    def paste_from_clipboard(self):
        clip = get_clipboard_text(self.root, trim=True)
        if not clip:
            self.link_display.configure(
                text="Clipboard is empty — copy a Spotify link first.",
                text_color=theme.WARNING,
            )
            return
        self.url_entry.delete(0, "end")
        self.url_entry.insert(0, clip)
        self._on_url_entry_change(clip)

    def open_link_popup(self):
        popup = ctk.CTkToplevel(self.root)
        popup.title("Paste Spotify Link")
        popup.geometry("460x220")
        popup.configure(fg_color=theme.BG_SURFACE)
        popup.transient(self.root)
        theme.apply_window_icon(popup)
        popup.grab_set()

        ctk.CTkLabel(
            popup,
            text="Paste Spotify Link",
            font=theme.font_section(),
            text_color=theme.TEXT_PRIMARY,
        ).pack(pady=(18, 4))
        ctk.CTkLabel(
            popup,
            text="Playlist, Album, or Track URL",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack()

        url_var = ctk.StringVar(value=self.url_entry.get())
        entry = ctk.CTkEntry(
            popup,
            textvariable=url_var,
            font=theme.font_body(),
            width=410,
            height=38,
            corner_radius=theme.RADIUS_SM,
            fg_color=theme.BG_INPUT,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
            text_color=theme.TEXT_PRIMARY,
        )
        entry.pack(pady=10, padx=20)
        entry.focus_set()
        attach_entry_context_menu(entry, trim_on_paste=True)

        def confirm():
            url = url_var.get().strip()
            if not url:
                popup.destroy()
                return
            ok, msg, _ = validate_spotify_link(
                url, allowed_kinds=("track", "album", "playlist"), default_type=None
            )
            if not ok:
                messagebox.showerror("Invalid Link", msg, parent=popup)
                return
            self.url_entry.delete(0, "end")
            self.url_entry.insert(0, url)
            self._on_url_entry_change(url)
            popup.destroy()

        btn_frame = ctk.CTkFrame(popup, fg_color="transparent")
        btn_frame.pack(pady=6)
        ctk.CTkButton(
            btn_frame,
            text="Confirm",
            font=theme.font_body_bold(),
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.TEXT_ON_ACCENT,
            width=120,
            height=36,
            corner_radius=theme.RADIUS_SM,
            command=confirm,
        ).pack(side="left", padx=6)
        ctk.CTkButton(
            btn_frame,
            text="Cancel",
            font=theme.font_body(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=110,
            height=36,
            corner_radius=theme.RADIUS_SM,
            command=popup.destroy,
        ).pack(side="left", padx=6)

        popup.bind("<Return>", lambda _e: confirm())
        popup.bind("<Escape>", lambda _e: (popup.destroy(), "break")[1])

    # Helpers

    def sanitize_filename(self, name: str) -> str:
        return sanitize_filename(name)

    def _resolve_output_dir_safe(self) -> tuple[str, str | None]:
        try:
            path, notice = resolve_download_dir()
            return str(path), notice
        except Exception as exc:
            fallback = str(Path.home() / "Downloads" / DEFAULT_OUTPUT_FOLDER_NAME)
            return fallback, f"Using fallback folder '{fallback}' ({exc})."

    def _default_output_dir(self) -> str:
        path, notice = resolve_download_dir()
        if notice and hasattr(self, "folder_notice_label"):
            self.safe_after(lambda n=notice: self._show_folder_notice(n))
        return str(path)

    def _show_folder_notice(self, notice: str | None) -> None:
        if self._closed or not hasattr(self, "folder_notice_label"):
            return
        if not self.folder_notice_label.winfo_exists():
            return
        if notice:
            self.folder_notice_label.configure(text=notice)
            if not self.folder_notice_label.winfo_manager():
                self.folder_notice_label.pack(anchor="w", padx=18, pady=(0, 10))
        else:
            self.folder_notice_label.configure(text="")
            if self.folder_notice_label.winfo_manager():
                self.folder_notice_label.pack_forget()

    def change_output_folder(self):
        current_dir, _ = self._resolve_output_dir_safe()
        chosen = filedialog.askdirectory(
            title="Select Download Folder",
            initialdir=current_dir if os.path.isdir(current_dir) else str(Path.home()),
            parent=self.root,
        )
        if not chosen:
            return
        try:
            resolved, notice = resolve_download_dir(override=chosen)
        except Exception as exc:
            messagebox.showerror(
                "Folder Not Writable",
                f"SpotiTool cannot write files to:\n{chosen}\n\nPlease pick another folder.",
                parent=self.root,
            )
            logger.warning("User selected unwritable folder '%s': %s", chosen, exc)
            return

        if notice:
            messagebox.showwarning(
                "Folder Not Writable",
                f"SpotiTool cannot write to '{chosen}'.\n\n{notice}",
                parent=self.root,
            )
            return

        set_configured_download_dir(resolved)
        if hasattr(self, "output_dir_label") and self.output_dir_label.winfo_exists():
            self.output_dir_label.configure(text=str(resolved))
        self._show_folder_notice(None)

    def open_output_folder(self):
        try:
            output_dir = self._default_output_dir()
            os.makedirs(output_dir, exist_ok=True)
            if os.name == "nt":
                os.startfile(output_dir)  # noqa: S606 launching Explorer is intended
            elif sys.platform == "darwin":
                subprocess.run(["open", output_dir], check=False)
            else:
                subprocess.run(["xdg-open", output_dir], check=False)
        except PermissionError as exc:
            logger.warning("Permission denied opening output folder: %s", exc)
            messagebox.showerror(
                "Cannot Open Folder",
                "SpotiTool doesn't have permission to access the current download folder.\n\n"
                "Click 'Change…' next to Save Folder to pick a writable folder (such as Music or Downloads).",
                parent=self.root,
            )
        except Exception as exc:
            logger.warning("Could not open folder: %s", exc)
            messagebox.showerror(
                "Cannot Open Folder",
                f"Unable to open the download folder in your file manager.\n\nDetails: {exc}",
                parent=self.root,
            )

    # Download control

    def start_download(self):
        if self.downloading or (self._worker_thread is not None and self._worker_thread.is_alive()):
            messagebox.showwarning("Busy", "Download already in progress.")
            return
        candidate = (
            (self.url_entry.get() if hasattr(self, "url_entry") else "")
            or (self._pending_url or "")
        ).strip()
        if not candidate:
            messagebox.showwarning(
                "No Link", "Paste a Spotify track, album, or playlist link first."
            )
            return
        ok, msg, _ = validate_spotify_link(
            candidate, allowed_kinds=("track", "album", "playlist"), default_type=None
        )
        if not ok:
            if hasattr(self, "link_display") and self.link_display.winfo_exists():
                self.link_display.configure(text=msg, text_color=theme.DANGER)
            messagebox.showerror("Invalid Link", msg)
            return

        # Check FFmpeg upfront on the UI thread for instant, clear feedback
        try:
            require_ffmpeg()
        except FFmpegMissingError as exc:
            self.update_status("FFmpeg is missing — cannot convert audio.", kind="error")
            messagebox.showerror("FFmpeg Required", str(exc))
            return

        # Snapshot widget selections on the main thread (never touch Tk widgets off-thread)
        selected_fmt = self._selected_format()
        selected_br = self._selected_bitrate()
        selected_policy = self._selected_policy()
        self._pending_url = candidate

        # Reset all run state cleanly before starting
        self._cancel_event = threading.Event()
        self.downloading = True
        self._set_controls_busy(True)
        self.progress.set(0)
        self.status_label.configure(text="Starting download…", text_color=theme.TEXT_PRIMARY)
        self.track_label.configure(text="")

        cancel_ev = self._cancel_event
        self._worker_thread = threading.Thread(
            target=self.download_collection,
            args=(candidate, selected_fmt, selected_br, cancel_ev, selected_policy),
            daemon=True,
        )
        self._worker_thread.start()

    def stop_download(self):
        """Immediately cancel the active download and transcoding subprocess."""
        self.downloading = False
        self._cancel_event.set()
        self.update_status("Cancelling download…", kind="warning")

    def _set_controls_busy(self, busy: bool):
        if self._closed or not self.root.winfo_exists():
            return
        ctrl_state = "disabled" if busy else "normal"
        if self.start_btn.winfo_exists():
            self.start_btn.configure(
                state="disabled" if busy else "normal",
                text="Downloading…" if busy else "Start download",
            )
        if self.stop_btn.winfo_exists():
            self.stop_btn.configure(
                state="normal" if busy else "disabled",
                fg_color=theme.DANGER if busy else theme.BTN_SECONDARY,
                text_color="#FFFFFF" if busy else theme.TEXT_PRIMARY,
            )
        for widget_name in (
            "format_dropdown",
            "bitrate_dropdown",
            "policy_dropdown",
            "url_entry",
            "change_folder_btn",
        ):
            widget = getattr(self, widget_name, None)
            if widget is not None and widget.winfo_exists():
                widget.configure(state=ctrl_state)

    def _reset_buttons(self):
        self._worker_thread = None
        self._set_controls_busy(False)

    # Spotify metadata fetching

    def get_playlist_tracks(self, url: str):
        return get_playlist_tracks(self.sp, url)

    def build_search_query(self, track: dict) -> str:
        return build_search_query(track)

    def download_collection(
        self,
        url: str,
        format_selected: str | None = None,
        bitrate: str | None = None,
        cancel_event: threading.Event | None = None,
        existing_policy: str = "auto_rename",
    ):
        fmt = format_selected or "flac"
        br = bitrate or "320"
        cancel_ev = cancel_event or self._cancel_event

        try:
            self.update_status("Fetching Spotify metadata…")
            playlist_name, tracks = self.get_playlist_tracks(url)
            total = len(tracks)

            if total == 0:
                self.downloading = False
                self.update_status("No downloadable tracks found.", kind="warning")
                self.safe_after(
                    lambda: messagebox.showwarning(
                        "Empty",
                        "No downloadable tracks found.\n\n"
                        "The playlist/album may contain only local files or podcast episodes.",
                    )
                )
                return

            base_output = self._default_output_dir()
            os.makedirs(base_output, exist_ok=True)

            if _is_collection_url(url) or total > 1:
                output_dir = os.path.join(base_output, self.sanitize_filename(playlist_name))
                os.makedirs(output_dir, exist_ok=True)
            else:
                output_dir = base_output

            success, failed, skipped = 0, 0, 0
            failure_reasons: list[str] = []
            used_names: set[str] = set()
            stopped_early = False

            for i, track in enumerate(tracks):
                if not self.downloading or self._closed or cancel_ev.is_set():
                    stopped_early = True
                    break

                track_title = f"{track['name']} — {track['artist']}"
                self.update_track(f"Track {i + 1} of {total}: {track_title}")

                def on_stage_progress(frac: float, stage_text: str, idx: int = i):
                    overall = ((idx + max(0.0, min(1.0, frac))) / total) * 100.0
                    self.update_progress(overall)
                    self.update_status(stage_text)

                try:
                    _enrich_track_metadata(self.sp, track)
                    query = self.build_search_query(track)
                    result = download_single_track(
                        query,
                        track,
                        output_dir,
                        format_selected=fmt,
                        bitrate=br,
                        used_basenames=used_names,
                        cancel_event=cancel_ev,
                        stage_callback=on_stage_progress,
                        existing_policy=existing_policy,
                    )
                    if result == "skipped":
                        skipped += 1
                    else:
                        success += 1
                except DownloadCancelledError:
                    stopped_early = True
                    break
                except FFmpegMissingError:
                    raise
                except Exception as err:
                    logger.error("Track download failed (%s): %s", track_title, err, exc_info=True)
                    failed += 1
                    failure_reasons.append(f"{track_title}: {err}")

                self.update_progress(((i + 1) / total) * 100.0)

            self.downloading = False
            if self._closed:
                return

            if stopped_early:
                self.update_progress(0)
                self.update_status(
                    f"Cancelled — {success} saved, {skipped} skipped, {failed} failed",
                    kind="warning",
                )
                return

            status = f"Finished — {success} saved, {skipped} skipped, {failed} failed"
            self.update_status(status, kind="success" if failed == 0 else "warning")

            if success == 0 and skipped == 0 and failed > 0:
                detail = "\n\n".join(failure_reasons[:2])
                self.safe_after(
                    lambda d=detail: messagebox.showerror(
                        "Download Failed", f"Could not download track(s):\n\n{d}"
                    )
                )
                return

            final_msg = (
                f"Saved to:\n{output_dir}\n\n"
                f"Downloaded: {success}\n"
                f"Skipped:    {skipped}\n"
                f"Failed:     {failed}"
            )
            if failure_reasons:
                final_msg += "\n\nErrors:\n• " + "\n• ".join(failure_reasons[:3])
            self.safe_after(lambda m=final_msg: messagebox.showinfo("Complete", m))

        except DownloadCancelledError:
            self.downloading = False
            self.update_progress(0)
            self.update_status("Download cancelled.", kind="warning")
        except Exception as exc:
            logger.error("Download collection error: %s", exc, exc_info=True)
            self.downloading = False
            error_message = str(exc)
            self.update_status(f"Download failed: {error_message.splitlines()[0]}", kind="error")
            self.safe_after(lambda msg=error_message: messagebox.showerror("Error", msg))
        finally:
            self.downloading = False
            self.safe_after(self._reset_buttons)
            self.update_track("")

    # Single track download

    def _selected_format(self) -> str:
        """Normalise the dropdown label to a format keyword (flac/mp3/m4a/wav/opus/ogg)."""
        label = (self.format_dropdown.get() or "mp3").lower()
        return _extension_for(label)

    def _selected_bitrate(self) -> str:
        text = self.bitrate_dropdown.get() or "320"
        for value in ("128", "192", "256", "320"):
            if value in text:
                return value
        return "320"

    def _selected_policy(self) -> str:
        if hasattr(self, "policy_dropdown"):
            label = self.policy_dropdown.get()
            return EXISTING_POLICY_LABELS.get(label, "auto_rename")
        return "auto_rename"

    def get_ydl_config(self, temp_file_template):
        """Delegate to the shared builder so GUI and CLI behave identically."""
        return get_ydl_config(
            self._selected_format(),
            self._selected_bitrate(),
            temp_file_template,
        )

    def download_single_track(self, search_query: str, track: dict, output_dir: str):
        """Download one track using the shared, retry-capable implementation."""
        return download_single_track(
            search_query,
            track,
            output_dir,
            format_selected=self._selected_format(),
            bitrate=self._selected_bitrate(),
        )

    # Thread-safe UI scheduling

    def safe_after(self, func):
        if self._closed:
            return
        self._ui.post(func)

    def update_status(self, message: str, kind: str | None = None):
        def apply():
            if self._closed or not self.status_label.winfo_exists():
                return
            color_map = {
                "success": theme.SUCCESS,
                "error": theme.DANGER,
                "warning": theme.WARNING,
                "info": theme.TEXT_PRIMARY,
            }
            if kind in color_map:
                color = color_map[kind]
            elif message.startswith("Saved ") or message.startswith("Finished"):
                color = theme.SUCCESS
            else:
                color = theme.TEXT_PRIMARY
            self.status_label.configure(text=message, text_color=color)

        self.safe_after(apply)

    def update_track(self, message: str):
        self.safe_after(
            lambda: self.track_label.configure(text=message)
            if not self._closed and self.track_label.winfo_exists()
            else None
        )

    def update_progress(self, value: float):
        clamped = max(0.0, min(100.0, float(value)))
        self.safe_after(
            lambda: self.progress.set(clamped / 100.0)
            if not self._closed and self.progress.winfo_exists()
            else None
        )


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", str(name or "")).strip()
    cleaned = re.sub(r"[\.\s]+$", "", cleaned)[:150]
    if not cleaned:
        return "untitled"
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED:
        cleaned = f"_{cleaned}"[:150]
    return cleaned


def normalize_string(s: str) -> str:
    if not s:
        return ""
    s = s.lower()
    for pat in [
        r"\(remastered.*?\)",
        r"\[remastered.*?\]",
        r"\(remix.*?\)",
        r"\[remix.*?\]",
        r"\(version.*?\)",
        r"\[version.*?\]",
        r"\(feat.*?\)",
        r"\[feat.*?\]",
        r"\(ft.*?\)",
        r"\[ft.*?\]",
        r"\(official.*?\)",
        r"\[official.*?\]",
    ]:
        s = re.sub(pat, "", s, flags=re.IGNORECASE)
    s = re.sub(r"[^\w\s]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _extract_playlist_item_track(item):
    """Extract the inner track dict from a Spotify playlist item (supports both 'track' and 2026 'item')."""
    if not isinstance(item, dict):
        return None
    if "track" in item:
        return item.get("track")
    if "item" in item:
        return item.get("item")
    return item


def _is_playable_track(item) -> bool:
    if not item or not isinstance(item, dict):
        return False
    if item.get("is_local"):
        return False
    track = _extract_playlist_item_track(item)
    if not track or not isinstance(track, dict):
        return False
    if track.get("is_local"):
        return False
    if track.get("type") == "episode":
        return False
    if not track.get("name"):
        return False
    if not track.get("artists"):
        return False
    return True


def _track_dict(
    track, album_name: str, album_art_url, track_number: int = 0, disc_number: int = 1
) -> dict:
    artists = track.get("artists") or []
    artist_name = (
        artists[0]["name"] if artists and artists[0].get("name") else "Unknown Artist"
    )
    return {
        "name": track["name"],
        "artist": artist_name,
        "album": album_name,
        "album_art": album_art_url,
        "track_number": track_number,
        "disc_number": disc_number,
        "duration_ms": int(track.get("duration_ms") or 0),
    }


def _fetch_playlist_from_embed(
    playlist_id: str, fallback_name: str | None = None
) -> tuple[str, list[dict]]:
    """Fetch public playlist tracks via Spotify's official embed page (__NEXT_DATA__).

    Used as an automatic fallback when Spotify's Web API returns 403/401 in Development Mode
    for public playlists not owned by the authenticated user.
    """
    embed_url = f"https://open.spotify.com/embed/playlist/{playlist_id}"
    resp = _DEEZER_SESSION.get(
        embed_url,
        headers={"Accept": "text/html,application/xhtml+xml"},
        timeout=12,
    )
    resp.raise_for_status()

    match = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        resp.text,
        re.S,
    )
    if not match:
        raise ValueError("Spotify embed page did not contain playlist metadata.")

    payload = json.loads(match.group(1))
    entity = (
        payload.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity", {})
    )
    if not isinstance(entity, dict) or not entity:
        raise ValueError("Spotify playlist appears private or unavailable.")

    name = (entity.get("name") or fallback_name or "Spotify Playlist").strip()

    # Best available playlist cover art as fallback until per-track enrichment runs
    playlist_art = None
    sources = (
        ((entity.get("coverArt") or {}).get("sources"))
        or ((entity.get("visualIdentity") or {}).get("image"))
        or []
    )
    if isinstance(sources, list) and sources:
        valid_sources = [s for s in sources if isinstance(s, dict) and s.get("url")]
        if valid_sources:
            valid_sources.sort(key=lambda s: int(s.get("maxWidth") or s.get("width") or 0), reverse=True)
            playlist_art = valid_sources[0]["url"]

    tracks: list[dict] = []
    position = 1
    for entry in entity.get("trackList") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("entityType") == "episode":
            continue
        title = (entry.get("title") or "").strip()
        subtitle = (entry.get("subtitle") or "").replace("\xa0", " ").strip()
        if not title:
            continue
        primary_artist = subtitle.split(",")[0].strip() if subtitle else "Unknown Artist"
        track_uri = str(entry.get("uri") or "")
        parsed_uri = parse_spotify_resource(track_uri, default_type=None)
        spotify_id = parsed_uri[1] if parsed_uri and parsed_uri[0] == "track" else None

        tracks.append(
            {
                "name": title,
                "artist": primary_artist or "Unknown Artist",
                "album": name,
                "album_art": playlist_art,
                "track_number": position,
                "disc_number": 1,
                "duration_ms": int(entry.get("duration") or 0),
                "spotify_id": spotify_id,
                "_needs_enrichment": bool(spotify_id),
            }
        )
        position += 1

    if not tracks:
        raise ValueError("Spotify embed page returned no playable tracks.")

    logger.info(
        "Fetched %d track(s) for public playlist '%s' (%s) via Spotify embed fallback.",
        len(tracks),
        name,
        playlist_id,
    )
    return name, tracks


def _enrich_track_metadata(sp, track: dict) -> dict:
    """Lazily enrich embed-sourced tracks with full album name & artwork via /v1/tracks/{id}."""
    if not track.get("_needs_enrichment") or not track.get("spotify_id") or sp is None:
        return track
    try:
        full = sp.track(track["spotify_id"])
        if isinstance(full, dict):
            album = full.get("album") or {}
            if album.get("name"):
                track["album"] = album["name"]
            images = album.get("images") or []
            if images and isinstance(images[0], dict) and images[0].get("url"):
                track["album_art"] = images[0]["url"]
            if full.get("track_number"):
                track["track_number"] = int(full["track_number"])
            if full.get("disc_number"):
                track["disc_number"] = int(full["disc_number"])
            if full.get("duration_ms"):
                track["duration_ms"] = int(full["duration_ms"])
    except Exception as exc:
        logger.debug("Track enrichment skipped for %s: %s", track.get("spotify_id"), exc)
    finally:
        track["_needs_enrichment"] = False
    return track


def _fetch_playlist(sp, url: str):
    playlist = sp.playlist(url)
    name = playlist["name"]
    tracks = []

    try:
        page = sp.playlist_items(url, additional_types=("track",))
    except TypeError:
        page = sp.playlist_items(url)
    position = 1

    while page:
        for item in page.get("items", []):
            if not _is_playable_track(item):
                continue
            track = _extract_playlist_item_track(item)
            try:
                art = None
                if track.get("album") and track["album"].get("images"):
                    art = track["album"]["images"][0]["url"]
                tracks.append(
                    _track_dict(
                        track,
                        album_name=track["album"]["name"] if track.get("album") else "",
                        album_art_url=art,
                        track_number=position,
                    )
                )
                position += 1
            except (KeyError, IndexError, TypeError):
                continue

        page = sp.next(page) if page.get("next") else None
        if page:
            time.sleep(0.05)

    return name, tracks


def _fetch_album(sp, url: str):
    album = sp.album(url)
    name = album["name"]
    art = album["images"][0]["url"] if album.get("images") else None
    tracks = []

    page = album["tracks"]
    while page:
        for track in page.get("items", []):
            if not track or not track.get("artists"):
                continue
            tracks.append(
                _track_dict(
                    track,
                    album_name=name,
                    album_art_url=art,
                    track_number=track.get("track_number", 0),
                    disc_number=track.get("disc_number", 1),
                )
            )

        page = sp.next(page) if page.get("next") else None
        if page:
            time.sleep(0.05)

    return name, tracks


def _fetch_track(sp, url: str):
    track = sp.track(url)
    art = None
    if track.get("album") and track["album"].get("images"):
        art = track["album"]["images"][0]["url"]
    return track["name"], [
        _track_dict(
            track,
            album_name=track["album"]["name"] if track.get("album") else "",
            album_art_url=art,
            track_number=track.get("track_number", 0),
            disc_number=track.get("disc_number", 1),
        )
    ]


def _is_collection_url(url: str) -> bool:
    parsed = parse_spotify_resource(url, default_type=None)
    return bool(parsed and parsed[0] in ("playlist", "album"))


def get_playlist_tracks(sp, url: str):
    parsed = parse_spotify_resource(url, default_type=None)
    if not parsed:
        raise ValueError(
            "Invalid Spotify link. Expected a Spotify track, album, or playlist URL/URI."
        )

    kind, resource_id = parsed
    canonical = f"spotify:{kind}:{resource_id}"
    if kind not in ("playlist", "album", "track"):
        raise ValueError(
            f"Unsupported Spotify '{kind}' link. Please supply a track, album, or playlist URL."
        )

    def _run_with_client(client):
        if kind == "playlist":
            return _fetch_playlist(client, canonical)
        if kind == "album":
            return _fetch_album(client, canonical)
        return _fetch_track(client, canonical)

    try:
        return _run_with_client(sp)
    except Exception as primary_exc:
        if kind == "playlist":
            logger.warning(
                "Spotify API playlist fetch failed for %s (%s); trying public embed fallback.",
                canonical,
                primary_exc,
            )
            try:
                return _fetch_playlist_from_embed(resource_id)
            except Exception as embed_exc:
                logger.warning("Spotify embed fallback failed for %s: %s", canonical, embed_exc)
                raise RuntimeError(
                    f"Could not fetch playlist from Spotify ({primary_exc}).\n\n"
                    "Spotify's Web API restricts reading playlists owned by other accounts in "
                    "Development Mode, and the public embed fallback also failed "
                    "(the playlist may be private). Copy the tracks to your own playlist or "
                    "make sure the playlist is public."
                ) from primary_exc

        logger.warning(
            "Primary Spotify metadata fetch failed for %s (%s); trying public client fallback.",
            canonical,
            primary_exc,
        )
        try:
            pub_sp = get_public_spotify_client()
            return _run_with_client(pub_sp)
        except Exception:
            raise RuntimeError(
                f"Could not fetch metadata from Spotify ({primary_exc}).\n"
                "Check your internet connection and Spotify API credentials."
            ) from primary_exc


def _fuzzy_token_match(expected: str, candidate: str) -> bool:
    """Match normalized titles/artists without false positives on empty or tiny strings."""
    if not expected or not candidate:
        return False
    if expected == candidate:
        return True
    shorter, longer = (
        (expected, candidate) if len(expected) <= len(candidate) else (candidate, expected)
    )
    if len(shorter) < 4:
        return False
    return bool(re.search(rf"\b{re.escape(shorter)}\b", longer))


def build_search_query(track: dict) -> str:
    track_norm = normalize_string(track["name"])
    artist_norm = normalize_string(track["artist"])

    if track_norm and artist_norm:
        for query in (
            f"{track['artist']} {track['name']}",
            f"{track['name']} {track['artist']}",
        ):
            try:
                url = "https://api.deezer.com/search?q=" + urllib.parse.quote_plus(query)
                resp = _DEEZER_SESSION.get(url, timeout=5)
                resp.raise_for_status()

                for result in resp.json().get("data", []):
                    if result.get("type") != "track":
                        continue
                    cand_title = normalize_string(result.get("title", ""))
                    cand_artist = normalize_string((result.get("artist") or {}).get("name", ""))
                    if _fuzzy_token_match(track_norm, cand_title) and _fuzzy_token_match(
                        artist_norm, cand_artist
                    ):
                        return f"{result['artist']['name']} {result['title']} audio"
            except Exception:
                continue

    return f"{track['artist']} {track['name']} audio"


def _normalize_lossy_bitrate(bitrate: str, default: str = "256") -> str:
    try:
        val = int(str(bitrate).strip())
        if 64 <= val <= 320:
            return str(val)
    except ValueError:
        pass
    return default


def _normalize_aac_bitrate(bitrate: str) -> str:
    return _normalize_lossy_bitrate(bitrate, default="256")


def get_ydl_config(
    format_selected: str,
    bitrate: str,
    temp_file_template: str,
    player_clients: str | None = None,
    cookies_from_browser: str | None = None,
):
    format_selected = (format_selected or "mp3").lower()
    bitrate = str(bitrate or "320").strip()
    escaped_template = temp_file_template.replace("%", "%%")
    base_opts: dict = {
        "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
        "outtmpl": escaped_template + ".%(ext)s",
        "quiet": True,
        "no_warnings": True,
        "retries": 5,
        "fragment_retries": 5,
        "ignoreerrors": False,
        "noplaylist": True,
        "playlist_items": "1",
    }

    ffmpeg_loc = find_ffmpeg()
    if ffmpeg_loc:
        base_opts["ffmpeg_location"] = ffmpeg_loc

    js_rt = _detect_js_runtimes()
    if js_rt:
        base_opts["js_runtimes"] = js_rt

    clients = player_clients or os.getenv("SPOTITOOL_PLAYER_CLIENTS")
    if clients:
        base_opts["extractor_args"] = {"youtube": {"player_client": clients.split(",")}}

    cookies = cookies_from_browser or os.getenv("SPOTITOOL_COOKIES_FROM_BROWSER")
    if cookies:
        base_opts["cookiesfrombrowser"] = (cookies,)

    if "flac" in format_selected:
        ext = "flac"
        base_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "flac",
                "preferredquality": "0",
            }
        ]
        base_opts["postprocessor_args"] = {"extractaudio": ["-compression_level", "8"]}

    elif "aac" in format_selected or "m4a" in format_selected:
        ext = "m4a"
        aac_br = _normalize_aac_bitrate(bitrate)
        base_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "aac",
                "preferredquality": aac_br,
            }
        ]
        base_opts["postprocessor_args"] = {"extractaudio": ["-b:a", f"{aac_br}k"]}

    elif "wav" in format_selected:
        ext = "wav"
        base_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "wav",
            }
        ]
        base_opts["postprocessor_args"] = {"extractaudio": ["-acodec", "pcm_s16le"]}

    elif "opus" in format_selected:
        ext = "opus"
        opus_br = _normalize_lossy_bitrate(bitrate, default="192")
        base_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "opus",
                "preferredquality": opus_br,
            }
        ]
        base_opts["postprocessor_args"] = {"extractaudio": ["-b:a", f"{opus_br}k"]}

    elif "ogg" in format_selected or "vorbis" in format_selected:
        ext = "ogg"
        ogg_br = _normalize_lossy_bitrate(bitrate, default="192")
        base_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "vorbis",
                "preferredquality": ogg_br,
            }
        ]
        base_opts["postprocessor_args"] = {"extractaudio": ["-b:a", f"{ogg_br}k"]}

    else:
        ext = "mp3"
        quality_map = {"128": "7", "192": "4", "256": "2", "320": "0"}
        quality = quality_map.get(bitrate, "0")
        base_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": quality,
            }
        ]
        base_opts["postprocessor_args"] = {"extractaudio": ["-q:a", quality]}

    return base_opts, ext


def _prepare_cover_art(raw_bytes: bytes) -> tuple[bytes, str, int, int] | None:
    """Inspect cover bytes and ensure JPEG or PNG format with accurate dimensions."""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            width, height = img.size
            fmt = (img.format or "").upper()
            if fmt == "PNG":
                return raw_bytes, "image/png", width, height
            if fmt in ("JPEG", "JPG"):
                return raw_bytes, "image/jpeg", width, height
            out = io.BytesIO()
            img.convert("RGB").save(out, format="JPEG", quality=92)
            return out.getvalue(), "image/jpeg", width, height
    except Exception:
        return None


def _build_flac_picture(art_info: tuple[bytes, str, int, int]) -> Picture:
    art_bytes, mime, width, height = art_info
    pic = Picture()
    pic.data = art_bytes
    pic.type = 3
    pic.mime = mime
    pic.width = width
    pic.height = height
    pic.depth = 24
    return pic


def _apply_id3_frames(tags: ID3, track: dict, art_info: tuple[bytes, str, int, int] | None) -> None:
    tags.add(TIT2(encoding=3, text=track["name"]))
    tags.add(TPE1(encoding=3, text=track["artist"]))
    tags.add(TALB(encoding=3, text=track.get("album", "")))
    if track.get("track_number"):
        tags.add(TRCK(encoding=3, text=str(track["track_number"])))
    if track.get("disc_number"):
        tags.add(TPOS(encoding=3, text=str(track["disc_number"])))
    if art_info:
        art_bytes, mime, _w, _h = art_info
        tags.add(
            APIC(
                encoding=3,
                mime=mime,
                type=3,
                desc="Cover",
                data=art_bytes,
            )
        )


def embed_metadata(audio_path: str, track: dict) -> None:
    ext = os.path.splitext(audio_path)[1].lower()
    art_info = None
    if track.get("album_art"):
        try:
            req = urllib.request.Request(
                track["album_art"],
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                art_info = _prepare_cover_art(resp.read())
        except Exception as exc:
            logger.debug("Cover art fetch failed for %s: %s", track.get("name"), exc)

    try:
        if ext == ".flac":
            audio = FLAC(audio_path)
            audio.clear()
            audio["title"] = track["name"]
            audio["artist"] = track["artist"]
            audio["album"] = track.get("album", "")
            audio["albumartist"] = track["artist"]
            if track.get("track_number"):
                audio["tracknumber"] = str(track["track_number"])
            if track.get("disc_number"):
                audio["discnumber"] = str(track["disc_number"])
            if art_info:
                audio.clear_pictures()
                audio.add_picture(_build_flac_picture(art_info))
            audio.save()
            return

        if ext == ".mp3":
            try:
                audio = MP3(audio_path, ID3=ID3)
            except ID3NoHeaderError:
                audio = MP3(audio_path)
                audio.add_tags()
            except Exception:
                audio = MP3(audio_path)
            if audio.tags is None:
                audio.add_tags()
            _apply_id3_frames(audio.tags, track, art_info)
            audio.save(v2_version=3)
            return

        if ext in (".m4a", ".mp4"):
            audio = MP4(audio_path)
            if audio.tags is None:
                audio.add_tags()
            audio.tags["\xa9nam"] = [track["name"]]
            audio.tags["\xa9ART"] = [track["artist"]]
            audio.tags["\xa9alb"] = [track.get("album", "")]
            audio.tags["aART"] = [track["artist"]]
            if track.get("track_number"):
                audio.tags["trkn"] = [(int(track["track_number"]), 0)]
            if track.get("disc_number"):
                audio.tags["disk"] = [(int(track["disc_number"]), 0)]
            if art_info:
                art_bytes, mime, _w, _h = art_info
                img_fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
                audio.tags["covr"] = [MP4Cover(art_bytes, imageformat=img_fmt)]
            audio.save()
            return

        if ext == ".wav":
            audio = WAVE(audio_path)
            if audio.tags is None:
                audio.add_tags()
            _apply_id3_frames(audio.tags, track, art_info)
            audio.save()
            return

        if ext in (".opus", ".ogg"):
            audio = OggOpus(audio_path) if ext == ".opus" else OggVorbis(audio_path)
            audio["title"] = [track["name"]]
            audio["artist"] = [track["artist"]]
            audio["album"] = [track.get("album", "")]
            audio["albumartist"] = [track["artist"]]
            if track.get("track_number"):
                audio["tracknumber"] = [str(track["track_number"])]
            if track.get("disc_number"):
                audio["discnumber"] = [str(track["disc_number"])]
            if art_info:
                pic = _build_flac_picture(art_info)
                encoded_pic = base64.b64encode(pic.write()).decode("ascii")
                audio["metadata_block_picture"] = [encoded_pic]
            audio.save()
            return

    except Exception as exc:
        logger.warning("Metadata tagging failed for %s: %s", audio_path, exc, exc_info=True)


def _extension_for(format_selected: str) -> str:
    """Map a user-facing format name to the output file extension."""
    fmt = (format_selected or "mp3").lower()
    if "flac" in fmt:
        return "flac"
    if "wav" in fmt:
        return "wav"
    if "aac" in fmt or "m4a" in fmt:
        return "m4a"
    if "opus" in fmt:
        return "opus"
    if "ogg" in fmt or "vorbis" in fmt:
        return "ogg"
    return "mp3"


def _unique_basename(base_name: str, track: dict, used_basenames: set[str] | None) -> str:
    if used_basenames is None:
        return base_name
    key = base_name.lower()
    if key not in used_basenames:
        used_basenames.add(key)
        return base_name

    counter = int(track.get("track_number") or 2)
    while True:
        suffix = f" ({counter})"
        candidate = f"{base_name[:150 - len(suffix)]}{suffix}"
        if candidate.lower() not in used_basenames:
            used_basenames.add(candidate.lower())
            return candidate
        counter += 1


def _transcode_with_ffmpeg(
    ffmpeg_path: str,
    src_path: str,
    dst_path: str,
    ext: str,
    bitrate: str,
    cancel_event: threading.Event | None = None,
) -> None:
    """Convert downloaded source audio to ``dst_path`` using ``ffmpeg`` with cancel support."""
    br = _normalize_lossy_bitrate(bitrate, default="320")
    cmd = [ffmpeg_path, "-y", "-hide_banner", "-loglevel", "error", "-i", src_path, "-vn"]

    if ext == "flac":
        cmd += ["-c:a", "flac", "-compression_level", "8"]
    elif ext == "wav":
        cmd += ["-c:a", "pcm_s16le"]
    elif ext == "m4a":
        cmd += ["-c:a", "aac", "-b:a", f"{br}k", "-movflags", "+faststart"]
    elif ext == "opus":
        cmd += ["-c:a", "libopus", "-b:a", f"{br}k"]
    elif ext == "ogg":
        cmd += ["-c:a", "libvorbis", "-b:a", f"{br}k"]
    else:
        cmd += ["-c:a", "libmp3lame", "-b:a", f"{br}k"]

    cmd.append(dst_path)

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=creationflags,
    )
    try:
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                proc.kill()
                proc.wait(timeout=3)
                raise DownloadCancelledError("Cancelled during audio conversion.")
            time.sleep(0.08)
        _out, err_bytes = proc.communicate(timeout=5)
        if proc.returncode != 0:
            err_msg = (err_bytes or b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"FFmpeg audio conversion failed ({ext}): {err_msg or proc.returncode}")
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass


def resolve_target_filepath(
    output_dir: str,
    base_name: str,
    ext: str,
    existing_policy: str = "auto_rename",
) -> tuple[str, bool]:
    """Resolve destination filepath according to ``existing_policy``.

    ``existing_policy`` may be ``'auto_rename'``, ``'overwrite'``, or ``'skip'``.
    Returns ``(filepath, should_skip)``.
    """
    policy = (existing_policy or "auto_rename").strip().lower()
    if policy not in ("auto_rename", "overwrite", "skip"):
        policy = "auto_rename"

    primary = os.path.join(output_dir, f"{base_name}.{ext}")
    exists_valid = os.path.exists(primary) and os.path.getsize(primary) > _MIN_AUDIO_BYTES
    if not exists_valid:
        return primary, False

    if policy == "skip":
        return primary, True
    if policy == "overwrite":
        return primary, False

    # auto_rename: Artist - Song (1).ext, Artist - Song (2).ext, ...
    idx = 1
    while True:
        suffix = f" ({idx})"
        trimmed = base_name[: max(1, 150 - len(suffix))]
        candidate = os.path.join(output_dir, f"{trimmed}{suffix}.{ext}")
        if not (os.path.exists(candidate) and os.path.getsize(candidate) > _MIN_AUDIO_BYTES):
            return candidate, False
        idx += 1


def _atomic_place_file(src_path: str, dst_path: str) -> None:
    """Place ``src_path`` at ``dst_path`` atomically without corrupting existing files."""
    os.makedirs(os.path.dirname(dst_path) or ".", exist_ok=True)
    staging = f"{dst_path}.{os.getpid()}.{threading.get_ident()}.part_tmp"
    try:
        shutil.move(src_path, staging)
        os.replace(staging, dst_path)
    finally:
        if os.path.exists(staging):
            try:
                os.remove(staging)
            except OSError:
                pass


_UNWANTED_VARIANT_WORDS = (
    "cover",
    "live",
    "acoustic",
    "unplugged",
    "concert",
    "tribute",
    "mashup",
    "karaoke",
    "instrumental",
    "slowed",
    "reverb",
    "sped up",
    "speed up",
    "nightcore",
    "8d audio",
    "bass boosted",
    "piano version",
    "guitar version",
    "drum cover",
    "fan made",
    "rehearsal",
    "bootleg",
)


def _has_yt_dlp_ejs() -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec("yt_dlp_ejs") is not None
    except Exception:
        return False


def _parse_duration_seconds(value) -> int:
    """Convert numeric seconds or 'MM:SS' / 'H:MM:SS' strings into integer seconds."""
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(round(value)))
    text = str(value).strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    parts = text.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return 0


def _is_unwanted_variant(candidate_title: str, expected_title: str) -> bool:
    """Return True if candidate is a cover/live/slowed/karaoke edit not in expected_title."""
    cand = f" {(candidate_title or '').lower()} "
    exp = f" {(expected_title or '').lower()} "
    for word in _UNWANTED_VARIANT_WORDS:
        # Word-boundary match so e.g. 'live' doesn't match 'deliver' or 'alive'
        if re.search(rf"\b{re.escape(word)}\b", cand) and not re.search(
            rf"\b{re.escape(word)}\b", exp
        ):
            return True
    return False


def _clean_music_query(search_query: str, track: dict) -> str:
    """Build a crisp search query without trailing 'audio' noise for YouTube Music."""
    artist = (track.get("artist") or "").strip()
    name = (track.get("name") or "").strip()
    if artist and name:
        return f"{artist} {name}"
    q = (search_query or "").strip()
    if q.lower().endswith(" audio"):
        q = q[:-6].strip()
    return q


def _find_youtube_music_urls(
    search_query: str, track: dict, max_results: int = 3
) -> list[str]:
    """Resolve up to ``max_results`` ranked official YouTube Music watch URLs for ``track``.

    Prioritizes YouTube Music's ``songs`` catalog (official record-label Topic studio
    uploads) and filters out covers, live recordings, and slowed/reverb edits unless
    explicitly requested by the Spotify track title.
    """
    if YTMusic is None:
        return []
    query = _clean_music_query(search_query, track)
    if not query:
        return []

    expected_title = (track.get("name") or "").strip()
    expected_artist = (track.get("artist") or "").strip()
    expected_sec = int(round((track.get("duration_ms") or 0) / 1000.0))

    try:
        ytm = YTMusic()
        song_hits = ytm.search(query, filter="songs", limit=6) or []
        video_hits = ytm.search(query, filter="videos", limit=4) or [] if not song_hits else []
    except Exception as exc:
        logger.debug("YTMusic search failed for '%s': %s", query, exc)
        return []

    scored: list[tuple[float, str, str]] = []
    seen_ids: set[str] = set()

    for is_official_song, candidates in ((True, song_hits), (False, video_hits)):
        for rank, item in enumerate(candidates):
            if not isinstance(item, dict):
                continue
            vid = str(item.get("videoId") or "").strip()
            if not vid or vid in seen_ids:
                continue
            seen_ids.add(vid)

            title = str(item.get("title") or "")
            artists_str = " ".join(
                str(a.get("name") or "")
                for a in (item.get("artists") or [])
                if isinstance(a, dict)
            )
            dur_sec = _parse_duration_seconds(item.get("duration_seconds") or item.get("duration"))

            score = (15.0 if is_official_song else 4.0) + float(8 - rank)
            if _fuzzy_token_match(normalize_string(expected_title), normalize_string(title)):
                score += 10.0
            if _fuzzy_token_match(normalize_string(expected_artist), normalize_string(artists_str)):
                score += 8.0
            if _is_unwanted_variant(title, expected_title):
                score -= 25.0
            if expected_sec > 0 and dur_sec > 0:
                diff = abs(dur_sec - expected_sec)
                if diff <= 10:
                    score += 8.0
                elif diff <= 25:
                    score += 3.0
                elif dur_sec < max(45, expected_sec * 0.5) or dur_sec > expected_sec * 1.8:
                    score -= 20.0

            scored.append((score, vid, title))

    scored.sort(key=lambda t: t[0], reverse=True)
    # Keep only positively scored matches (never return a cover/live recording as a fallback)
    urls = [
        f"https://www.youtube.com/watch?v={vid}"
        for score, vid, _t in scored[:max_results]
        if score > 0
    ]
    if urls:
        logger.info(
            "YTMusic resolved '%s' -> %s (top title='%s')",
            query,
            urls[0],
            scored[0][2],
        )
    return urls


def _find_youtube_music_url(search_query: str, track: dict) -> str | None:
    """Resolve the single best official YouTube Music watch URL for ``track``."""
    urls = _find_youtube_music_urls(search_query, track, max_results=1)
    return urls[0] if urls else None


def _download_source_pytubefix(
    video_url: str | None,
    search_query: str,
    temp_dir: str,
    cancel_event: threading.Event | None = None,
    stage_callback: Callable[[float, str], None] | None = None,
    expected_title: str = "",
) -> str:
    """Engine 1: pure-Python ``pytubefix`` official YouTube audio stream download."""
    if PyTubeYouTube is None:
        raise RuntimeError("pytubefix is not installed.")
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelledError("Download cancelled.")

    target_url = video_url
    if not target_url:
        if PyTubeSearch is None:
            raise RuntimeError("No video URL and pytubefix Search unavailable.")
        results = PyTubeSearch(search_query).videos or []
        chosen = None
        for cand in results:
            cand_title = str(getattr(cand, "title", "") or "")
            if not _is_unwanted_variant(cand_title, expected_title):
                chosen = cand
                break
        if chosen is None and results:
            chosen = results[0]
        if chosen is None:
            raise FileNotFoundError(f"pytubefix found no YouTube matches for '{search_query}'.")
        target_url = chosen.watch_url

    last_exc: Exception | None = None
    for client in (None, "ANDROID_VR", "WEB"):
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("Download cancelled.")

        def on_progress(stream, _chunk, bytes_remaining):
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("Download cancelled by user.")
            if stage_callback:
                total_b = getattr(stream, "filesize", 0) or 0
                if total_b > 0:
                    pct = max(0.0, min(1.0, (total_b - bytes_remaining) / float(total_b)))
                    stage_callback(pct * 0.72, f"Downloading audio ({int(pct * 100)}%)…")

        try:
            kwargs: dict = {"on_progress_callback": on_progress}
            if client is not None:
                kwargs["client"] = client
            yt = PyTubeYouTube(target_url, **kwargs)
            audio_streams = yt.streams.filter(only_audio=True).order_by("abr").desc()
            stream = audio_streams.first() if audio_streams else yt.streams.get_audio_only()
            if stream is None:
                raise ValueError("pytubefix returned no audio-only streams.")

            out_path = stream.download(output_path=temp_dir, filename_prefix="source_")
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("Download cancelled.")
            if not out_path or not os.path.isfile(out_path) or os.path.getsize(out_path) <= _MIN_AUDIO_BYTES:
                raise ValueError("pytubefix wrote an empty audio stream.")
            return out_path
        except DownloadCancelledError:
            raise
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "pytubefix failed for '%s' (client=%s): %s",
                target_url,
                client or "default",
                exc,
            )

    raise RuntimeError(f"pytubefix failed: {last_exc}") from last_exc


def _download_source_ytdlp(
    target: str,
    temp_dir: str,
    ffmpeg_path: str,
    js_rt: dict[str, dict],
    strategy: str | None = None,
    cookies: str | None = None,
    cancel_event: threading.Event | None = None,
    stage_callback: Callable[[float, str], None] | None = None,
) -> str:
    """Engine 2: ``yt-dlp`` (with ``yt-dlp-ejs`` + Node/Bun JS runtime)."""
    raw_template = os.path.join(temp_dir, "source").replace("%", "%%")

    def progress_hook(d: dict):
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("Download cancelled by user.")
        if stage_callback and d.get("status") == "downloading":
            total_b = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done_b = d.get("downloaded_bytes") or 0
            if total_b > 0:
                pct = min(1.0, done_b / float(total_b))
                stage_callback(pct * 0.72, f"Downloading audio ({int(pct * 100)}%)…")

    ydl_opts: dict = {
        "format": "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
        "outtmpl": raw_template + ".%(ext)s",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 15,
        "ignoreerrors": False,
        "noplaylist": True,
        "playlist_items": "1",
        "ffmpeg_location": ffmpeg_path,
        "progress_hooks": [progress_hook],
    }
    if js_rt:
        ydl_opts["js_runtimes"] = js_rt
    if strategy:
        ydl_opts["extractor_args"] = {"youtube": {"player_client": strategy.split(",")}}
    if cookies:
        ydl_opts["cookiesfrombrowser"] = (cookies,)

    with YoutubeDL(ydl_opts) as ydl:
        ydl.download([target])

    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelledError("Download cancelled.")

    raw_candidates = [
        os.path.join(temp_dir, f)
        for f in os.listdir(temp_dir)
        if f.startswith("source.") and not f.endswith(".part")
    ]
    if not raw_candidates:
        raise FileNotFoundError("yt-dlp finished without writing a source audio stream.")

    raw_source = max(raw_candidates, key=os.path.getsize)
    if os.path.getsize(raw_source) <= _MIN_AUDIO_BYTES:
        raise ValueError("Downloaded source audio stream is empty.")
    return raw_source


def download_single_track(
    search_query: str,
    track: dict,
    output_dir: str,
    format_selected: str,
    bitrate: str,
    player_clients: str | None = None,
    cookies_from_browser: str | None = None,
    used_basenames: set[str] | None = None,
    cancel_event: threading.Event | None = None,
    stage_callback: Callable[[float, str], None] | None = None,
    existing_policy: str = "auto_rename",
):
    ffmpeg_path = require_ffmpeg()
    ext = _extension_for(format_selected)
    raw_base = sanitize_filename(f"{track['artist']} - {track['name']}")
    base_name = _unique_basename(raw_base, track, used_basenames)
    final_file, should_skip = resolve_target_filepath(
        output_dir, base_name, ext, existing_policy=existing_policy
    )

    if should_skip:
        logger.info("Skipping existing file (policy=skip): %s", final_file)
        return "skipped"

    js_rt = _detect_js_runtimes()
    cookies = cookies_from_browser or os.getenv("SPOTITOOL_COOKIES_FROM_BROWSER")
    ytdl_mocked = YoutubeDL is not _ORIG_YTDL
    has_ejs = _has_yt_dlp_ejs()
    last_error: Exception | None = None

    if not ytdl_mocked:
        logger.info(
            "Downloader env: python=%s pytubefix=%s ytmusicapi=%s yt_dlp_ejs=%s js=%s",
            sys.executable,
            PyTubeYouTube is not None,
            YTMusic is not None,
            has_ejs,
            list(js_rt.keys()),
        )

    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelledError("Download cancelled.")

    if stage_callback:
        stage_callback(0.05, f"Searching official audio for '{track['name']}'…")

    # Resolve ranked official YouTube Music studio track URLs (filters out covers & live edits)
    yt_video_urls: list[str] = []
    if not ytdl_mocked and not cookies:
        yt_video_urls = _find_youtube_music_urls(search_query, track, max_results=2)

    expected_title = (track.get("name") or "").strip()
    primary_url = yt_video_urls[0] if yt_video_urls else None
    backup_url = yt_video_urls[1] if len(yt_video_urls) > 1 else None

    # Build ordered attempts across two independent official YouTube engines (SoundCloud disabled):
    #   Engine 1: pytubefix (pure-Python, Node PO-token aware) on official YTMusic track
    #   Engine 2: yt-dlp + yt-dlp-ejs (default, android_vr, web_embedded) on official YTMusic track
    #   Backup candidate: second ranked official YTMusic track if the first video ID is region-locked
    attempts: list[tuple[str, Callable[[str], str]]] = []
    if not ytdl_mocked and not cookies and not player_clients and PyTubeYouTube is not None:
        attempts.append(
            (
                "pytubefix",
                lambda td, u=primary_url: _download_source_pytubefix(
                    video_url=u,
                    search_query=search_query,
                    temp_dir=td,
                    cancel_event=cancel_event,
                    stage_callback=stage_callback,
                    expected_title=expected_title,
                ),
            )
        )

    yt_target = primary_url or f"ytsearch1:{search_query}"
    ytdlp_strategies: list[str | None] = [player_clients]
    if not cookies and not ytdl_mocked:
        ytdlp_strategies += ["android_vr", "web_embedded"]
    for strat in dict.fromkeys(ytdlp_strategies):
        label = f"yt-dlp ({strat or 'default'})"
        attempts.append(
            (
                label,
                lambda td, s=strat, t=yt_target: _download_source_ytdlp(
                    target=t,
                    temp_dir=td,
                    ffmpeg_path=ffmpeg_path,
                    js_rt=js_rt,
                    strategy=s,
                    cookies=cookies,
                    cancel_event=cancel_event,
                    stage_callback=stage_callback,
                ),
            )
        )

    if backup_url and not ytdl_mocked and not cookies:
        if PyTubeYouTube is not None:
            attempts.append(
                (
                    "pytubefix (alt match)",
                    lambda td, u=backup_url: _download_source_pytubefix(
                        video_url=u,
                        search_query=search_query,
                        temp_dir=td,
                        cancel_event=cancel_event,
                        stage_callback=stage_callback,
                        expected_title=expected_title,
                    ),
                )
            )
        attempts.append(
            (
                "yt-dlp (alt match)",
                lambda td, u=backup_url: _download_source_ytdlp(
                    target=u,
                    temp_dir=td,
                    ffmpeg_path=ffmpeg_path,
                    js_rt=js_rt,
                    strategy=None,
                    cookies=cookies,
                    cancel_event=cancel_event,
                    stage_callback=stage_callback,
                ),
            )
        )

    for attempt_idx, (backend_label, fetch_fn) in enumerate(attempts, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("Download cancelled.")

        temp_dir = tempfile.mkdtemp(prefix="audio_dl_", dir=str(get_temp_dir()))
        try:
            logger.info(
                "Downloading '%s' (attempt %d/%d, backend=%s, target=%s)",
                search_query,
                attempt_idx,
                len(attempts),
                backend_label,
                ext,
            )
            raw_source = fetch_fn(temp_dir)

            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("Download cancelled.")

            if stage_callback:
                stage_callback(0.78, f"Converting to {ext.upper()}…")

            converted_path = os.path.join(temp_dir, f"converted.{ext}")
            _transcode_with_ffmpeg(
                ffmpeg_path=ffmpeg_path,
                src_path=raw_source,
                dst_path=converted_path,
                ext=ext,
                bitrate=bitrate,
                cancel_event=cancel_event,
            )

            if not os.path.isfile(converted_path) or os.path.getsize(converted_path) <= _MIN_AUDIO_BYTES:
                raise ValueError(f"Converted {ext.upper()} file is empty or corrupted.")

            if stage_callback:
                stage_callback(0.92, "Embedding metadata and cover art…")

            embed_metadata(converted_path, track)
            _atomic_place_file(converted_path, final_file)

            if stage_callback:
                stage_callback(1.0, f"Saved {os.path.basename(final_file)}")
            logger.info(
                "Successfully saved '%s' via %s (%d bytes)",
                final_file,
                backend_label,
                os.path.getsize(final_file),
            )
            return "downloaded"

        except DownloadCancelledError:
            logger.info("Download cancelled for '%s'", search_query)
            raise
        except Exception as exc:
            last_error = exc
            logger.warning(
                "Download attempt %d (%s) failed for '%s': %s",
                attempt_idx,
                backend_label,
                search_query,
                exc,
            )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    missing_hint = ""
    if not ytdl_mocked and (not has_ejs or PyTubeYouTube is None or YTMusic is None):
        missing_hint = (
            f"\n\nMissing downloader components in {sys.executable}. Run:\n"
            f'  "{sys.executable}" -m pip install --upgrade "yt-dlp[default]" pytubefix ytmusicapi'
        )
    raise RuntimeError(
        f"Could not download '{track.get('artist', '')} - {track.get('name', '')}':\n"
        f"{last_error}{missing_hint}\n\n"
        "If YouTube blocked your IP, try setting:\n"
        "  SPOTITOOL_COOKIES_FROM_BROWSER=edge  (or chrome / firefox)"
    )


def download_track(
    sp,
    url,
    format="flac",
    bitrate="320",
    output_dir=None,
    progress_callback=None,
    cookies_from_browser=None,
    cancel_event: threading.Event | None = None,
    existing_policy: str = "auto_rename",
):
    """Standalone download function usable by CLI and GUI.

    Returns a result dict: {'target_dir', 'success', 'skipped', 'failed', 'errors'}.
    Raises RuntimeError if every track failed (and none were skipped), so callers
    never report false success.
    """
    require_ffmpeg()
    playlist_name, tracks = get_playlist_tracks(sp, url)
    total = len(tracks)
    if total == 0:
        raise RuntimeError("No downloadable tracks were found at that Spotify link.")

    resolved_base, fallback_notice = resolve_download_dir(override=output_dir)
    if fallback_notice:
        logger.warning(fallback_notice)
    base_output = str(resolved_base)
    os.makedirs(base_output, exist_ok=True)

    if _is_collection_url(url) or total > 1:
        target_dir = os.path.join(base_output, sanitize_filename(playlist_name))
        os.makedirs(target_dir, exist_ok=True)
    else:
        target_dir = base_output

    success = 0
    failed = 0
    skipped = 0
    errors: list[str] = []
    used_names: set[str] = set()

    for i, track in enumerate(tracks):
        if cancel_event is not None and cancel_event.is_set():
            break
        if progress_callback:
            try:
                progress_callback((i / total) * 100)
            except Exception:
                pass
        label = f"{track.get('artist', '?')} - {track.get('name', '?')}"

        def stage_cb(frac: float, _msg: str, idx: int = i):
            if progress_callback:
                try:
                    progress_callback(((idx + frac) / total) * 100)
                except Exception:
                    pass

        try:
            _enrich_track_metadata(sp, track)
            result = download_single_track(
                build_search_query(track),
                track,
                target_dir,
                format_selected=format,
                bitrate=bitrate,
                cookies_from_browser=cookies_from_browser,
                used_basenames=used_names,
                cancel_event=cancel_event,
                stage_callback=stage_cb,
                existing_policy=existing_policy,
            )
            if result == "skipped":
                skipped += 1
            else:
                success += 1
        except DownloadCancelledError:
            break
        except Exception as exc:
            failed += 1
            errors.append(f"{label}: {exc}")

    if progress_callback and total > 0:
        try:
            progress_callback(100.0)
        except Exception:
            pass

    if success == 0 and skipped == 0 and failed > 0:
        detail = "\n".join(errors[:3])
        raise RuntimeError(f"All {failed} download(s) failed.\n{detail}")

    return {
        "target_dir": target_dir,
        "success": success,
        "skipped": skipped,
        "failed": failed,
        "errors": errors,
    }


if __name__ == "__main__":
    from .spotify_auth import get_spotify_client

    if __package__ in (None, ""):
        raise SystemExit("Run this module as: python -m spotifyProject.spotify_downloader")

    root = ctk.CTk()
    sp = get_spotify_client()
    app = ConversionTool(root, sp)
    root.mainloop()
