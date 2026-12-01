"""Tests for Issue 3: FFmpeg detection, all 6 audio formats, metadata/cover art, and cancellation."""
from __future__ import annotations

import base64
import io
import os
import threading
import wave

import numpy as np
import pytest
from mutagen.flac import FLAC, Picture
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE
from PIL import Image

from spotifyProject import spotify_downloader
from spotifyProject.spotify_downloader import (
    DownloadCancelledError,
    FFmpegMissingError,
    _extension_for,
    _transcode_with_ffmpeg,
    embed_metadata,
    find_ffmpeg,
    require_ffmpeg,
)


def _make_sine_wav(path: str, duration: float = 1.0, sr: int = 44100) -> None:
    t = np.linspace(0, duration, int(sr * duration), endpoint=False, dtype=np.float32)
    pcm = (0.4 * np.sin(2 * np.pi * 440.0 * t) * 32767).astype(np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def _make_png_bytes() -> bytes:
    img = Image.new("RGB", (64, 64), color=(30, 215, 96))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TestFFmpegDetectionAndCancel:
    def test_require_ffmpeg_raises_clear_error_when_missing(self, monkeypatch):
        monkeypatch.setattr(spotify_downloader, "find_ffmpeg", lambda: None)
        with pytest.raises(FFmpegMissingError, match="FFmpeg was not found"):
            require_ffmpeg()

    def test_find_ffmpeg_locates_bundled_or_system_binary(self):
        exe = find_ffmpeg()
        assert exe is not None
        assert os.path.isfile(exe)

    def test_transcode_respects_pre_set_cancel_event(self, tmp_path):
        ffmpeg_exe = require_ffmpeg()
        src = str(tmp_path / "src.wav")
        dst = str(tmp_path / "out.mp3")
        _make_sine_wav(src, duration=2.0)

        cancel_ev = threading.Event()
        cancel_ev.set()
        with pytest.raises(DownloadCancelledError):
            _transcode_with_ffmpeg(ffmpeg_exe, src, dst, "mp3", "192", cancel_event=cancel_ev)


class TestAllSixFormatsTranscodeAndMetadata:
    @pytest.mark.parametrize("fmt_label, ext", [
        ("FLAC (Lossless)", "flac"),
        ("MP3", "mp3"),
        ("M4A / AAC", "m4a"),
        ("WAV", "wav"),
        ("Opus (.opus)", "opus"),
        ("OGG Vorbis (.ogg)", "ogg"),
    ])
    def test_transcode_and_embed_metadata_all_formats(self, tmp_path, monkeypatch, fmt_label, ext):
        assert _extension_for(fmt_label) == ext
        ffmpeg_exe = require_ffmpeg()
        src = str(tmp_path / "src.wav")
        dst = str(tmp_path / f"song.{ext}")
        _make_sine_wav(src, duration=0.8)

        _transcode_with_ffmpeg(ffmpeg_exe, src, dst, ext, "192")
        assert os.path.isfile(dst)
        assert os.path.getsize(dst) > 1024

        png_bytes = _make_png_bytes()

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def read(self):
                return png_bytes

        monkeypatch.setattr(spotify_downloader.urllib.request, "urlopen", lambda *a, **kw: FakeResp())

        track = {
            "name": "Starburster",
            "artist": "Fontaines D.C.",
            "album": "Romance",
            "album_art": "https://example.com/cover.png",
            "track_number": 3,
            "disc_number": 1,
        }
        embed_metadata(dst, track)

        if ext == "flac":
            af = FLAC(dst)
            assert af["title"] == ["Starburster"]
            assert af["artist"] == ["Fontaines D.C."]
            assert len(af.pictures) == 1
        elif ext == "mp3":
            af = MP3(dst)
            assert str(af.tags["TIT2"]) == "Starburster"
            assert str(af.tags["TPE1"]) == "Fontaines D.C."
            assert any(k.startswith("APIC") for k in af.tags.keys())
        elif ext == "m4a":
            af = MP4(dst)
            assert af.tags["\xa9nam"] == ["Starburster"]
            assert af.tags["\xa9ART"] == ["Fontaines D.C."]
            assert len(af.tags["covr"]) == 1
        elif ext == "wav":
            af = WAVE(dst)
            assert af.tags is not None
            assert str(af.tags["TIT2"]) == "Starburster"
            assert str(af.tags["TPE1"]) == "Fontaines D.C."
            assert any(k.startswith("APIC") for k in af.tags.keys())
        elif ext == "opus":
            af = OggOpus(dst)
            assert af["title"] == ["Starburster"]
            assert af["artist"] == ["Fontaines D.C."]
            pic = Picture(base64.b64decode(af["metadata_block_picture"][0]))
            assert pic.width == 64
        elif ext == "ogg":
            af = OggVorbis(dst)
            assert af["title"] == ["Starburster"]
            assert af["artist"] == ["Fontaines D.C."]
            pic = Picture(base64.b64decode(af["metadata_block_picture"][0]))
            assert pic.width == 64
