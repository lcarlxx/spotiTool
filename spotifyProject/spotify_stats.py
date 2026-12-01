import io
import logging
import threading
import time

import customtkinter as ctk
import requests
import spotipy
from PIL import Image

from . import theme
from .ui_helpers import UiDispatcher, bind_escape_navigation

logger = logging.getLogger(__name__)

_MAX_IMAGE_CACHE = 120


class SpotifyStatsPage:
    def __init__(self, root, sp: spotipy.Spotify, username=None, on_back=None):
        self.root = root
        self.sp = sp
        self.username = username
        self._on_back = on_back
        self._closed = False
        self.time_range = ctk.StringVar(value="Last 6 Months")
        self._stats_req_id = 0

        # Keep CTkImage references alive (GC protection)
        self.artist_images: list[ctk.CTkImage] = []
        self.track_images: list[ctk.CTkImage] = []
        self.now_playing_image = None
        self.recent_images: list[ctk.CTkImage] = []

        # Thread-safe cache of downloaded PIL images (never Tk objects)
        self._image_cache: dict[str, Image.Image] = {}
        self._cache_lock = threading.Lock()
        self._http_lock = threading.Lock()
        self._session = requests.Session()

        # Playback progress tracking (protected by _playback_lock)
        self._playback_lock = threading.Lock()
        self.current_track_duration = 0
        self.progress_ms = 0
        self.last_sync_time = 0.0
        self.is_playing = False
        self._current_header = ""
        self._refresh_in_flight = False
        self._last_end_refresh = 0.0

        self.root.title("SpotiTool — Listening Stats")
        self.root.geometry("680x760")
        self.root.minsize(600, 640)
        self.root.configure(fg_color=theme.BG_APP)
        self.root.resizable(True, True)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        theme.apply_window_icon(self.root)
        bind_escape_navigation(self.root, self.go_back_to_home)
        self._ui = UiDispatcher(self.root)

        self.build_ui()

        # Show skeletons immediately so the window never looks blank
        self._show_stats_skeleton()
        self._show_recent_skeleton()

        # Kick off background data fetches
        self.playback_refresh_loop()
        self.update_progress_loop()
        self._safe_after(150, self.refresh_top_stats)
        self._safe_after(350, self.refresh_recently_played)

    def close(self):
        self._closed = True
        self._ui.close()
        try:
            with self._http_lock:
                self._session.close()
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

    def build_ui(self):
        # Pinned Top Navigation Bar (always visible while scrolling)
        topbar = ctk.CTkFrame(self.root, fg_color=theme.BG_SURFACE, corner_radius=0)
        topbar.pack(fill="x")

        header = ctk.CTkFrame(topbar, fg_color="transparent")
        header.pack(fill="x", padx=theme.SPACE_LG, pady=12)

        title_left = ctk.CTkFrame(header, fg_color="transparent")
        title_left.pack(side="left")

        back_ic = theme.get_icon("arrow_left", size=theme.ICON_SIZE)
        self.back_btn = ctk.CTkButton(
            title_left,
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

        t_col = ctk.CTkFrame(title_left, fg_color="transparent")
        t_col.pack(side="left")
        ctk.CTkLabel(
            t_col,
            text="Listening Stats",
            font=theme.font_title(),
            text_color=theme.TEXT_PRIMARY,
        ).pack(anchor="w")
        ctk.CTkLabel(
            t_col,
            text="Live playback, top rankings, and recent history",
            font=theme.font_caption(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(anchor="w")

        ref_ic = theme.get_icon("refresh", size=theme.ICON_SIZE)
        ctk.CTkButton(
            header,
            text="Refresh",
            image=ref_ic,
            compound="left",
            font=theme.font_caption(),
            fg_color=theme.BTN_SECONDARY,
            hover_color=theme.BTN_SECONDARY_HOVER,
            text_color=theme.TEXT_PRIMARY,
            width=96,
            height=32,
            corner_radius=theme.RADIUS_SM,
            command=self._refresh_all,
        ).pack(side="right")

        theme.make_divider(self.root).pack(fill="x")

        self.main_scrollable = ctk.CTkScrollableFrame(self.root, fg_color="transparent")
        self.main_scrollable.pack(fill="both", expand=True, padx=theme.SPACE_MD, pady=theme.SPACE_MD)

        # NOW PLAYING SURFACE (clean single surface, no box-in-box nesting)
        self.now_playing_frame = ctk.CTkFrame(
            self.main_scrollable,
            fg_color=theme.BG_SURFACE,
            corner_radius=theme.RADIUS_MD,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
        )
        self.now_playing_frame.pack(fill="x", padx=theme.SPACE_SM, pady=(0, theme.SPACE_MD))

        np_head = ctk.CTkFrame(self.now_playing_frame, fg_color="transparent")
        np_head.pack(fill="x", padx=theme.SPACE_MD, pady=(12, theme.SPACE_XS))
        ctk.CTkLabel(
            np_head,
            text="Now playing",
            font=theme.font_section(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(side="left")

        self.now_playing_container = ctk.CTkFrame(
            self.now_playing_frame,
            fg_color="transparent",
        )
        self.now_playing_container.pack(fill="x", padx=theme.SPACE_MD, pady=(theme.SPACE_XS, theme.SPACE_MD))

        self.now_playing_cover = ctk.CTkLabel(
            self.now_playing_container, fg_color="transparent", text=""
        )

        self._np_right = ctk.CTkFrame(self.now_playing_container, fg_color="transparent")
        self._np_right.pack(side="left", padx=(0, theme.SPACE_SM), pady=theme.SPACE_XS, fill="x", expand=True)

        self.now_playing_label = ctk.CTkLabel(
            self._np_right,
            text="Checking Spotify playback…",
            font=theme.font_body_bold(),
            text_color=theme.TEXT_PRIMARY,
            wraplength=440,
            justify="left",
            anchor="w",
        )
        self.now_playing_label.pack(anchor="w", fill="x")

        self.playback_bar = ctk.CTkProgressBar(
            self._np_right,
            height=4,
            corner_radius=2,
            progress_color=theme.ACCENT,
            fg_color=theme.BG_CARD,
        )
        self.playback_bar.set(0)
        self.playback_bar.pack(fill="x", pady=(theme.SPACE_SM, 0))

        # TIME RANGE HEADER BAR
        time_frame = ctk.CTkFrame(self.main_scrollable, fg_color="transparent")
        time_frame.pack(fill="x", padx=theme.SPACE_SM, pady=(theme.SPACE_XS, theme.SPACE_SM))
        ctk.CTkLabel(
            time_frame,
            text="Top rankings",
            text_color=theme.TEXT_SECONDARY,
            font=theme.font_section(),
        ).pack(side="left")
        self.time_combobox = ctk.CTkComboBox(
            time_frame,
            variable=self.time_range,
            values=["Last 4 Weeks", "Last 6 Months", "Last 12 Months"],
            font=theme.font_caption(),
            width=164,
            height=32,
            corner_radius=theme.RADIUS_SM,
            fg_color=theme.BG_SURFACE,
            border_color=theme.BORDER_SUBTLE,
            button_color=theme.BTN_SECONDARY,
            button_hover_color=theme.BTN_SECONDARY_HOVER,
            dropdown_fg_color=theme.BG_SURFACE,
            text_color=theme.TEXT_PRIMARY,
            command=lambda _: self.refresh_top_stats(),
        )
        self.time_combobox.pack(side="right")

        # UNIFIED TWO-COLUMN TOP STATS SURFACE (split by 1px vertical hairline divider)
        stats_surface = ctk.CTkFrame(
            self.main_scrollable,
            fg_color=theme.BG_SURFACE,
            corner_radius=theme.RADIUS_MD,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
        )
        stats_surface.pack(fill="both", expand=True, padx=theme.SPACE_SM, pady=(0, theme.SPACE_MD))
        stats_surface.grid_columnconfigure(0, weight=1)
        stats_surface.grid_columnconfigure(1, weight=0)
        stats_surface.grid_columnconfigure(2, weight=1)

        self.top_artists_frame = ctk.CTkFrame(stats_surface, fg_color="transparent")
        self.top_artists_frame.grid(row=0, column=0, sticky="nsew", padx=(4, 4), pady=4)

        theme.make_divider(stats_surface, horizontal=False).grid(
            row=0, column=1, sticky="ns", pady=12
        )

        self.top_tracks_frame = ctk.CTkFrame(stats_surface, fg_color="transparent")
        self.top_tracks_frame.grid(row=0, column=2, sticky="nsew", padx=(4, 4), pady=4)

        # RECENTLY PLAYED SECTION
        recent_head = ctk.CTkFrame(self.main_scrollable, fg_color="transparent")
        recent_head.pack(fill="x", padx=theme.SPACE_SM, pady=(theme.SPACE_XS, theme.SPACE_SM))
        ctk.CTkLabel(
            recent_head,
            text="Recently played",
            font=theme.font_section(),
            text_color=theme.TEXT_SECONDARY,
        ).pack(side="left")

        self.recent_frame = ctk.CTkFrame(
            self.main_scrollable,
            fg_color=theme.BG_SURFACE,
            corner_radius=theme.RADIUS_MD,
            border_width=1,
            border_color=theme.BORDER_SUBTLE,
        )
        self.recent_frame.pack(fill="both", expand=True, padx=theme.SPACE_SM, pady=(0, theme.SPACE_SM))

        self.recent_scrollable = ctk.CTkScrollableFrame(
            self.recent_frame,
            fg_color="transparent",
            height=240,
        )
        self.recent_scrollable.pack(fill="both", expand=True, padx=theme.SPACE_SM, pady=theme.SPACE_SM)

    def _refresh_all(self):
        self.refresh_playback()
        self.refresh_top_stats()
        self.refresh_recently_played()

    # Skeleton loaders

    def _skeleton_row(self, parent, img_size=42):
        row = ctk.CTkFrame(
            parent,
            fg_color=theme.SKELETON_BG,
            height=img_size + 12,
            corner_radius=theme.RADIUS_SM,
        )
        row.pack(fill="x", pady=4, padx=10)
        row.pack_propagate(False)
        ctk.CTkLabel(
            row,
            text="",
            fg_color=theme.SKELETON_FG,
            width=img_size,
            height=img_size,
            corner_radius=8,
        ).pack(side="left", padx=8, pady=6)
        ctk.CTkLabel(
            row,
            text="",
            fg_color=theme.SKELETON_FG,
            width=120,
            height=14,
            corner_radius=4,
        ).pack(side="left", padx=6)

    def _show_stats_skeleton(self):
        if not self._alive():
            return
        for frame, label in [
            (self.top_artists_frame, "Top Artists"),
            (self.top_tracks_frame, "Top Songs"),
        ]:
            for w in frame.winfo_children():
                w.destroy()
            ctk.CTkLabel(
                frame,
                text=label,
                font=theme.font_section(),
                text_color=theme.TEXT_PRIMARY,
            ).pack(anchor="w", padx=14, pady=(12, 6))
            for _ in range(5):
                self._skeleton_row(frame, img_size=40)
            ctk.CTkFrame(frame, fg_color="transparent", height=6).pack()

    def _show_recent_skeleton(self, count=5):
        if not self._alive():
            return
        for w in self.recent_scrollable.winfo_children():
            w.destroy()
        for _ in range(count):
            self._skeleton_row(self.recent_scrollable, img_size=46)

    # Image helpers

    def _fetch_pil_image(self, img_url: str, size: tuple) -> Image.Image | None:
        if self._closed or not img_url:
            return None
        cache_key = f"{img_url}@{size[0]}x{size[1]}"
        with self._cache_lock:
            if cache_key in self._image_cache:
                return self._image_cache[cache_key]
        try:
            with self._http_lock:
                if self._closed:
                    return None
                response = self._session.get(img_url, timeout=4)
            response.raise_for_status()
            with Image.open(io.BytesIO(response.content)) as raw:
                pil_img = theme.round_pil_image(raw, size, radius=8)
            with self._cache_lock:
                if len(self._image_cache) >= _MAX_IMAGE_CACHE:
                    self._image_cache.pop(next(iter(self._image_cache)), None)
                self._image_cache[cache_key] = pil_img
            return pil_img
        except Exception as exc:
            logger.debug("Cover download failed for %s: %s", img_url, exc)
            return None

    def _make_ctk_image(self, pil_img: Image.Image | None, size: tuple) -> ctk.CTkImage | None:
        if pil_img is None:
            return None
        try:
            return ctk.CTkImage(light_image=pil_img, dark_image=pil_img, size=size)
        except Exception as exc:
            logger.debug("Could not build CTkImage: %s", exc)
            return None

    # Now Playing

    def _alive(self) -> bool:
        if self._closed:
            return False
        try:
            return bool(self.root.winfo_exists())
        except Exception:
            return False

    def _safe_after(self, delay: int, callback):
        if self._closed:
            return None
        if threading.current_thread() is not threading.main_thread() or delay <= 0:
            self._ui.post(callback)
            return None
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
            self.now_playing_cover.pack(side="left", before=self._np_right, padx=(0, 12), pady=theme.SPACE_XS)

    def set_now_playing(self, text: str, hide_cover: bool = False, ratio: float = 0.0):
        def apply():
            if not self._alive():
                return
            if hide_cover:
                self._hide_cover()
            if self.now_playing_label.winfo_exists():
                self.now_playing_label.configure(text=text)
            if self.playback_bar.winfo_exists():
                self.playback_bar.set(max(0.0, min(1.0, ratio)))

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
            now_playing = self.sp.current_playback(additional_types="episode")
            if now_playing and now_playing.get("item"):
                item = now_playing["item"]
                name = item.get("name") or "Unknown"
                if item.get("type") == "episode":
                    creator = (item.get("show") or {}).get("name") or "Podcast"
                    images = item.get("images") or (item.get("show") or {}).get("images") or []
                else:
                    artist_names = [a["name"] for a in item.get("artists", []) if a.get("name")]
                    creator = ", ".join(artist_names) or "Unknown Artist"
                    images = (item.get("album") or {}).get("images") or []

                duration_ms = int(item.get("duration_ms") or 0)
                progress_ms = int(now_playing.get("progress_ms") or 0)
                is_playing = bool(now_playing.get("is_playing", False))
                header = f"{name}\n{creator}"

                with self._playback_lock:
                    self.current_track_duration = duration_ms
                    self.progress_ms = progress_ms
                    self.last_sync_time = time.time()
                    self.is_playing = is_playing
                    self._current_header = header

                state_tag = "Playing" if is_playing else "Paused"
                progress_str = f"{self.ms_to_time(progress_ms)} / {self.ms_to_time(duration_ms)}"
                text = f"{header}\n{state_tag}  •  {progress_str}"
                ratio = (progress_ms / float(duration_ms)) if duration_ms > 0 else 0.0

                pil_img = None
                if images:
                    pick = images[1] if len(images) > 1 else images[0]
                    pil_img = self._fetch_pil_image(pick.get("url", ""), (76, 76))

                def update(img=pil_img, t=text, r=ratio):
                    if not self._alive():
                        return
                    ctk_img = self._make_ctk_image(img, (76, 76))
                    self._show_cover(ctk_img)
                    if self.now_playing_label.winfo_exists():
                        self.now_playing_label.configure(text=t)
                    if self.playback_bar.winfo_exists():
                        self.playback_bar.set(max(0.0, min(1.0, r)))

                self._safe_after(0, update)
            else:
                with self._playback_lock:
                    self.is_playing = False
                    self._current_header = ""
                self.set_now_playing(
                    "Nothing playing on Spotify right now.",
                    hide_cover=True,
                    ratio=0.0,
                )
        except Exception as exc:
            logger.debug("Playback refresh failed: %s", exc)
            with self._playback_lock:
                self.is_playing = False
            self.set_now_playing(
                "Could not reach Spotify. Click Refresh to try again.",
                hide_cover=True,
                ratio=0.0,
            )
        finally:
            with self._playback_lock:
                self._refresh_in_flight = False

    def update_progress_loop(self):
        if not self._alive():
            return
        trigger_refresh = False
        text_to_set = None
        ratio_to_set = None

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
                    text_to_set = f"{self._current_header}\nPlaying  •  {progress_str}"
                    ratio_to_set = current_ms / float(self.current_track_duration)
                elif now - self._last_end_refresh >= 5.0:
                    self._last_end_refresh = now
                    trigger_refresh = True

        if text_to_set is not None and self.now_playing_label.winfo_exists():
            self.now_playing_label.configure(text=text_to_set)
        if ratio_to_set is not None and self.playback_bar.winfo_exists():
            self.playback_bar.set(max(0.0, min(1.0, ratio_to_set)))
        if trigger_refresh:
            self.refresh_playback()

        self._safe_after(1_000, self.update_progress_loop)

    # Top Stats

    def refresh_top_stats(self):
        if not self._alive():
            return
        self._stats_req_id += 1
        req_id = self._stats_req_id
        selected_label = self.time_range.get()
        self._show_stats_skeleton()
        threading.Thread(
            target=self._refresh_top_stats_worker,
            args=(selected_label, req_id),
            daemon=True,
        ).start()

    def _refresh_top_stats_worker(self, selected_label: str = "Last 6 Months", req_id: int = 0):
        time_map = {
            "Last 4 Weeks": "short_term",
            "Last 6 Months": "medium_term",
            "Last 12 Months": "long_term",
        }
        selected_range = time_map.get(selected_label, "medium_term")

        try:
            top_artists = self.sp.current_user_top_artists(limit=5, time_range=selected_range)
            top_tracks = self.sp.current_user_top_tracks(limit=5, time_range=selected_range)

            artist_data = []
            for i, artist in enumerate(top_artists.get("items", []), 1):
                img = None
                if artist.get("images"):
                    img = self._fetch_pil_image(artist["images"][-1]["url"], (42, 42))
                artist_data.append({
                    "rank": i,
                    "name": artist.get("name") or "Unknown",
                    "img": img,
                })

            track_data = []
            for i, track in enumerate(top_tracks.get("items", []), 1):
                img = None
                album = track.get("album") or {}
                if album.get("images"):
                    img = self._fetch_pil_image(album["images"][-1]["url"], (42, 42))
                track_data.append({
                    "rank": i,
                    "name": track.get("name") or "Unknown",
                    "img": img,
                })

            def update_ui(ad=artist_data, td=track_data, rid=req_id):
                if not self._alive() or (rid and rid != self._stats_req_id):
                    return
                self._render_ranked_panel(
                    self.top_artists_frame,
                    "Top artists",
                    ad,
                    self.artist_images,
                    "No artist stats for this range.",
                )
                self._render_ranked_panel(
                    self.top_tracks_frame,
                    "Top tracks",
                    td,
                    self.track_images,
                    "No track stats for this range.",
                )

            self._safe_after(0, update_ui)

        except Exception as exc:
            logger.warning("Stats error: %s", exc)

            def show_err(rid=req_id):
                if not self._alive() or (rid and rid != self._stats_req_id):
                    return
                for frame, label in [
                    (self.top_artists_frame, "Top Artists"),
                    (self.top_tracks_frame, "Top Songs"),
                ]:
                    for w in frame.winfo_children():
                        w.destroy()
                    ctk.CTkLabel(
                        frame,
                        text=label,
                        font=theme.font_section(),
                        text_color=theme.TEXT_PRIMARY,
                    ).pack(anchor="w", padx=14, pady=(12, 6))
                    ctk.CTkLabel(
                        frame,
                        text="Could not load stats.",
                        text_color=theme.DANGER,
                        font=theme.font_caption(),
                    ).pack(pady=(12, 6))
                    ctk.CTkButton(
                        frame,
                        text="Retry",
                        font=theme.font_caption(),
                        fg_color=theme.BTN_SECONDARY,
                        hover_color=theme.BTN_SECONDARY_HOVER,
                        text_color=theme.TEXT_PRIMARY,
                        width=80,
                        height=28,
                        command=self.refresh_top_stats,
                    ).pack(pady=(0, 14))

            self._safe_after(0, show_err)

    def _render_ranked_panel(self, frame, title: str, items: list, img_store: list, empty_msg: str):
        for w in frame.winfo_children():
            w.destroy()
        ctk.CTkLabel(
            frame,
            text=title,
            font=theme.font_section(),
            text_color=theme.TEXT_PRIMARY,
        ).pack(anchor="w", padx=14, pady=(12, 6))
        img_store.clear()

        if not items:
            ctk.CTkLabel(
                frame,
                text=empty_msg,
                text_color=theme.TEXT_SECONDARY,
                font=theme.font_caption(),
                wraplength=220,
            ).pack(pady=20, padx=12)
            return

        for item in items:
            row = ctk.CTkFrame(
                frame,
                fg_color=theme.BG_CARD,
                corner_radius=theme.RADIUS_SM,
            )
            row.pack(fill="x", pady=3, padx=10)
            theme.attach_card_hover(row)

            inner = ctk.CTkFrame(row, fg_color="transparent")
            inner.pack(fill="x", padx=8, pady=6)

            ctk_img = self._make_ctk_image(item["img"], (42, 42))
            if ctk_img:
                img_store.append(ctk_img)
                ctk.CTkLabel(inner, image=ctk_img, text="", fg_color="transparent").pack(
                    side="left", padx=(0, 8)
                )

            ctk.CTkLabel(
                inner,
                text=f"#{item['rank']}  {item['name']}",
                text_color=theme.TEXT_PRIMARY,
                font=theme.font_body_bold(),
                wraplength=175,
                justify="left",
                anchor="w",
            ).pack(side="left", fill="x", expand=True)

        ctk.CTkFrame(frame, fg_color="transparent", height=6).pack()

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
            for item in recent_played.get("items", []):
                track = item.get("track") or {}
                if not track:
                    continue
                img = None
                album = track.get("album") or {}
                if album.get("images"):
                    img = self._fetch_pil_image(album["images"][-1]["url"], (48, 48))
                artist_names = [a["name"] for a in track.get("artists", []) if a.get("name")]
                artists = ", ".join(artist_names) or "Unknown Artist"
                items_data.append({
                    "name": track.get("name") or "Unknown",
                    "artists": artists,
                    "img": img,
                })

            def update_ui(data=items_data):
                if not self._alive():
                    return
                for w in self.recent_scrollable.winfo_children():
                    w.destroy()
                self.recent_images.clear()
                if not data:
                    ctk.CTkLabel(
                        self.recent_scrollable,
                        text="No recently played tracks yet.",
                        text_color=theme.TEXT_SECONDARY,
                        font=theme.font_caption(),
                    ).pack(pady=24)
                    return
                for item in data:
                    row = ctk.CTkFrame(
                        self.recent_scrollable,
                        fg_color=theme.BG_CARD,
                        corner_radius=theme.RADIUS_SM,
                    )
                    row.pack(fill="x", pady=3, padx=4)
                    theme.attach_card_hover(row)

                    inner = ctk.CTkFrame(row, fg_color="transparent")
                    inner.pack(fill="x", padx=10, pady=7)

                    ctk_img = self._make_ctk_image(item["img"], (48, 48))
                    if ctk_img:
                        self.recent_images.append(ctk_img)
                        ctk.CTkLabel(inner, image=ctk_img, text="", fg_color="transparent").pack(
                            side="left", padx=(0, 12)
                        )
                    text_stack = ctk.CTkFrame(inner, fg_color="transparent")
                    text_stack.pack(side="left", fill="x", expand=True)
                    ctk.CTkLabel(
                        text_stack,
                        text=item["name"],
                        text_color=theme.TEXT_PRIMARY,
                        font=theme.font_body_bold(),
                        anchor="w",
                    ).pack(anchor="w")
                    ctk.CTkLabel(
                        text_stack,
                        text=item["artists"],
                        text_color=theme.TEXT_SECONDARY,
                        font=theme.font_caption(),
                        anchor="w",
                    ).pack(anchor="w")

            self._safe_after(0, update_ui)
        except Exception as exc:
            logger.warning("Recently played error: %s", exc)

            def show_err():
                if not self._alive():
                    return
                for w in self.recent_scrollable.winfo_children():
                    w.destroy()
                ctk.CTkLabel(
                    self.recent_scrollable,
                    text="Could not load recently played tracks.",
                    text_color=theme.DANGER,
                    font=theme.font_caption(),
                ).pack(pady=(16, 6))
                ctk.CTkButton(
                    self.recent_scrollable,
                    text="Retry",
                    font=theme.font_caption(),
                    fg_color=theme.BTN_SECONDARY,
                    hover_color=theme.BTN_SECONDARY_HOVER,
                    text_color=theme.TEXT_PRIMARY,
                    width=84,
                    height=28,
                    command=self.refresh_recently_played,
                ).pack(pady=(0, 12))

            self._safe_after(0, show_err)

    def ms_to_time(self, ms) -> str:
        if not ms or ms < 0:
            return "0:00"
        seconds = int(ms / 1000)
        return f"{seconds // 60}:{seconds % 60:02d}"


if __name__ == "__main__":
    from .spotify_auth import get_spotify_client

    theme.init_theme("dark")
    root = ctk.CTk()
    SpotifyStatsPage(root, get_spotify_client())
    root.mainloop()
