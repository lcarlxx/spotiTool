"""Unit and regression tests for Issue 1: microphone, WASAPI loopback, and mixed audio capture."""
from __future__ import annotations

import os
import wave

import numpy as np
import pytest

from spotifyProject import audio_capture, cli


class TestDeviceSelection:
    def test_find_microphone_device_excludes_stereo_mix_and_sound_mapper(self):
        fake_devices = [
            {"name": "Microsoft Sound Mapper - Input", "max_input_channels": 2, "hostapi": 0},
            {"name": "Stereo Mix (Realtek(R) Audio)", "max_input_channels": 2, "hostapi": 0},
            {"name": "Microphone Array (AMD Audio Device)", "max_input_channels": 2, "hostapi": 2},
            {"name": "Speaker (Realtek(R) Audio)", "max_input_channels": 0, "hostapi": 2},
        ]
        assert audio_capture.find_microphone_device(fake_devices) == 2

    def test_find_system_audio_device_matches_loopback(self):
        fake_devices = [
            {"name": "Microphone Array", "max_input_channels": 2, "hostapi": 2},
            {"name": "Stereo Mix (Realtek(R) Audio)", "max_input_channels": 2, "hostapi": 2},
        ]
        assert audio_capture.find_system_audio_device(fake_devices) == 1

    def test_system_stream_falls_back_cleanly_when_unavailable(self, monkeypatch):
        monkeypatch.setattr(audio_capture, "sys", type("S", (), {"platform": "linux"})())
        monkeypatch.setattr(audio_capture, "refresh_portaudio_devices", lambda: None)
        monkeypatch.setattr(
            audio_capture.sd,
            "query_devices",
            lambda: [{"name": "Microphone Only", "max_input_channels": 1}],
        )
        with pytest.raises(RuntimeError, match="Stereo Mix"):
            audio_capture.capture_system_stream(duration=0.2)


class TestSignalProcessingAndMixer:
    def test_downmix_to_mono_prevents_phase_cancellation_on_inverted_array(self):
        t = np.linspace(0, 1.0, 4410, endpoint=False, dtype=np.float32)
        tone = 0.5 * np.sin(2 * np.pi * 440 * t)
        # 180-degree out-of-phase stereo array where naive (L+R)/2 would cancel to zero
        inverted_stereo = np.stack([tone, -tone], axis=1)
        mono = audio_capture.downmix_to_mono(inverted_stereo)
        rms = float(np.sqrt(np.mean(mono * mono)))
        assert rms > 0.3

    def test_normalize_signal_boosts_quiet_music_but_leaves_silence_unboosted(self):
        t = np.linspace(0, 1.0, 4410, endpoint=False, dtype=np.float32)
        quiet_music = 0.03 * np.sin(2 * np.pi * 440 * t)
        normed = audio_capture.normalize_signal(quiet_music)
        assert float(np.max(np.abs(normed))) == pytest.approx(audio_capture.TARGET_PEAK, rel=0.05)

        dead_silence = np.full(4410, 1e-8, dtype=np.float32)
        silent_out = audio_capture.normalize_signal(dead_silence)
        assert float(np.max(np.abs(silent_out))) < 1e-4

    def test_mix_streams_combines_mic_and_system_and_handles_single_active(self):
        sr = 44100
        t = np.linspace(0, 0.5, sr // 2, endpoint=False, dtype=np.float32)
        mic_sig = 0.025 * np.sin(2 * np.pi * 440 * t)
        sys_sig = 0.40 * np.sin(2 * np.pi * 880 * t)

        mic_stream = audio_capture.CaptureStream(
            samples=mic_sig,
            samplerate=sr,
            source_kind="mic",
            backend="wasapi-raw",
            device_name="Mic",
            peak=float(np.max(np.abs(mic_sig))),
            rms=float(np.sqrt(np.mean(mic_sig * mic_sig))),
        )
        sys_stream = audio_capture.CaptureStream(
            samples=sys_sig,
            samplerate=sr,
            source_kind="system",
            backend="wasapi-loopback",
            device_name="Speakers",
            peak=float(np.max(np.abs(sys_sig))),
            rms=float(np.sqrt(np.mean(sys_sig * sys_sig))),
        )

        mixed, out_sr = audio_capture.mix_streams(mic_stream, sys_stream)
        assert out_sr == audio_capture.TARGET_SAMPLERATE
        assert float(np.max(np.abs(mixed))) == pytest.approx(audio_capture.TARGET_PEAK, rel=0.05)

        # Single active stream when mic is silent still produces clean normalized output
        silent_mic = audio_capture.CaptureStream(
            samples=np.zeros_like(mic_sig),
            samplerate=sr,
            source_kind="mic",
            backend="wasapi-raw",
            device_name="Mic",
            peak=0.0,
            rms=0.0,
        )
        only_sys, _ = audio_capture.mix_streams(silent_mic, sys_stream)
        assert float(np.max(np.abs(only_sys))) == pytest.approx(audio_capture.TARGET_PEAK, rel=0.05)

    def test_record_to_wav_both_mode_writes_valid_mono_wav(self, tmp_path, monkeypatch):
        sr = 48000
        t = np.linspace(0, 0.25, sr // 4, endpoint=False, dtype=np.float32)
        sig = 0.2 * np.sin(2 * np.pi * 523.25 * t)
        fake_mic = audio_capture.CaptureStream(
            samples=sig,
            samplerate=sr,
            source_kind="mic",
            backend="test",
            device_name="Test Mic",
            peak=0.2,
            rms=0.14,
        )
        fake_sys = audio_capture.CaptureStream(
            samples=sig,
            samplerate=sr,
            source_kind="system",
            backend="test",
            device_name="Test Speakers",
            peak=0.2,
            rms=0.14,
        )
        monkeypatch.setattr(audio_capture, "capture_microphone_stream", lambda **kw: fake_mic)
        monkeypatch.setattr(audio_capture, "capture_system_stream", lambda **kw: fake_sys)

        wav_path, diag = audio_capture.record_to_wav(source="both", duration=0.25)
        try:
            assert os.path.isfile(wav_path)
            assert "Test Mic" in diag["summary"]
            assert "Test Speakers" in diag["summary"]
            with wave.open(wav_path, "rb") as wf:
                assert wf.getnchannels() == 1
                assert wf.getsampwidth() == 2
                assert wf.getframerate() == audio_capture.TARGET_SAMPLERATE
                assert wf.getnframes() > 0
        finally:
            if os.path.exists(wav_path):
                os.remove(wav_path)

    def test_cli_accepts_both_source(self):
        args = cli.build_parser().parse_args(["recognize", "--source", "both", "--duration", "6"])
        assert args.source == "both"
        assert args.duration == 6

    @pytest.mark.skipif(os.name != "nt", reason="Windows WASAPI struct layout test")
    def test_wasapi_waveformatex_struct_packing_matches_mmreg_spec(self):
        import ctypes
        assert ctypes.sizeof(audio_capture._WAVEFORMATEX) == 18
        assert ctypes.sizeof(audio_capture._WAVEFORMATEXTENSIBLE) == 40
        # Verify IEEE float32 packet decode preserves exact linear float values
        expected = np.array([[0.25, -0.25], [0.5, -0.5]], dtype=np.float32)
        decoded = audio_capture._decode_pcm_packet(expected.tobytes(), 2, 2, 32, is_float=True)
        np.testing.assert_allclose(decoded, expected)
