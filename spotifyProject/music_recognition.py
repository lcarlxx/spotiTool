import asyncio
import hashlib
import io
import json
import logging
import os
import tempfile
import threading
import wave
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

from .auth import get_user_playlist, set_user_playlist
from .config import USER_DATA_DIR, ensure_user_data_dir, get_recent_songs_path
from .spotify_auth import add_song_to_playlist, extract_spotify_uri

logger = logging.getLogger(__name__)

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("green")

__all__ = [
    "MusicRecognitionTool",
    "extract_spotify_uri",
    "_find_system_audio_device",
    "_device_samplerate",
    "_recognize_with_shazam",
]


def _write_wav(path: str, samplerate: int, recording) -> None:
    """Write a mono int16 numpy recording to a WAV file using the stdlib."""
    with wave.open(path, 'wb') as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(samplerate)
        handle.writeframes(recording.tobytes())


def _find_system_audio_device() -> int | None:
    """Find a system-audio loopback input device (Stereo Mix / What U Hear / Loopback)."""
    keywords = ('stereo mix', 'loopback', 'what u hear', 'what you hear', 'wave out mix')
    for index, device in enumerate(sd.query_devices()):
        if device.get('max_input_channels', 0) <= 0:
            continue
        name = str(device.get('name', '')).lower()
        if any(keyword in name for keyword in keywords):
            return index
    return None


def _device_samplerate(device: int | None, fallback: int = 44100) -> int:
    """Return the native input sample rate for `device`, or `fallback`."""
    try:
        info = sd.query_devices(device, 'input')
        sr = int(round(float(info.get('default_samplerate') or fallback)))
        if 8000 <= sr <= 192000:
            return sr
    except Exception:
        pass
    return fallback


def _extract_cover_url(track: dict) -> str | None:
    images = track.get('images', {})
    if isinstance(images, dict):
        return images.get('coverart') or images.get('coverart400')
    return None


def _extract_spotify_uri(track: dict) -> str | None:
    hub = track.get('hub', {})
    for provider in hub.get('providers', []):
        if provider.get('type') == 'SPOTIFY':
            for action in provider.get('actions', []):
                uri = extract_spotify_uri(action.get('uri', ''), default_type=None)
                if uri and uri.startswith('spotify:track:'):
                    return uri
    return None


async def _recognize_with_shazam(audio_path: str) -> dict | None:
    shazam = Shazam()
    try:
        result = await shazam.recognize(audio_path)
    except Exception as exc:
        logger.debug('Shazam recognize error: %s', exc)
        return None
    finally:
        # Release the aiohttp session so Python does not warn about unclosed sessions.
        try:
            await shazam.close()
        except Exception:
            pass
    if not result or 'track' not in result:
        return None
    track = result['track']
    return {
        'title': track.get('title', '').strip(),
        'artist': track.get('subtitle', '').strip(),
        'uri': _extract_spotify_uri(track),
        'cover_url': _extract_cover_url(track),
    }


def _is_same_song(entry: dict, title: str, artist: str, uri: str) -> bool:
    entry_uri = (entry.get('uri') or '').strip()
    if uri and entry_uri:
        return entry_uri == uri
    return (
        (entry.get('title') or '').strip().lower() == title.strip().lower()
        and (entry.get('artist') or '').strip().lower() == artist.strip().lower()
    )


class MusicRecognitionTool:
    def __init__(self, root, sp: spotipy.Spotify, username: str):
        self.root = root
        self.sp = sp
        self.username = username
        self.USER_DATA_DIR = ensure_user_data_dir()
        self.RECENT_SONGS_FILE = get_recent_songs_path(username)
        self.CACHE_DIR = self.USER_DATA_DIR / 'cover_cache'
        self.CACHE_DIR.mkdir(parents=True, exist_ok=True)

        self._songs_lock = threading.Lock()
        self._recording_lock = threading.Lock()
        self._recording = False

        self.recent_songs = self.load_recent_songs()
        self.cover_images: list[ctk.CTkImage] = []
        self.image_cache: dict[str, Image.Image] = {}
        self.load_queue: Queue = Queue()
        self.stop_loader = False

        self.session = requests.Session()
        retry = Retry(total=3, backoff_factor=0.3)
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)

        self.root.title('Music Recognition 🎙️')
        self.root.geometry('550x650')
        self.root.configure(fg_color='#1a1a2e')
        self.root.resizable(False, False)
        self.root.protocol('WM_DELETE_WINDOW', self.close)

        self._start_image_loader()
        self.build_ui()

    def _alive(self) -> bool:
        try:
            return bool(self.root.winfo_exists())
        except Exception:
            return False

    def _safe_after(self, delay: int, callback) -> None:
        if self.stop_loader or not self._alive():
            return
        try:
            self.root.after(delay, callback)
        except Exception:
            pass

    def build_ui(self):
        ctk.CTkLabel(
            self.root, text='Music Recognition 🎙️',
            font=ctk.CTkFont('Helvetica', 18, 'bold'),
            fg_color='#1a1a2e', text_color='#1DB954',
        ).pack(pady=20)

        ctk.CTkLabel(
            self.root, text='Tap a button to identify a song',
            font=ctk.CTkFont('Helvetica', 11),
            fg_color='#1a1a2e', text_color='#aaaaaa',
        ).pack(pady=(0, 10))

        self.mic_btn = ctk.CTkButton(
            self.root, text='🎙️\nListen via Microphone',
            font=ctk.CTkFont('Helvetica', 13, 'bold'),
            fg_color='#0f3460', text_color='white',
            width=280, height=52, command=self.listen_mic,
        )
        self.mic_btn.pack(pady=5)

        self.sys_btn = ctk.CTkButton(
            self.root, text='🖥️\nDetect System Audio',
            font=ctk.CTkFont('Helvetica', 13, 'bold'),
            fg_color='#0f3460', text_color='white',
            width=280, height=52, command=self.listen_system,
        )
        self.sys_btn.pack(pady=5)

        self.playlist_label = ctk.CTkLabel(
            self.root, text='', font=ctk.CTkFont('Helvetica', 9),
            fg_color='#1a1a2e', text_color='#aaaaaa',
        )
        self.playlist_label.pack(pady=(5, 0))
        self.update_playlist_display()

        ctk.CTkButton(
            self.root, text='🔄 Change Playlist?',
            font=ctk.CTkFont('Helvetica', 11),
            fg_color='#16213e', text_color='white', width=180,
            command=self.change_playlist_dialog,
        ).pack(pady=(10, 5))

        ctk.CTkButton(
            self.root, text='Return to Homepage',
            font=ctk.CTkFont('Helvetica', 11),
            fg_color='#535353', text_color='white', width=180,
            command=self.go_back_to_home,
        ).pack(pady=5)

        self.status_var = ctk.StringVar(value='Ready...')
        ctk.CTkLabel(
            self.root, textvariable=self.status_var,
            font=ctk.CTkFont('Helvetica', 11),
            fg_color='#1a1a2e', text_color='#1DB954',
            wraplength=480, justify='center',
        ).pack(pady=10)

        ctk.CTkLabel(
            self.root, text='📜 Recently Discovered Songs',
            font=ctk.CTkFont('Helvetica', 14, 'bold'),
            fg_color='#1a1a2e', text_color='#1DB954',
        ).pack(pady=(15, 5))

        list_frame = ctk.CTkFrame(self.root, fg_color='#1a1a2e')
        list_frame.pack(pady=5, padx=30, fill='both', expand=True)

        self.recent_scrollable = ctk.CTkScrollableFrame(list_frame, fg_color='#1a1a2e')
        self.recent_scrollable.pack(fill='both', expand=True)

        self.update_recent_songs_list()

    def set_status(self, msg: str):
        self._safe_after(0, lambda: self.status_var.set(msg))

    def _set_recording_buttons(self, recording: bool):
        state = 'disabled' if recording else 'normal'

        def apply():
            if self.mic_btn.winfo_exists():
                self.mic_btn.configure(state=state)
            if self.sys_btn.winfo_exists():
                self.sys_btn.configure(state=state)

        self._safe_after(0, apply)

    def add_recent_song(self, title: str, artist: str, uri: str, cover_url: str | None = None):
        song_entry = {
            'title': title,
            'artist': artist,
            'uri': uri,
            'cover_url': cover_url,
            'timestamp': datetime.now().isoformat(),
        }
        with self._songs_lock:
            self.recent_songs = [
                s for s in self.recent_songs
                if not _is_same_song(s, title, artist, uri)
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
                if not song.get('uri') and _is_same_song(song, title, artist, ''):
                    song['uri'] = resolved_uri
                    changed = True
            if changed:
                self.save_recent_songs()

    def load_recent_songs(self) -> list:
        target = self.RECENT_SONGS_FILE
        legacy = USER_DATA_DIR / 'recent_songs.json'
        source = target if target.exists() else (legacy if legacy.exists() else None)
        if source is None:
            return []
        try:
            data = json.loads(source.read_text(encoding='utf-8'))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def save_recent_songs(self) -> None:
        try:
            self.RECENT_SONGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp_file = self.RECENT_SONGS_FILE.with_suffix('.json.tmp')
            tmp_file.write_text(
                json.dumps(self.recent_songs, indent=2, ensure_ascii=False),
                encoding='utf-8',
            )
            tmp_file.replace(self.RECENT_SONGS_FILE)
        except Exception as exc:
            logger.warning('Failed to save recent songs: %s', exc)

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
                    if self.stop_loader or not cover_frame.winfo_exists():
                        continue
                    cache_key = hashlib.md5(cover_url.encode('utf-8')).hexdigest()
                    cache_path = self.CACHE_DIR / f'{cache_key}.jpg'
                    img = None
                    if cache_key in self.image_cache:
                        img = self.image_cache[cache_key]
                    elif cache_path.exists():
                        try:
                            img = Image.open(cache_path).convert('RGB').resize(
                                (64, 64), Image.Resampling.LANCZOS
                            )
                            self.image_cache[cache_key] = img
                        except Exception:
                            cache_path.unlink(missing_ok=True)
                    else:
                        try:
                            response = self.session.get(cover_url, timeout=4)
                            response.raise_for_status()
                            img = Image.open(io.BytesIO(response.content)).convert('RGB').resize(
                                (64, 64), Image.Resampling.LANCZOS
                            )
                            self.image_cache[cache_key] = img
                            try:
                                img.save(cache_path, 'JPEG', quality=95)
                            except OSError as save_exc:
                                logger.debug('Cover disk cache write failed: %s', save_exc)
                        except Exception as exc:
                            logger.debug('Cover download failed for %s: %s', cover_url, exc)

                    if img and not self.stop_loader and cover_frame.winfo_exists():
                        def update_ui(cf=cover_frame, pil_img=img):
                            if self.stop_loader or not cf.winfo_exists():
                                return
                            ctk_img = ctk.CTkImage(
                                light_image=pil_img, dark_image=pil_img, size=(64, 64)
                            )
                            self.cover_images.append(ctk_img)
                            for child in cf.winfo_children():
                                child.destroy()
                            ctk.CTkLabel(
                                cf, image=ctk_img, fg_color='#0f3460', text=''
                            ).pack(fill='both', expand=True)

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
            for idx, song in enumerate(snapshot):
                song_frame = ctk.CTkFrame(self.recent_scrollable, fg_color='#16213e')
                song_frame.pack(fill='x', pady=6, padx=8)
                cover_url = song.get('cover_url')
                cover_frame = ctk.CTkFrame(song_frame, fg_color='#415347', width=72, height=72)
                cover_frame.pack(side='left', padx=(0, 15))
                cover_frame.pack_propagate(False)
                icon_label = ctk.CTkLabel(
                    cover_frame, text='🎵', font=ctk.CTkFont('Helvetica', 30),
                    fg_color='#0f3460', text_color='#555555',
                )
                icon_label.pack(expand=True)
                if cover_url:
                    self.load_queue.put((cover_frame, cover_url, icon_label))
                info_frame = ctk.CTkFrame(song_frame, fg_color='#16213e')
                info_frame.pack(side='left', fill='x', expand=True)
                ctk.CTkLabel(
                    info_frame, text=f'{idx + 1}. {song.get("title", "Unknown")}',
                    fg_color='#16213e', text_color='white',
                    font=ctk.CTkFont('Helvetica', 11, 'bold'), anchor='w',
                ).pack(anchor='w', pady=(0, 2))
                ctk.CTkLabel(
                    info_frame, text=song.get('artist', ''),
                    fg_color='#16213e', text_color='#aaaaaa',
                    font=ctk.CTkFont('Helvetica', 10), anchor='w',
                ).pack(anchor='w')

        self._safe_after(0, update)

    def _begin_recording(self) -> bool:
        with self._recording_lock:
            if self._recording:
                return False
            self._recording = True
        self._set_recording_buttons(True)
        return True

    def _end_recording(self) -> None:
        with self._recording_lock:
            self._recording = False
        self._set_recording_buttons(False)

    def _process_audio(self, wav_path: str):
        self.set_status('🎵 Identifying with Shazam...')
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                result_dict = loop.run_until_complete(_recognize_with_shazam(wav_path))
            finally:
                loop.close()
                asyncio.set_event_loop(None)
        except Exception as exc:
            self.set_status(f'❌ Recognition failed: {exc}')
            return
        finally:
            try:
                if os.path.exists(wav_path):
                    os.remove(wav_path)
            except OSError:
                pass

        if not result_dict or not result_dict.get('title'):
            self.set_status('❌ Could not identify the song.\nTry louder or clearer audio.')
            return

        title = result_dict['title']
        artist = result_dict['artist']
        uri = result_dict.get('uri') or ''
        cover_url = result_dict.get('cover_url')
        self.set_status(f'✅ Identified: {title} by {artist}')
        self.add_recent_song(title, artist, uri, cover_url)
        self._safe_after(0, lambda: self._ask_to_save(title, artist, uri))

    def listen_mic(self):
        if not self._begin_recording():
            return
        threading.Thread(target=self._mic_worker, daemon=True).start()

    def _mic_worker(self):
        self.set_status('🎙️ Recording via microphone...\nPlay the song near your mic!')
        try:
            fs = _device_samplerate(None, 44100)
            duration = 6
            recording = sd.rec(int(duration * fs), samplerate=fs, channels=1, dtype='int16')
            sd.wait()
            with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as tmp:
                wav_path = tmp.name
            _write_wav(wav_path, fs, recording)
            self._process_audio(wav_path)
        except Exception as exc:
            self.set_status(f'❌ Mic Error: {exc}')
        finally:
            self._end_recording()

    def listen_system(self):
        if not self._begin_recording():
            return
        threading.Thread(target=self._system_audio_worker, daemon=True).start()

    def _system_audio_worker(self):
        self.set_status('🖥️ Recording system audio...')
        try:
            device = _find_system_audio_device()
            if device is None:
                self.set_status(
                    '❌ No system audio device found.\nEnable Stereo Mix in Windows sound settings.'
                )
                return
            fs = _device_samplerate(device, 44100)
            duration = 6
            recording = sd.rec(
                int(duration * fs), samplerate=fs, channels=1, dtype='int16', device=device
            )
            sd.wait()
            with tempfile.NamedTemporaryFile(suffix='.wav', delete=False) as tmp:
                wav_path = tmp.name
            _write_wav(wav_path, fs, recording)
            self._process_audio(wav_path)
        except Exception as exc:
            self.set_status(f'❌ System Audio Error: {exc}')
        finally:
            self._end_recording()

    def _resolve_uri(self, name: str, artist: str, uri: str) -> str | None:
        """Return a valid spotify:track: URI, searching Spotify as fallback if needed."""
        if uri and uri.startswith('spotify:track:'):
            return uri

        self.set_status('🔍 Looking up track on Spotify...')
        try:
            for query in (f'track:"{name}" artist:"{artist}"', f'{name} {artist}'):
                results = self.sp.search(q=query, type='track', limit=5)
                tracks = results.get('tracks', {}).get('items', [])
                if not tracks:
                    continue
                target_title = name.strip().lower()
                target_artist = artist.strip().lower()
                for item in tracks:
                    item_name = (item.get('name') or '').strip().lower()
                    artists = item.get('artists') or []
                    item_artist = (artists[0].get('name') if artists else '').strip().lower()
                    if item_name == target_title and item_artist == target_artist:
                        return item['uri']
                return tracks[0]['uri']
        except Exception as exc:
            self.set_status(f'❌ Spotify search failed: {exc}')
        return None

    def _save_song_async(self, name: str, artist: str, uri: str, playlist_uri: str):
        def worker():
            resolved_uri = self._resolve_uri(name, artist, uri)
            if not resolved_uri:
                self._safe_after(
                    0,
                    lambda: messagebox.showerror(
                        'Not Found',
                        f"Could not find '{name}' by {artist} on Spotify.\n"
                        'The track may not be available in your region.',
                    ),
                )
                return

            self._update_recent_song_uri(name, artist, resolved_uri)
            try:
                used_id = add_song_to_playlist(self.sp, resolved_uri, playlist_uri=playlist_uri)
                try:
                    playlist_name = self.sp.playlist(used_id).get('name', 'your playlist')
                except Exception:
                    playlist_name = 'your playlist'
                self.set_status(f"✅ Added '{name}' to {playlist_name}")
                self._safe_after(
                    0,
                    lambda pn=playlist_name: messagebox.showinfo(
                        'Success ✅', f"'{name}' was added to {pn}!"
                    ),
                )
            except Exception as exc:
                err_text = str(exc)
                self.set_status(f'❌ Failed to add song: {err_text}')
                self._safe_after(
                    0, lambda msg=err_text: messagebox.showerror('Error', f'Failed to add song:\n{msg}')
                )

        threading.Thread(target=worker, daemon=True).start()

    def _ask_to_save(self, name: str, artist: str, uri: str):
        if not self._alive():
            return
        current_playlist = get_user_playlist(self.username)
        playlist_text = 'your selected playlist' if current_playlist else 'a Spotify playlist'
        answer = messagebox.askyesno(
            'Add to Playlist?',
            f'Found: {name} by {artist}\n\nAdd this song to {playlist_text}?',
        )
        if not answer:
            return

        if not current_playlist:
            # Dev-mode Spotify apps cannot create playlists via the API; prompt once.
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
                text='📁 No playlist selected yet (click Change Playlist to paste a link)'
            )
            return

        playlist_id = current_playlist.split(':')[-1]
        self.playlist_label.configure(text=f'📁 Active Playlist: {playlist_id[:12]}...')

        def fetch_name():
            try:
                playlist = self.sp.playlist(current_playlist)
                pname = playlist.get('name') or playlist_id[:12]
                self._safe_after(
                    0,
                    lambda: self.playlist_label.configure(text=f'📁 Active Playlist: {pname}')
                    if self.playlist_label.winfo_exists()
                    else None,
                )
            except Exception:
                pass

        threading.Thread(target=fetch_name, daemon=True).start()

    def change_playlist_dialog(self, on_selected=None):
        popup = ctk.CTkToplevel(self.root)
        popup.title('Select Spotify Playlist')
        popup.geometry('420x210')
        popup.configure(fg_color='#1a1a2e')
        popup.resizable(False, False)
        popup.transient(self.root)
        popup.grab_set()

        ctk.CTkLabel(
            popup, text='Select Playlist', font=ctk.CTkFont('Helvetica', 14, 'bold'),
            fg_color='#1a1a2e', text_color='#1DB954',
        ).pack(pady=(18, 4))
        ctk.CTkLabel(
            popup, text='Paste your Spotify Playlist link:',
            font=ctk.CTkFont('Helvetica', 10), fg_color='#1a1a2e', text_color='#aaaaaa',
        ).pack()

        url_var = ctk.StringVar()
        entry = ctk.CTkEntry(
            popup, textvariable=url_var, font=ctk.CTkFont('Helvetica', 11),
            width=340, fg_color='#16213e', text_color='white',
        )
        entry.pack(pady=10, padx=20)
        entry.focus_set()

        btn_frame = ctk.CTkFrame(popup, fg_color='#1a1a2e')
        btn_frame.pack(pady=4)

        confirm_btn = ctk.CTkButton(
            btn_frame, text='Confirm', font=ctk.CTkFont('Helvetica', 11, 'bold'),
            fg_color='#1DB954', text_color='black', width=120,
        )
        confirm_btn.pack(side='left', padx=8)

        cancel_btn = ctk.CTkButton(
            btn_frame, text='Cancel', font=ctk.CTkFont('Helvetica', 11),
            fg_color='#535353', text_color='white', width=120, command=popup.destroy,
        )
        cancel_btn.pack(side='left', padx=8)

        def confirm():
            url = url_var.get().strip()
            if not url:
                popup.destroy()
                return
            uri = extract_spotify_uri(url, default_type='playlist')
            if not uri or not uri.startswith('spotify:playlist:'):
                messagebox.showerror(
                    'Invalid Link', '❌ Please paste a valid Spotify playlist link.', parent=popup
                )
                return

            confirm_btn.configure(state='disabled', text='Checking...')
            cancel_btn.configure(state='disabled')

            def verify_worker():
                try:
                    playlist = self.sp.playlist(uri)
                    pname = playlist.get('name', 'Selected Playlist')
                except Exception as exc:
                    err_text = str(exc)

                    def on_err():
                        if popup.winfo_exists():
                            confirm_btn.configure(state='normal', text='Confirm')
                            cancel_btn.configure(state='normal')
                            messagebox.showerror(
                                'Error', f'Could not access playlist:\n{err_text}', parent=popup
                            )

                    self._safe_after(0, on_err)
                    return

                def on_ok():
                    set_user_playlist(self.username, uri)
                    self.update_playlist_display()
                    if popup.winfo_exists():
                        popup.destroy()
                    messagebox.showinfo('Playlist Selected ✅', f'Now adding songs to:\n{pname}')
                    if callable(on_selected):
                        on_selected(uri)

                self._safe_after(0, on_ok)

            threading.Thread(target=verify_worker, daemon=True).start()

        confirm_btn.configure(command=confirm)
        popup.bind('<Return>', lambda _e: confirm())
        popup.bind('<Escape>', lambda _e: popup.destroy())

    def close(self):
        self.stop_loader = True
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
        self.close()


if __name__ == '__main__':
    from .spotify_auth import get_spotify_client

    root = ctk.CTk()
    app = MusicRecognitionTool(root, get_spotify_client(), 'test_user')
    root.mainloop()
