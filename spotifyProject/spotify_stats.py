import io
import logging
import threading
import time

import customtkinter as ctk
import requests
import spotipy
from PIL import Image

logger = logging.getLogger(__name__)

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("green")

# Colours used throughout
BG          = '#232723'
GREEN       = '#1db954'
CARD_COLOR  = '#457e59'
SKELETON_BG = '#2d3d2d'
SKELETON_FG = '#3a4d3a'

_MAX_IMAGE_CACHE = 100


class SpotifyStatsPage:
    def __init__(self, root, sp: spotipy.Spotify, username=None):
        self.root = root
        self.sp = sp
        self.username = username
        self._closed = False
        self.time_range = ctk.StringVar(value='Last 6 Months')

        # Keep CTkImage references alive (GC protection)
        self.artist_images: list[ctk.CTkImage] = []
        self.track_images: list[ctk.CTkImage] = []
        self.now_playing_image = None
        self.recent_images: list[ctk.CTkImage] = []

        # Thread-safe cache of downloaded PIL images (never Tk objects)
        self._image_cache: dict[str, Image.Image] = {}
        self._cache_lock = threading.Lock()
        self._session = requests.Session()

        # Playback progress tracking (protected by _playback_lock)
        self._playback_lock = threading.Lock()
        self.current_track_duration = 0
        self.progress_ms = 0
        self.last_sync_time = 0.0
        self.is_playing = False
        self._current_header = ''
        self._refresh_in_flight = False
        self._last_end_refresh = 0.0

        self.root.title('Spotify Stats 🎶')
        self.root.geometry('600x700')
        self.root.configure(fg_color=BG)
        self.root.resizable(False, False)
        self.root.protocol('WM_DELETE_WINDOW', self.close)

        self.main_scrollable = ctk.CTkScrollableFrame(self.root, fg_color=BG)
        self.main_scrollable.pack(fill='both', expand=True, padx=10, pady=10)

        self.build_ui()

        # Show skeletons immediately so the window never looks blank
        self._show_stats_skeleton()
        self._show_recent_skeleton()

        # Kick off background data fetches (playback_refresh_loop triggers initial playback fetch)
        self.playback_refresh_loop()
        self.update_progress_loop()
        self._safe_after(200, self.refresh_top_stats)
        self._safe_after(450, self.refresh_recently_played)

    def close(self):
        self._closed = True
        try:
            self._session.close()
        except Exception:
            pass
        try:
            if self.root.winfo_exists():
                self.root.destroy()
        except Exception:
            pass

    # UI construction

    def build_ui(self):
        ctk.CTkLabel(
            self.main_scrollable, text='Spotify Stats 🎶',
            font=ctk.CTkFont('Helvetica', 36, 'bold'),
            fg_color=BG, text_color=GREEN,
        ).pack(pady=15)

        # NOW PLAYING
        self.now_playing_frame = ctk.CTkFrame(self.main_scrollable, fg_color=BG)
        ctk.CTkLabel(
            self.now_playing_frame, text='Now Playing',
            font=ctk.CTkFont('Helvetica', 16, 'bold'),
            fg_color=BG, text_color=GREEN,
        ).pack(pady=(10, 5))
        self.now_playing_frame.pack(fill='x', padx=20, pady=8)

        self.now_playing_container = ctk.CTkFrame(self.now_playing_frame, fg_color=CARD_COLOR)
        self.now_playing_container.pack(fill='x', padx=5, pady=(0, 10))

        self.now_playing_cover = ctk.CTkLabel(
            self.now_playing_container, fg_color=CARD_COLOR, text=''
        )
        # Packed dynamically only when cover art is present so stale PhotoImages never linger

        self.now_playing_label = ctk.CTkLabel(
            self.now_playing_container, text='Connecting...',
            font=ctk.CTkFont('Helvetica', 15),
            fg_color=CARD_COLOR, text_color='white',
            wraplength=400, justify='left',
        )
        self.now_playing_label.pack(side='left', padx=10, pady=10, fill='x', expand=True)

        # TIME RANGE
        time_frame = ctk.CTkFrame(self.main_scrollable, fg_color=BG)
        time_frame.pack(fill='x', padx=20, pady=5)
        ctk.CTkLabel(
            time_frame, text='Time Range:',
            fg_color=BG, text_color='white',
            font=ctk.CTkFont('Helvetica', 14, 'bold'),
        ).pack(side='left', padx=5)
        self.time_combobox = ctk.CTkComboBox(
            time_frame, variable=self.time_range,
            values=['Last 4 Weeks', 'Last 6 Months', 'Last 12 Months'],
            command=lambda _: self.refresh_top_stats(),
        )
        self.time_combobox.pack(side='left', padx=5)

        # TOP STATS (artists | tracks)
        stats_container = ctk.CTkFrame(self.main_scrollable, fg_color=BG)
        stats_container.pack(fill='both', expand=True, padx=20, pady=8)

        self.top_artists_frame = ctk.CTkFrame(stats_container, fg_color=BG)
        self.top_artists_frame.pack(side='left', fill='both', expand=True, padx=(0, 4))

        self.top_tracks_frame = ctk.CTkFrame(stats_container, fg_color=BG)
        self.top_tracks_frame.pack(side='right', fill='both', expand=True, padx=(4, 0))

        # RECENTLY PLAYED
        self.recent_frame = ctk.CTkFrame(self.main_scrollable, fg_color=BG)
        ctk.CTkLabel(
            self.recent_frame, text='Recently Played Tracks',
            font=ctk.CTkFont('Helvetica', 16, 'bold'),
            fg_color=BG, text_color=GREEN,
        ).pack(pady=(10, 5))
        self.recent_frame.pack(fill='both', expand=True, padx=20, pady=(8, 0))

        self.recent_scrollable = ctk.CTkScrollableFrame(
            self.recent_frame, fg_color=BG, height=250
        )
        self.recent_scrollable.pack(fill='both', expand=True, padx=10, pady=(0, 10))

    # Skeleton loaders

    def _skeleton_row(self, parent, img_size=40):
        """Return a single greyed-out placeholder row."""
        row = ctk.CTkFrame(parent, fg_color=SKELETON_BG, height=img_size + 8)
        row.pack(fill='x', pady=2, padx=5)
        row.pack_propagate(False)
        ctk.CTkLabel(
            row, text='', fg_color=SKELETON_FG,
            width=img_size, height=img_size, corner_radius=4,
        ).pack(side='left', padx=5, pady=4)
        ctk.CTkLabel(
            row, text='', fg_color=SKELETON_FG,
            width=110, height=14, corner_radius=3,
        ).pack(side='left', padx=6)

    def _show_stats_skeleton(self):
        """Replace artist/track panels with placeholder rows instantly."""
        if not self._alive():
            return
        for frame, label in [
            (self.top_artists_frame, 'Top Artists'),
            (self.top_tracks_frame, 'Top Songs'),
        ]:
            for w in frame.winfo_children():
                w.destroy()
            ctk.CTkLabel(
                frame, text=label,
                font=ctk.CTkFont('Helvetica', 16, 'bold'),
                text_color=GREEN,
            ).pack(pady=5)
            for _ in range(5):
                self._skeleton_row(frame, img_size=40)

    def _show_recent_skeleton(self, count=6):
        """Replace recent-tracks list with placeholder rows instantly."""
        if not self._alive():
            return
        for w in self.recent_scrollable.winfo_children():
            w.destroy()
        for _ in range(count):
            self._skeleton_row(self.recent_scrollable, img_size=50)

    # Image helpers

    def _fetch_pil_image(self, img_url: str, size: tuple) -> Image.Image | None:
        """Download and cache a resized PIL image. Safe to call from any thread."""
        if self._closed or not img_url:
            return None
        cache_key = f"{img_url}@{size[0]}x{size[1]}"
        with self._cache_lock:
            if cache_key in self._image_cache:
                return self._image_cache[cache_key]
        try:
            response = self._session.get(img_url, timeout=4)
            response.raise_for_status()
            pil_img = Image.open(io.BytesIO(response.content)).convert('RGB').resize(
                size, Image.Resampling.LANCZOS
            )
            with self._cache_lock:
                if len(self._image_cache) >= _MAX_IMAGE_CACHE:
                    self._image_cache.pop(next(iter(self._image_cache)), None)
                self._image_cache[cache_key] = pil_img
            return pil_img
        except Exception as exc:
            logger.debug('Cover download failed for %s: %s', img_url, exc)
            return None

    def _make_ctk_image(self, pil_img: Image.Image | None, size: tuple) -> ctk.CTkImage | None:
        """Wrap a PIL image in a CTkImage. Main thread only."""
        if pil_img is None:
            return None
        try:
            return ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=size)
        except Exception as exc:
            logger.debug('Could not build CTkImage: %s', exc)
            return None

    # Now Playing

    def _alive(self) -> bool:
        """True while this window still exists — stops orphaned timers/writers."""
        if self._closed:
            return False
        try:
            return bool(self.root.winfo_exists())
        except Exception:
            return False

    def _safe_after(self, delay: int, callback):
        """Schedule a UI update only if the window still exists."""
        if not self._alive():
            return None
        try:
            return self.root.after(delay, callback)
        except Exception:
            return None

    def _hide_cover(self):
        if self.now_playing_cover.winfo_exists():
            self.now_playing_cover.pack_forget()
        self.now_playing_image = None

    def _show_cover(self, ctk_img: ctk.CTkImage | None):
        if not self.now_playing_cover.winfo_exists():
            return
        if ctk_img is None:
            self._hide_cover()
            return
        self.now_playing_image = ctk_img
        self.now_playing_cover.configure(image=ctk_img)
        if not self.now_playing_cover.winfo_manager():
            self.now_playing_cover.pack(
                side='left', padx=10, pady=10, before=self.now_playing_label
            )

    def set_now_playing(self, text: str, hide_cover: bool = False):
        def apply():
            if not self._alive():
                return
            if hide_cover:
                self._hide_cover()
            self.now_playing_label.configure(text=text)

        self._safe_after(0, apply)

    def playback_refresh_loop(self):
        if not self._alive():
            return
        self.refresh_playback()
        self._safe_after(10_000, self.playback_refresh_loop)

    def refresh_playback(self):
        with self._playback_lock:
            if self._refresh_in_flight:
                return
            self._refresh_in_flight = True
        threading.Thread(target=self._refresh_playback_worker, daemon=True).start()

    def _refresh_playback_worker(self):
        try:
            now_playing = self.sp.current_playback(additional_types='episode')
            if now_playing and now_playing.get('item'):
                item = now_playing['item']
                name = item.get('name') or 'Unknown'
                if item.get('type') == 'episode':
                    creator = (item.get('show') or {}).get('name') or 'Podcast'
                    images = item.get('images') or (item.get('show') or {}).get('images') or []
                else:
                    artist_names = [a['name'] for a in item.get('artists', []) if a.get('name')]
                    creator = ', '.join(artist_names) or 'Unknown Artist'
                    images = (item.get('album') or {}).get('images') or []

                duration_ms = int(item.get('duration_ms') or 0)
                progress_ms = int(now_playing.get('progress_ms') or 0)
                is_playing = bool(now_playing.get('is_playing', False))
                header = f"{name}\n👤 {creator}"

                with self._playback_lock:
                    self.current_track_duration = duration_ms
                    self.progress_ms = progress_ms
                    self.last_sync_time = time.time()
                    self.is_playing = is_playing
                    self._current_header = header

                status_icon = '▶️' if is_playing else '⏸️'
                progress_str = (
                    f"{self.ms_to_time(progress_ms)} / {self.ms_to_time(duration_ms)}"
                )
                text = f"{header}\n{status_icon} {progress_str}"

                pil_img = None
                if images:
                    pick = images[1] if len(images) > 1 else images[0]
                    pil_img = self._fetch_pil_image(pick.get('url', ''), (80, 80))

                def update(img=pil_img, t=text):
                    if not self._alive():
                        return
                    self.now_playing_label.configure(text=t)
                    ctk_img = self._make_ctk_image(img, (80, 80))
                    self._show_cover(ctk_img)

                self._safe_after(0, update)
            else:
                with self._playback_lock:
                    self.is_playing = False
                    self._current_header = ''
                self.set_now_playing('Nothing is currently playing.', hide_cover=True)
        except Exception as exc:
            logger.debug('Playback refresh failed: %s', exc)
            with self._playback_lock:
                self.is_playing = False
            self.set_now_playing(
                'Status: Connection to Spotify was interrupted.', hide_cover=True
            )
        finally:
            with self._playback_lock:
                self._refresh_in_flight = False

    def update_progress_loop(self):
        if not self._alive():
            return
        trigger_refresh = False
        text_to_set = None

        with self._playback_lock:
            if self.is_playing and self._current_header:
                now = time.time()
                elapsed = (now - self.last_sync_time) * 1000.0
                current_ms = self.progress_ms + elapsed

                if self.current_track_duration > 0 and current_ms < self.current_track_duration:
                    progress_str = (
                        f"{self.ms_to_time(current_ms)} / "
                        f"{self.ms_to_time(self.current_track_duration)}"
                    )
                    text_to_set = f"{self._current_header}\n▶️ {progress_str}"
                elif now - self._last_end_refresh >= 5.0:
                    self._last_end_refresh = now
                    trigger_refresh = True

        if text_to_set is not None and self.now_playing_label.winfo_exists():
            self.now_playing_label.configure(text=text_to_set)
        if trigger_refresh:
            self.refresh_playback()

        self._safe_after(1_000, self.update_progress_loop)

    # Top Stats

    def refresh_top_stats(self):
        if not self._alive():
            return
        self._show_stats_skeleton()
        threading.Thread(target=self._refresh_top_stats_worker, daemon=True).start()

    def _refresh_top_stats_worker(self):
        time_map = {
            'Last 4 Weeks': 'short_term',
            'Last 6 Months': 'medium_term',
            'Last 12 Months': 'long_term',
        }
        selected_range = time_map.get(self.time_range.get(), 'medium_term')

        try:
            top_artists = self.sp.current_user_top_artists(limit=5, time_range=selected_range)
            top_tracks = self.sp.current_user_top_tracks(limit=5, time_range=selected_range)

            artist_data = []
            for i, artist in enumerate(top_artists.get('items', []), 1):
                img = None
                if artist.get('images'):
                    img = self._fetch_pil_image(artist['images'][-1]['url'], (40, 40))
                artist_data.append({
                    'rank': i,
                    'name': artist.get('name') or 'Unknown',
                    'img': img,
                })

            track_data = []
            for i, track in enumerate(top_tracks.get('items', []), 1):
                img = None
                album = track.get('album') or {}
                if album.get('images'):
                    img = self._fetch_pil_image(album['images'][-1]['url'], (40, 40))
                track_data.append({
                    'rank': i,
                    'name': track.get('name') or 'Unknown',
                    'img': img,
                })

            def update_ui(ad=artist_data, td=track_data):
                if not self._alive():
                    return
                # Artists
                for w in self.top_artists_frame.winfo_children():
                    w.destroy()
                ctk.CTkLabel(
                    self.top_artists_frame, text='Top Artists',
                    font=ctk.CTkFont('Helvetica', 16, 'bold'),
                    text_color=GREEN,
                ).pack(pady=5)
                self.artist_images.clear()
                if not ad:
                    ctk.CTkLabel(
                        self.top_artists_frame, text='No artist data yet.',
                        text_color='#aaaaaa', font=ctk.CTkFont(size=12),
                    ).pack(pady=10)
                for item in ad:
                    row = ctk.CTkFrame(self.top_artists_frame, fg_color=CARD_COLOR)
                    row.pack(fill='x', pady=2, padx=5)
                    ctk_img = self._make_ctk_image(item['img'], (40, 40))
                    if ctk_img:
                        self.artist_images.append(ctk_img)
                        ctk.CTkLabel(row, image=ctk_img, text='').pack(side='left', padx=5)
                    ctk.CTkLabel(
                        row, text=f"{item['rank']}. {item['name']}",
                        text_color='white', font=ctk.CTkFont(size=12),
                        wraplength=150, justify='left',
                    ).pack(side='left', padx=5)

                # Tracks
                for w in self.top_tracks_frame.winfo_children():
                    w.destroy()
                ctk.CTkLabel(
                    self.top_tracks_frame, text='Top Songs',
                    font=ctk.CTkFont('Helvetica', 16, 'bold'),
                    text_color=GREEN,
                ).pack(pady=5)
                self.track_images.clear()
                if not td:
                    ctk.CTkLabel(
                        self.top_tracks_frame, text='No track data yet.',
                        text_color='#aaaaaa', font=ctk.CTkFont(size=12),
                    ).pack(pady=10)
                for item in td:
                    row = ctk.CTkFrame(self.top_tracks_frame, fg_color=CARD_COLOR)
                    row.pack(fill='x', pady=2, padx=5)
                    ctk_img = self._make_ctk_image(item['img'], (40, 40))
                    if ctk_img:
                        self.track_images.append(ctk_img)
                        ctk.CTkLabel(row, image=ctk_img, text='').pack(side='left', padx=5)
                    ctk.CTkLabel(
                        row, text=f"{item['rank']}. {item['name']}",
                        text_color='white', font=ctk.CTkFont(size=12),
                        wraplength=150, justify='left',
                    ).pack(side='left', padx=5)

            self._safe_after(0, update_ui)

        except Exception as exc:
            logger.warning("Stats error: %s", exc)

            def show_err():
                if not self._alive():
                    return
                for frame, label in [
                    (self.top_artists_frame, 'Top Artists'),
                    (self.top_tracks_frame, 'Top Songs'),
                ]:
                    for w in frame.winfo_children():
                        w.destroy()
                    ctk.CTkLabel(
                        frame, text=label,
                        font=ctk.CTkFont('Helvetica', 16, 'bold'),
                        text_color=GREEN,
                    ).pack(pady=5)
                    ctk.CTkLabel(
                        frame, text='⚠️ Could not load stats.',
                        text_color='#aaaaaa', font=ctk.CTkFont(size=12),
                    ).pack(pady=10)

            self._safe_after(0, show_err)

    # Recently Played

    def refresh_recently_played(self):
        if not self._alive():
            return
        self._show_recent_skeleton()
        threading.Thread(target=self._recent_played_worker, daemon=True).start()

    def _recent_played_worker(self):
        try:
            recent_played = self.sp.current_user_recently_played(limit=10)

            items_data = []
            for item in recent_played.get('items', []):
                track = item.get('track') or {}
                if not track:
                    continue
                img = None
                album = track.get('album') or {}
                if album.get('images'):
                    img = self._fetch_pil_image(album['images'][-1]['url'], (50, 50))
                artist_names = [a['name'] for a in track.get('artists', []) if a.get('name')]
                artists = ', '.join(artist_names) or 'Unknown Artist'
                items_data.append({
                    'name': track.get('name') or 'Unknown',
                    'artists': artists,
                    'img': img,
                })

            def update_ui(data=items_data):
                if not self._alive():
                    return
                for w in self.recent_scrollable.winfo_children():
                    w.destroy()
                self.recent_images.clear()
                if not data:
                    ctk.CTkLabel(
                        self.recent_scrollable, text='No recently played tracks yet.',
                        text_color='#aaaaaa', font=ctk.CTkFont(size=12),
                    ).pack(pady=15)
                    return
                for item in data:
                    row = ctk.CTkFrame(self.recent_scrollable, fg_color=CARD_COLOR)
                    row.pack(fill='x', pady=3, padx=5)
                    ctk_img = self._make_ctk_image(item['img'], (50, 50))
                    if ctk_img:
                        self.recent_images.append(ctk_img)
                        ctk.CTkLabel(row, image=ctk_img, text='').pack(side='left', padx=10)
                    info_text = f"{item['name']}\n👤 {item['artists']}"
                    ctk.CTkLabel(
                        row, text=info_text, text_color='white',
                        justify='left', anchor='w', wraplength=420,
                    ).pack(side='left', padx=10, pady=4)

            self._safe_after(0, update_ui)
        except Exception as exc:
            logger.warning("Recently played error: %s", exc)

            def show_err():
                if not self._alive():
                    return
                for w in self.recent_scrollable.winfo_children():
                    w.destroy()
                ctk.CTkLabel(
                    self.recent_scrollable, text='⚠️ Could not load recently played tracks.',
                    text_color='#aaaaaa', font=ctk.CTkFont(size=12),
                ).pack(pady=15)

            self._safe_after(0, show_err)

    # Utility

    def ms_to_time(self, ms) -> str:
        if not ms or ms < 0:
            return '0:00'
        seconds = int(ms / 1000)
        return f"{seconds // 60}:{seconds % 60:02d}"


if __name__ == '__main__':
    from .spotify_auth import get_spotify_client

    root = ctk.CTk()
    SpotifyStatsPage(root, get_spotify_client())
    root.mainloop()
