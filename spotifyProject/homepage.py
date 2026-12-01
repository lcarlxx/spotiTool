from tkinter import messagebox

import customtkinter as ctk

from . import __version__, theme
from .auth import clear_remember_me
from .spotify_auth import get_spotify_client


def _load_logo(size: tuple[int, int], variant: str = "mark") -> ctk.CTkImage | None:
    """Return a crisp CTkImage of the SpotiTool logo at the requested size, or None."""
    return theme.load_brand_logo(size, variant=variant)


class HomePage:
    def __init__(self, root, username: str, sp=None, on_logout=None):
        self.root = root
        self.username = username
        self.sp = sp if sp is not None else get_spotify_client(username=username)
        self._on_logout = on_logout
        self._logo_img = None
        self._about_win = None
        self._about_logo_img = None
        self._active = True
        self._pending_after_id: str | None = None
        self._buttons: list[ctk.CTkButton] = []
        # key -> (toplevel_window, close_callable)
        self._open_tools: dict[str, tuple[ctk.CTkToplevel, object]] = {}

        for child in list(self.root.winfo_children()):
            try:
                child.destroy()
            except Exception:
                pass

        self.root.title("SpotiTool")
        self.root.geometry("600x430")
        self.root.configure(fg_color=theme.BG_APP)
        self.root.resizable(True, True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_root_close)
        theme.apply_window_icon(self.root)

        self.build_ui()
        try:
            self.root.update_idletasks()
            scale = float(ctk.ScalingTracker.get_window_scaling(self.root) or 1.0)
            req_w = max(580, int(round(self.root.winfo_reqwidth() / scale)) + 16)
            req_h = int(round(self.root.winfo_reqheight() / scale)) + 4
            self.root.geometry(f"{req_w}x{req_h}")
            self.root.minsize(req_w, req_h)
        except Exception:
            pass

    def build_ui(self):
        # Quiet Top Bar
        header = ctk.CTkFrame(
            self.root,
            fg_color=theme.BG_SURFACE,
            corner_radius=0,
        )
        header.pack(fill="x")

        header_inner = ctk.CTkFrame(header, fg_color="transparent")
        header_inner.pack(fill="x", padx=theme.SPACE_LG, pady=12)

        brand_frame = ctk.CTkFrame(header_inner, fg_color="transparent")
        brand_frame.pack(side="left")

        self._logo_img = _load_logo((32, 32), variant="mark")
        if self._logo_img:
            ctk.CTkLabel(
                brand_frame, image=self._logo_img, text="", fg_color="transparent"
            ).pack(side="left", padx=(0, 12))
        else:
            ic = theme.get_icon("music", size=24)
            ctk.CTkLabel(brand_frame, image=ic, text="", fg_color="transparent").pack(
                side="left", padx=(0, 12)
            )

        title_stack = ctk.CTkFrame(brand_frame, fg_color="transparent")
        title_stack.pack(side="left")
        ctk.CTkLabel(
            title_stack,
            text="SpotiTool",
            font=theme.font_title(),
            text_color=theme.TEXT_PRIMARY,
        ).pack(anchor="w")
        ctk.CTkLabel(
            title_stack,
            text=self.username,
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(anchor="w")

        actions_frame = ctk.CTkFrame(header_inner, fg_color="transparent")
        actions_frame.pack(side="right")

        theme_icon = theme.get_icon("theme", size=theme.ICON_SIZE)
        self._theme_btn = ctk.CTkButton(
            actions_frame,
            text="Theme",
            image=theme_icon,
            compound="left",
            font=theme.font_caption(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=84,
            height=32,
            corner_radius=theme.RADIUS_SM,
            command=self._handle_theme_toggle,
        )
        self._theme_btn.pack(side="left", padx=(0, theme.SPACE_SM))

        ctk.CTkButton(
            actions_frame,
            text="About",
            font=theme.font_caption(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=64,
            height=32,
            corner_radius=theme.RADIUS_SM,
            command=self.show_about,
        ).pack(side="left", padx=(0, theme.SPACE_SM))

        self._logout_btn = ctk.CTkButton(
            actions_frame,
            text="Log out",
            font=theme.font_caption(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.DANGER,
            text_color=theme.TEXT_PRIMARY,
            width=72,
            height=32,
            corner_radius=theme.RADIUS_SM,
            command=self.logout,
        )
        self._logout_btn.pack(side="left")

        theme.make_divider(self.root).pack(fill="x")

        # Main Content Container
        body = ctk.CTkFrame(self.root, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=theme.SPACE_LG, pady=(theme.SPACE_LG, theme.SPACE_MD))

        top_meta = ctk.CTkFrame(body, fg_color="transparent")
        top_meta.pack(fill="x", pady=(0, theme.SPACE_SM))

        ctk.CTkLabel(
            top_meta,
            text="Tools",
            font=theme.font_section(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(side="left")

        self._status_label = ctk.CTkLabel(
            top_meta,
            text="",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        )
        self._status_label.pack(side="right")

        # Single unified surface with hairline row dividers (replaces stacked card chrome)
        tool_list = ctk.CTkFrame(
            body,
            fg_color=theme.BG_SURFACE,
            corner_radius=theme.RADIUS_MD,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
        )
        tool_list.pack(fill="x")

        tool_specs = [
            (
                "mic",
                "Music Recognition",
                "Identify songs from microphone, system audio, or both.",
                self.launch_recognition,
            ),
            (
                "stats",
                "Listening Stats",
                "Live playback, top artists, top tracks, and recent history.",
                self.launch_stats,
            ),
            (
                "download",
                "Audio Downloader",
                "Download tracks, albums, and playlists in six audio formats.",
                self.launch_stm,
            ),
        ]

        chevron_ic = theme.get_icon(
            "chevron_right",
            size=theme.ICON_SIZE,
            light_color=theme.ICON_LIGHT_MUTED,
            dark_color=theme.ICON_DARK_MUTED,
        )

        for idx, (icon_name, title, subtitle, cmd) in enumerate(tool_specs):
            if idx > 0:
                theme.make_divider(tool_list).pack(fill="x", padx=theme.SPACE_MD)

            row_frame = ctk.CTkFrame(
                tool_list,
                fg_color="transparent",
                corner_radius=theme.RADIUS_SM,
            )
            row_frame.pack(fill="x", padx=theme.SPACE_SM, pady=theme.SPACE_SM)
            theme.attach_card_hover(
                row_frame, normal_color="transparent", hover_color=theme.BG_CARD
            )

            inner = ctk.CTkFrame(row_frame, fg_color="transparent")
            inner.pack(fill="x", padx=12, pady=12)

            ic = theme.get_icon(
                icon_name,
                size=theme.ICON_SIZE,
                light_color=theme.ICON_LIGHT_MUTED,
                dark_color=theme.ICON_DARK_MUTED,
            )
            icon_lbl = ctk.CTkLabel(
                inner, image=ic, text="", fg_color="transparent", width=24
            )
            icon_lbl.pack(side="left", padx=(0, 12))

            text_col = ctk.CTkFrame(inner, fg_color="transparent")
            text_col.pack(side="left", fill="x", expand=True)
            title_lbl = ctk.CTkLabel(
                text_col,
                text=title,
                font=theme.font_body_bold(),
                text_color=theme.TEXT_PRIMARY,
                anchor="w",
            )
            title_lbl.pack(anchor="w")
            sub_lbl = ctk.CTkLabel(
                text_col,
                text=subtitle,
                font=theme.font_caption(),
                text_color=theme.TEXT_SECONDARY,
                anchor="w",
            )
            sub_lbl.pack(anchor="w", pady=(2, 0))

            btn = ctk.CTkButton(
                inner,
                text="Open",
                image=chevron_ic,
                compound="right",
                font=theme.font_caption(),
                fg_color=theme.BTN_SECONDARY,
                hover_color=theme.BTN_SECONDARY_HOVER,
                text_color=theme.TEXT_PRIMARY,
                width=80,
                height=32,
                corner_radius=theme.RADIUS_SM,
                command=cmd,
            )
            btn.pack(side="right", padx=(12, 0))
            self._buttons.append(btn)

            for click_target in (row_frame, inner, icon_lbl, text_col, title_lbl, sub_lbl):
                click_target.bind("<Button-1>", lambda _e, action=cmd: action())

        ctk.CTkLabel(
            body,
            text="Press Esc inside any tool to return here.",
            font=theme.font_caption(),
            text_color=theme.TEXT_MUTED,
        ).pack(anchor="w", pady=(12, 0))

    def _handle_theme_toggle(self):
        new_mode = theme.toggle_appearance_mode()
        if self._status_label.winfo_exists():
            self._status_label.configure(text=f"{new_mode} theme")

    def _set_buttons_loading(self, active_label: str):
        for btn in self._buttons:
            if btn.winfo_exists():
                btn.configure(state="disabled", fg_color=theme.BTN_DISABLED)
        if self._status_label.winfo_exists():
            self._status_label.configure(text=f"Opening {active_label}…")

    def _restore_buttons(self):
        if not self._active or not self.root.winfo_exists():
            return
        for btn in self._buttons:
            if btn.winfo_exists():
                btn.configure(state="normal", fg_color=theme.BTN_SECONDARY)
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

    def _return_to_home(self):
        """Restore and focus the workspace window after returning from a tool screen."""
        if not self._active:
            return
        try:
            if self.root.winfo_exists():
                self.root.deiconify()
                self.root.lift()
                self.root.focus_force()
        except Exception:
            pass

    def _launch_tool_window(self, key: str, label: str, factory):
        if not self._active:
            return
        if self._focus_existing_tool(key):
            return
        self._set_buttons_loading(label)

        def open_tool():
            self._pending_after_id = None
            if not self._active or not self.root.winfo_exists():
                return
            win = ctk.CTkToplevel(self.root)
            tool_holder: dict[str, object] = {}

            def close_tool():
                self._open_tools.pop(key, None)
                tool_obj = tool_holder.get("tool")
                close_fn = getattr(tool_obj, "close", None)
                if callable(close_fn):
                    close_fn()
                elif win.winfo_exists():
                    win.destroy()
                self._restore_buttons()
                self._return_to_home()

            try:
                tool = factory(win, close_tool)
                tool_holder["tool"] = tool
            except Exception as exc:
                try:
                    win.destroy()
                except Exception:
                    pass
                self._restore_buttons()
                messagebox.showerror("Error", f"Could not open {label}:\n{exc}")
                return

            self._open_tools[key] = (win, close_tool)
            win.protocol("WM_DELETE_WINDOW", close_tool)
            self._restore_buttons()
            win.after(
                80,
                lambda: (win.lift(), win.focus_force())
                if self._active and win.winfo_exists()
                else None,
            )

        self._pending_after_id = self.root.after(40, open_tool)

    def _close_all_tools(self):
        if self._pending_after_id is not None:
            try:
                self.root.after_cancel(self._pending_after_id)
            except Exception:
                pass
            self._pending_after_id = None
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
        self._active = False
        self._close_all_tools()
        try:
            self.root.destroy()
        except Exception:
            pass

    # Tool launchers

    def launch_recognition(self):
        def build(win, on_back):
            from .music_recognition import MusicRecognitionTool
            return MusicRecognitionTool(win, self.sp, self.username, on_back=on_back)

        self._launch_tool_window("recognition", "Music Recognition", build)

    def launch_stats(self):
        def build(win, on_back):
            from .spotify_stats import SpotifyStatsPage
            return SpotifyStatsPage(win, self.sp, self.username, on_back=on_back)

        self._launch_tool_window("stats", "Spotify Stats", build)

    def launch_stm(self):
        def build(win, on_back):
            from .spotify_downloader import ConversionTool
            return ConversionTool(win, self.sp, on_back=on_back)

        self._launch_tool_window("downloader", "Spotify Downloader", build)

    # Logout & About

    def logout(self):
        self._active = False
        self._close_all_tools()
        clear_remember_me(self.username)
        if callable(self._on_logout):
            self._on_logout()
        else:
            from .main import LoginScreen
            LoginScreen(self.root)

    def show_about(self):
        if self._about_win is not None:
            try:
                if self._about_win.winfo_exists():
                    self._about_win.lift()
                    self._about_win.focus_force()
                    return self._about_win
            except Exception:
                pass
            self._about_win = None

        dialog = ctk.CTkToplevel(self.root)
        self._about_win = dialog
        dialog.title("About SpotiTool")
        dialog.geometry("420x360")
        dialog.resizable(False, False)
        dialog.configure(fg_color=theme.BG_SURFACE)
        dialog.transient(self.root)
        theme.apply_window_icon(dialog)

        def close_about(_e=None):
            self._about_win = None
            try:
                if dialog.winfo_exists():
                    dialog.destroy()
            except Exception:
                pass
            return "break"

        dialog.protocol("WM_DELETE_WINDOW", close_about)
        dialog.bind("<Escape>", close_about)
        setattr(dialog, "_escape_nav_handler", close_about)

        body = ctk.CTkFrame(dialog, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=24, pady=20)

        self._about_logo_img = _load_logo((108, 108), variant="full")
        if self._about_logo_img:
            ctk.CTkLabel(
                body, image=self._about_logo_img, text="", fg_color="transparent"
            ).pack(pady=(4, 8))
        else:
            ctk.CTkLabel(
                body, text="SpotiTool", font=theme.font_hero(), text_color=theme.TEXT_PRIMARY
            ).pack(pady=(8, 4))

        ctk.CTkLabel(
            body,
            text=f"Version {__version__}",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack()

        ctk.CTkLabel(
            body,
            text=(
                "Recognize music from Microphone, System Audio, or Both.\n"
                "Track live playback and listening stats.\n"
                "Download tracks, albums, and playlists with metadata."
            ),
            font=theme.font_body(),
            text_color=theme.TEXT_SECONDARY,
            justify="center",
            wraplength=350,
        ).pack(pady=(14, 18))

        ctk.CTkButton(
            body,
            text="Close",
            font=theme.font_body_bold(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=110,
            height=34,
            corner_radius=theme.RADIUS_SM,
            command=close_about,
        ).pack()

        try:
            dialog.grab_set()
            dialog.focus_force()
        except Exception:
            pass
        return dialog
