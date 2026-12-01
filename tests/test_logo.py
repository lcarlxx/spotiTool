"""Tests for Issue 2: SpotiTool brand logo assets and window icon wiring."""
from __future__ import annotations

import customtkinter as ctk
from PIL import Image

from spotifyProject import theme
from spotifyProject.config import PROJECT_ROOT
from spotifyProject.homepage import HomePage


def test_brand_assets_exist_and_ico_is_multisize():
    mark_path = theme.get_logo_path("mark")
    full_path = theme.get_logo_path("full")
    ico_path = theme.get_logo_path("ico")

    assert mark_path.is_file(), f"Missing {mark_path}"
    assert full_path.is_file(), f"Missing {full_path}"
    assert ico_path.is_file(), f"Missing {ico_path}"

    with Image.open(mark_path) as mark:
        assert mark.mode == "RGBA"
        assert mark.size == (512, 512)

    with Image.open(full_path) as full:
        assert full.mode == "RGBA"
        assert full.size == (512, 512)

    with Image.open(ico_path) as ico:
        sizes = set(ico.info.get("sizes") or [])
        for required in ((16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)):
            assert required in sizes, f"ICO missing {required}; got {sizes}"


def test_load_brand_logo_and_window_icon(ctk_root):
    mark = theme.load_brand_logo((36, 36), variant="mark")
    full = theme.load_brand_logo((108, 108), variant="full")
    assert isinstance(mark, ctk.CTkImage)
    assert isinstance(full, ctk.CTkImage)
    # Cached return
    assert theme.load_brand_logo((36, 36), variant="mark") is mark

    win = ctk.CTkToplevel(ctk_root)
    try:
        assert theme.apply_window_icon(win) is True
    finally:
        win.destroy()


def test_about_dialog_renders_logo_and_closes_on_escape(ctk_root):
    win = ctk.CTkToplevel(ctk_root)
    try:
        page = HomePage(win, username="tester", sp=object())
        assert page._logo_img is not None

        dialog = page.show_about()
        assert dialog is not None
        assert dialog.winfo_exists()
        assert page._about_logo_img is not None

        # Verify Escape binding and dismissal
        assert dialog.bind("<Escape>")
        dialog.update()
        dialog.focus_force()
        dialog.event_generate("<Escape>")
        ctk_root.update()
        if dialog.winfo_exists():
            dialog._escape_nav_handler()
            ctk_root.update()
        assert not dialog.winfo_exists()
        assert page._about_win is None
    finally:
        try:
            win.destroy()
        except Exception:
            pass


def test_original_logos_untouched():
    logos_dir = PROJECT_ROOT / "logos"
    if not logos_dir.is_dir():
        return
    names = {p.name for p in logos_dir.iterdir() if p.is_file()}
    assert "spotiTool_logo-transparent.png" in names
    assert "spotiTool_logo-matte-black.png" in names
    assert "spotiTool_logo-matte-blur.png" in names
