# SpotiTool v2.0 — Development Notes

This document summarizes the engineering changes shipped in **SpotiTool v2.0**, the real-world hurdles encountered during development and testing, and the adjustments made to keep the desktop experience reliable.

---

## Summary of Changes

### 1. Audio Capture & Music Recognition (`audio_capture.py`, `music_recognition.py`)
- Replaced legacy PortAudio-only capture with a dedicated Windows WASAPI capture module (`spotifyProject/audio_capture.py`).
- Added three selectable input modes: **Microphone**, **System Audio** (WASAPI loopback — no Stereo Mix required), and **Both** (simultaneous mic + system loopback capture mixed in software).
- Added diagnostic audio logging (device name, backend, sample rate, peak/RMS dBFS, mute/volume state) and mid-recording **Cancel** support.
- Removed numbered prefixes (`1.`, `2.`, …) from the *Recently discovered* list for cleaner scanning.

### 2. Clipboard UX & Link Validation (`ui_helpers.py`, `main.py`, `music_recognition.py`, `spotify_downloader.py`)
- Added a unified right-click context menu (**Cut**, **Copy**, **Paste**, **Select All**) and **`Shift+Insert`** support to every text entry.
- Automatic whitespace trimming on paste and real-time Spotify link validation (`track`, `album`, `playlist`, regional `/intl-xx/`, `/embed/`, and `spotify:` URIs) with friendly inline feedback.

### 3. Multi-Engine Official Audio Downloader & Playlist Support (`spotify_downloader.py`)
- Expanded format support to all six offered formats: **FLAC (Lossless)**, **MP3**, **M4A / AAC**, **WAV**, **Opus (.opus)**, and **OGG Vorbis (.ogg)**, each with FFmpeg transcoding, Mutagen metadata tagging, and embedded album cover art.
- Added reliable FFmpeg discovery (env override, project/exe folder, PATH, WinGet/Scoop/Chocolatey paths, and bundled `imageio-ffmpeg`) with clear setup instructions when missing.
- Replaced single-engine YouTube search with an official studio-track pipeline:
  1. **`ytmusicapi`** resolves official record-label YouTube Music `songs` entries scored by title, artist, and Spotify `duration_ms` while filtering out covers, live recordings, acoustic versions, karaoke, and slowed/reverb edits.
  2. **`pytubefix`** (pure-Python, Node PO-token aware) runs first on the top official match.
  3. **`yt-dlp[default]` (`yt-dlp-ejs` + Node/Bun/bundled `nodejs-wheel`)** runs as an independent fallback across `default`, `android_vr`, and `web_embedded` clients plus secondary official matches.
- Added back-to-back repeat download state resets, atomic file placement (`.part_tmp` staging + zero leftover temp dirs), and an explicit conflict policy setting (**Auto-rename**, **Overwrite**, **Skip**).
- Added **public Spotify playlist embed fallback** (`open.spotify.com/embed/playlist/<id>`) with lazy per-track `/v1/tracks/{id}` metadata enrichment so third-party public playlists work cleanly even under Spotify's 2026 Development Mode restrictions.

### 4. Anchored Paths & Storage Reliability (`config.py`, `logging_setup.py`, `auth.py`, `spotify_auth.py`, `cli.py`)
- Removed every `os.getcwd()` / `Path.cwd()` dependency across `spotifyProject/`. All paths (downloads, `user_data/`, logs, temp files, `.env`, credentials, settings) now anchor to `PROJECT_ROOT` (source) or `sys.executable`'s folder (frozen `.exe`).
- Default downloads save to `<project_or_exe>/SpotiTool Downloads`, probed with real NTFS write checks at startup and falling back cleanly to `~/Music/SpotiTool Downloads` or `~/Downloads/SpotiTool Downloads` with a user-facing notice if read-only.
- Added a persistent **Save folder** picker (**Change…**) stored in `user_data/settings.json` and hardened **Output folder** opening with readable permission-error dialogs.

### 5. Brand Identity, Navigation & `unslop` UI Redesign (`theme.py`, `assets/`, all 5 screens)
- Selected `spotiTool_logo-transparent.png` for crisp small-size legibility and strong contrast on both dark and light surfaces, generating dedicated `logo_mark.png` (512×512 emblem), `logo_full.png` (512×512 full lockup), and multi-size `spotitool.ico` (16–256 px) without modifying the originals.
- Registered a Windows `AppUserModelID` and wired `apply_window_icon()` across every root window, tool window, modal popup, styled **About** dialog, and PyInstaller `.spec`.
- Added consistent top-left **Back** buttons and **`Esc`** shortcuts across **Listening Stats**, **Audio Downloader**, and **Music Recognition** (with modal popup `Esc` isolation and pinned scrolling header on Listening Stats).
- Applied the `unslop` 9-pass visual redesign across all five screens: warm-neutral zinc/obsidian dark mode and clean light mode, single focal accent reserved for primary actions and active progress, strict 4px/8px spacing, uniform 16px vector icons with zero decorative emojis in GUI strings, calm sentence-case headings, hairline-divided surfaces, and DPI-aware window sizing.

---

## Hurdles Encountered & Adjustments Made

| Hurdle | Root Cause | Adjustment |
|---|---|---|
| **Microphone recognition always failed** | Windows Audio Engine acoustic echo cancellation / beamforming suppressed music played near the laptop mic, and sample-rate mismatches broke capture. | Switched Windows mic capture to WASAPI RAW mode with native sample-rate capture and resampling, plus added WASAPI loopback and software dual-source mixing (**Both** mode) so Stereo Mix is no longer required. |
| **Downloads failed with `WinError 5` on `C:\WINDOWS\system32\SpotiTool Downloads`** | Shortcuts and elevated launches start with `C:\Windows\System32` as the working directory, and the downloader resolved output paths via `os.getcwd()`. | Eliminated all `cwd` path lookups (enforced by an AST test in `tests/test_paths.py`), anchored everything to the project/exe directory, added real write probes with fallback, and added a persistent Save Folder setting. |
| **YouTube downloads failed with `HTTP Error 403` and `Requested format is not available`** | `yt-dlp` 2026.x requires the `yt-dlp-ejs` JavaScript challenge solver package (`yt-dlp[default]`) alongside a JS runtime; additionally, system Python (`C:\Python314` / `AppData\Local\Python`) and `.venv` had mismatched package installs. | Installed `yt-dlp[default]` (`yt-dlp-ejs`), `pytubefix` (with bundled `nodejs-wheel-binaries`), and `ytmusicapi` across all local Python 3.14 environments, added bundled Node detection in `_detect_js_runtimes()`, and added runtime environment diagnostics to logs and error messages. |
| **SoundCloud fallback pulled covers & phone recordings** | A brief experiment using SoundCloud as a Tier 3 fallback returned user-uploaded covers and unrelated remixes when YouTube was misconfigured. | Removed SoundCloud fallback completely. Replaced it with strict official YouTube Music `songs` resolution (`_find_youtube_music_urls`) that rejects covers/live/acoustic/slowed/karaoke variants (with word-boundary checks so words like *Alive* or *Deliver* are never falsely rejected) and tries two independent official YouTube engines (`pytubefix` + `yt-dlp`). |
| **`No module named 'certifi'` after upgrading system Python packages** | Running `pip` under one Python 3.14 interpreter uninstalled `certifi` from shared user `site-packages` (`AppData\Roaming\Python\Python314\site-packages`) and reinstalled it into system `C:\Python314\Lib\site-packages`, breaking the sibling Python 3.14 launcher. | Installed `certifi`, `yt-dlp[default]`, `pytubefix`, and `ytmusicapi` into shared `--user` `site-packages` and verified imports across all three local Python interpreters. |
| **Playlists returned `HTTP 403 Forbidden` while albums worked** | Spotify's 2026 Development Mode Web API restricts `GET /v1/playlists/{id}/items` to playlists owned or collaborated on by the authenticated account, changed the item payload key from `track` to `item`, and rejects `additional_types=track,episode` without market scope. | Updated `_fetch_playlist` to pass `additional_types=("track",)` and support both `item["track"]` and `item["item"]`, and added automatic fallback to Spotify's public embed page (`open.spotify.com/embed/playlist/<id>`) with lazy per-track `/v1/tracks/{id}` enrichment for exact album names and cover art. |
| **CustomTkinter window icons reverted after 200ms** | CustomTkinter's `CTkToplevel.__init__` schedules a 200ms timer on Windows that overwrites custom icons with its default `.ico`. | `apply_window_icon()` sets `spotitool.ico` immediately and re-applies at 250ms, alongside `SetCurrentProcessExplicitAppUserModelID` for proper Windows taskbar grouping. |
| **Homepage clipped text, then showed too much bottom space** | Fixed `480px` height clipped the bottom hint at 125% Windows DPI scaling; passing raw physical `winfo_reqheight()` into `geometry()` then double-scaled by 1.25× and created ~125px of empty bottom space. | Converted `winfo_reqwidth()` / `winfo_reqheight()` back to logical coordinates via `ctk.ScalingTracker.get_window_scaling(root)` so the window hugs content cleanly at any DPI scaling. |
| **Tk thread-safety crashes (`0xc0000008`) on Python 3.14** | Calling `widget.after()` or `winfo_exists()` from background worker threads triggered Win32 invalid-handle crashes on window close. | Added `UiDispatcher` (`ui_helpers.py`), a thread-safe queue pumped strictly on the main Tk thread across all screens, and shared a session-scoped `ctk_root` fixture in `tests/conftest.py`. |

---

## Test Coverage

The test suite expanded from 113 tests (v1.1) to **172 tests** (v2.0) covering audio capture, clipboard menus and link validation, all six audio formats and metadata embedding, back-to-back download policies, multi-backend fallback and playlist embed enrichment, anchored path resolution, brand assets, Back/`Esc` navigation, and all five redesigned UI screens, with zero `pyflakes` warnings.
