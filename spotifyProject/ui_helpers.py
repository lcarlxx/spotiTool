"""Shared UI helpers: right-click clipboard menus, Shift+Insert, and Spotify URL validation."""
from __future__ import annotations

from queue import Empty, Queue
import tkinter as tk
from typing import Callable

import customtkinter as ctk

from .spotify_auth import parse_spotify_resource


class UiDispatcher:
    """Thread-safe UI callback queue pumped exclusively on the main Tk thread.

    Prevents background threads from ever calling ``widget.after()`` or ``winfo_exists()``
    directly, avoiding Tcl deadlocks and Win32 ``0xc0000008`` invalid-handle crashes on
    window teardown in Python 3.13/3.14.
    """

    def __init__(self, root: tk.Misc, poll_ms: int = 35):
        self._root = root
        self._poll_ms = poll_ms
        self._queue: Queue[Callable[[], None]] = Queue()
        self._closed = False
        self._after_id: str | None = None
        self._schedule_next()

    def _schedule_next(self) -> None:
        if self._closed:
            return
        try:
            if self._root.winfo_exists():
                self._after_id = self._root.after(self._poll_ms, self._pump)
        except Exception:
            self._closed = True

    def _pump(self) -> None:
        self._after_id = None
        if self._closed:
            return
        self.flush()
        self._schedule_next()

    def flush(self) -> None:
        """Execute all currently queued callbacks on the main thread."""
        while not self._closed:
            try:
                cb = self._queue.get_nowait()
            except Empty:
                break
            try:
                if not self._closed and self._root.winfo_exists():
                    cb()
            except Exception:
                pass

    def post(self, callback: Callable[[], None]) -> None:
        """Enqueue ``callback`` from any thread without touching Tcl."""
        if self._closed:
            return
        self._queue.put(callback)

    def close(self) -> None:
        """Stop future dispatches and cancel pending main-thread poll timer."""
        self._closed = True
        if self._after_id is not None:
            try:
                self._root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

_NON_SPOTIFY_HINTS = (
    "youtube.com",
    "youtu.be",
    "music.youtube.com",
    "soundcloud.com",
    "music.apple.com",
    "deezer.com",
    "tidal.com",
)


def validate_spotify_link(
    raw_text: str,
    allowed_kinds: tuple[str, ...] = ("track", "album", "playlist"),
    default_type: str | None = None,
) -> tuple[bool, str, tuple[str, str] | None]:
    """Validate and trim a Spotify link/URI.

    Returns ``(is_valid, friendly_message, (kind, resource_id) | None)``.
    """
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return False, "Please paste a Spotify link first.", None

    parsed = parse_spotify_resource(cleaned, default_type=default_type)
    if parsed is None:
        lower = cleaned.lower()
        if any(domain in lower for domain in _NON_SPOTIFY_HINTS):
            return (
                False,
                "That looks like a non-Spotify link. Please paste an open.spotify.com URL.",
                None,
            )
        kinds_str = (
            allowed_kinds[0]
            if len(allowed_kinds) == 1
            else f"{', '.join(allowed_kinds[:-1])}, or {allowed_kinds[-1]}"
        )
        example = allowed_kinds[0] if allowed_kinds else "track"
        return (
            False,
            f"Invalid link. Paste a valid Spotify {kinds_str} link "
            f"(e.g. https://open.spotify.com/{example}/...).",
            None,
        )

    kind, resource_id = parsed
    if kind not in allowed_kinds:
        if len(allowed_kinds) == 1:
            return (
                False,
                f"That's a Spotify {kind} link — please paste a Spotify {allowed_kinds[0]} link instead.",
                None,
            )
        kinds_str = f"{', '.join(allowed_kinds[:-1])}, or {allowed_kinds[-1]}"
        return (
            False,
            f"Spotify {kind} links aren't supported here — please paste a {kinds_str} link.",
            None,
        )

    return True, f"Valid Spotify {kind} link", (kind, resource_id)


def _inner_tk_entry(entry_widget) -> tk.Entry:
    return getattr(entry_widget, "_entry", entry_widget)


def _is_entry_editable(entry_widget) -> bool:
    try:
        state = str(entry_widget.cget("state")).lower()
    except Exception:
        state = "normal"
    return state not in ("disabled", "readonly")


def _is_secret_entry(entry_widget) -> bool:
    try:
        show_val = entry_widget.cget("show")
        return bool(show_val)
    except Exception:
        return False


def _ensure_ctk_entry_active(entry_widget) -> None:
    """Deactivate CTkEntry placeholder text before programmatic insertion."""
    deactivate_fn = getattr(entry_widget, "_deactivate_placeholder", None)
    if callable(deactivate_fn):
        try:
            deactivate_fn()
        except Exception:
            pass
    try:
        _inner_tk_entry(entry_widget).focus_set()
    except Exception:
        pass


def get_clipboard_text(widget, *, trim: bool = True) -> str | None:
    """Safely read text from the system clipboard, returning None if empty/unavailable."""
    try:
        raw = widget.clipboard_get()
    except tk.TclError:
        return None
    if raw is None:
        return None
    text = str(raw)
    return text.strip() if trim else text


def paste_into_entry(
    entry_widget,
    *,
    trim: bool = True,
    on_change: Callable[[str], None] | None = None,
) -> str:
    """Paste clipboard text into ``entry_widget`` at the cursor/selection."""
    if not _is_entry_editable(entry_widget):
        return "break"
    text = get_clipboard_text(entry_widget, trim=trim)
    if text is None:
        return "break"

    _ensure_ctk_entry_active(entry_widget)
    inner = _inner_tk_entry(entry_widget)
    try:
        if inner.selection_present():
            inner.delete("sel.first", "sel.last")
    except tk.TclError:
        pass
    inner.insert("insert", text)

    if callable(on_change):
        try:
            on_change(entry_widget.get())
        except Exception:
            pass
    return "break"


def copy_from_entry(entry_widget) -> str:
    """Copy current selection from ``entry_widget`` to the clipboard."""
    if _is_secret_entry(entry_widget):
        return "break"
    inner = _inner_tk_entry(entry_widget)
    try:
        if inner.selection_present():
            selected = inner.selection_get()
            inner.clipboard_clear()
            inner.clipboard_append(selected)
    except tk.TclError:
        pass
    return "break"


def cut_from_entry(
    entry_widget,
    *,
    on_change: Callable[[str], None] | None = None,
) -> str:
    """Cut current selection from ``entry_widget`` to the clipboard."""
    if not _is_entry_editable(entry_widget) or _is_secret_entry(entry_widget):
        return "break"
    inner = _inner_tk_entry(entry_widget)
    try:
        if inner.selection_present():
            selected = inner.selection_get()
            inner.clipboard_clear()
            inner.clipboard_append(selected)
            inner.delete("sel.first", "sel.last")
            if callable(on_change):
                on_change(entry_widget.get())
    except tk.TclError:
        pass
    return "break"


def select_all_in_entry(entry_widget) -> str:
    """Select all text in ``entry_widget``."""
    _ensure_ctk_entry_active(entry_widget)
    inner = _inner_tk_entry(entry_widget)
    try:
        inner.select_range(0, "end")
        inner.icursor("end")
    except tk.TclError:
        pass
    return "break"


def attach_entry_context_menu(
    entry_widget: ctk.CTkEntry | tk.Entry,
    *,
    trim_on_paste: bool = True,
    on_change: Callable[[str], None] | None = None,
) -> tk.Menu:
    """Attach a right-click Cut/Copy/Paste/Select All menu + Shift+Insert + Ctrl+V handler."""
    inner = _inner_tk_entry(entry_widget)

    menu = tk.Menu(
        inner,
        tearoff=0,
        bg="#1e222b",
        fg="#f3f5f8",
        activebackground="#1ed760",
        activeforeground="#0f1115",
        relief="flat",
        bd=1,
    )

    menu.add_command(
        label="Cut",
        accelerator="Ctrl+X",
        command=lambda: cut_from_entry(entry_widget, on_change=on_change),
    )
    menu.add_command(
        label="Copy",
        accelerator="Ctrl+C",
        command=lambda: copy_from_entry(entry_widget),
    )
    menu.add_command(
        label="Paste",
        accelerator="Ctrl+V",
        command=lambda: paste_into_entry(entry_widget, trim=trim_on_paste, on_change=on_change),
    )
    menu.add_separator()
    menu.add_command(
        label="Select All",
        accelerator="Ctrl+A",
        command=lambda: select_all_in_entry(entry_widget),
    )

    def show_context_menu(event):
        _ensure_ctk_entry_active(entry_widget)
        is_light = (ctk.get_appearance_mode() or "Dark").lower() == "light"
        if is_light:
            menu.configure(
                bg="#FFFFFF",
                fg="#0F172A",
                activebackground="#16A34A",
                activeforeground="#FFFFFF",
            )
        else:
            menu.configure(
                bg="#1C2330",
                fg="#F1F5F9",
                activebackground="#1ED760",
                activeforeground="#07130B",
            )
        editable = _is_entry_editable(entry_widget)
        secret = _is_secret_entry(entry_widget)
        try:
            has_sel = bool(inner.selection_present())
        except tk.TclError:
            has_sel = False
        has_clip = get_clipboard_text(entry_widget, trim=False) is not None
        has_text = bool(entry_widget.get())

        menu.entryconfigure("Cut", state="normal" if (editable and has_sel and not secret) else "disabled")
        menu.entryconfigure("Copy", state="normal" if (has_sel and not secret) else "disabled")
        menu.entryconfigure("Paste", state="normal" if (editable and has_clip) else "disabled")
        menu.entryconfigure("Select All", state="normal" if has_text else "disabled")

        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def handle_paste(_event=None):
        return paste_into_entry(entry_widget, trim=trim_on_paste, on_change=on_change)

    def handle_cut(_event=None):
        return cut_from_entry(entry_widget, on_change=on_change)

    def handle_select_all(_event=None):
        return select_all_in_entry(entry_widget)

    for target in {entry_widget, inner}:
        try:
            target.bind("<Button-3>", show_context_menu)
            target.bind("<Shift-Insert>", handle_paste)
            target.bind("<Shift-KeyPress-Insert>", handle_paste)
        except Exception:
            pass

    inner.bind("<Control-v>", handle_paste)
    inner.bind("<Control-V>", handle_paste)
    inner.bind("<<Paste>>", handle_paste)
    inner.bind("<Control-x>", handle_cut)
    inner.bind("<Control-X>", handle_cut)
    inner.bind("<Control-a>", handle_select_all)
    inner.bind("<Control-A>", handle_select_all)

    if callable(on_change):
        inner.bind("<KeyRelease>", lambda _e: on_change(entry_widget.get()), add="+")

    # Store reference so Tk doesn't garbage-collect the menu
    setattr(entry_widget, "_context_menu", menu)
    return menu


def bind_escape_navigation(window, on_escape: Callable[[], None]) -> Callable:
    """Bind ``<Escape>`` on ``window`` to invoke ``on_escape`` unless a child dialog is open."""

    def _handle_escape(_event=None):
        try:
            for child in window.winfo_children():
                if isinstance(child, (tk.Toplevel, ctk.CTkToplevel)) and child.winfo_exists():
                    return None
        except Exception:
            pass
        on_escape()
        return "break"

    window.bind("<Escape>", _handle_escape)
    setattr(window, "_escape_nav_handler", _handle_escape)
    return _handle_escape
