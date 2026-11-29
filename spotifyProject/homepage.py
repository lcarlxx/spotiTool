from tkinter import messagebox

import customtkinter as ctk
from PIL import Image

from .auth import clear_remember_me
from .config import RESOURCE_DIR
from .spotify_auth import get_spotify_client

# Color Palette
BG_COLOR       = "#232723"
PRIMARY        = "#62d089"
TEXT_PRIMARY   = "#e1ece3"
SECONDARY      = "#457e59"
TEXT_SECONDARY = "#a8b2a8"
DISABLED_COLOR = "#3a4d3a"

# Logo loader
_LOGO_PATH = RESOURCE_DIR / "spotiTool_logo-blurred.png"


def _load_logo(size: tuple[int, int]) -> ctk.CTkImage | None:
    """Return a CTkImage of the SpotiTool logo at the requested size, or None."""
    try:
        img = Image.open(_LOGO_PATH).resize(size, Image.Resampling.LANCZOS)
        return ctk.CTkImage(light_image=img, dark_image=img, size=size)
    except Exception:
        return None


class HomePage:
    def __init__(self, root, username: str, sp=None, on_logout=None):
        self.root = root
        self.username = username
        self.sp = sp if sp is not None else get_spotify_client(username=username)
        self._on_logout = on_logout
        self._logo_img = None
        self._buttons: list[ctk.CTkButton] = []
        # key -> (toplevel_window, close_callable)
        self._open_tools: dict[str, tuple[ctk.CTkToplevel, object]] = {}

        for child in list(self.root.winfo_children()):
            try:
                child.destroy()
            except Exception:
                pass

        self.root.title("SpotiTool - Home")
        self.root.geometry("650x550")
        self.root.configure(fg_color=BG_COLOR)
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self._on_root_close)

        self.build_ui()

    def build_ui(self):
        # Header Bar
        header = ctk.CTkFrame(self.root, fg_color=BG_COLOR, corner_radius=0)
        header.pack(fill="x", pady=15)

        # Logo + fallback wordmark on the left
        brand_frame = ctk.CTkFrame(header, fg_color=BG_COLOR)
        brand_frame.pack(side="left", padx=25)

        self._logo_img = _load_logo((100, 100))
        if self._logo_img:
            ctk.CTkLabel(
                brand_frame, image=self._logo_img, text="", fg_color=BG_COLOR
            ).pack(side="left", padx=(0, 8))
        else:
            ctk.CTkLabel(
                brand_frame, text="🎵",
                font=ctk.CTkFont("Helvetica", 28),
                fg_color=BG_COLOR, text_color=PRIMARY,
            ).pack(side="left", padx=(0, 4))

            ctk.CTkLabel(
                brand_frame, text="SpotiTool",
                font=ctk.CTkFont("Helvetica", 26, weight="bold"),
                fg_color=BG_COLOR, text_color=PRIMARY,
            ).pack(side="left")

        actions_frame = ctk.CTkFrame(header, fg_color=BG_COLOR)
        actions_frame.pack(side="right", padx=25)

        ctk.CTkButton(
            actions_frame, text="About",
            font=ctk.CTkFont("Helvetica", 12),
            fg_color=TEXT_SECONDARY, hover_color=SECONDARY,
            text_color=BG_COLOR, width=70, height=30,
            command=self.show_about,
        ).pack(side="left", padx=(0, 8))

        ctk.CTkButton(
            actions_frame, text="Log Out",
            font=ctk.CTkFont("Helvetica", 12),
            fg_color="#535353", hover_color="#c0392b",
            text_color=TEXT_PRIMARY, width=76, height=30,
            command=self.logout,
        ).pack(side="left")

        # Welcome Message
        ctk.CTkLabel(
            self.root, text=f"Welcome back, {self.username}! 👋🏾",
            font=ctk.CTkFont("Helvetica", 15),
            text_color=TEXT_PRIMARY,
        ).pack(pady=40)

        ctk.CTkLabel(
            self.root, text="Available Tools",
            font=ctk.CTkFont("Helvetica", 16, weight="bold"),
            text_color=TEXT_PRIMARY,
        ).pack(pady=(0, 15))

        # Status shown while a tool window is opening
        self._status_label = ctk.CTkLabel(
            self.root, text="",
            font=ctk.CTkFont("Helvetica", 11),
            text_color=TEXT_SECONDARY,
        )
        self._status_label.pack(pady=(0, 5))

        # Feature Buttons
        button_specs = [
            ("Music Recognition 🎙️", self.launch_recognition),
            ("Spotify Stats 📝",      self.launch_stats),
            ("Spotify Downloader 🎶", self.launch_stm),
        ]

        for text, cmd in button_specs:
            btn = ctk.CTkButton(
                self.root, text=text,
                font=ctk.CTkFont("Helvetica", 14, weight="bold"),
                fg_color=PRIMARY, hover_color=SECONDARY,
                text_color=BG_COLOR,
                width=350, height=45, corner_radius=8,
                command=cmd,
            )
            btn.pack(pady=10)
            self._buttons.append(btn)

    # Button & window state helpers

    def _set_buttons_loading(self, active_label: str):
        """Disable all feature buttons briefly while a tool window initializes."""
        for btn in self._buttons:
            btn.configure(state="disabled", fg_color=DISABLED_COLOR)
        self._status_label.configure(text=f"Opening {active_label}...")

    def _restore_buttons(self):
        """Re-enable all feature buttons once a tool window is ready."""
        if not self.root.winfo_exists():
            return
        for btn in self._buttons:
            if btn.winfo_exists():
                btn.configure(state="normal", fg_color=PRIMARY)
        if self._status_label.winfo_exists():
            self._status_label.configure(text="")

    def _focus_existing_tool(self, key: str) -> bool:
        entry = self._open_tools.get(key)
        if not entry:
            return False
        win, _ = entry
        try:
            if win.winfo_exists():
                win.deiconify()
                win.lift()
                win.focus_force()
                return True
        except Exception:
            pass
        self._open_tools.pop(key, None)
        return False

    def _launch_tool_window(self, key: str, label: str, factory):
        if self._focus_existing_tool(key):
            return
        self._set_buttons_loading(label)

        def open_tool():
            if not self.root.winfo_exists():
                return
            win = ctk.CTkToplevel(self.root)
            try:
                tool = factory(win)
            except Exception as exc:
                try:
                    win.destroy()
                except Exception:
                    pass
                self._restore_buttons()
                messagebox.showerror("Error", f"Could not open {label}:\n{exc}")
                return

            def close_tool():
                self._open_tools.pop(key, None)
                close_fn = getattr(tool, "close", None)
                if callable(close_fn):
                    close_fn()
                elif win.winfo_exists():
                    win.destroy()
                self._restore_buttons()

            self._open_tools[key] = (win, close_tool)
            win.protocol("WM_DELETE_WINDOW", close_tool)
            self._restore_buttons()
            win.after(80, lambda: (win.lift(), win.focus_force()) if win.winfo_exists() else None)

        self.root.after(50, open_tool)

    def _close_all_tools(self):
        for key, (win, close_fn) in list(self._open_tools.items()):
            self._open_tools.pop(key, None)
            try:
                if callable(close_fn):
                    close_fn()
                elif win.winfo_exists():
                    win.destroy()
            except Exception:
                pass

    def _on_root_close(self):
        self._close_all_tools()
        try:
            self.root.destroy()
        except Exception:
            pass

    # Tool launchers

    def launch_recognition(self):
        def build(win):
            from .music_recognition import MusicRecognitionTool
            return MusicRecognitionTool(win, self.sp, self.username)

        self._launch_tool_window("recognition", "Music Recognition", build)

    def launch_stats(self):
        def build(win):
            from .spotify_stats import SpotifyStatsPage
            return SpotifyStatsPage(win, self.sp, self.username)

        self._launch_tool_window("stats", "Spotify Stats", build)

    def launch_stm(self):
        def build(win):
            from .spotify_downloader import ConversionTool
            return ConversionTool(win, self.sp)

        self._launch_tool_window("downloader", "Spotify Downloader", build)

    # Logout & About

    def logout(self):
        self._close_all_tools()
        clear_remember_me(self.username)
        if callable(self._on_logout):
            self._on_logout()
        else:
            from .main import LoginScreen
            LoginScreen(self.root)

    def show_about(self):
        messagebox.showinfo(
            "About",
            "This is SpotiTool, a Spotify companion app.\n\n"
            "• Identify songs using your microphone or system audio\n"
            "• View your Spotify listening stats\n"
            "• Download songs in multiple audio formats\n\n"
            "Built with Python, CustomTkinter & Spotify API",
        )
