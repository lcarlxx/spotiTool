"""Tests for Issue 4: back-to-back downloads, existing-file policies, and GUI state reset."""
from __future__ import annotations

import os
import tempfile
import wave

import customtkinter as ctk
import numpy as np
import pytest

from spotifyProject import spotify_downloader
from spotifyProject.spotify_downloader import (
    ConversionTool,
    download_single_track,
    resolve_target_filepath,
)


def _write_dummy_audio(path: str, freq: float = 440.0, sr: int = 44100) -> None:
    t = np.linspace(0, 0.4, int(sr * 0.4), endpoint=False, dtype=np.float32)
    pcm = (0.3 * np.sin(2 * np.pi * freq * t) * 32767).astype(np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


class TestExistingFilePolicies:
    def test_resolve_target_filepath_auto_rename_overwrite_and_skip(self, tmp_path):
        out = str(tmp_path)
        p1, skip1 = resolve_target_filepath(out, "Artist - Song", "mp3", "auto_rename")
        assert p1 == os.path.join(out, "Artist - Song.mp3")
        assert skip1 is False

        # Create primary file > 1024 bytes
        with open(p1, "wb") as f:
            f.write(b"x" * 2048)

        # auto_rename -> Song (1).mp3, then Song (2).mp3
        p2, skip2 = resolve_target_filepath(out, "Artist - Song", "mp3", "auto_rename")
        assert p2 == os.path.join(out, "Artist - Song (1).mp3")
        assert skip2 is False
        with open(p2, "wb") as f:
            f.write(b"x" * 2048)

        p3, skip3 = resolve_target_filepath(out, "Artist - Song", "mp3", "auto_rename")
        assert p3 == os.path.join(out, "Artist - Song (2).mp3")
        assert skip3 is False

        # overwrite -> overwrites primary file
        po, skip_o = resolve_target_filepath(out, "Artist - Song", "mp3", "overwrite")
        assert po == p1
        assert skip_o is False

        # skip -> skips primary file
        ps, skip_s = resolve_target_filepath(out, "Artist - Song", "mp3", "skip")
        assert ps == p1
        assert skip_s is True

    @pytest.mark.parametrize("fmt", ["flac", "mp3", "m4a", "wav", "opus", "ogg"])
    def test_three_back_to_back_downloads_in_each_format_no_leftover_temps(
        self, tmp_path, monkeypatch, fmt
    ):
        temp_root = tmp_path / "sys_temp"
        temp_root.mkdir()
        out_dir = tmp_path / "downloads"
        out_dir.mkdir()

        # Route mkdtemp into our isolated temp_root so we can assert zero leftovers
        orig_mkdtemp = tempfile.mkdtemp
        monkeypatch.setattr(
            spotify_downloader.tempfile,
            "mkdtemp",
            lambda prefix="audio_dl_", dir=None: orig_mkdtemp(prefix=prefix, dir=str(temp_root)),
        )

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def download(self, urls):
                outtmpl = self.opts["outtmpl"].replace("%%", "%")
                wav_src = outtmpl.replace("%(ext)s", "wav")
                _write_dummy_audio(wav_src)

        monkeypatch.setattr(spotify_downloader, "YoutubeDL", FakeYDL)

        track = {
            "name": "Repeat Song",
            "artist": "Test Artist",
            "album": "Test Album",
            "album_art": None,
            "track_number": 1,
            "disc_number": 1,
        }

        for run_idx in range(3):
            status = download_single_track(
                "Test Artist Repeat Song audio",
                track,
                str(out_dir),
                format_selected=fmt,
                bitrate="192",
                existing_policy="auto_rename",
            )
            assert status == "downloaded", f"Run {run_idx + 1} failed for {fmt}"

        produced = sorted(os.listdir(out_dir))
        assert produced == sorted([
            f"Test Artist - Repeat Song.{fmt}",
            f"Test Artist - Repeat Song (1).{fmt}",
            f"Test Artist - Repeat Song (2).{fmt}",
        ])
        # Verify zero leftover audio_dl_* temp folders or .part_tmp files
        assert os.listdir(temp_root) == []
        assert not any(f.endswith(".part_tmp") for f in os.listdir(out_dir))

        # Test overwrite policy replaces cleanly without adding a 4th file
        status_ow = download_single_track(
            "Test Artist Repeat Song audio",
            track,
            str(out_dir),
            format_selected=fmt,
            bitrate="192",
            existing_policy="overwrite",
        )
        assert status_ow == "downloaded"
        assert len(os.listdir(out_dir)) == 3

        # Test skip policy returns 'skipped'
        status_sk = download_single_track(
            "Test Artist Repeat Song audio",
            track,
            str(out_dir),
            format_selected=fmt,
            bitrate="192",
            existing_policy="skip",
        )
        assert status_sk == "skipped"


class TestGuiStateResetBetweenRuns:
    def test_gui_resets_buttons_and_retains_url_across_consecutive_runs(
        self, ctk_root, tmp_path, monkeypatch
    ):
        win = ctk.CTkToplevel(ctk_root)
        win.geometry("10x10+-2000+-2000")
        try:
            monkeypatch.setattr(
                spotify_downloader,
                "get_playlist_tracks",
                lambda sp, url: ("Song", [{"name": "Song", "artist": "Artist"}]),
            )
            monkeypatch.setattr(spotify_downloader, "build_search_query", lambda t: "Artist Song")
            monkeypatch.setattr(
                spotify_downloader, "download_single_track", lambda *a, **kw: "downloaded"
            )
            monkeypatch.setattr(spotify_downloader.messagebox, "showinfo", lambda *a, **kw: None)

            tool = ConversionTool(win, sp=None)
            tool._default_output_dir = lambda: str(tmp_path)  # type: ignore[method-assign]
            test_url = "https://open.spotify.com/track/653n07EfYnFGDxt5ANpqoC"
            tool.url_entry.insert(0, test_url)
            tool._on_url_entry_change(test_url)

            for _ in range(3):
                tool.start_download()
                assert tool._worker_thread is not None
                tool._worker_thread.join(timeout=5)
                tool._ui.flush()
                win.update_idletasks()
                assert tool.downloading is False
                assert tool._worker_thread is None
                assert tool.start_btn.cget("state") == "normal"
                assert tool.stop_btn.cget("state") == "disabled"
                assert tool.url_entry.get() == test_url
            tool.close()
        finally:
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass
