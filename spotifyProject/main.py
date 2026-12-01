import threading
from tkinter import messagebox

import customtkinter as ctk

from . import theme
from .auth import (
    clear_remember_me,
    get_remembered_user,
    get_user_spotify_id,
    load_users,
    login_user,
    register_user,
    set_remember_me,
    set_user_spotify_id,
)
from .config import check_startup_paths, validate_spotify_credentials
from .homepage import HomePage
from .logging_setup import setup_logging
from .spotify_auth import get_spotify_client, resolve_cache_path, sync_default_cache
from .ui_helpers import UiDispatcher, attach_entry_context_menu

theme.init_theme("dark")


def _load_logo(size: tuple[int, int], variant: str = "full") -> ctk.CTkImage | None:
    """Return a crisp CTkImage of the SpotiTool logo at the requested size, or None."""
    return theme.load_brand_logo(size, variant=variant)


def _clear_root(root: ctk.CTk) -> None:
    for child in list(root.winfo_children()):
        try:
            child.destroy()
        except Exception:
            pass


class LoginScreen:
    def __init__(self, root: ctk.CTk):
        self.root = root
        _clear_root(self.root)
        self.root.title("SpotiTool — Sign in")
        self.root.geometry("440x600")
        self.root.configure(fg_color=theme.BG_APP)
        self.root.resizable(False, False)
        theme.apply_window_icon(self.root)

        self._logo_img = None
        self._overlay_logo_img = None
        self._loading_overlay = None
        self._loading_msg_label = None
        self._loading_bar = None
        self._busy = False
        self._active = True
        self._ui = UiDispatcher(self.root)

        self.build_ui()

    def _alive(self) -> bool:
        if not self._active:
            return False
        try:
            return bool(self.root.winfo_exists())
        except Exception:
            return False

    def _safe_after(self, delay: int, callback) -> None:
        if not self._active:
            return
        if threading.current_thread() is not threading.main_thread() or delay <= 0:
            self._ui.post(callback)
            return
        if not self._alive():
            return
        try:
            self.root.after(delay, callback)
        except Exception:
            pass

    def build_ui(self):
        outer = ctk.CTkFrame(self.root, fg_color="transparent")
        outer.pack(fill="both", expand=True, padx=theme.SPACE_LG, pady=theme.SPACE_LG)

        card = ctk.CTkFrame(
            outer,
            fg_color=theme.BG_SURFACE,
            corner_radius=theme.RADIUS_LG,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
        )
        card.pack(fill="both", expand=True)

        # Brand header
        brand_box = ctk.CTkFrame(card, fg_color="transparent")
        brand_box.pack(pady=(theme.SPACE_LG, theme.SPACE_MD))

        self._logo_img = _load_logo((112, 112), variant="full")
        if self._logo_img:
            ctk.CTkLabel(
                brand_box, image=self._logo_img, text="", fg_color="transparent"
            ).pack(pady=(0, theme.SPACE_XS))
        else:
            music_ic = theme.get_icon("music", size=32)
            ctk.CTkLabel(
                brand_box, image=music_ic, text="", fg_color="transparent"
            ).pack(pady=(0, theme.SPACE_SM))
            ctk.CTkLabel(
                brand_box,
                text="SpotiTool",
                font=theme.font_hero(),
                text_color=theme.TEXT_PRIMARY,
            ).pack()

        ctk.CTkLabel(
            brand_box,
            text="Sign in to your local profile",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(pady=(theme.SPACE_XS, 0))

        theme.make_divider(card).pack(fill="x", padx=theme.SPACE_LG)

        form = ctk.CTkFrame(card, fg_color="transparent")
        form.pack(fill="x", padx=theme.SPACE_XL, pady=(theme.SPACE_MD, 0))

        # Username
        ctk.CTkLabel(
            form,
            text="Username",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(anchor="w", pady=(theme.SPACE_XS, theme.SPACE_XS))
        self.username_entry = ctk.CTkEntry(
            form,
            placeholder_text="Username",
            font=theme.font_body(),
            height=40,
            corner_radius=theme.RADIUS_SM,
            fg_color=theme.BG_INPUT,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
            text_color=theme.TEXT_PRIMARY,
        )
        self.username_entry.pack(fill="x")
        self.username_entry.bind("<Return>", lambda _e: self.handle_login())
        attach_entry_context_menu(self.username_entry, trim_on_paste=True)

        # Password
        ctk.CTkLabel(
            form,
            text="Password",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(anchor="w", pady=(theme.SPACE_MD, theme.SPACE_XS))
        self.password_entry = ctk.CTkEntry(
            form,
            placeholder_text="Password",
            font=theme.font_body(),
            height=40,
            corner_radius=theme.RADIUS_SM,
            show="•",
            fg_color=theme.BG_INPUT,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
            text_color=theme.TEXT_PRIMARY,
        )
        self.password_entry.pack(fill="x")
        self.password_entry.bind("<Return>", lambda _e: self.handle_login())
        attach_entry_context_menu(self.password_entry, trim_on_paste=False)

        # Remember Me
        self.remember_var = ctk.BooleanVar()
        ctk.CTkCheckBox(
            form,
            text="Remember me",
            variable=self.remember_var,
            checkbox_width=16,
            checkbox_height=16,
            corner_radius=4,
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            border_color=theme.BORDER_STRONG,
            text_color=theme.TEXT_SECONDARY,
            font=theme.font_caption(),
        ).pack(pady=(theme.SPACE_MD, theme.SPACE_MD), anchor="w")

        # Primary & secondary actions (single focal CTA)
        ctk.CTkButton(
            form,
            text="Sign in",
            font=theme.font_body_bold(),
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.TEXT_ON_ACCENT,
            height=40,
            corner_radius=theme.RADIUS_SM,
            command=self.handle_login,
        ).pack(fill="x", pady=(0, theme.SPACE_SM))

        ctk.CTkButton(
            form,
            text="Create account",
            font=theme.font_body(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            height=36,
            corner_radius=theme.RADIUS_SM,
            command=self.handle_register,
        ).pack(fill="x")

        # Inline status / error feedback
        self.status_label = ctk.CTkLabel(
            card,
            text="",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
            wraplength=320,
            justify="center",
        )
        self.status_label.pack(pady=(theme.SPACE_MD, theme.SPACE_MD), padx=theme.SPACE_LG)

    def _set_feedback(self, text: str, kind: str = "info"):
        if not self._alive() or not self.status_label.winfo_exists():
            return
        colors = {
            "error": theme.DANGER,
            "success": theme.SUCCESS,
            "info": theme.TEXT_SECONDARY,
        }
        self.status_label.configure(text=text, text_color=colors.get(kind, theme.TEXT_SECONDARY))

    # Loading overlay

    def _show_loading(self, message: str = "Connecting to Spotify…"):
        if self._loading_overlay is not None:
            self._update_loading_msg(message)
            return

        overlay = ctk.CTkFrame(self.root, fg_color=theme.BG_APP, corner_radius=0)
        overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        self._loading_overlay = overlay

        center = ctk.CTkFrame(
            overlay,
            fg_color=theme.BG_SURFACE,
            corner_radius=theme.RADIUS_LG,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
        )
        center.place(relx=0.5, rely=0.5, anchor="center", relwidth=0.84)

        self._overlay_logo_img = _load_logo((108, 108), variant="full")
        if self._overlay_logo_img:
            ctk.CTkLabel(
                center, image=self._overlay_logo_img, text="", fg_color="transparent"
            ).pack(pady=(32, 12))
        else:
            ic = theme.get_icon("music", size=40, light_color="#16A34A", dark_color="#1ED760")
            ctk.CTkLabel(center, image=ic, text="", fg_color="transparent").pack(pady=(32, 12))

        self._loading_msg_label = ctk.CTkLabel(
            center,
            text=message,
            font=theme.font_body_bold(),
            text_color=theme.TEXT_PRIMARY,
            wraplength=310,
        )
        self._loading_msg_label.pack(pady=4, padx=20)

        self._loading_bar = ctk.CTkProgressBar(
            center,
            width=240,
            height=4,
            corner_radius=2,
            mode="indeterminate",
            progress_color=theme.ACCENT,
            fg_color=theme.BG_CARD,
        )
        self._loading_bar.pack(pady=theme.SPACE_MD)
        self._loading_bar.start()

        ctk.CTkLabel(
            center,
            text="Complete sign-in in your browser if prompted.",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(pady=(0, theme.SPACE_LG))

    def _update_loading_msg(self, message: str):
        if self._loading_msg_label and self._loading_msg_label.winfo_exists():
            self._loading_msg_label.configure(text=message)

    def _hide_loading(self):
        if self._loading_bar:
            try:
                self._loading_bar.stop()
            except Exception:
                pass
        if self._loading_overlay and self._loading_overlay.winfo_exists():
            self._loading_overlay.destroy()
        self._loading_overlay = None
        self._loading_msg_label = None
        self._loading_bar = None

    # Login / Register

    def handle_login(self):
        if self._busy or not self._active:
            return
        username = self.username_entry.get().strip().lower()
        password = self.password_entry.get()
        if not username or not password:
            self._set_feedback("Please enter both your username and password.", "error")
            return
        success, message = login_user(username, password)
        if success:
            self._set_feedback(message, "success")
            set_remember_me(username, self.remember_var.get())
            self.verify_spotify_account(username)
        else:
            self._set_feedback(message, "error")

    def handle_register(self):
        if self._busy or not self._active:
            return
        username = self.username_entry.get().strip().lower()
        password = self.password_entry.get()
        if not username or not password:
            self._set_feedback("Please choose a username and password.", "error")
            return
        success, message = register_user(username, password)
        if success:
            self._set_feedback(message, "success")
            set_remember_me(username, self.remember_var.get())
            messagebox.showinfo(
                "Account Created",
                "Account created! Next, link your Spotify account.",
            )
            self.verify_spotify_account(username)
        else:
            self._set_feedback(message, "error")

    # Spotify auth (threaded)

    def _user_cache_path(self, username: str):
        users = load_users()
        other_linked = any(
            u.strip().lower() != username and bool(d.get("spotify_id"))
            for u, d in users.items()
        )
        return resolve_cache_path(username, seed_from_default=not other_linked)

    def verify_spotify_account(self, username: str):
        if not self._active:
            return
        try:
            validate_spotify_credentials()
        except ValueError as exc:
            self._busy = False
            messagebox.showerror("Spotify Credentials Required", str(exc))
            return

        self._busy = True
        self._show_loading("Connecting to Spotify…")
        cache_path = self._user_cache_path(username)

        def worker():
            try:
                sp = get_spotify_client(username=username, cache_path=cache_path)
                sp_user = sp.current_user()
                display_name = sp_user.get("display_name") or sp_user.get("id", "Unknown")
                self._safe_after(
                    0,
                    lambda: self._on_spotify_connected(
                        username, sp, sp_user, display_name, cache_path
                    ),
                )
            except Exception as exc:
                err_msg = str(exc)
                self._safe_after(0, lambda: self._on_spotify_error(username, err_msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_spotify_connected(self, username: str, sp, sp_user: dict, display_name: str, cache_path):
        if not self._alive():
            return
        self._busy = False
        self._hide_loading()

        spotify_id = sp_user.get("id")
        expected_id = get_user_spotify_id(username)
        if expected_id and spotify_id and expected_id == spotify_id:
            sync_default_cache(cache_path)
            self.open_homepage(username, sp)
            return

        answer = messagebox.askyesno(
            "Confirm Spotify Account",
            f"The linked Spotify account is:\n\n{display_name}\n\nContinue with this account?",
        )
        if answer:
            if spotify_id:
                set_user_spotify_id(username, spotify_id)
            sync_default_cache(cache_path)
            self.open_homepage(username, sp)
        else:
            self.link_spotify(username, force_reauth=True)

    def _on_spotify_error(self, username: str, err_msg: str):
        if not self._alive():
            return
        self._busy = False
        self._hide_loading()
        self._set_feedback("Could not connect to Spotify.", "error")
        retry = messagebox.askyesno(
            "Spotify Connection Error",
            f"Could not reach Spotify:\n{err_msg}\n\nOpen browser to sign in again?",
        )
        if retry:
            self.link_spotify(username, force_reauth=True)

    def link_spotify(self, username: str, force_reauth: bool = False):
        if not self._active:
            return
        try:
            validate_spotify_credentials()
        except ValueError as exc:
            self._busy = False
            messagebox.showerror("Spotify Credentials Required", str(exc))
            return

        self._busy = True
        self._show_loading("Complete Spotify authorization in your browser…")
        cache_path = self._user_cache_path(username)

        def worker():
            try:
                sp = get_spotify_client(
                    force_reauth=force_reauth,
                    username=username,
                    cache_path=cache_path,
                )
                sp_user = sp.current_user()
                self._safe_after(
                    0, lambda: self._on_spotify_linked(username, sp, sp_user, cache_path)
                )
            except Exception as exc:
                err_msg = str(exc)
                self._safe_after(0, lambda: self._on_link_error(err_msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_spotify_linked(self, username: str, sp, sp_user: dict, cache_path):
        if not self._alive():
            return
        self._busy = False
        self._hide_loading()
        spotify_id = sp_user.get("id")
        if spotify_id:
            set_user_spotify_id(username, spotify_id)
        sync_default_cache(cache_path)
        display_name = sp_user.get("display_name") or spotify_id or "Unknown"
        messagebox.showinfo("Spotify Linked", f"Spotify account '{display_name}' linked!")
        self.open_homepage(username, sp)

    def _on_link_error(self, err_msg: str):
        if not self._alive():
            return
        self._busy = False
        self._hide_loading()
        self._set_feedback("Spotify authorization failed.", "error")
        messagebox.showerror("Spotify Error", f"Spotify linking failed:\n{err_msg}")

    def open_homepage(self, username: str, sp=None):
        if not self._alive():
            return
        self._active = False
        self._ui.close()

        def handle_logout():
            clear_remember_me(username)
            LoginScreen(self.root)

        HomePage(self.root, username, sp=sp, on_logout=handle_logout)


def main():
    setup_logging()
    theme.set_windows_app_id()
    dl_notice = None
    try:
        _dl_dir, dl_notice = check_startup_paths()
    except Exception:
        dl_notice = None
    root = ctk.CTk()
    remembered_user = get_remembered_user()
    login_screen = LoginScreen(root)
    if dl_notice:
        root.after(200, lambda msg=dl_notice: messagebox.showwarning("Download Folder Changed", msg))
    if remembered_user:
        login_screen._busy = True
        login_screen._set_feedback(f"Welcome back, {remembered_user}! Signing you in…", "info")
        root.update_idletasks()
        root.after(350, lambda: login_screen.verify_spotify_account(remembered_user))
    root.mainloop()


if __name__ == "__main__":
    main()
