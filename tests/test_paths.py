"""Tests for Issue 1: anchored paths, WinError 5 prevention, fallback, and persistent download dir."""
from __future__ import annotations

import os
from pathlib import Path

import customtkinter as ctk

from spotifyProject import config, spotify_downloader
from spotifyProject.spotify_downloader import ConversionTool


class TestAnchoredPaths:
    def test_no_cwd_usage_in_spotify_project_source(self):
        import ast

        pkg_dir = Path(config.__file__).resolve().parent
        for py_file in pkg_dir.glob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    assert node.func.attr not in ("getcwd", "cwd"), (
                        f"Found .{node.func.attr}() call in {py_file.name}:{node.lineno}"
                    )

    def test_default_download_dir_ignores_working_directory(self, tmp_path, monkeypatch):
        fake_root = tmp_path / "app_root"
        fake_root.mkdir()
        other_cwd = tmp_path / "simulated_system32"
        other_cwd.mkdir()

        monkeypatch.setattr(config, "PROJECT_ROOT", fake_root)
        monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path / "udata")
        monkeypatch.chdir(other_cwd)

        resolved, notice = config.resolve_download_dir()
        assert notice is None
        assert resolved == fake_root / config.DEFAULT_DOWNLOADS_FOLDER_NAME
        assert resolved.is_dir()
        assert not (other_cwd / config.DEFAULT_DOWNLOADS_FOLDER_NAME).exists()

    def test_unwritable_project_dir_falls_back_to_music_or_downloads_with_notice(
        self, tmp_path, monkeypatch
    ):
        readonly_root = tmp_path / "program_files_app"
        readonly_root.mkdir()
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setattr(config, "PROJECT_ROOT", readonly_root)
        monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path / "udata")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

        orig_probe = config._probe_dir_writable

        def fake_probe(path: Path) -> bool:
            if str(path).startswith(str(readonly_root)):
                return False
            return orig_probe(path)

        monkeypatch.setattr(config, "_probe_dir_writable", fake_probe)

        resolved, notice = config.resolve_download_dir()
        assert resolved == fake_home / "Music" / config.DEFAULT_DOWNLOADS_FOLDER_NAME
        assert resolved.is_dir()
        assert notice is not None
        assert "not writable" in notice.lower()

    def test_custom_download_dir_setting_is_persisted(self, tmp_path, monkeypatch):
        udata = tmp_path / "udata"
        custom_dir = tmp_path / "My Custom Music"
        custom_dir.mkdir()

        monkeypatch.setattr(config, "USER_DATA_DIR", udata)
        monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path / "proj")
        (tmp_path / "proj").mkdir()

        assert config.set_configured_download_dir(custom_dir) is True
        assert config.get_configured_download_dir() == custom_dir.resolve()
        resolved, notice = config.resolve_download_dir()
        assert resolved == custom_dir.resolve()
        assert notice is None

        # Reset back to default
        assert config.set_configured_download_dir(None) is True
        assert config.get_configured_download_dir() is None

    def test_open_output_folder_creates_anchored_folder_and_handles_permission_error(
        self, ctk_root, tmp_path, monkeypatch
    ):
        fake_root = tmp_path / "proj_root"
        fake_root.mkdir()
        other_cwd = tmp_path / "other_dir"
        other_cwd.mkdir()
        monkeypatch.setattr(config, "PROJECT_ROOT", fake_root)
        monkeypatch.setattr(config, "USER_DATA_DIR", tmp_path / "udata")
        monkeypatch.chdir(other_cwd)

        opened: list[str] = []
        if os.name == "nt":
            monkeypatch.setattr(os, "startfile", lambda p: opened.append(str(p)))
        else:
            monkeypatch.setattr(
                spotify_downloader.subprocess,
                "run",
                lambda args, **kw: opened.append(str(args[-1])),
            )

        win = ctk.CTkToplevel(ctk_root)
        win.geometry("10x10+-2000+-2000")
        try:
            tool = ConversionTool(win, sp=None)
            tool.open_output_folder()
            expected = str(fake_root / config.DEFAULT_DOWNLOADS_FOLDER_NAME)
            assert opened == [expected]
            assert os.path.isdir(expected)

            # Readable error on PermissionError (no raw unhandled crash)
            errors: list[tuple[str, str]] = []
            monkeypatch.setattr(
                spotify_downloader.messagebox,
                "showerror",
                lambda title, msg, **kw: errors.append((title, msg)),
            )
            monkeypatch.setattr(
                spotify_downloader,
                "resolve_download_dir",
                lambda *a, **kw: (_ for _ in ()).throw(PermissionError("denied")),
            )
            tool.open_output_folder()
            assert len(errors) == 1
            assert "permission" in errors[0][1].lower()
            tool.close()
        finally:
            if win.winfo_exists():
                win.destroy()
