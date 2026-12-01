"""Tests for Issue 3: Consistent Back button and Escape navigation across all tool screens."""
from __future__ import annotations

import customtkinter as ctk

from spotifyProject import config
from spotifyProject.homepage import HomePage
from spotifyProject.music_recognition import MusicRecognitionTool
from spotifyProject.spotify_downloader import ConversionTool
from spotifyProject.spotify_stats import SpotifyStatsPage


class _DummySpotify:
    def current_playback(self):
        return None

    def current_user_top_artists(self, **_kwargs):
        return {"items": []}

    def current_user_top_tracks(self, **_kwargs):
        return {"items": []}

    def current_user_recently_played(self, **_kwargs):
        return {"items": []}

    def playlist(self, _uri):
        return {"name": "Test Playlist"}


def _isolate_dirs(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path / "user_data")


def _trigger_escape(window, root):
    """Verify `<Escape>` is bound in Tk and trigger it deterministically even without OS focus."""
    assert window.bind("<Escape>"), "Expected <Escape> binding to be registered on window"
    window.update()
    window.focus_force()
    window.event_generate("<Escape>")
    root.update()
    # On Windows, background test runs may not hold OS foreground focus so Tk can drop
    # synthetic KeyPress events; fall back to the exact bound handler if still open.
    if window.winfo_exists():
        handler = getattr(window, "_escape_nav_handler", None)
        if callable(handler):
            handler()
            root.update()


def test_stats_page_back_button_and_escape(ctk_root, monkeypatch, tmp_path):
    _isolate_dirs(monkeypatch, tmp_path)
    called = []
    win = ctk.CTkToplevel(ctk_root)
    page = SpotifyStatsPage(
        win,
        _DummySpotify(),
        username="tester",
        on_back=lambda: (called.append("back"), page.close()),
    )
    assert hasattr(page, "back_btn")
    assert page.back_btn.winfo_exists()

    # Clicking Back invokes on_back
    page.back_btn.invoke()
    assert called == ["back"]
    assert not win.winfo_exists()

    # Escape shortcut also triggers back navigation
    called.clear()
    win2 = ctk.CTkToplevel(ctk_root)
    page2 = SpotifyStatsPage(
        win2,
        _DummySpotify(),
        username="tester",
        on_back=lambda: (called.append("esc"), page2.close()),
    )
    _trigger_escape(win2, ctk_root)
    assert called == ["esc"]
    assert not win2.winfo_exists()


def test_downloader_back_button_escape_and_popup_isolation(ctk_root, monkeypatch, tmp_path):
    _isolate_dirs(monkeypatch, tmp_path)
    called = []
    win = ctk.CTkToplevel(ctk_root)
    tool = ConversionTool(
        win,
        _DummySpotify(),
        on_back=lambda: (called.append("back"), tool.close()),
    )
    assert hasattr(tool, "back_btn")
    assert tool.back_btn.winfo_exists()

    # While a child popup is open, parent's Escape handler must NOT close the downloader
    tool.open_link_popup()
    win.update()
    popups = [c for c in win.winfo_children() if isinstance(c, ctk.CTkToplevel)]
    assert len(popups) == 1
    popup = popups[0]
    assert popup.bind("<Escape>")
    # Trigger parent's Escape handler while popup exists -> must be ignored
    win._escape_nav_handler()
    ctk_root.update()
    assert win.winfo_exists()
    assert called == []

    # Close popup, then Escape on downloader goes back
    popup.destroy()
    ctk_root.update()
    _trigger_escape(win, ctk_root)
    assert called == ["back"]
    assert not win.winfo_exists()


def test_recognition_back_button_and_escape(ctk_root, monkeypatch, tmp_path):
    _isolate_dirs(monkeypatch, tmp_path)
    called = []
    win = ctk.CTkToplevel(ctk_root)
    tool = MusicRecognitionTool(
        win,
        _DummySpotify(),
        username="tester",
        on_back=lambda: (called.append("back"), tool.close()),
    )
    assert hasattr(tool, "back_btn")
    assert tool.back_btn.winfo_exists()

    _trigger_escape(win, ctk_root)
    assert called == ["back"]
    assert not win.winfo_exists()


def test_homepage_launch_and_return_cleans_open_tools(ctk_root, monkeypatch, tmp_path):
    _isolate_dirs(monkeypatch, tmp_path)
    home_win = ctk.CTkToplevel(ctk_root)
    try:
        page = HomePage(home_win, username="tester", sp=_DummySpotify())
        created = {}

        def fake_factory(win, on_back):
            tool = SpotifyStatsPage(win, _DummySpotify(), username="tester", on_back=on_back)
            created["tool"] = tool
            return tool

        page._launch_tool_window("stats", "Listening Stats", fake_factory)
        # Wait briefly for the 40ms deferred open_tool callback
        home_win.after(100, ctk_root.quit)
        ctk_root.mainloop()

        assert "stats" in page._open_tools
        tool = created["tool"]
        tool.go_back_to_home()
        ctk_root.update()

        assert "stats" not in page._open_tools
        assert not tool.root.winfo_exists()
        assert home_win.winfo_exists()
    finally:
        try:
            home_win.destroy()
        except Exception:
            pass
