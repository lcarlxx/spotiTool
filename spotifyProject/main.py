import threading
from tkinter import messagebox

import customtkinter as ctk
from PIL import Image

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
from .config import RESOURCE_DIR, validate_spotify_credentials
from .homepage import HomePage
from .logging_setup import setup_logging
from .spotify_auth import get_spotify_client, resolve_cache_path, sync_default_cache

# Color Palette
BG_COLOR       = "#232723"
PRIMARY        = "#62d089"
TEXT_PRIMARY   = "#e1ece3"
SECONDARY      = "#457e59"
TEXT_SECONDARY = "#a8b2a8"

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("green")

# Logo loader
_LOGO_PATH = RESOURCE_DIR / "spotiTool_logo-blurred.png"


def _load_logo(size: tuple[int, int]) -> ctk.CTkImage | None:
    """Return a CTkImage of the SpotiTool logo at the requested size, or None."""
    try:
        img = Image.open(_LOGO_PATH).resize(size, Image.Resampling.LANCZOS)
        return ctk.CTkImage(light_image=img, dark_image=img, size=size)
    except Exception:
        return None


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
        self.root.title("SpotiTool - Login")
        self.root.geometry("400x600")
        self.root.configure(fg_color=BG_COLOR)
        self.root.resizable(False, False)

        self._logo_img = None
        self._overlay_logo_img = None
        self._loading_overlay = None
        self._loading_msg_label = None
        self._loading_bar = None
        self._busy = False

        self.build_ui()

    def _alive(self) -> bool:
        try:
            return bool(self.root.winfo_exists())
        except Exception:
            return False

    def _safe_after(self, delay: int, callback) -> None:
        if not self._alive():
            return
        try:
            self.root.after(delay, callback)
        except Exception:
            pass

    def build_ui(self):
        # Title row: logo + fallback wordmark
        title_frame = ctk.CTkFrame(self.root, fg_color=BG_COLOR)
        title_frame.pack(pady=40)

        self._logo_img = _load_logo((150, 150))
        if self._logo_img:
            ctk.CTkLabel(
                title_frame, image=self._logo_img, text="", fg_color=BG_COLOR
            ).pack(side="left", padx=(0, 10))
        else:
            ctk.CTkLabel(
                title_frame, text="🎵",
                font=ctk.CTkFont("Helvetica", 36),
                fg_color=BG_COLOR, text_color=PRIMARY,
            ).pack(side="left", padx=(0, 6))

            ctk.CTkLabel(
                title_frame, text="SpotiTool",
                font=ctk.CTkFont("Helvetica", 28, weight="bold"),
                fg_color=BG_COLOR, text_color=PRIMARY,
            ).pack(side="left")

        # Username
        ctk.CTkLabel(
            self.root, text="Username", font=ctk.CTkFont("Helvetica", 12),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=50)
        self.username_entry = ctk.CTkEntry(
            self.root, font=ctk.CTkFont("Helvetica", 13),
            width=300, fg_color=BG_COLOR, border_color=TEXT_SECONDARY,
            text_color=TEXT_PRIMARY,
        )
        self.username_entry.pack(pady=8, padx=50)
        self.username_entry.bind("<Return>", lambda _e: self.handle_login())

        # Password
        ctk.CTkLabel(
            self.root, text="Password", font=ctk.CTkFont("Helvetica", 12),
            text_color=TEXT_PRIMARY,
        ).pack(anchor="w", padx=50, pady=(10, 0))
        self.password_entry = ctk.CTkEntry(
            self.root, font=ctk.CTkFont("Helvetica", 13),
            width=300, show="•", fg_color=BG_COLOR, border_color=TEXT_SECONDARY,
            text_color=TEXT_PRIMARY,
        )
        self.password_entry.pack(pady=8, padx=50)
        self.password_entry.bind("<Return>", lambda _e: self.handle_login())

        # Remember Me
        self.remember_var = ctk.BooleanVar()
        ctk.CTkCheckBox(
            self.root, text="Remember Me",
            variable=self.remember_var,
            fg_color=PRIMARY, hover_color=SECONDARY,
            text_color=TEXT_SECONDARY, font=ctk.CTkFont("Helvetica", 11),
        ).pack(pady=12, anchor="w", padx=50)

        # Buttons
        ctk.CTkButton(
            self.root, text="Login",
            font=ctk.CTkFont("Helvetica", 13, weight="bold"),
            fg_color=PRIMARY, hover_color=SECONDARY, text_color=BG_COLOR,
            width=300, height=35, command=self.handle_login,
        ).pack(pady=(15, 8), padx=50)

        ctk.CTkButton(
            self.root, text="Create Account",
            font=ctk.CTkFont("Helvetica", 12),
            fg_color=TEXT_SECONDARY, hover_color=SECONDARY, text_color=BG_COLOR,
            width=300, height=35, command=self.handle_register,
        ).pack(pady=8, padx=50)

        # Status
        self.status_label = ctk.CTkLabel(
            self.root, text="", font=ctk.CTkFont("Helvetica", 11),
            text_color=TEXT_SECONDARY,
        )
        self.status_label.pack(pady=15)

    # Loading overlay

    def _show_loading(self, message: str = "Connecting to Spotify..."):
        """Cover the login form with an animated loading overlay."""
        if self._loading_overlay is not None:
            self._update_loading_msg(message)
            return

        overlay = ctk.CTkFrame(self.root, fg_color=BG_COLOR, corner_radius=0)
        overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        self._loading_overlay = overlay

        self._overlay_logo_img = _load_logo((150, 150))
        if self._overlay_logo_img:
            ctk.CTkLabel(
                overlay, image=self._overlay_logo_img, text="", fg_color=BG_COLOR
            ).pack(expand=True, pady=(60, 6))
        else:
            ctk.CTkLabel(
                overlay, text="🎵",
                font=ctk.CTkFont("Helvetica", 64),
                fg_color=BG_COLOR, text_color=PRIMARY,
            ).pack(expand=True, pady=(70, 4))

        self._loading_msg_label = ctk.CTkLabel(
            overlay, text=message,
            font=ctk.CTkFont("Helvetica", 13),
            text_color=TEXT_PRIMARY, wraplength=340,
        )
        self._loading_msg_label.pack(pady=6)

        self._loading_bar = ctk.CTkProgressBar(
            overlay, width=260, mode="indeterminate",
            progress_color=PRIMARY, fg_color=SECONDARY,
        )
        self._loading_bar.pack(pady=14)
        self._loading_bar.start()

        ctk.CTkLabel(
            overlay, text="This may open a browser window",
            font=ctk.CTkFont("Helvetica", 10),
            text_color=TEXT_SECONDARY,
        ).pack(pady=(0, 20))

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
        if self._busy:
            return
        username = self.username_entry.get().strip().lower()
        password = self.password_entry.get()
        if not username or not password:
            self.status_label.configure(text="Please fill in all fields.")
            return
        success, message = login_user(username, password)
        if success:
            set_remember_me(username, self.remember_var.get())
            self.verify_spotify_account(username)
        else:
            self.status_label.configure(text=message)

    def handle_register(self):
        if self._busy:
            return
        username = self.username_entry.get().strip().lower()
        password = self.password_entry.get()
        if not username or not password:
            self.status_label.configure(text="Please fill in all fields.")
            return
        success, message = register_user(username, password)
        if success:
            set_remember_me(username, self.remember_var.get())
            messagebox.showinfo(
                "Account Created Successfully!",
                "Account created! Now link your Spotify account.",
            )
            self.verify_spotify_account(username)
        else:
            self.status_label.configure(text=message)

    # Spotify auth (threaded)

    def _user_cache_path(self, username: str):
        users = load_users()
        other_linked = any(
            u.strip().lower() != username and bool(d.get("spotify_id"))
            for u, d in users.items()
        )
        return resolve_cache_path(username, seed_from_default=not other_linked)

    def verify_spotify_account(self, username: str):
        """Connect to Spotify in a background thread so the UI stays responsive."""
        try:
            validate_spotify_credentials()
        except ValueError as exc:
            messagebox.showerror("Spotify Credentials Required", str(exc))
            return

        self._busy = True
        self._show_loading("Connecting to Spotify...")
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
            f"The linked Spotify account is:\n\n🎵 {display_name}\n\nIs this correct?",
        )
        if answer:
            if spotify_id:
                set_user_spotify_id(username, spotify_id)
            sync_default_cache(cache_path)
            self.open_homepage(username, sp)
        else:
            self.link_spotify(username, force_reauth=True)

    def _on_spotify_error(self, username: str, err_msg: str):
        self._busy = False
        self._hide_loading()
        retry = messagebox.askyesno(
            "Spotify Error",
            f"Could not reach Spotify:\n{err_msg}\n\nOpen browser to log in again?",
        )
        if retry:
            self.link_spotify(username, force_reauth=True)

    def link_spotify(self, username: str, force_reauth: bool = False):
        """Re-authenticate with Spotify in a background thread."""
        try:
            validate_spotify_credentials()
        except ValueError as exc:
            messagebox.showerror("Spotify Credentials Required", str(exc))
            return

        self._busy = True
        self._show_loading("Complete the login in your browser, then return here.")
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
        self._busy = False
        self._hide_loading()
        spotify_id = sp_user.get("id")
        if spotify_id:
            set_user_spotify_id(username, spotify_id)
        sync_default_cache(cache_path)
        display_name = sp_user.get("display_name") or spotify_id or "Unknown"
        messagebox.showinfo("Linked!", f"Spotify account '{display_name}' linked!")
        self.open_homepage(username, sp)

    def _on_link_error(self, err_msg: str):
        self._busy = False
        self._hide_loading()
        messagebox.showerror("Spotify Error", f"Spotify linking failed:\n{err_msg}")

    # Navigation (reuses the single CTk root — never starts a nested mainloop)

    def open_homepage(self, username: str, sp=None):
        if not self._alive():
            return

        def handle_logout():
            clear_remember_me(username)
            LoginScreen(self.root)

        HomePage(self.root, username, sp=sp, on_logout=handle_logout)


def main():
    setup_logging()
    root = ctk.CTk()
    remembered_user = get_remembered_user()
    login_screen = LoginScreen(root)
    if remembered_user:
        login_screen.status_label.configure(
            text=f"Welcome back {remembered_user}! Logging in automatically..."
        )
        root.update_idletasks()
        root.after(400, lambda: login_screen.verify_spotify_account(remembered_user))
    root.mainloop()


if __name__ == "__main__":
    main()
