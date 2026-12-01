"""UI smoke tests for Issue 5: all overhauled screens, theme toggle, icons, and empty/loading states."""
from __future__ import annotations

import customtkinter as ctk

from spotifyProject import theme
from spotifyProject.homepage import HomePage
from spotifyProject.main import LoginScreen
from spotifyProject.music_recognition import MusicRecognitionTool
from spotifyProject.spotify_downloader import ConversionTool
from spotifyProject.spotify_stats import SpotifyStatsPage


class _DummySpotify:
    def current_playback(self, additional_types=None):
        return None

    def current_user_top_artists(self, limit=5, time_range="medium_term"):
        return {"items": []}

    def current_user_top_tracks(self, limit=5, time_range="medium_term"):
        return {"items": []}

    def current_user_recently_played(self, limit=10):
        return {"items": []}

    def playlist(self, uri):
        return {"name": "Test Playlist"}


def test_theme_icons_and_appearance_toggle():
    for icon_name in (
        "mic",
        "speaker",
        "download",
        "stats",
        "paste",
        "folder",
        "play",
        "stop",
        "refresh",
        "theme",
        "music",
        "arrow_left",
        "chevron_right",
    ):
        img = theme.get_icon(icon_name, size=theme.ICON_SIZE)
        assert isinstance(img, ctk.CTkImage)

    start_mode = ctk.get_appearance_mode()
    toggled = theme.toggle_appearance_mode()
    assert toggled.lower() != start_mode.lower()
    # Restore original mode
    theme.toggle_appearance_mode()


def test_gui_modules_free_of_decorative_emojis():
    from spotifyProject.config import RESOURCE_DIR

    decorative = ("✅", "❌", "⏹", "⚠️", "⏭️", "⬇️", "🔍", "🔄", "🏷️", "🎙️", "🖥️", "🎵", "📋", "📂")
    for fname in ("main.py", "homepage.py", "music_recognition.py", "spotify_downloader.py", "spotify_stats.py"):
        src = (RESOURCE_DIR / fname).read_text(encoding="utf-8")
        for emoji in decorative:
            assert emoji not in src, f"Found decorative emoji {emoji!r} in {fname}"


def test_all_five_overhauled_screens_construct_and_teardown_cleanly(ctk_root, tmp_path, monkeypatch):
    from spotifyProject import config
    monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path / "udata")
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path / "proj")
    (tmp_path / "proj").mkdir(exist_ok=True)

    # Test LoginScreen on a dedicated toplevel
    win_login = ctk.CTkToplevel(ctk_root)
    win_login.geometry("460x640+-2000+-2000")
    try:
        login = LoginScreen(win_login)
        win_login.update_idletasks()
        assert login.username_entry.winfo_exists()
        assert login.password_entry.winfo_exists()
        login._active = False
        login._ui.close()
    finally:
        if win_login.winfo_exists():
            win_login.destroy()

    # Test HomePage
    win_home = ctk.CTkToplevel(ctk_root)
    win_home.geometry("680x580+-2000+-2000")
    try:
        home = HomePage(win_home, "tester", sp=_DummySpotify())
        win_home.update()
        assert len(home._buttons) == 3
        # Ensure logical window height tightly matches DPI-scaled required height (neither clipped nor oversized)
        scale = float(ctk.ScalingTracker.get_window_scaling(win_home) or 1.0)
        logical_req_h = win_home.winfo_reqheight() / scale
        logical_geom_h = int(win_home.geometry().split("x")[1].split("+")[0])
        assert logical_req_h <= logical_geom_h <= logical_req_h + 24
        home._active = False
    finally:
        if win_home.winfo_exists():
            win_home.destroy()

    # Test MusicRecognitionTool (with isolated user_data_dir)
    win_rec = ctk.CTkToplevel(ctk_root)
    win_rec.geometry("600x720+-2000+-2000")
    try:
        from spotifyProject import music_recognition
        monkeypatch.setattr(music_recognition, "ensure_user_data_dir", lambda: tmp_path)
        monkeypatch.setattr(music_recognition, "get_recent_songs_path", lambda _u: tmp_path / "recent.json")
        rec = MusicRecognitionTool(win_rec, _DummySpotify(), "tester")
        rec.add_recent_song("Test Track", "Test Artist", "spotify:track:123")
        rec._ui.flush()
        win_rec.update_idletasks()
        assert rec.source_var.get() == "Both"
        assert rec.listen_btn.winfo_exists()
        # Recently discovered rows must NOT be numbered (no "1. Test Track")
        label_texts = []
        def _collect_texts(widget):
            for child in widget.winfo_children():
                try:
                    t = child.cget("text")
                    if t:
                        label_texts.append(str(t))
                except Exception:
                    pass
                _collect_texts(child)
        _collect_texts(rec.recent_scrollable)
        assert "Test Track" in label_texts
        assert "1. Test Track" not in label_texts
        rec.close()
    finally:
        if win_rec.winfo_exists():
            win_rec.destroy()

    # Test ConversionTool (Audio Downloader)
    win_dl = ctk.CTkToplevel(ctk_root)
    win_dl.geometry("760x710+-2000+-2000")
    try:
        dl = ConversionTool(win_dl, _DummySpotify())
        win_dl.update_idletasks()
        assert dl.url_entry.winfo_exists()
        assert dl.policy_dropdown.winfo_exists()
        dl.on_format_change("MP3")
        dl.on_format_change("Opus (.opus)")
        dl.on_format_change("FLAC (Lossless)")
        dl.close()
    finally:
        if win_dl.winfo_exists():
            win_dl.destroy()

    # Test SpotifyStatsPage
    win_stats = ctk.CTkToplevel(ctk_root)
    win_stats.geometry("680x760+-2000+-2000")
    try:
        stats = SpotifyStatsPage(win_stats, _DummySpotify(), "tester")
        win_stats.update_idletasks()
        assert stats.playback_bar.winfo_exists()
        stats.close()
    finally:
        if win_stats.winfo_exists():
            win_stats.destroy()
