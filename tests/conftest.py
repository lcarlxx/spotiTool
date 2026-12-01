"""Shared pytest fixtures and import bootstrap."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def user_data_dir(tmp_path, monkeypatch):
    """Point the app's data directory at a temporary folder."""
    from spotifyProject import auth

    monkeypatch.setattr(auth, "DATA_FILE", tmp_path / "user_data.json")
    return tmp_path


@pytest.fixture(scope="session")
def ctk_root():
    """Single session-scoped CustomTkinter root to avoid multiple CTk() roots on Windows."""
    import tkinter as tk
    import customtkinter as ctk

    try:
        root = ctk.CTk()
        root.geometry("10x10+-2000+-2000")
        root.update_idletasks()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
        return
    yield root
    try:
        root.destroy()
    except Exception:
        pass
