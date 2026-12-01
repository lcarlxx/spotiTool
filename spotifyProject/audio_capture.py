"""Cross-mode audio capture for SpotiTool (Microphone, System Audio, and Both).

Provides:
- Native Windows Core Audio (WASAPI) microphone capture using ``IAudioClient2``
  with ``AUDCLNT_STREAMOPTIONS_RAW`` so built-in AI Noise Suppression / Voice Focus
  APOs (common on AMD/Realtek laptops) do not gate or zero out music signals.
- Native Windows WASAPI Loopback capture from the active default render output
  (speakers/headphones) without requiring "Stereo Mix", with automatic fallback to
  PortAudio loopback devices (Stereo Mix / What U Hear) if needed.
- Parallel Microphone + System Audio capture mixed into a single normalized mono
  PCM WAV stream in software.
"""
from __future__ import annotations

import logging
import sys
import tempfile
import threading
import time
import uuid
import wave
from dataclasses import dataclass
from typing import Callable

import numpy as np
import sounddevice as sd

from .config import get_temp_dir

logger = logging.getLogger(__name__)

LOOPBACK_KEYWORDS = (
    "stereo mix",
    "loopback",
    "what u hear",
    "what you hear",
    "wave out mix",
    "mixage stéréo",
)

TARGET_SAMPLERATE = 44100
SILENCE_PEAK_THRESHOLD = 1.5e-4   # ~ -76 dBFS
SILENCE_RMS_THRESHOLD = 3.0e-5    # ~ -90 dBFS
MAX_AUTO_GAIN = 45.0              # ~ +33 dB cap so dead noise floor isn't boosted to full scale
TARGET_PEAK = 0.88


@dataclass
class CaptureStream:
    """Captured mono float32 audio stream and diagnostic metadata."""

    samples: np.ndarray          # 1-D float32 array in [-1.0, 1.0]
    samplerate: int
    source_kind: str             # 'mic' | 'system'
    backend: str                 # e.g. 'wasapi-raw', 'wasapi', 'wasapi-loopback', 'sounddevice'
    device_name: str
    peak: float
    rms: float
    muted: bool = False
    volume: float | None = None

    @property
    def is_silent(self) -> bool:
        return self.peak < SILENCE_PEAK_THRESHOLD or self.rms < SILENCE_RMS_THRESHOLD


def _db(val: float) -> float:
    if val <= 1e-12:
        return -120.0
    return float(20.0 * np.log10(val))


def refresh_portaudio_devices() -> None:
    """Re-initialize PortAudio so device switches in Windows Settings take effect live."""
    try:
        sd._terminate()
        sd._initialize()
    except Exception as exc:
        logger.debug("PortAudio re-init skipped: %s", exc)


def is_loopback_name(name: str) -> bool:
    lowered = (name or "").lower()
    return any(keyword in lowered for keyword in LOOPBACK_KEYWORDS)


def find_system_audio_device(devices: list[dict] | None = None) -> int | None:
    """Find a PortAudio system-audio loopback input device (Stereo Mix / What U Hear)."""
    dev_list = devices if devices is not None else list(sd.query_devices())
    # Prefer WASAPI / DirectSound over MME (truncated names) when multiple exist
    matches: list[tuple[int, int]] = []
    for index, device in enumerate(dev_list):
        if device.get("max_input_channels", 0) <= 0:
            continue
        name = str(device.get("name", ""))
        if is_loopback_name(name):
            hostapi = int(device.get("hostapi", 0))
            matches.append((hostapi, index))
    if not matches:
        return None
    # Return first match in original order if hostapi wasn't set (keeps unit-test compatibility)
    return matches[0][1]


def find_microphone_device(devices: list[dict] | None = None) -> int | None:
    """Find a physical PortAudio microphone input device (excluding Stereo Mix / loopback)."""
    dev_list = devices if devices is not None else list(sd.query_devices())
    candidates: list[tuple[int, int]] = []
    for index, device in enumerate(dev_list):
        if device.get("max_input_channels", 0) <= 0:
            continue
        name = str(device.get("name", ""))
        lower = name.lower()
        if is_loopback_name(lower):
            continue
        if "sound mapper" in lower or "primary sound capture" in lower:
            continue
        score = 0
        if "mic" in lower or "input" in lower or "array" in lower or "headset" in lower:
            score += 10
        score += int(device.get("hostapi", 0))
        candidates.append((score, index))

    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    # Fallback: any non-loopback input device
    for index, device in enumerate(dev_list):
        if device.get("max_input_channels", 0) > 0 and not is_loopback_name(str(device.get("name", ""))):
            return index
    return None


def device_samplerate(device: int | None, fallback: int = TARGET_SAMPLERATE) -> int:
    """Return the native input sample rate for ``device``, or ``fallback``."""
    try:
        info = sd.query_devices(device, "input")
        sr = int(round(float(info.get("default_samplerate") or fallback)))
        if 8000 <= sr <= 192000:
            return sr
    except Exception:
        pass
    return fallback


def downmix_to_mono(samples: np.ndarray) -> np.ndarray:
    """Convert 1-D or 2-D float32 audio to DC-centered 1-D mono without phase cancellation."""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return np.zeros(0, dtype=np.float32)
    if arr.ndim == 1:
        mono = arr - float(np.mean(arr))
        return mono.astype(np.float32, copy=False)

    if arr.shape[1] == 1:
        col = arr[:, 0]
        return (col - float(np.mean(col))).astype(np.float32, copy=False)

    # Remove DC offset per channel first
    centered = arr - np.mean(arr, axis=0, keepdims=True)
    ch0 = centered[:, 0]
    ch1 = centered[:, 1]
    summed = 0.5 * (ch0 + ch1)
    diffed = 0.5 * (ch0 - ch1)

    # Pick candidate with best energy so out-of-phase dual-mic arrays or dead channels don't cancel
    options = [summed, diffed, ch0, ch1]
    rms_vals = [float(np.sqrt(np.mean(opt * opt))) for opt in options]
    best_idx = int(np.argmax(rms_vals))
    # Prefer standard (L+R)/2 unless another option has >1.6x higher RMS (indicating phase inversion/dead ch)
    if rms_vals[0] > 0 and rms_vals[best_idx] < rms_vals[0] * 1.6:
        return summed.astype(np.float32, copy=False)
    return options[best_idx].astype(np.float32, copy=False)


def resample_mono(mono: np.ndarray, src_sr: int, dst_sr: int = TARGET_SAMPLERATE) -> np.ndarray:
    """Resample 1-D float32 audio from ``src_sr`` to ``dst_sr`` using linear interpolation."""
    if src_sr <= 0 or dst_sr <= 0 or src_sr == dst_sr or mono.size <= 1:
        return mono.astype(np.float32, copy=False)
    dst_len = max(1, int(round(mono.size * (dst_sr / float(src_sr)))))
    src_x = np.linspace(0.0, 1.0, num=mono.size, endpoint=False, dtype=np.float64)
    dst_x = np.linspace(0.0, 1.0, num=dst_len, endpoint=False, dtype=np.float64)
    out = np.interp(dst_x, src_x, mono.astype(np.float64))
    return out.astype(np.float32)


def normalize_signal(
    mono: np.ndarray,
    target_peak: float = TARGET_PEAK,
    max_gain: float = MAX_AUTO_GAIN,
) -> np.ndarray:
    """Normalize non-silent mono float32 audio toward ``target_peak`` with a safe gain cap."""
    if mono.size == 0:
        return mono
    centered = mono - float(np.mean(mono))
    peak = float(np.max(np.abs(centered)))
    rms = float(np.sqrt(np.mean(centered * centered)))
    if peak < SILENCE_PEAK_THRESHOLD or rms < SILENCE_RMS_THRESHOLD:
        return np.clip(centered, -1.0, 1.0).astype(np.float32, copy=False)

    gain = min(target_peak / peak, max_gain)
    boosted = centered * gain
    return np.clip(boosted, -1.0, 1.0).astype(np.float32, copy=False)


def highpass_filter(mono: np.ndarray, sr: int, cutoff_hz: float = 85.0) -> np.ndarray:
    """Remove DC / sub-bass fan & handling rumble below ``cutoff_hz`` via FFT zeroing."""
    if mono.size < 64 or sr <= 0:
        return mono
    spec = np.fft.rfft(mono.astype(np.float64))
    freqs = np.fft.rfftfreq(mono.size, d=1.0 / sr)
    # Smoothly attenuate below cutoff_hz so no ringing is introduced
    mask = np.clip((freqs - 30.0) / max(1.0, cutoff_hz - 30.0), 0.0, 1.0)
    filtered = np.fft.irfft(spec * mask, n=mono.size)
    return filtered.astype(np.float32)


def _envelope_correlation(a: np.ndarray, b: np.ndarray, sr: int) -> tuple[int, float]:
    """Compare 10 ms RMS energy envelopes to detect speaker-to-mic acoustic bleed & lag."""
    hop = max(1, sr // 100)  # 10 ms frames
    n_frames = min(len(a), len(b)) // hop
    if n_frames < 20:
        return 0, 0.0
    ea = np.sqrt(np.mean(a[: n_frames * hop].reshape(n_frames, hop) ** 2, axis=1))
    eb = np.sqrt(np.mean(b[: n_frames * hop].reshape(n_frames, hop) ** 2, axis=1))
    ea = ea - np.mean(ea)
    eb = eb - np.mean(eb)
    denom = float(np.linalg.norm(ea) * np.linalg.norm(eb))
    if denom <= 1e-12:
        return 0, 0.0
    max_lag_frames = min(25, n_frames - 1)  # ±250 ms
    best_corr = 0.0
    best_lag = 0
    for lag in range(-max_lag_frames, max_lag_frames + 1):
        if lag >= 0:
            c = float(np.dot(ea[lag:], eb[: n_frames - lag]) / denom)
        else:
            c = float(np.dot(ea[: n_frames + lag], eb[-lag:]) / denom)
        if c > best_corr:
            best_corr = c
            best_lag = lag
    return best_lag * hop, best_corr


def mix_streams(mic_stream: CaptureStream | None, sys_stream: CaptureStream | None) -> tuple[np.ndarray, int]:
    """Mix Microphone and System Audio streams into a single normalized mono waveform.

    Filters low-frequency mic rumble and detects speaker-to-mic acoustic bleed via
    energy-envelope correlation so room echo/fan noise never degrades Shazam matching.
    """
    sr = TARGET_SAMPLERATE
    sys_arr: np.ndarray | None = None
    mic_arr: np.ndarray | None = None

    if sys_stream is not None and sys_stream.samples.size > 0 and not sys_stream.is_silent:
        sys_arr = normalize_signal(
            resample_mono(sys_stream.samples, sys_stream.samplerate, sr),
            target_peak=0.82,
            max_gain=MAX_AUTO_GAIN,
        )
    if mic_stream is not None and mic_stream.samples.size > 0 and not mic_stream.is_silent:
        mic_clean = highpass_filter(
            resample_mono(mic_stream.samples, mic_stream.samplerate, sr),
            sr=sr,
            cutoff_hz=85.0,
        )
        # Use gentler max_gain when system audio is also present so quiet room fan noise isn't boosted 45x
        gain_cap = 12.0 if sys_arr is not None else MAX_AUTO_GAIN
        mic_arr = normalize_signal(mic_clean, target_peak=0.80, max_gain=gain_cap)

    if sys_arr is None and mic_arr is None:
        fallback = sys_stream or mic_stream
        if fallback is not None and fallback.samples.size > 0:
            return resample_mono(fallback.samples, fallback.samplerate, sr), sr
        return np.zeros(sr, dtype=np.float32), sr

    if sys_arr is None:
        return normalize_signal(mic_arr, target_peak=TARGET_PEAK), sr  # type: ignore[arg-type]
    if mic_arr is None:
        return normalize_signal(sys_arr, target_peak=TARGET_PEAK), sr

    min_len = min(len(sys_arr), len(mic_arr))
    sys_cut = sys_arr[:min_len]
    mic_cut = mic_arr[:min_len]
    lag_samples, env_corr = _envelope_correlation(sys_cut, mic_cut, sr)
    logger.info("Software mixer envelope correlation (System vs Mic): %.3f (lag=%d samples)", env_corr, lag_samples)

    aligned_mic = np.zeros(min_len, dtype=np.float32)
    if lag_samples >= 0 and min_len - lag_samples > 0:
        aligned_mic[lag_samples:] = mic_cut[: min_len - lag_samples]
    elif lag_samples < 0 and min_len + lag_samples > 0:
        aligned_mic[: min_len + lag_samples] = mic_cut[-lag_samples:]
    else:
        aligned_mic = mic_cut

    if env_corr >= 0.25:
        # Mic is hearing speaker bleed of the same song: align and keep system signal dominant
        combined = 0.88 * sys_cut + 0.16 * aligned_mic
    else:
        # Distinct sources: blend both cleanly
        combined = 0.62 * sys_cut + 0.52 * aligned_mic

    soft_limited = np.tanh(combined).astype(np.float32)
    return normalize_signal(soft_limited, target_peak=TARGET_PEAK, max_gain=4.0), sr


def write_wav_mono(path: str, samplerate: int, samples: np.ndarray) -> None:
    """Write mono float32 or int16 numpy audio to a 16-bit PCM WAV file."""
    arr = np.asarray(samples)
    if arr.ndim > 1:
        arr = downmix_to_mono(arr)
    if np.issubdtype(arr.dtype, np.floating):
        clipped = np.clip(arr, -1.0, 1.0)
        pcm16 = (clipped * 32767.0).astype(np.int16)
    else:
        pcm16 = arr.astype(np.int16, copy=False)

    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(int(samplerate))
        handle.writeframes(pcm16.tobytes())


# ── Windows Core Audio (WASAPI) native implementation ─────────────────────────

if sys.platform == "win32":
    import ctypes
    from ctypes import (
        POINTER,
        Structure,
        byref,
        c_float,
        c_int,
        c_long,
        c_ubyte,
        c_uint32,
        c_uint64,
        c_ushort,
        c_void_p,
        c_wchar_p,
    )
    from ctypes.wintypes import BOOL, DWORD, UINT, WORD

    class _GUID(Structure):
        _fields_ = [
            ("Data1", c_uint32),
            ("Data2", c_ushort),
            ("Data3", c_ushort),
            ("Data4", c_ubyte * 8),
        ]

        @classmethod
        def parse(cls, text: str) -> "_GUID":
            return cls.from_buffer_copy(uuid.UUID(text).bytes_le)

    class _PROPERTYKEY(Structure):
        _fields_ = [("fmtid", _GUID), ("pid", DWORD)]

    class _PROPVARIANT_UNION(ctypes.Union):
        _fields_ = [
            ("pwszVal", c_wchar_p),
            ("ullVal", c_uint64),
        ]

    class _PROPVARIANT(Structure):
        _fields_ = [
            ("vt", WORD),
            ("wReserved1", WORD),
            ("wReserved2", WORD),
            ("wReserved3", WORD),
            ("val", _PROPVARIANT_UNION),
        ]

    class _WAVEFORMATEX(Structure):
        _pack_ = 1
        _fields_ = [
            ("wFormatTag", WORD),
            ("nChannels", WORD),
            ("nSamplesPerSec", DWORD),
            ("nAvgBytesPerSec", DWORD),
            ("nBlockAlign", WORD),
            ("wBitsPerSample", WORD),
            ("cbSize", WORD),
        ]

    class _WAVEFORMATEXTENSIBLE(Structure):
        _pack_ = 1
        _fields_ = [
            ("Format", _WAVEFORMATEX),
            ("wValidBitsPerSample", WORD),
            ("dwChannelMask", DWORD),
            ("SubFormat", _GUID),
        ]

    class _AudioClientProperties(Structure):
        _fields_ = [
            ("cbSize", c_uint32),
            ("bIsOffload", BOOL),
            ("eCategory", c_int),
            ("Options", c_int),
        ]

    _CLSID_MMDeviceEnumerator = _GUID.parse("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
    _IID_IMMDeviceEnumerator = _GUID.parse("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _IID_IAudioClient = _GUID.parse("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
    _IID_IAudioClient2 = _GUID.parse("{726778CD-F60A-4eda-82DE-E47610CD78AA}")
    _IID_IAudioCaptureClient = _GUID.parse("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    _IID_IAudioEndpointVolume = _GUID.parse("{5CDF2C82-841E-4546-9722-0CF74078229A}")
    _KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = _GUID.parse("{00000003-0000-0010-8000-00aa00389b71}")
    _PKEY_Device_FriendlyName = _PROPERTYKEY(
        _GUID.parse("{a45c254e-df1c-4efd-8020-67d146a850e0}"), 14
    )

    _CLSCTX_ALL = 0x17
    _COINIT_MULTITHREADED = 0x0
    _STGM_READ = 0x0
    _DEVICE_STATE_ACTIVE = 0x1
    _eRender = 0
    _eCapture = 1
    _eConsole = 0

    _AUDCLNT_SHAREMODE_SHARED = 0
    _AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
    _AUDCLNT_BUFFERFLAGS_SILENT = 0x2
    _AUDCLNT_STREAMOPTIONS_RAW = 0x1

    _WAVE_FORMAT_IEEE_FLOAT = 0x0003
    _WAVE_FORMAT_EXTENSIBLE = 0xFFFE
    _VT_LPWSTR = 31

    def _vtable(obj_ptr: c_void_p, index: int, restype, *argtypes):
        vtbl = ctypes.cast(obj_ptr, POINTER(POINTER(c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[index])

    def _com_release(obj_ptr: c_void_p) -> None:
        if obj_ptr and obj_ptr.value:
            try:
                _vtable(obj_ptr, 2, c_uint32)(obj_ptr)
            except Exception:
                pass

    def _endpoint_friendly_name(dev_ptr: c_void_p) -> str:
        ole32 = ctypes.windll.ole32
        store_ptr = c_void_p()
        try:
            # IMMDevice::OpenPropertyStore = index 4
            hr = _vtable(dev_ptr, 4, c_long, DWORD, POINTER(c_void_p))(
                dev_ptr, _STGM_READ, byref(store_ptr)
            )
            if hr != 0 or not store_ptr.value:
                return "Audio Endpoint"
            prop = _PROPVARIANT()
            # IPropertyStore::GetValue = index 5
            hr = _vtable(store_ptr, 5, c_long, POINTER(_PROPERTYKEY), POINTER(_PROPVARIANT))(
                store_ptr, byref(_PKEY_Device_FriendlyName), byref(prop)
            )
            if hr == 0 and prop.vt == _VT_LPWSTR and prop.val.pwszVal:
                name = str(prop.val.pwszVal)
                try:
                    ole32.PropVariantClear(byref(prop))
                except Exception:
                    pass
                return name
        except Exception:
            pass
        finally:
            _com_release(store_ptr)
        return "Audio Endpoint"

    def _endpoint_id(dev_ptr: c_void_p) -> str:
        ole32 = ctypes.windll.ole32
        raw_id = c_wchar_p()
        if _vtable(dev_ptr, 5, c_long, POINTER(c_wchar_p))(dev_ptr, byref(raw_id)) == 0 and raw_id.value:
            val = str(raw_id.value)
            ole32.CoTaskMemFree(raw_id)
            return val
        return ""

    def _endpoint_volume_state(dev_ptr: c_void_p) -> tuple[float | None, bool]:
        vol_ptr = c_void_p()
        try:
            hr = _vtable(
                dev_ptr, 3, c_long, POINTER(_GUID), DWORD, c_void_p, POINTER(c_void_p)
            )(dev_ptr, byref(_IID_IAudioEndpointVolume), _CLSCTX_ALL, None, byref(vol_ptr))
            if hr != 0 or not vol_ptr.value:
                return None, False
            vol = c_float(1.0)
            mute = BOOL(0)
            _vtable(vol_ptr, 9, c_long, POINTER(c_float))(vol_ptr, byref(vol))
            _vtable(vol_ptr, 15, c_long, POINTER(BOOL))(vol_ptr, byref(mute))
            return float(vol.value), bool(mute.value)
        except Exception:
            return None, False
        finally:
            _com_release(vol_ptr)

    def _decode_pcm_packet(
        raw_bytes: bytes, frames: int, channels: int, bits: int, is_float: bool
    ) -> np.ndarray:
        if is_float and bits == 32:
            return np.frombuffer(raw_bytes, dtype=np.float32).reshape(frames, channels).copy()
        if bits == 16:
            arr = np.frombuffer(raw_bytes, dtype=np.int16).reshape(frames, channels)
            return (arr.astype(np.float32)) / 32768.0
        if bits == 32:
            arr = np.frombuffer(raw_bytes, dtype=np.int32).reshape(frames, channels)
            return (arr.astype(np.float32)) / 2147483648.0
        if bits == 24:
            # Unpack 24-bit signed little-endian PCM
            b = np.frombuffer(raw_bytes, dtype=np.uint8).reshape(frames * channels, 3)
            val = (
                b[:, 0].astype(np.int32)
                | (b[:, 1].astype(np.int32) << 8)
                | (b[:, 2].astype(np.int32) << 16)
            )
            val = np.where(val & 0x800000, val - 0x1000000, val)
            return (val.reshape(frames, channels).astype(np.float32)) / 8388608.0
        return np.zeros((frames, channels), dtype=np.float32)

    def _capture_from_endpoint(
        dev_ptr: c_void_p,
        duration: float,
        *,
        loopback: bool,
        prefer_raw: bool,
        stop_event: threading.Event | None = None,
    ) -> tuple[np.ndarray, int, str]:
        ole32 = ctypes.windll.ole32
        client_ptr = c_void_p()
        cap_ptr = c_void_p()
        pwfx = POINTER(_WAVEFORMATEX)()
        started = False
        used_raw = False

        try:
            iid = _IID_IAudioClient2 if (prefer_raw and not loopback) else _IID_IAudioClient
            hr = _vtable(
                dev_ptr, 3, c_long, POINTER(_GUID), DWORD, c_void_p, POINTER(c_void_p)
            )(dev_ptr, byref(iid), _CLSCTX_ALL, None, byref(client_ptr))
            if hr != 0 or not client_ptr.value:
                hr = _vtable(
                    dev_ptr, 3, c_long, POINTER(_GUID), DWORD, c_void_p, POINTER(c_void_p)
                )(dev_ptr, byref(_IID_IAudioClient), _CLSCTX_ALL, None, byref(client_ptr))
                if hr != 0 or not client_ptr.value:
                    raise RuntimeError(f"IAudioClient Activate failed (0x{hr & 0xFFFFFFFF:08X})")
            elif prefer_raw and not loopback:
                props = _AudioClientProperties(
                    cbSize=ctypes.sizeof(_AudioClientProperties),
                    bIsOffload=False,
                    eCategory=0,
                    Options=_AUDCLNT_STREAMOPTIONS_RAW,
                )
                hr_raw = _vtable(
                    client_ptr, 16, c_long, POINTER(_AudioClientProperties)
                )(client_ptr, byref(props))
                if hr_raw == 0:
                    used_raw = True
                else:
                    logger.debug(
                        "AUDCLNT_STREAMOPTIONS_RAW unsupported (0x%08X); using standard stream",
                        hr_raw & 0xFFFFFFFF,
                    )

            hr_mix = _vtable(client_ptr, 8, c_long, POINTER(POINTER(_WAVEFORMATEX)))(
                client_ptr, byref(pwfx)
            )
            if hr_mix != 0 or not pwfx:
                raise RuntimeError(f"GetMixFormat failed (0x{hr_mix & 0xFFFFFFFF:08X})")

            wfx = pwfx.contents
            channels = max(1, int(wfx.nChannels))
            samplerate = int(wfx.nSamplesPerSec)
            bits = int(wfx.wBitsPerSample)
            block_align = int(wfx.nBlockAlign)
            is_float = wfx.wFormatTag == _WAVE_FORMAT_IEEE_FLOAT
            if wfx.wFormatTag == _WAVE_FORMAT_EXTENSIBLE:
                ext = ctypes.cast(pwfx, POINTER(_WAVEFORMATEXTENSIBLE)).contents
                is_float = bytes(ext.SubFormat) == bytes(_KSDATAFORMAT_SUBTYPE_IEEE_FLOAT)

            stream_flags = _AUDCLNT_STREAMFLAGS_LOOPBACK if loopback else 0
            hr_init = _vtable(
                client_ptr,
                3,
                c_long,
                c_int,
                DWORD,
                c_uint64,
                c_uint64,
                POINTER(_WAVEFORMATEX),
                POINTER(_GUID),
            )(
                client_ptr,
                _AUDCLNT_SHAREMODE_SHARED,
                stream_flags,
                10_000_000,
                0,
                pwfx,
                None,
            )
            if hr_init != 0:
                raise RuntimeError(f"IAudioClient Initialize failed (0x{hr_init & 0xFFFFFFFF:08X})")

            hr_svc = _vtable(client_ptr, 14, c_long, POINTER(_GUID), POINTER(c_void_p))(
                client_ptr, byref(_IID_IAudioCaptureClient), byref(cap_ptr)
            )
            if hr_svc != 0 or not cap_ptr.value:
                raise RuntimeError(
                    f"GetService(IAudioCaptureClient) failed (0x{hr_svc & 0xFFFFFFFF:08X})"
                )

            start_fn = _vtable(client_ptr, 10, c_long)
            stop_fn = _vtable(client_ptr, 11, c_long)
            get_next = _vtable(cap_ptr, 5, c_long, POINTER(UINT))
            get_buf = _vtable(
                cap_ptr,
                3,
                c_long,
                POINTER(c_void_p),
                POINTER(UINT),
                POINTER(DWORD),
                POINTER(c_uint64),
                POINTER(c_uint64),
            )
            rel_buf = _vtable(cap_ptr, 4, c_long, UINT)

            hr_start = start_fn(client_ptr)
            if hr_start != 0:
                raise RuntimeError(f"IAudioClient Start failed (0x{hr_start & 0xFFFFFFFF:08X})")
            started = True

            target_frames = max(1, int(round(duration * samplerate)))
            chunks: list[np.ndarray] = []
            collected = 0
            deadline = time.monotonic() + duration + 0.35

            while collected < target_frames and time.monotonic() < deadline:
                if stop_event is not None and stop_event.is_set():
                    break
                pkt = UINT(0)
                if get_next(cap_ptr, byref(pkt)) != 0:
                    break
                if pkt.value == 0:
                    time.sleep(0.01)
                    continue
                while pkt.value > 0:
                    if stop_event is not None and stop_event.is_set():
                        break
                    data_ptr = c_void_p()
                    num_frames = UINT(0)
                    flags = DWORD(0)
                    pos = c_uint64(0)
                    qpc = c_uint64(0)
                    if (
                        get_buf(
                            cap_ptr,
                            byref(data_ptr),
                            byref(num_frames),
                            byref(flags),
                            byref(pos),
                            byref(qpc),
                        )
                        != 0
                    ):
                        break
                    nf = int(num_frames.value)
                    if nf > 0:
                        if (flags.value & _AUDCLNT_BUFFERFLAGS_SILENT) or not data_ptr.value:
                            arr = np.zeros((nf, channels), dtype=np.float32)
                        else:
                            raw = ctypes.string_at(data_ptr.value, nf * block_align)
                            arr = _decode_pcm_packet(raw, nf, channels, bits, is_float)
                        chunks.append(arr)
                        collected += nf
                    rel_buf(cap_ptr, num_frames)
                    if collected >= target_frames:
                        break
                    if get_next(cap_ptr, byref(pkt)) != 0:
                        break

            stop_fn(client_ptr)
            started = False

            if not chunks:
                raw_audio = np.zeros((target_frames, channels), dtype=np.float32)
            else:
                raw_audio = np.concatenate(chunks, axis=0)
                if len(raw_audio) < target_frames and not (stop_event and stop_event.is_set()):
                    pad = np.zeros((target_frames - len(raw_audio), channels), dtype=np.float32)
                    raw_audio = np.concatenate([raw_audio, pad], axis=0)
                else:
                    raw_audio = raw_audio[:target_frames]

            backend = (
                "wasapi-loopback"
                if loopback
                else ("wasapi-raw" if used_raw else "wasapi")
            )
            return raw_audio, samplerate, backend
        finally:
            if started and client_ptr and client_ptr.value:
                try:
                    _vtable(client_ptr, 11, c_long)(client_ptr)
                except Exception:
                    pass
            if pwfx:
                ole32.CoTaskMemFree(pwfx)
            _com_release(cap_ptr)
            _com_release(client_ptr)

    def _capture_wasapi_microphone(
        duration: float, stop_event: threading.Event | None = None
    ) -> CaptureStream:
        ole32 = ctypes.windll.ole32
        hr_co = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        enum_ptr = c_void_p()
        coll_ptr = c_void_p()
        default_ptr = c_void_p()
        chosen_ptr = c_void_p()
        try:
            hr = ole32.CoCreateInstance(
                byref(_CLSID_MMDeviceEnumerator),
                None,
                _CLSCTX_ALL,
                byref(_IID_IMMDeviceEnumerator),
                byref(enum_ptr),
            )
            if hr != 0 or not enum_ptr.value:
                raise RuntimeError(f"MMDeviceEnumerator failed (0x{hr & 0xFFFFFFFF:08X})")

            default_id = ""
            if (
                _vtable(enum_ptr, 4, c_long, c_int, c_int, POINTER(c_void_p))(
                    enum_ptr, _eCapture, _eConsole, byref(default_ptr)
                )
                == 0
                and default_ptr.value
            ):
                default_name = _endpoint_friendly_name(default_ptr)
                default_id = _endpoint_id(default_ptr)
                if not is_loopback_name(default_name):
                    chosen_ptr = default_ptr
                    default_ptr = c_void_p()

            if not chosen_ptr.value:
                hr_enum = _vtable(enum_ptr, 3, c_long, c_int, DWORD, POINTER(c_void_p))(
                    enum_ptr, _eCapture, _DEVICE_STATE_ACTIVE, byref(coll_ptr)
                )
                if hr_enum != 0 or not coll_ptr.value:
                    raise RuntimeError("Could not enumerate Windows capture endpoints.")
                count = UINT(0)
                _vtable(coll_ptr, 3, c_long, POINTER(UINT))(coll_ptr, byref(count))
                best_score = -10
                for idx in range(int(count.value)):
                    item_ptr = c_void_p()
                    if (
                        _vtable(coll_ptr, 4, c_long, UINT, POINTER(c_void_p))(
                            coll_ptr, idx, byref(item_ptr)
                        )
                        != 0
                        or not item_ptr.value
                    ):
                        continue
                    name = _endpoint_friendly_name(item_ptr)
                    item_id = _endpoint_id(item_ptr)
                    if is_loopback_name(name):
                        _com_release(item_ptr)
                        continue
                    score = 1
                    low = name.lower()
                    if "mic" in low or "array" in low or "headset" in low:
                        score += 10
                    if item_id == default_id:
                        score += 5
                    if score > best_score:
                        _com_release(chosen_ptr)
                        chosen_ptr = item_ptr
                        best_score = score
                    else:
                        _com_release(item_ptr)

            if not chosen_ptr.value:
                raise RuntimeError(
                    "No physical microphone device found. Plug in or enable a microphone in Windows Sound Settings."
                )

            dev_name = _endpoint_friendly_name(chosen_ptr)
            vol, muted = _endpoint_volume_state(chosen_ptr)

            try:
                raw_audio, sr, backend = _capture_from_endpoint(
                    chosen_ptr, duration, loopback=False, prefer_raw=True, stop_event=stop_event
                )
            except Exception as raw_exc:
                logger.info("RAW mic capture fallback (%s): %s", dev_name, raw_exc)
                raw_audio, sr, backend = _capture_from_endpoint(
                    chosen_ptr, duration, loopback=False, prefer_raw=False, stop_event=stop_event
                )

            mono = downmix_to_mono(raw_audio)
            peak = float(np.max(np.abs(mono))) if mono.size else 0.0
            rms = float(np.sqrt(np.mean(mono * mono))) if mono.size else 0.0

            # If RAW stream came back silent while non-RAW wasn't tried, try standard APO stream once
            if backend == "wasapi-raw" and peak < SILENCE_PEAK_THRESHOLD and not (stop_event and stop_event.is_set()):
                try:
                    alt_audio, alt_sr, alt_backend = _capture_from_endpoint(
                        chosen_ptr, min(duration, 1.5), loopback=False, prefer_raw=False, stop_event=stop_event
                    )
                    alt_mono = downmix_to_mono(alt_audio)
                    alt_peak = float(np.max(np.abs(alt_mono))) if alt_mono.size else 0.0
                    if alt_peak > peak * 2.0 and alt_peak >= SILENCE_PEAK_THRESHOLD:
                        raw_audio, sr, backend = _capture_from_endpoint(
                            chosen_ptr, duration, loopback=False, prefer_raw=False, stop_event=stop_event
                        )
                        mono = downmix_to_mono(raw_audio)
                        peak = float(np.max(np.abs(mono))) if mono.size else 0.0
                        rms = float(np.sqrt(np.mean(mono * mono))) if mono.size else 0.0
                except Exception:
                    pass

            logger.info(
                "Mic capture complete: device='%s' backend=%s sr=%d frames=%d peak=%.5f (%.1f dBFS) rms=%.5f (%.1f dBFS) muted=%s vol=%s",
                dev_name,
                backend,
                sr,
                mono.size,
                peak,
                _db(peak),
                rms,
                _db(rms),
                muted,
                f"{vol:.2f}" if vol is not None else "n/a",
            )
            return CaptureStream(
                samples=mono,
                samplerate=sr,
                source_kind="mic",
                backend=backend,
                device_name=dev_name,
                peak=peak,
                rms=rms,
                muted=muted,
                volume=vol,
            )
        finally:
            _com_release(chosen_ptr)
            _com_release(default_ptr)
            _com_release(coll_ptr)
            _com_release(enum_ptr)
            if hr_co in (0, 1):
                ole32.CoUninitialize()

    def _capture_wasapi_loopback(
        duration: float, stop_event: threading.Event | None = None
    ) -> CaptureStream:
        ole32 = ctypes.windll.ole32
        hr_co = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        enum_ptr = c_void_p()
        dev_ptr = c_void_p()
        try:
            hr = ole32.CoCreateInstance(
                byref(_CLSID_MMDeviceEnumerator),
                None,
                _CLSCTX_ALL,
                byref(_IID_IMMDeviceEnumerator),
                byref(enum_ptr),
            )
            if hr != 0 or not enum_ptr.value:
                raise RuntimeError(f"MMDeviceEnumerator failed (0x{hr & 0xFFFFFFFF:08X})")

            hr_def = _vtable(enum_ptr, 4, c_long, c_int, c_int, POINTER(c_void_p))(
                enum_ptr, _eRender, _eConsole, byref(dev_ptr)
            )
            if hr_def != 0 or not dev_ptr.value:
                raise RuntimeError("No active Windows speaker/headphone output device found.")

            dev_name = _endpoint_friendly_name(dev_ptr)
            vol, muted = _endpoint_volume_state(dev_ptr)
            raw_audio, sr, backend = _capture_from_endpoint(
                dev_ptr, duration, loopback=True, prefer_raw=False, stop_event=stop_event
            )
            mono = downmix_to_mono(raw_audio)
            peak = float(np.max(np.abs(mono))) if mono.size else 0.0
            rms = float(np.sqrt(np.mean(mono * mono))) if mono.size else 0.0
            logger.info(
                "System loopback capture complete: device='%s' backend=%s sr=%d frames=%d peak=%.5f (%.1f dBFS) rms=%.5f (%.1f dBFS) muted=%s vol=%s",
                dev_name,
                backend,
                sr,
                mono.size,
                peak,
                _db(peak),
                rms,
                _db(rms),
                muted,
                f"{vol:.2f}" if vol is not None else "n/a",
            )
            return CaptureStream(
                samples=mono,
                samplerate=sr,
                source_kind="system",
                backend=backend,
                device_name=dev_name,
                peak=peak,
                rms=rms,
                muted=muted,
                volume=vol,
            )
        finally:
            _com_release(dev_ptr)
            _com_release(enum_ptr)
            if hr_co in (0, 1):
                ole32.CoUninitialize()


# ── PortAudio (sounddevice) fallbacks ─────────────────────────────────────────

def _capture_sounddevice(
    device: int,
    duration: float,
    source_kind: str,
    stop_event: threading.Event | None = None,
) -> CaptureStream:
    info = sd.query_devices(device, "input")
    dev_name = str(info.get("name", f"Device {device}"))
    sr = device_samplerate(device, TARGET_SAMPLERATE)
    channels = max(1, min(2, int(info.get("max_input_channels", 1) or 1)))
    frames = max(1, int(round(duration * sr)))

    chunks: list[np.ndarray] = []
    collected = 0
    with sd.InputStream(samplerate=sr, device=device, channels=channels, dtype="float32") as stream:
        block = max(256, int(sr * 0.05))
        while collected < frames:
            if stop_event is not None and stop_event.is_set():
                break
            to_read = min(block, frames - collected)
            data, _overflow = stream.read(to_read)
            chunks.append(np.array(data, dtype=np.float32, copy=True))
            collected += len(data)

    raw_audio = (
        np.concatenate(chunks, axis=0)
        if chunks
        else np.zeros((frames, channels), dtype=np.float32)
    )
    mono = downmix_to_mono(raw_audio)
    peak = float(np.max(np.abs(mono))) if mono.size else 0.0
    rms = float(np.sqrt(np.mean(mono * mono))) if mono.size else 0.0
    logger.info(
        "PortAudio %s capture complete: idx=%d name='%s' sr=%d ch=%d peak=%.5f (%.1f dBFS) rms=%.5f (%.1f dBFS)",
        source_kind,
        device,
        dev_name,
        sr,
        channels,
        peak,
        _db(peak),
        rms,
        _db(rms),
    )
    return CaptureStream(
        samples=mono,
        samplerate=sr,
        source_kind=source_kind,
        backend="sounddevice",
        device_name=dev_name,
        peak=peak,
        rms=rms,
    )


# ── Public capture entry points ───────────────────────────────────────────────

def capture_microphone_stream(
    duration: float = 8.0,
    stop_event: threading.Event | None = None,
) -> CaptureStream:
    """Capture audio from a physical microphone (bypassing Stereo Mix & noise-gating APOs)."""
    if sys.platform == "win32":
        try:
            return _capture_wasapi_microphone(duration, stop_event=stop_event)
        except Exception as wasapi_exc:
            logger.warning("WASAPI microphone capture failed, falling back to PortAudio: %s", wasapi_exc)

    refresh_portaudio_devices()
    devices = list(sd.query_devices())
    mic_idx = find_microphone_device(devices)
    if mic_idx is None:
        raise RuntimeError(
            "No microphone input device found. Connect or enable a microphone in Sound Settings."
        )
    return _capture_sounddevice(mic_idx, duration, "mic", stop_event=stop_event)


def capture_system_stream(
    duration: float = 8.0,
    stop_event: threading.Event | None = None,
) -> CaptureStream:
    """Capture system audio via Windows WASAPI Loopback, falling back to Stereo Mix if needed."""
    wasapi_error: Exception | None = None
    if sys.platform == "win32":
        try:
            stream = _capture_wasapi_loopback(duration, stop_event=stop_event)
            if not stream.is_silent or (stop_event and stop_event.is_set()):
                return stream
            # If WASAPI loopback was completely silent, check if Stereo Mix has signal as fallback
            logger.info("WASAPI loopback captured silence; checking Stereo Mix fallback if available.")
            refresh_portaudio_devices()
            loopback_idx = find_system_audio_device()
            if loopback_idx is None:
                return stream
        except Exception as exc:
            wasapi_error = exc
            logger.warning("WASAPI loopback failed (%s); trying Stereo Mix fallback.", exc)

    refresh_portaudio_devices()
    devices = list(sd.query_devices())
    loopback_idx = find_system_audio_device(devices)
    if loopback_idx is None:
        detail = f" (WASAPI error: {wasapi_error})" if wasapi_error else ""
        raise RuntimeError(
            "System audio capture is unavailable"
            f"{detail}. Enable 'Stereo Mix' in Windows Sound Settings or switch source to Microphone."
        )
    return _capture_sounddevice(loopback_idx, duration, "system", stop_event=stop_event)


def record_to_wav(
    source: str = "both",
    duration: float = 8.0,
    stop_event: threading.Event | None = None,
    status_cb: Callable[[str], None] | None = None,
) -> tuple[str, dict]:
    """Record ``mic``, ``system``, or ``both`` into a normalized mono WAV temp file.

    Returns ``(wav_path, diagnostics_dict)``. Raises ``RuntimeError`` with a user-friendly
    explanation if no device could be opened or if the captured audio is completely silent.
    """
    mode = (source or "both").strip().lower()
    if mode not in ("mic", "system", "both"):
        raise ValueError(f"Unsupported audio source '{source}'. Expected 'mic', 'system', or 'both'.")

    logger.info("Starting audio capture: mode=%s duration=%.1fs", mode, duration)

    mic_stream: CaptureStream | None = None
    sys_stream: CaptureStream | None = None
    mic_error: Exception | None = None
    sys_error: Exception | None = None

    fallback_wavs: list[str] = []

    if mode == "mic":
        if status_cb:
            status_cb("🎙️ Listening via Microphone… Play the song near your mic!")
        mic_stream = capture_microphone_stream(duration=duration, stop_event=stop_event)
        if stop_event and stop_event.is_set():
            raise RuntimeError("Recording cancelled.")
        if mic_stream.is_silent:
            hint = (
                "Your microphone is muted in Windows Sound Settings."
                if mic_stream.muted or (mic_stream.volume is not None and mic_stream.volume <= 0.01)
                else "Check your keyboard mic-mute key, Windows Microphone Privacy permissions, or move closer to the speaker."
            )
            logger.warning("Microphone recording on '%s' was silent (peak=%.2e). %s", mic_stream.device_name, mic_stream.peak, hint)
            raise RuntimeError(f"Microphone '{mic_stream.device_name}' captured only silence.\n{hint}")
        mono = highpass_filter(
            resample_mono(mic_stream.samples, mic_stream.samplerate, TARGET_SAMPLERATE),
            sr=TARGET_SAMPLERATE,
            cutoff_hz=85.0,
        )
        normalized = normalize_signal(mono, target_peak=TARGET_PEAK)
        used_summary = f"Microphone ({mic_stream.device_name})"

    elif mode == "system":
        if status_cb:
            status_cb("🖥️ Capturing System Audio… Make sure music is playing on this PC!")
        sys_stream = capture_system_stream(duration=duration, stop_event=stop_event)
        if stop_event and stop_event.is_set():
            raise RuntimeError("Recording cancelled.")
        if sys_stream.is_silent:
            logger.warning("System audio recording on '%s' was silent (peak=%.2e).", sys_stream.device_name, sys_stream.peak)
            raise RuntimeError(
                f"No system audio detected on '{sys_stream.device_name}'.\n"
                "Make sure music is actively playing on this computer and not muted."
            )
        mono = resample_mono(sys_stream.samples, sys_stream.samplerate, TARGET_SAMPLERATE)
        normalized = normalize_signal(mono, target_peak=TARGET_PEAK)
        used_summary = f"System Audio ({sys_stream.device_name})"

    else:
        if status_cb:
            status_cb("🎙️+🖥️ Capturing Microphone + System Audio together…")

        def run_mic():
            nonlocal mic_stream, mic_error
            try:
                mic_stream = capture_microphone_stream(duration=duration, stop_event=stop_event)
            except Exception as exc:
                mic_error = exc
                logger.warning("Both-mode microphone leg failed: %s", exc)

        def run_sys():
            nonlocal sys_stream, sys_error
            try:
                sys_stream = capture_system_stream(duration=duration, stop_event=stop_event)
            except Exception as exc:
                sys_error = exc
                logger.warning("Both-mode system-audio leg failed: %s", exc)

        t_mic = threading.Thread(target=run_mic, daemon=True)
        t_sys = threading.Thread(target=run_sys, daemon=True)
        t_mic.start()
        t_sys.start()
        t_mic.join()
        t_sys.join()

        if stop_event and stop_event.is_set():
            raise RuntimeError("Recording cancelled.")

        if mic_stream is None and sys_stream is None:
            raise RuntimeError(
                f"Could not capture Microphone ({mic_error}) or System Audio ({sys_error})."
            )

        mic_ok = mic_stream is not None and not mic_stream.is_silent
        sys_ok = sys_stream is not None and not sys_stream.is_silent
        if not mic_ok and not sys_ok:
            raise RuntimeError(
                "Both Microphone and System Audio captured silence.\n"
                "Play a song on your speakers or near your microphone and check mute settings."
            )

        normalized, _ = mix_streams(mic_stream if mic_ok else None, sys_stream if sys_ok else None)
        parts = []
        if mic_ok and mic_stream:
            parts.append(f"Mic ({mic_stream.device_name})")
        if sys_ok and sys_stream:
            parts.append(f"System ({sys_stream.device_name})")
        used_summary = " + ".join(parts)
        logger.info("Mixed Both-mode audio from: %s", used_summary)

        # If both legs had signal, save clean individual fallback clips from the same capture
        # in case loud competing noise on one leg masks the song in the combined mix.
        if mic_ok and sys_ok and sys_stream and mic_stream:
            for tag, samples_arr in (
                ("sys", normalize_signal(resample_mono(sys_stream.samples, sys_stream.samplerate, TARGET_SAMPLERATE))),
                (
                    "mic",
                    normalize_signal(
                        highpass_filter(
                            resample_mono(mic_stream.samples, mic_stream.samplerate, TARGET_SAMPLERATE),
                            sr=TARGET_SAMPLERATE,
                        )
                    ),
                ),
            ):
                fb_tmp = tempfile.NamedTemporaryFile(
                    prefix=f"spotitool_fb_{tag}_",
                    suffix=".wav",
                    dir=str(get_temp_dir()),
                    delete=False,
                )
                fb_path = fb_tmp.name
                fb_tmp.close()
                try:
                    write_wav_mono(fb_path, TARGET_SAMPLERATE, samples_arr)
                    fallback_wavs.append(fb_path)
                except Exception:
                    try:
                        import os
                        os.remove(fb_path)
                    except OSError:
                        pass

    tmp = tempfile.NamedTemporaryFile(
        prefix="spotitool_rec_",
        suffix=".wav",
        dir=str(get_temp_dir()),
        delete=False,
    )
    wav_path = tmp.name
    tmp.close()
    try:
        write_wav_mono(wav_path, TARGET_SAMPLERATE, normalized)
    except Exception:
        import os
        for p in [wav_path, *fallback_wavs]:
            try:
                os.remove(p)
            except OSError:
                pass
        raise

    diag = {
        "mode": mode,
        "summary": used_summary,
        "samplerate": TARGET_SAMPLERATE,
        "duration": duration,
        "mic_device": mic_stream.device_name if mic_stream else None,
        "mic_peak": mic_stream.peak if mic_stream else None,
        "sys_device": sys_stream.device_name if sys_stream else None,
        "sys_peak": sys_stream.peak if sys_stream else None,
        "fallback_wavs": fallback_wavs,
    }
    return wav_path, diag
