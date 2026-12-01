"""Command-line interface for spotiTool.

Test and use the app's core features without launching the GUI:

    python -m spotifyProject validate
    python -m spotifyProject login
    python -m spotifyProject stats --range short
    python -m spotifyProject recognize --source system --duration 10
    python -m spotifyProject download <spotify-url> --format flac
    python -m spotifyProject gui
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import wave
from pathlib import Path

import sounddevice as sd

from . import __version__
from .auth import get_remembered_user
from .config import (
    PROJECT_ROOT,
    ensure_user_data_dir,
    get_cache_path,
    get_default_cache_path,
    get_default_download_dir,
    get_spotify_credentials,
    resolve_download_dir,
    validate_spotify_credentials,
)
from .logging_setup import setup_logging
from .audio_capture import record_to_wav
from .music_recognition import (
    _find_system_audio_device,
    _recognize_with_shazam,
)
from .spotify_auth import (
    add_song_to_playlist,
    get_public_spotify_client,
    get_spotify_client,
    parse_spotify_resource,
)

TIME_RANGES = {"short": "short_term", "medium": "medium_term", "long": "long_term"}


# helpers

def _out(msg: str = "") -> None:
    print(msg, flush=True)


def _fail(msg: str) -> int:
    _out(f"❌ {msg}")
    return 1


def _positive_int(name: str, max_val: int | None = None):
    def _parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{name} must be an integer.")
        if value <= 0:
            raise argparse.ArgumentTypeError(f"{name} must be greater than 0.")
        if max_val is not None and value > max_val:
            raise argparse.ArgumentTypeError(f"{name} must be at most {max_val}.")
        return value

    return _parse


def _active_oauth_cache(username: str | None = None) -> Path | None:
    """Return an existing Spotify OAuth cache file if available."""
    if username and username.strip():
        user_cache = get_cache_path(username)
        return user_cache if user_cache.exists() else None
    default_cache = get_default_cache_path()
    if default_cache.exists():
        return default_cache
    remembered = get_remembered_user()
    if remembered:
        rem_cache = get_cache_path(remembered)
        if rem_cache.exists():
            return rem_cache
    return None


def _spotify_for_reads(username: str | None = None):
    """Use a cached OAuth session when present, else a public (no-login) client."""
    cache = _active_oauth_cache(username)
    if cache is not None:
        return get_spotify_client(cache_path=cache)
    _out("ℹ️  No saved Spotify login found — using public API access "
         f"(run `{_prog_name()} login` for full read access).")
    return get_public_spotify_client()


def _ms_to_time(ms: int | float | None) -> str:
    if not ms or ms < 0:
        return "0:00"
    secs = int(ms / 1000)
    return f"{secs // 60}:{secs % 60:02d}"


# validate

def cmd_validate(args) -> int:
    """Check that credentials and environment are set up correctly."""
    ok = True
    _out(f"SpotiTool {__version__}  ({_prog_name()})")
    _out("-" * 52)

    client_id, client_secret, redirect_uri = get_spotify_credentials()
    if client_id and client_secret:
        _out(f"✅ Credentials found (client ID …{client_id[-6:]})")
    else:
        ok = False
        missing = []
        if not client_id:
            missing.append("SPOTIPY_CLIENT_ID")
        if not client_secret:
            missing.append("SPOTIPY_CLIENT_SECRET")
        _out(f"❌ Missing credentials: {', '.join(missing)}")
        _out("   Fix by EITHER setting these environment variables:")
        _out('     setx SPOTIPY_CLIENT_ID "your-id"')
        _out('     setx SPOTIPY_CLIENT_SECRET "your-secret"')
        _out("   OR creating a file named spotify_credentials.json in:")
        _out(f"     {PROJECT_ROOT}")
    _out(f"   Redirect URI: {redirect_uri}")

    try:
        from .spotify_downloader import find_ffmpeg

        ffmpeg_exe = find_ffmpeg()
        if ffmpeg_exe:
            _out(f"✅ ffmpeg available ({ffmpeg_exe})")
        else:
            ok = False
            _out("❌ ffmpeg not found (run `winget install Gyan.FFmpeg` or `pip install imageio-ffmpeg`)")
    except Exception as exc:  # pragma: no cover
        _out(f"⚠️  Could not check ffmpeg: {exc}")

    try:
        devices = sd.query_devices()
        inputs = [d for d in devices if d.get("max_input_channels", 0) > 0]
        _out(f"✅ Audio input devices: {len(inputs)}")
        loopback = _find_system_audio_device()
        if loopback is None:
            _out("⚠️  No system-audio loopback device found — use `recognize --source mic`")
        else:
            _out(f"✅ System audio device: {devices[loopback]['name']}")
    except Exception as exc:
        _out(f"⚠️  Audio device check failed: {exc}")

    cached = _active_oauth_cache()
    if cached is not None:
        _out(f"✅ Spotify login cached ({cached})")
    else:
        _out(f"ℹ️  Not logged in yet — run `{_prog_name()} login`")
    _out(f"ℹ️  Data directory: {ensure_user_data_dir()}")
    try:
        dl_dir, dl_notice = resolve_download_dir()
        _out(f"✅ Downloads folder: {dl_dir}")
        if dl_notice:
            _out(f"⚠️  {dl_notice}")
    except Exception as exc:
        ok = False
        _out(f"❌ Downloads folder check failed: {exc}")

    if ok:
        _out("\n✅ Setup looks good.")
        return 0
    _out("\n❌ Setup needs attention (see ❌ items above).")
    return 1


# login

def cmd_login(args) -> int:
    validate_spotify_credentials()
    _out("Opening your browser for Spotify login…")
    sp = get_spotify_client(force_reauth=args.force)
    me = sp.current_user()
    _out(f"✅ Logged in as: {me.get('display_name') or me.get('id')}")
    _out(f"   Token cached at: {get_default_cache_path()}")
    return 0


# stats

def _first_artist_name(track: dict) -> str:
    artists = track.get("artists") or []
    if artists and artists[0].get("name"):
        return artists[0]["name"]
    return "Unknown Artist"


def cmd_stats(args) -> int:
    cache = _active_oauth_cache(getattr(args, "user", None))
    if cache is None:
        return _fail(
            f"Spotify login required to view listening stats.\n"
            f"   Run: {_prog_name()} login"
        )
    try:
        sp = get_spotify_client(cache_path=cache)
    except Exception as exc:
        return _fail(str(exc))

    time_range = TIME_RANGES[args.range]
    failures = 0

    # Now Playing
    _out("\n▶️  Now Playing")
    _out("-" * 52)
    try:
        playback = sp.current_playback(additional_types="episode")
        if playback and playback.get("item"):
            item = playback["item"]
            icon = "▶️" if playback.get("is_playing") else "⏸️"
            prog = _ms_to_time(playback.get("progress_ms"))
            dur = _ms_to_time(item.get("duration_ms"))
            if item.get("type") == "episode":
                creator = (item.get("show") or {}).get("name") or "Podcast"
            else:
                creator = _first_artist_name(item)
            _out(f"{icon} {item.get('name', 'Unknown')} — {creator}  ({prog} / {dur})")
        else:
            _out("Nothing is currently playing.")
    except Exception as exc:
        failures += 1
        _out(f"⚠️  Could not load playback state: {exc}")

    def section(title: str, fetch, render) -> None:
        nonlocal failures
        _out(f"\n{title}")
        _out("-" * 52)
        try:
            items = fetch()
            if items:
                for line in render(items):
                    _out(line)
            else:
                _out("No data yet — listen to some music first!")
        except Exception as exc:
            failures += 1
            msg = str(exc)
            if any(code in msg for code in ("401", "403")) or "scope" in msg.lower():
                _out(
                    "⚠️  Not available with the current login.\n"
                    f"    Run: {_prog_name()} login --force"
                )
            else:
                _out(f"⚠️  Could not load: {msg}")

    section(
        f"🎨 Top Artists ({args.range})",
        lambda: sp.current_user_top_artists(limit=10, time_range=time_range).get("items", []),
        lambda items: [
            f"{i:>2}. {a.get('name', 'Unknown')}"
            + (f"  ({', '.join(a.get('genres', [])[:3])})" if a.get("genres") else "")
            for i, a in enumerate(items, 1)
        ],
    )
    section(
        "🎵 Top Tracks",
        lambda: sp.current_user_top_tracks(limit=10, time_range=time_range).get("items", []),
        lambda items: [
            f"{i:>2}. {t.get('name', 'Unknown')} — {_first_artist_name(t)}"
            for i, t in enumerate(items, 1)
        ],
    )
    section(
        "🕒 Recently Played",
        lambda: sp.current_user_recently_played(limit=10).get("items", []),
        lambda items: [
            f"• {(it.get('track') or {}).get('name', 'Unknown')} — "
            f"{_first_artist_name(it.get('track') or {})}"
            for it in items
            if it.get("track")
        ],
    )
    return 0 if failures == 0 else 1


# recognize

def _write_wav(path: str, samplerate: int, recording) -> None:
    """Write a mono int16 numpy recording to a WAV file using the stdlib."""
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(samplerate)
        handle.writeframes(recording.tobytes())


def _record(duration: int, samplerate: int | None, source: str) -> str:
    """Record audio and return the path to a temporary WAV file."""
    wav_path, diag = record_to_wav(
        source=source,
        duration=float(duration),
        status_cb=_out,
    )
    _out(f"   Captured via: {diag.get('summary', source)}")
    return wav_path


def _resolve_track_uri(title: str, artist: str, username: str | None = None) -> str | None:
    """Find a spotify:track: URI when Shazam did not embed one."""
    try:
        sp = _spotify_for_reads(username)
        for query in (f'track:"{title}" artist:"{artist}"', f"{title} {artist}"):
            try:
                items = sp.search(q=query, type="track", limit=5).get("tracks", {}).get("items", [])
            except Exception:
                continue
            if not items:
                continue
            target_title = title.lower().strip()
            target_artist = artist.lower().strip()
            for item in items:
                name = (item.get("name") or "").lower().strip()
                owner = _first_artist_name(item).lower().strip()
                if name == target_title and owner == target_artist:
                    return item["uri"]
            return items[0]["uri"]
    except Exception:
        pass
    return None


def cmd_recognize(args) -> int:
    try:
        wav_path, diag = record_to_wav(
            source=args.source,
            duration=float(args.duration),
            status_cb=_out,
        )
        _out(f"   Captured via: {diag.get('summary', args.source)}")
    except Exception as exc:
        return _fail(str(exc))

    all_paths = [wav_path, *(diag.get("fallback_wavs") or [])]
    _out("🎵 Identifying with Shazam…")
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            result = None
            for candidate in all_paths:
                result = loop.run_until_complete(_recognize_with_shazam(candidate))
                if result and result.get("title"):
                    break
        finally:
            loop.close()
            asyncio.set_event_loop(None)
    except Exception as exc:
        return _fail(f"Recognition failed: {exc}")
    finally:
        for p in all_paths:
            try:
                os.remove(p)
            except OSError:
                pass

    if not result or not result.get("title"):
        return _fail("Shazam couldn't identify the song. Try clearer or louder audio.")

    title, artist = result["title"], result["artist"]
    uri = result.get("uri")
    _out(f"\n🎵 Found: {title} by {artist}")

    if uri:
        _out(f"   Spotify URI: {uri}")
    else:
        _out("   No Spotify link in the Shazam result — searching Spotify…")
        uri = _resolve_track_uri(title, artist, username=args.user)
        _out(f"   Spotify URI: {uri}" if uri else "   ❌ Not found on Spotify either")

    if args.add:
        if not uri:
            return _fail("Cannot add: track was not found on Spotify.")
        playlist_ref = args.playlist
        if not playlist_ref and args.user:
            from .auth import get_user_playlist

            playlist_ref = get_user_playlist(args.user)
            if not playlist_ref:
                return _fail(
                    f"User '{args.user}' has no saved playlist. "
                    "Pick one in the GUI, or pass --playlist <id|link>."
                )
        if not playlist_ref:
            return _fail("To add the song, pass --user NAME or --playlist ID.")
        try:
            cache = _active_oauth_cache(args.user)
            sp = get_spotify_client(cache_path=cache) if cache else get_spotify_client(username=args.user)
            used_id = add_song_to_playlist(sp, uri, playlist_ref)
            _out(f"✅ Added '{title}' to playlist {used_id}")
        except Exception as exc:
            return _fail(f"Could not add to playlist: {exc}")
    return 0


# download

def cmd_download(args) -> int:
    from .spotify_downloader import download_track

    url = args.url.strip()
    parsed = parse_spotify_resource(url, default_type=None)
    if not parsed or parsed[0] not in ("track", "album", "playlist"):
        return _fail(
            "That doesn't look like a supported Spotify link.\n"
            "   Examples:\n"
            "     https://open.spotify.com/track/<id>\n"
            "     https://open.spotify.com/album/<id>\n"
            "     https://open.spotify.com/playlist/<id>"
        )
    args.url = url

    fmt = args.format
    _out(f"⬇️  Downloading {args.url} as {fmt.upper()}…")
    try:
        sp = _spotify_for_reads()
        result = download_track(
            sp,
            args.url,
            format=fmt,
            bitrate=str(args.bitrate),
            output_dir=args.out,
            cookies_from_browser=args.cookies_from_browser,
            existing_policy=args.existing,
        )
    except Exception as exc:
        return _fail(str(exc))

    _out(f"\n📁 Location: {result['target_dir']}")
    _out(
        f"✅ Downloaded: {result['success']}   ⏭️  Skipped: {result['skipped']}"
        f"   ❌ Failed: {result['failed']}"
    )
    for err in result["errors"][:5]:
        _out(f"   • {err}")
    return 0 if result["failed"] == 0 else 1


# gui

def cmd_gui(args) -> int:
    try:
        from .main import main as gui_main
    except Exception as exc:
        return _fail(f"Could not start the GUI: {exc}")
    try:
        gui_main()
    except KeyboardInterrupt:
        return 0
    return 0


# argument parsing

def _prog_name() -> str:
    """Show the real executable/script name when invoked directly, else module path."""
    if getattr(sys, "frozen", False):
        return os.path.basename(sys.executable)
    argv0 = os.path.basename(sys.argv[0] or "").lower()
    if argv0 in ("spotitool", "spotitool.exe", "spotitool-script.py"):
        return "spotitool"
    if argv0 == "run_cli.py":
        return "python run_cli.py"
    return "python -m spotifyProject"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=_prog_name(),
        description="SpotiTool CLI — run and test every feature without the GUI.",
    )
    parser.add_argument("--version", action="version", version=f"SpotiTool {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Check credentials, ffmpeg and audio devices")
    p_val.set_defaults(func=cmd_validate)

    p_login = sub.add_parser("login", help="Log in to Spotify once and cache the token")
    p_login.add_argument(
        "--force", action="store_true", help="Ignore the cached token and log in again"
    )
    p_login.set_defaults(func=cmd_login)

    p_stats = sub.add_parser(
        "stats", help="Show now playing, top artists, top tracks and recently played"
    )
    p_stats.add_argument(
        "--range", choices=list(TIME_RANGES), default="short", help="Time range (default: short)"
    )
    p_stats.add_argument(
        "--user", default=None, help="Optional app username whose Spotify session to use"
    )
    p_stats.set_defaults(func=cmd_stats)

    p_rec = sub.add_parser("recognize", help="Identify the song that is currently playing")
    p_rec.add_argument(
        "--source",
        choices=["system", "mic", "both"],
        default="system",
        help="Audio source: system, mic, or both (default: system)",
    )
    p_rec.add_argument(
        "--duration",
        type=_positive_int("--duration", max_val=120),
        default=10,
        help="Recording length in seconds (1-120, default: 10)",
    )
    p_rec.add_argument("--add", action="store_true", help="Add the found song to a playlist")
    p_rec.add_argument("--user", help="App username whose saved playlist to use (with --add)")
    p_rec.add_argument("--playlist", help="Playlist ID or link to add to (with --add)")
    p_rec.set_defaults(func=cmd_recognize)

    p_dl = sub.add_parser("download", help="Download a track, album or playlist")
    p_dl.add_argument("url", help="Spotify track, album or playlist URL")
    p_dl.add_argument(
        "--format",
        choices=["flac", "mp3", "m4a", "wav", "opus", "ogg"],
        default="flac",
    )
    p_dl.add_argument(
        "--bitrate",
        type=_positive_int("--bitrate", max_val=320),
        default=320,
        help="Bitrate for lossy formats in kbps (default: 320)",
    )
    p_dl.add_argument(
        "--out",
        default=None,
        help=f"Output directory (default: {get_default_download_dir()})",
    )
    p_dl.add_argument(
        "--existing",
        choices=["auto_rename", "overwrite", "skip"],
        default="auto_rename",
        help="How to handle existing files: auto_rename (default), overwrite, or skip",
    )
    p_dl.add_argument(
        "--cookies-from-browser",
        default=None,
        metavar="BROWSER",
        help="Use browser cookies for YouTube (chrome, edge, firefox, …) "
             "if downloads are blocked with HTTP 403",
    )
    p_dl.set_defaults(func=cmd_download)

    p_gui = sub.add_parser("gui", help="Launch the desktop application")
    p_gui.set_defaults(func=cmd_gui)

    return parser


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to cp1252 and crash on emoji output
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    setup_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        _out("\nInterrupted.")
        return 130
    except Exception as exc:
        return _fail(str(exc))


if __name__ == "__main__":
    sys.exit(main())
