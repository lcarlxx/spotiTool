"""Tests for Issue 2: right-click clipboard menus, Shift+Insert, paste trimming, and URL validation."""
from __future__ import annotations

import customtkinter as ctk
import pytest

from spotifyProject.ui_helpers import (
    attach_entry_context_menu,
    copy_from_entry,
    cut_from_entry,
    paste_into_entry,
    select_all_in_entry,
    validate_spotify_link,
)


class TestValidateSpotifyLink:
    @pytest.mark.parametrize(
        "raw, expected_kind",
        [
            ("  https://open.spotify.com/track/1CfuBY3BDdKpooQ9L5zgUc?si=xyz  \n", "track"),
            ("\thttps://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy\r\n", "album"),
            ("https://open.spotify.com/intl-de/playlist/0ZyG7KYBa5cT8oJua0V4jJ", "playlist"),
            ("spotify:track:1CfuBY3BDdKpooQ9L5zgUc", "track"),
        ],
    )
    def test_accepts_and_trims_valid_links(self, raw, expected_kind):
        ok, msg, parsed = validate_spotify_link(raw)
        assert ok is True
        assert parsed is not None and parsed[0] == expected_kind
        assert expected_kind in msg

    def test_rejects_empty_and_non_spotify_with_friendly_errors(self):
        ok, msg, _ = validate_spotify_link("   ")
        assert ok is False
        assert "paste a spotify link" in msg.lower()

        ok_yt, msg_yt, _ = validate_spotify_link("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert ok_yt is False
        assert "non-spotify" in msg_yt.lower()

    def test_rejects_unsupported_spotify_kinds_with_specific_message(self):
        ok, msg, _ = validate_spotify_link("https://open.spotify.com/artist/4Z8W4fKeB5YxbusRsdQVPb")
        assert ok is False
        assert "artist" in msg.lower()
        assert "track, album, or playlist" in msg.lower()

        ok_pl, msg_pl, _ = validate_spotify_link(
            "https://open.spotify.com/track/1CfuBY3BDdKpooQ9L5zgUc",
            allowed_kinds=("playlist",),
            default_type="playlist",
        )
        assert ok_pl is False
        assert "track link" in msg_pl.lower()
        assert "playlist link" in msg_pl.lower()


class TestEntryClipboardOperations:
    def test_context_menu_paste_trims_cut_copy_select_all_and_shift_insert(self, ctk_root):
        win = ctk.CTkToplevel(ctk_root)
        win.geometry("10x10+-2000+-2000")
        try:
            observed: list[str] = []
            entry = ctk.CTkEntry(win, placeholder_text="Paste link…")
            entry.pack()
            menu = attach_entry_context_menu(entry, trim_on_paste=True, on_change=observed.append)
            win.update_idletasks()

            # Verify menu items exist
            labels = [
                menu.entrycget(i, "label")
                for i in range(menu.index("end") + 1)
                if menu.type(i) == "command"
            ]
            assert labels == ["Cut", "Copy", "Paste", "Select All"]

            # Put whitespace-padded URL in clipboard and paste
            win.clipboard_clear()
            win.clipboard_append("  https://open.spotify.com/track/1CfuBY3BDdKpooQ9L5zgUc \n")
            paste_into_entry(entry, trim=True, on_change=observed.append)
            assert entry.get() == "https://open.spotify.com/track/1CfuBY3BDdKpooQ9L5zgUc"
            assert observed[-1] == "https://open.spotify.com/track/1CfuBY3BDdKpooQ9L5zgUc"

            # Select All + Cut
            select_all_in_entry(entry)
            cut_from_entry(entry, on_change=observed.append)
            assert entry.get() == ""
            assert win.clipboard_get() == "https://open.spotify.com/track/1CfuBY3BDdKpooQ9L5zgUc"

            # Shift+Insert binding on inner entry
            win.deiconify()
            win.update()
            win.clipboard_clear()
            win.clipboard_append("   spotify:album:4aawyAB9vmqN3uQ7FjRGTy   ")
            inner = entry._entry
            inner.focus_force()
            win.update()
            inner.event_generate("<Shift-Insert>", state=1)
            win.update()
            assert entry.get() == "spotify:album:4aawyAB9vmqN3uQ7FjRGTy"

            # Password field blocks Cut/Copy of secret text
            pw = ctk.CTkEntry(win, show="•")
            pw.pack()
            attach_entry_context_menu(pw, trim_on_paste=False)
            pw.insert(0, "supersecret")
            select_all_in_entry(pw)
            win.clipboard_clear()
            win.clipboard_append("unchanged")
            copy_from_entry(pw)
            assert win.clipboard_get() == "unchanged"
            cut_from_entry(pw)
            assert pw.get() == "supersecret"
        finally:
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass
