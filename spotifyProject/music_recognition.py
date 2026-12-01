import asyncio
import hashlib
import io
import json
import logging
import os
import threading
from datetime import datetime
from queue import Empty, Queue
from tkinter import messagebox

import customtkinter as ctk
import requests
import sounddevice as sd
import spotipy
from PIL import Image
from requests.adapters import HTTPAdapter
from shazamio import Shazam
from urllib3.util.retry import Retry

from . import theme
from .audio_capture import is_loopback_name, record_to_wav, write_wav_mono
from .auth import get_user_playlist, set_user_playlist
from .config import ensure_user_data_dir, get_recent_songs_path
from .spotify_auth import add_song_to_playlist, extract_spotify_uri
from .ui_helpers import (
    UiDispatcher,
    attach_entry_context_menu,
    bind_escape_navigation,
    validate_spotify_link,
)

logger = logging.getLogger(__name__)

__all__ = [
    "MusicRecognitionTool",
    "extract_spotify_uri",
    "_find_system_audio_device",
    "_device_samplerate",
    "_recognize_with_shazam",
]

_SOURCE_LABELS = {
    "Microphone": "mic",
    "System Audio": "system",
    "Both": "both",
}


def _write_wav(path: str, samplerate: int, recording) -> None:
    """Write a mono numpy recording to a 16-bit PCM WAV file."""
    write_wav_mono(path, samplerate, recording)


def _find_system_audio_device() -> int | None:
    """Find a system-audio loopback input device (Stereo Mix / What U Hear / Loopback)."""
    for index, device in enumerate(sd.query_devices()):
        if device.get("max_input_channels", 0) <= 0:
            continue
        name = str(device.get("name", ""))
        if is_loopback_name(name):
            return index
    return None


def _device_samplerate(device: int | None, fallback: int = 44100) -> int:
    """Return the native input sample rate for `device`, or `fallback`."""
    try:
        info = sd.query_devices(device, "input")
        sr = int(round(float(info.get("default_samplerate") or fallback)))
        if 8000 <= sr <= 192000:
            return sr
    except Exception:
        pass
    return fallback


def _extract_cover_url(track: dict) -> str | None:
    images = track.get("images", {})
    if isinstance(images, dict):
        return images.get("coverart") or images.get("coverart400")
    return None


def _extract_spotify_uri(track: dict) -> str | None:
    hub = track.get("hub", {})
    for provider in hub.get("providers", []):
        if provider.get("type") == "SPOTIFY":
            for action in provider.get("actions", []):
                uri = extract_spotify_uri(action.get("uri", ""), default_type=None)
                if uri and uri.startswith("spotify:track:"):
                    return uri
    return None


async def _recognize_with_shazam(audio_path: str) -> dict | None:
    try:
        file_size = os.path.getsize(audio_path)
    except OSError:
        file_size = -1
    logger.info("Submitting audio to Shazam: path=%s bytes=%d", audio_path, file_size)

    shazam = Shazam()
    try:
        result = await asyncio.wait_for(shazam.recognize(audio_path), timeout=18.0)
    except asyncio.TimeoutError as exc:
        logger.error("Shazam recognize timed out after 18s.")
        raise RuntimeError("Shazam request timed out. Check your internet connection.") from exc
    except Exception as exc:
        logger.error("Shazam recognize request failed: %s", exc, exc_info=True)
        raise RuntimeError(f"Shazam request failed: {exc}") from exc
    finally:
        try:
            await shazam.close()
        except Exception:
            pass

    if not result or "track" not in result:
        matches = len(result.get("matches", [])) if isinstance(result, dict) else 0
        logger.info("Shazam returned no track match (matches=%d).", matches)
        return None

    track = result["track"]
    parsed = {
        "title": track.get("title", "").strip(),
        "artist": track.get("subtitle", "").strip(),
        "uri": _extract_spotify_uri(track),
        "cover_url": _extract_cover_url(track),
    }
    logger.info(
        "Shazam matched: title='%s' artist='%s' uri=%s",
        parsed["title"],
        parsed["artist"],
        parsed["uri"],
    )
    return parsed


def _is_same_song(entry: dict, title: str, artist: str, uri: str) -> bool:
    entry_uri = (entry.get("uri") or "").strip()
    if uri and entry_uri:
        return entry_uri == uri
    return (
        (entry.get("title") or "").strip().lower() == title.strip().lower()
        and (entry.get("artist") or "").strip().lower() == artist.strip().lower()
    )


class MusicRecognitionTool:
    RECORD_SECONDS = 8.0

    def __init__(self, root, sp: spotipy.Spotify, username: str, on_back=None):
        self.root = root
        self.sp = sp
        self.username = username
        self._on_back = on_back
        self.USER_DATA_DIR = ensure_user_data_dir()
        self.RECENT_SONGS_FILE = get_recent_songs_path(username)
        self.CACHE_DIR = self.USER_DATA_DIR / "cover_cache"
        self.CACHE_DIR.mkdir(parents=True, exist_ok=True)

        self._songs_lock = threading.Lock()
        self._recording_lock = threading.Lock()
        self._recording = False
        self._stop_event = threading.Event()

        self.recent_songs = self.load_recent_songs()
        self.cover_images: list[ctk.CTkImage] = []
        self.image_cache: dict[str, Image.Image] = {}
        self.load_queue: Queue = Queue()
        self.stop_loader = False

        self.session = requests.Session()
        retry = Retry(total=3, backoff_factor=0.3)
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

        self.root.title("SpotiTool — Music Recognition")
        self.root.geometry("600x720")
        self.root.minsize(540, 620)
        self.root.configure(fg_color=theme.BG_APP)
        self.root.resizable(True, True)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        theme.apply_window_icon(self.root)
        bind_escape_navigation(self.root, self.go_back_to_home)
        self._ui = UiDispatcher(self.root)

        self._start_image_loader()
        self.build_ui()

    def _alive(self) -> bool:
        if self.stop_loader:
            return False
        try:
            return bool(self.root.winfo_exists())
        except Exception:
            return False

    def _safe_after(self, delay: int, callback) -> None:
        if self.stop_loader:
            return
        if threading.current_thread() is not threading.main_thread() or delay <= 0:
            self._ui.post(callback)
            return
        try:
            self.root.after(delay, callback)
        except Exception:
            pass

    def build_ui(self):
        # Clean Top Bar
        topbar = ctk.CTkFrame(self.root, fg_color=theme.BG_SURFACE, corner_radius=0)
        topbar.pack(fill="x")

        header_row = ctk.CTkFrame(topbar, fg_color="transparent")
        header_row.pack(fill="x", padx=theme.SPACE_LG, pady=12)

        back_ic = theme.get_icon("arrow_left", size=theme.ICON_SIZE)
        self.back_btn = ctk.CTkButton(
            header_row,
            text="Back",
            image=back_ic,
            compound="left",
            font=theme.font_caption(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=76,
            height=32,
            corner_radius=theme.RADIUS_SM,
            command=self.go_back_to_home,
        )
        self.back_btn.pack(side="left", padx=(0, theme.SPACE_MD))

        title_stack = ctk.CTkFrame(header_row, fg_color="transparent")
        title_stack.pack(side="left")
        ctk.CTkLabel(
            title_stack,
            text="Music Recognition",
            font=theme.font_title(),
            text_color=theme.TEXT_PRIMARY,
        ).pack(anchor="w")
        ctk.CTkLabel(
            title_stack,
            text="Identify songs and save matches to a playlist",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(anchor="w")

        theme.make_divider(self.root).pack(fill="x")

        container = ctk.CTkFrame(self.root, fg_color="transparent")
        container.pack(fill="both", expand=True, padx=theme.SPACE_LG, pady=theme.SPACE_MD)

        # Capture & Playlist Surface
        control_card = ctk.CTkFrame(
            container,
            fg_color=theme.BG_SURFACE,
            corner_radius=theme.RADIUS_MD,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
        )
        control_card.pack(fill="x", pady=(0, theme.SPACE_MD))

        ctk.CTkLabel(
            control_card,
            text="Input source",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(pady=(theme.SPACE_MD, theme.SPACE_SM))

        self.source_var = ctk.StringVar(value="Both")
        self.source_selector = ctk.CTkSegmentedButton(
            control_card,
            values=list(_SOURCE_LABELS.keys()),
            variable=self.source_var,
            font=theme.font_body_bold(),
            width=360,
            height=36,
            corner_radius=theme.RADIUS_SM,
            fg_color=theme.BG_CARD,
            selected_color=theme.ACCENT,
            selected_hover_color=theme.ACCENT_HOVER,
            unselected_color=theme.BG_CARD,
            unselected_hover_color=theme.BG_CARD_HOVER,
            text_color=theme.TEXT_PRIMARY,
        )
        self.source_selector.pack(padx=theme.SPACE_MD, pady=(0, theme.SPACE_MD))

        controls_row = ctk.CTkFrame(control_card, fg_color="transparent")
        controls_row.pack(pady=(0, theme.SPACE_SM))

        self._listen_icon = theme.get_icon(
            "mic", size=theme.ICON_SIZE, light_color="#FFFFFF", dark_color="#06140B"
        )
        self._stop_icon = theme.get_icon(
            "stop", size=theme.ICON_SIZE, light_color="#FFFFFF", dark_color="#FFFFFF"
        )

        self.listen_btn = ctk.CTkButton(
            controls_row,
            text="Listen",
            image=self._listen_icon,
            compound="left",
            font=theme.font_body_bold(),
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.TEXT_ON_ACCENT,
            width=180,
            height=40,
            corner_radius=theme.RADIUS_SM,
            command=self.start_listening,
        )
        self.listen_btn.pack(side="left", padx=(0, theme.SPACE_SM))

        self.stop_rec_btn = ctk.CTkButton(
            controls_row,
            text="Cancel",
            image=self._stop_icon,
            compound="left",
            font=theme.font_body(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.DANGER_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=104,
            height=40,
            corner_radius=theme.RADIUS_SM,
            state="disabled",
            command=self.cancel_recording,
        )
        self.stop_rec_btn.pack(side="left")

        # Animated listening indicator bar (shown only during active capture / Shazam lookup)
        self.listen_progress = ctk.CTkProgressBar(
            control_card,
            width=320,
            height=4,
            corner_radius=2,
            mode="indeterminate",
            progress_color=theme.ACCENT,
            fg_color=theme.BG_CARD,
        )

        self.status_var = ctk.StringVar(value="Select an input source and click Listen.")
        self.status_label = ctk.CTkLabel(
            control_card,
            textvariable=self.status_var,
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
            wraplength=480,
            justify="center",
        )
        self.status_label.pack(pady=(theme.SPACE_XS, theme.SPACE_MD), padx=theme.SPACE_MD)

        theme.make_divider(control_card).pack(fill="x", padx=theme.SPACE_MD)

        # Target playlist footer row
        playlist_bar = ctk.CTkFrame(control_card, fg_color="transparent")
        playlist_bar.pack(fill="x", padx=theme.SPACE_MD, pady=12)

        self.playlist_label = ctk.CTkLabel(
            playlist_bar,
            text="",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
            anchor="w",
        )
        self.playlist_label.pack(side="left", fill="x", expand=True, padx=(0, theme.SPACE_SM))

        ctk.CTkButton(
            playlist_bar,
            text="Change playlist",
            font=theme.font_caption(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=120,
            height=32,
            corner_radius=theme.RADIUS_SM,
            command=self.change_playlist_dialog,
        ).pack(side="right")

        self.update_playlist_display()

        # Recently Discovered Section
        hist_header = ctk.CTkFrame(container, fg_color="transparent")
        hist_header.pack(fill="x", pady=(theme.SPACE_XS, theme.SPACE_SM))
        ctk.CTkLabel(
            hist_header,
            text="Recently discovered",
            font=theme.font_section(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(side="left")

        history_card = ctk.CTkFrame(
            container,
            fg_color=theme.BG_SURFACE,
            corner_radius=theme.RADIUS_MD,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
        )
        history_card.pack(fill="both", expand=True)

        self.recent_scrollable = ctk.CTkScrollableFrame(
            history_card,
            fg_color="transparent",
            corner_radius=0,
        )
        self.recent_scrollable.pack(fill="both", expand=True, padx=theme.SPACE_SM, pady=theme.SPACE_SM)

        self.update_recent_songs_list()

    def set_status(self, msg: str, kind: str | None = None):
        def apply():
            if not self._alive():
                return
            self.status_var.set(msg)
            if self.status_label.winfo_exists():
                color_map = {
                    "success": theme.SUCCESS,
                    "error": theme.DANGER,
                    "warning": theme.WARNING,
                    "info": theme.TEXT_SECONDARY,
                }
                resolved_color = color_map.get(kind, theme.TEXT_PRIMARY) if kind else theme.TEXT_PRIMARY
                self.status_label.configure(text_color=resolved_color)

        self._safe_after(0, apply)

    def _set_recording_buttons(self, recording: bool):
        def apply():
            if not self._alive():
                return
            if self.listen_btn.winfo_exists():
                self.listen_btn.configure(
                    state="disabled" if recording else "normal",
                    text="Listening…" if recording else "Listen",
                )
            if self.stop_rec_btn.winfo_exists():
                self.stop_rec_btn.configure(
                    state="normal" if recording else "disabled",
                    fg_color=theme.DANGER if recording else theme.BTN_SECONDARY,
                    text_color="#FFFFFF" if recording else theme.TEXT_PRIMARY,
                )
            if self.source_selector.winfo_exists():
                self.source_selector.configure(state="disabled" if recording else "normal")
            if self.listen_progress.winfo_exists():
                if recording:
                    self.listen_progress.pack(before=self.status_label, pady=(theme.SPACE_XS, theme.SPACE_SM))
                    self.listen_progress.start()
                else:
                    self.listen_progress.stop()
                    self.listen_progress.pack_forget()

        self._safe_after(0, apply)

    def add_recent_song(self, title: str, artist: str, uri: str, cover_url: str | None = None):
        if self.stop_loader:
            return
        song_entry = {
            "title": title,
            "artist": artist,
            "uri": uri,
            "cover_url": cover_url,
            "timestamp": datetime.now().isoformat(),
        }
        with self._songs_lock:
            self.recent_songs = [
                s for s in self.recent_songs if not _is_same_song(s, title, artist, uri)
            ]
            self.recent_songs.insert(0, song_entry)
            self.recent_songs = self.recent_songs[:20]
            self.save_recent_songs()
        self.update_recent_songs_list()

    def _update_recent_song_uri(self, title: str, artist: str, resolved_uri: str):
        if not resolved_uri:
            return
        with self._songs_lock:
            changed = False
            for song in self.recent_songs:
                if not song.get("uri") and _is_same_song(song, title, artist, ""):
                    song["uri"] = resolved_uri
                    changed = True
            if changed:
                self.save_recent_songs()

    def load_recent_songs(self) -> list:
        target = self.RECENT_SONGS_FILE
        legacy = self.USER_DATA_DIR / "recent_songs.json"
        source = target if target.exists() else (legacy if legacy.exists() else None)
        if source is None:
            return []
        try:
            data = json.loads(source.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def save_recent_songs(self) -> None:
        try:
            self.RECENT_SONGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp_file = self.RECENT_SONGS_FILE.with_suffix(".json.tmp")
            tmp_file.write_text(
                json.dumps(self.recent_songs, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp_file.replace(self.RECENT_SONGS_FILE)
        except Exception as exc:
            logger.warning("Failed to save recent songs: %s", exc)

    def _start_image_loader(self):
        def loader_worker():
            while not self.stop_loader:
                try:
                    cover_frame, cover_url, _icon_label = self.load_queue.get(timeout=0.5)
                except Empty:
                    continue
                except Exception:
                    continue

                try:
                    if self.stop_loader:
                        continue
                    cache_key = hashlib.md5(cover_url.encode("utf-8")).hexdigest()
                    cache_path = self.CACHE_DIR / f"{cache_key}.jpg"
                    img = None
                    if cache_key in self.image_cache:
                        img = self.image_cache[cache_key]
                    elif cache_path.exists():
                        try:
                            with Image.open(cache_path) as raw_img:
                                img = theme.round_pil_image(raw_img, (54, 54), radius=8)
                            self.image_cache[cache_key] = img
                        except Exception:
                            cache_path.unlink(missing_ok=True)
                    else:
                        try:
                            response = self.session.get(cover_url, timeout=4)
                            response.raise_for_status()
                            with Image.open(io.BytesIO(response.content)) as raw_img:
                                rgb_copy = raw_img.convert("RGB")
                                try:
                                    rgb_copy.resize((64, 64), Image.Resampling.LANCZOS).save(
                                        cache_path, "JPEG", quality=92
                                    )
                                except OSError as save_exc:
                                    logger.debug("Cover disk cache write failed: %s", save_exc)
                                img = theme.round_pil_image(rgb_copy, (54, 54), radius=8)
                            self.image_cache[cache_key] = img
                        except Exception as exc:
                            logger.debug("Cover download failed for %s: %s", cover_url, exc)

                    if img and not self.stop_loader:
                        def update_ui(cf=cover_frame, pil_img=img):
                            if self.stop_loader or not self._alive() or not cf.winfo_exists():
                                return
                            ctk_img = ctk.CTkImage(
                                light_image=pil_img, dark_image=pil_img, size=(54, 54)
                            )
                            self.cover_images.append(ctk_img)
                            for child in cf.winfo_children():
                                child.destroy()
                            ctk.CTkLabel(
                                cf, image=ctk_img, fg_color="transparent", text=""
                            ).pack(fill="both", expand=True)

                        self._safe_after(0, update_ui)
                except Exception:
                    pass
                finally:
                    self.load_queue.task_done()

        self.loader_thread = threading.Thread(target=loader_worker, daemon=True)
        self.loader_thread.start()

    def update_recent_songs_list(self):
        def update():
            if not self._alive():
                return
            for widget in self.recent_scrollable.winfo_children():
                widget.destroy()
            self.cover_images.clear()
            with self._songs_lock:
                snapshot = list(self.recent_songs)
            if not snapshot:
                empty_box = ctk.CTkFrame(self.recent_scrollable, fg_color="transparent")
                empty_box.pack(pady=36)
                ic = theme.get_icon("music", size=32, light_color="#94A3B8", dark_color="#475569")
                ctk.CTkLabel(empty_box, image=ic, text="", fg_color="transparent").pack(pady=(0, 8))
                ctk.CTkLabel(
                    empty_box,
                    text="No discovered songs yet",
                    font=theme.font_body_bold(),
                    text_color=theme.TEXT_PRIMARY,
                ).pack()
                ctk.CTkLabel(
                    empty_box,
                    text="Play music through your speakers or near your mic and click Listen.",
                    font=theme.font_caption(),
                    text_color=theme.TEXT_SECONDARY,
                    wraplength=380,
                ).pack(pady=(2, 0))
                return

            note_ic = theme.get_icon("music", size=22, light_color="#64748B", dark_color="#64748B")
            for song in snapshot:
                song_frame = ctk.CTkFrame(
                    self.recent_scrollable,
                    fg_color=theme.BG_CARD,
                    corner_radius=theme.RADIUS_SM,
                )
                song_frame.pack(fill="x", pady=4, padx=4)
                theme.attach_card_hover(song_frame)

                row_inner = ctk.CTkFrame(song_frame, fg_color="transparent")
                row_inner.pack(fill="x", padx=10, pady=8)

                cover_url = song.get("cover_url")
                cover_frame = ctk.CTkFrame(
                    row_inner,
                    fg_color=theme.BG_SURFACE,
                    width=54,
                    height=54,
                    corner_radius=8,
                )
                cover_frame.pack(side="left", padx=(0, 12))
                cover_frame.pack_propagate(False)
                icon_label = ctk.CTkLabel(
                    cover_frame,
                    image=note_ic,
                    text="",
                    fg_color="transparent",
                )
                icon_label.pack(expand=True)
                if cover_url:
                    self.load_queue.put((cover_frame, cover_url, icon_label))

                info_frame = ctk.CTkFrame(row_inner, fg_color="transparent")
                info_frame.pack(side="left", fill="x", expand=True)
                ctk.CTkLabel(
                    info_frame,
                    text=song.get("title", "Unknown"),
                    text_color=theme.TEXT_PRIMARY,
                    font=theme.font_body_bold(),
                    anchor="w",
                ).pack(anchor="w")
                ctk.CTkLabel(
                    info_frame,
                    text=song.get("artist", ""),
                    text_color=theme.TEXT_SECONDARY,
                    font=theme.font_caption(),
                    anchor="w",
                ).pack(anchor="w", pady=(1, 0))

        self._safe_after(0, update)

    def _begin_recording(self) -> bool:
        with self._recording_lock:
            if self._recording:
                return False
            self._recording = True
            self._stop_event = threading.Event()
        self._set_recording_buttons(True)
        return True

    def _end_recording(self) -> None:
        with self._recording_lock:
            self._recording = False
        self._set_recording_buttons(False)

    def cancel_recording(self) -> None:
        self._stop_event.set()
        try:
            sd.stop()
        except Exception:
            pass
        self.set_status("Recording cancelled.", kind="warning")

    def _process_audio(
        self,
        wav_path: str,
        source_summary: str = "",
        fallback_wavs: list[str] | None = None,
    ):
        all_paths = [wav_path, *(fallback_wavs or [])]
        if self.stop_loader or self._stop_event.is_set():
            for p in all_paths:
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except OSError:
                    pass
            return

        via = f" ({source_summary})" if source_summary else ""
        self.set_status(f"Identifying song with Shazam{via}…")
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                result_dict = None
                for candidate_path in all_paths:
                    if self.stop_loader or self._stop_event.is_set():
                        break
                    result_dict = loop.run_until_complete(_recognize_with_shazam(candidate_path))
                    if result_dict and result_dict.get("title"):
                        break
            finally:
                loop.close()
                asyncio.set_event_loop(None)
        except Exception as exc:
            logger.error("Recognition error: %s", exc)
            self.set_status(str(exc), kind="error")
            return
        finally:
            for p in all_paths:
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except OSError:
                    pass

        if self.stop_loader or self._stop_event.is_set():
            return

        if not result_dict or not result_dict.get("title"):
            self.set_status(
                "No match found. Try playing louder or clearer audio.", kind="error"
            )
            return

        title = result_dict["title"]
        artist = result_dict["artist"]
        uri = result_dict.get("uri") or ""
        cover_url = result_dict.get("cover_url")
        self.set_status(f"Identified: {title} — {artist}", kind="success")
        self.add_recent_song(title, artist, uri, cover_url)
        self._safe_after(0, lambda: self._ask_to_save(title, artist, uri))

    def start_listening(self):
        selected_label = self.source_var.get()
        mode = _SOURCE_LABELS.get(selected_label, "both")
        self._start_capture_mode(mode)

    def listen_mic(self):
        self.source_var.set("Microphone")
        self._start_capture_mode("mic")

    def listen_system(self):
        self.source_var.set("System Audio")
        self._start_capture_mode("system")

    def listen_both(self):
        self.source_var.set("Both")
        self._start_capture_mode("both")

    def _start_capture_mode(self, mode: str):
        if not self._begin_recording():
            return
        stop_ev = self._stop_event
        threading.Thread(
            target=self._capture_worker, args=(mode, stop_ev), daemon=True
        ).start()

    def _capture_worker(self, mode: str, stop_ev: threading.Event):
        try:
            wav_path, diag = record_to_wav(
                source=mode,
                duration=self.RECORD_SECONDS,
                stop_event=stop_ev,
                status_cb=self.set_status,
            )
            fb_wavs = list(diag.get("fallback_wavs") or [])
            if self.stop_loader or stop_ev.is_set():
                for p in [wav_path, *fb_wavs]:
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                return
            self._process_audio(
                wav_path,
                source_summary=diag.get("summary", ""),
                fallback_wavs=fb_wavs,
            )
        except Exception as exc:
            if stop_ev.is_set():
                self.set_status("Recording cancelled.", kind="warning")
            else:
                logger.warning("Capture failed (mode=%s): %s", mode, exc)
                self.set_status(str(exc), kind="error")
        finally:
            self._end_recording()

    def _resolve_uri(self, name: str, artist: str, uri: str) -> str | None:
        """Return a valid spotify:track: URI, searching Spotify as fallback if needed."""
        if uri and uri.startswith("spotify:track:"):
            return uri

        self.set_status("Looking up track on Spotify…")
        clean_name = name.replace('"', "").strip()
        clean_artist = artist.replace('"', "").strip()
        last_exc: Exception | None = None
        for query in (f'track:"{clean_name}" artist:"{clean_artist}"', f"{name} {artist}"):
            try:
                results = self.sp.search(q=query, type="track", limit=5)
                tracks = results.get("tracks", {}).get("items", [])
                if not tracks:
                    continue
                target_title = name.strip().lower()
                target_artist = artist.strip().lower()
                for item in tracks:
                    item_name = (item.get("name") or "").strip().lower()
                    artists = item.get("artists") or []
                    item_artist = ((artists[0].get("name") if artists else "") or "").strip().lower()
                    if item_name == target_title and item_artist == target_artist:
                        return item["uri"]
                return tracks[0]["uri"]
            except Exception as exc:
                last_exc = exc
                continue
        if last_exc is not None:
            self.set_status(f"Spotify search failed: {last_exc}", kind="error")
        return None

    def _save_song_async(self, name: str, artist: str, uri: str, playlist_uri: str):
        def worker():
            resolved_uri = self._resolve_uri(name, artist, uri)
            if not resolved_uri:
                self._safe_after(
                    0,
                    lambda: messagebox.showerror(
                        "Not Found",
                        f"Could not find '{name}' by {artist} on Spotify.\n"
                        "The track may not be available in your region.",
                    ),
                )
                return

            self._update_recent_song_uri(name, artist, resolved_uri)
            try:
                used_id = add_song_to_playlist(self.sp, resolved_uri, playlist_uri=playlist_uri)
                try:
                    playlist_name = self.sp.playlist(used_id).get("name", "your playlist")
                except Exception:
                    playlist_name = "your playlist"
                self.set_status(f"Added '{name}' to {playlist_name}", kind="success")
                self._safe_after(
                    0,
                    lambda pn=playlist_name: messagebox.showinfo(
                        "Saved to Playlist", f"'{name}' was added to {pn}!"
                    ),
                )
            except Exception as exc:
                err_text = str(exc)
                self.set_status(f"Failed to add song: {err_text}", kind="error")
                self._safe_after(
                    0, lambda msg=err_text: messagebox.showerror("Error", f"Failed to add song:\n{msg}")
                )

        threading.Thread(target=worker, daemon=True).start()

    def _ask_to_save(self, name: str, artist: str, uri: str):
        if not self._alive():
            return
        current_playlist = get_user_playlist(self.username)
        playlist_text = "your selected playlist" if current_playlist else "a Spotify playlist"
        answer = messagebox.askyesno(
            "Add to Playlist?",
            f"Found: {name} by {artist}\n\nAdd this song to {playlist_text}?",
        )
        if not answer:
            return

        if not current_playlist:
            self.change_playlist_dialog(
                on_selected=lambda selected_uri: self._save_song_async(
                    name, artist, uri, selected_uri
                )
            )
            return

        self._save_song_async(name, artist, uri, current_playlist)

    def update_playlist_display(self):
        current_playlist = get_user_playlist(self.username)
        if not current_playlist:
            self.playlist_label.configure(
                text="Target playlist: None selected"
            )
            return

        playlist_id = current_playlist.split(":")[-1]
        self.playlist_label.configure(text=f"Target playlist: {playlist_id[:12]}…")

        def fetch_name():
            try:
                playlist = self.sp.playlist(current_playlist)
                pname = playlist.get("name") or playlist_id[:12]
                self._safe_after(
                    0,
                    lambda: self.playlist_label.configure(text=f"Target playlist: {pname}")
                    if self._alive() and self.playlist_label.winfo_exists()
                    else None,
                )
            except Exception:
                pass

        threading.Thread(target=fetch_name, daemon=True).start()

    def change_playlist_dialog(self, on_selected=None):
        popup = ctk.CTkToplevel(self.root)
        popup.title("Select Spotify Playlist")
        popup.geometry("460x250")
        popup.configure(fg_color=theme.BG_SURFACE)
        popup.resizable(False, False)
        popup.transient(self.root)
        theme.apply_window_icon(popup)
        popup.grab_set()

        verifying = False
        cancelled = False

        def close_popup():
            nonlocal cancelled
            cancelled = True
            if popup.winfo_exists():
                popup.destroy()

        popup.protocol("WM_DELETE_WINDOW", close_popup)

        ctk.CTkLabel(
            popup,
            text="Select Target Playlist",
            font=theme.font_section(),
            text_color=theme.TEXT_PRIMARY,
        ).pack(pady=(20, 4))
        ctk.CTkLabel(
            popup,
            text="Paste a Spotify playlist URL (Right-click, Ctrl+V, or Shift+Insert):",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack()

        url_var = ctk.StringVar()
        entry = ctk.CTkEntry(
            popup,
            textvariable=url_var,
            placeholder_text="https://open.spotify.com/playlist/…",
            font=theme.font_body(),
            width=390,
            height=38,
            corner_radius=theme.RADIUS_SM,
            fg_color=theme.BG_INPUT,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
            text_color=theme.TEXT_PRIMARY,
        )
        entry.pack(pady=(10, 4), padx=24)
        entry.focus_set()

        hint_label = ctk.CTkLabel(
            popup,
            text="",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
            wraplength=400,
        )
        hint_label.pack(pady=(0, 8))

        def on_entry_change(current_text: str):
            trimmed = (current_text or "").strip()
            if not trimmed:
                hint_label.configure(text="", text_color=theme.TEXT_SECONDARY)
                return
            ok, msg, _ = validate_spotify_link(
                trimmed, allowed_kinds=("playlist",), default_type="playlist"
            )
            hint_label.configure(
                text=f"✓ {msg}" if ok else msg,
                text_color=theme.SUCCESS if ok else theme.WARNING,
            )

        attach_entry_context_menu(entry, trim_on_paste=True, on_change=on_entry_change)

        btn_frame = ctk.CTkFrame(popup, fg_color="transparent")
        btn_frame.pack(pady=4)

        confirm_btn = ctk.CTkButton(
            btn_frame,
            text="Save Playlist",
            font=theme.font_body_bold(),
            fg_color=theme.ACCENT,
            hover_color=theme.ACCENT_HOVER,
            text_color=theme.TEXT_ON_ACCENT,
            width=135,
            height=36,
            corner_radius=theme.RADIUS_SM,
        )
        confirm_btn.pack(side="left", padx=6)

        cancel_btn = ctk.CTkButton(
            btn_frame,
            text="Cancel",
            font=theme.font_body(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=110,
            height=36,
            corner_radius=theme.RADIUS_SM,
            command=close_popup,
        )
        cancel_btn.pack(side="left", padx=6)

        def confirm():
            nonlocal verifying
            if verifying or cancelled:
                return
            url = url_var.get().strip()
            if not url:
                close_popup()
                return
            ok, msg, parsed = validate_spotify_link(
                url, allowed_kinds=("playlist",), default_type="playlist"
            )
            if not ok or not parsed:
                hint_label.configure(text=msg, text_color=theme.DANGER)
                messagebox.showerror("Invalid Link", msg, parent=popup)
                return
            uri = f"spotify:{parsed[0]}:{parsed[1]}"

            verifying = True
            confirm_btn.configure(state="disabled", text="Verifying…")
            cancel_btn.configure(state="disabled")

            def verify_worker():
                try:
                    playlist = self.sp.playlist(uri)
                    pname = playlist.get("name", "Selected Playlist")
                except Exception as exc:
                    err_text = str(exc)

                    def on_err():
                        nonlocal verifying
                        verifying = False
                        if not cancelled and popup.winfo_exists():
                            confirm_btn.configure(state="normal", text="Save Playlist")
                            cancel_btn.configure(state="normal")
                            messagebox.showerror(
                                "Error", f"Could not access playlist:\n{err_text}", parent=popup
                            )

                    self._safe_after(0, on_err)
                    return

                def on_ok():
                    nonlocal verifying
                    verifying = False
                    if cancelled or not popup.winfo_exists():
                        return
                    set_user_playlist(self.username, uri)
                    self.update_playlist_display()
                    popup.destroy()
                    messagebox.showinfo("Playlist Selected", f"Now adding songs to:\n{pname}")
                    if callable(on_selected):
                        on_selected(uri)

                self._safe_after(0, on_ok)

            threading.Thread(target=verify_worker, daemon=True).start()

        confirm_btn.configure(command=confirm)
        popup.bind("<Return>", lambda _e: confirm())
        popup.bind("<Escape>", lambda _e: (close_popup(), "break")[1])

    def close(self):
        self.stop_loader = True
        self._stop_event.set()
        self._ui.close()
        try:
            sd.stop()
        except Exception:
            pass
        try:
            self.session.close()
        except Exception:
            pass
        try:
            if self.root.winfo_exists():
                self.root.destroy()
        except Exception:
            pass

    def go_back_to_home(self):
        if callable(self._on_back):
            self._on_back()
        else:
            self.close()


if __name__ == "__main__":
    from .spotify_auth import get_spotify_client

    theme.init_theme("dark")
    root = ctk.CTk()
    app = MusicRecognitionTool(root, get_spotify_client(), "test_user")
    root.mainloop()
