"""Tests for the official-studio downloader pipeline: YTMusic -> pytubefix -> yt-dlp+ejs."""
from __future__ import annotations

import os
import threading
import wave

import numpy as np
import pytest

from spotifyProject import spotify_downloader
from spotifyProject.spotify_downloader import (
    DownloadCancelledError,
    _detect_js_runtimes,
    _find_youtube_music_url,
    _find_youtube_music_urls,
    _is_unwanted_variant,
    _parse_duration_seconds,
    download_single_track,
)


def _write_wav(path: str, seconds: float = 0.5, sr: int = 44100) -> None:
    t = np.linspace(0, seconds, int(sr * seconds), endpoint=False, dtype=np.float32)
    pcm = (0.3 * np.sin(2 * np.pi * 440.0 * t) * 32767).astype(np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def test_duration_parser_and_variant_filter():
    assert _parse_duration_seconds("3:57") == 237
    assert _parse_duration_seconds("1:02:03") == 3723
    assert _parse_duration_seconds(180.6) == 181
    assert _parse_duration_seconds(None) == 0

    # Filters covers, live recordings, acoustic edits, slowed/reverb
    assert _is_unwanted_variant("Song Name (Slowed + Reverb)", "Song Name") is True
    assert _is_unwanted_variant("Song Name - Acoustic Cover", "Song Name") is True
    assert _is_unwanted_variant("Song Name (Live at Wembley)", "Song Name") is True
    assert _is_unwanted_variant("Song Name (2008 Remaster)", "Song Name") is False
    # Word-boundary safety: 'live' does not falsely flag 'Alive' or 'Deliver'
    assert _is_unwanted_variant("Stayin' Alive", "Stayin' Alive") is False
    assert _is_unwanted_variant("Deliver Me", "Deliver") is False
    # Allows live/cover if the Spotify track itself is a live/cover version
    assert _is_unwanted_variant("Song Name (Live)", "Song Name (Live)") is False


def test_ytmusic_scorer_prefers_official_studio_over_covers_and_slowed(monkeypatch):
    class FakeYTMusic:
        def search(self, query, filter="songs", limit=6):
            return [
                {
                    "videoId": "badCover001",
                    "title": "This Could Be (Acoustic Cover)",
                    "artists": [{"name": "Random Cover Artist"}],
                    "duration": "3:10",
                },
                {
                    "videoId": "badSlowed01",
                    "title": "This Could Be (Slowed + Reverb)",
                    "artists": [{"name": "Random"}],
                    "duration": "4:45",
                },
                {
                    "videoId": "goodStudio1",
                    "title": "This Could Be…",
                    "artists": [{"name": "Nia Archives"}],
                    "duration": "3:18",
                },
            ]

    monkeypatch.setattr(spotify_downloader, "YTMusic", FakeYTMusic)
    track = {"name": "This Could Be…", "artist": "Nia Archives", "duration_ms": 198_000}
    url = _find_youtube_music_url("Nia Archives This Could Be audio", track)
    assert url == "https://www.youtube.com/watch?v=goodStudio1"

    urls = _find_youtube_music_urls("Nia Archives This Could Be audio", track, max_results=2)
    assert urls[0] == "https://www.youtube.com/watch?v=goodStudio1"


def test_detect_js_runtimes_finds_node_or_bun():
    runtimes = _detect_js_runtimes()
    assert isinstance(runtimes, dict)
    assert "node" in runtimes or "bun" in runtimes or "deno" in runtimes


def test_engine_fallback_pytubefix_to_ytdlp_and_alt_match_without_soundcloud(tmp_path, monkeypatch):
    """When pytubefix and primary yt-dlp fail, falls back cleanly across official YTMusic candidates."""
    calls: list[str] = []

    monkeypatch.setattr(
        spotify_downloader,
        "_find_youtube_music_urls",
        lambda q, t, max_results=2: [
            "https://www.youtube.com/watch?v=primary01",
            "https://www.youtube.com/watch?v=backup002",
        ],
    )

    def ptf_handler(video_url, search_query, temp_dir, **_kw):
        calls.append(f"pytubefix:{video_url}")
        if video_url == "https://www.youtube.com/watch?v=backup002":
            src = os.path.join(temp_dir, "source_ptf.wav")
            _write_wav(src)
            return src
        raise RuntimeError("simulated primary blocked")

    def fail_ytdlp(target, temp_dir, ffmpeg_path, js_rt, strategy=None, **_kw):
        calls.append(f"yt-dlp:{strategy or 'default'}:{target}")
        raise RuntimeError("simulated yt-dlp failure")

    monkeypatch.setattr(spotify_downloader, "_download_source_pytubefix", ptf_handler)
    monkeypatch.setattr(spotify_downloader, "_download_source_ytdlp", fail_ytdlp)

    track = {
        "name": "Morning Dew",
        "artist": "Beyoncé",
        "album": "Single",
        "album_art": None,
        "track_number": 1,
        "disc_number": 1,
        "duration_ms": 237_000,
    }
    res = download_single_track(
        "Beyoncé Morning Dew audio",
        track,
        str(tmp_path),
        format_selected="mp3",
        bitrate="192",
    )
    assert res == "downloaded"
    assert calls == [
        "pytubefix:https://www.youtube.com/watch?v=primary01",
        "yt-dlp:default:https://www.youtube.com/watch?v=primary01",
        "yt-dlp:android_vr:https://www.youtube.com/watch?v=primary01",
        "yt-dlp:web_embedded:https://www.youtube.com/watch?v=primary01",
        "pytubefix:https://www.youtube.com/watch?v=backup002",
    ]
    assert not any("soundcloud" in c for c in calls)
    assert os.path.isfile(tmp_path / "Beyoncé - Morning Dew.mp3")


def test_tier1_pytubefix_short_circuits_without_calling_ytdlp(tmp_path, monkeypatch):
    calls: list[str] = []

    monkeypatch.setattr(
        spotify_downloader,
        "_find_youtube_music_urls",
        lambda q, t, max_results=2: ["https://www.youtube.com/watch?v=studio99"],
    )

    def ok_ptf(video_url, search_query, temp_dir, **_kw):
        calls.append(f"pytubefix:{video_url}")
        src = os.path.join(temp_dir, "source_ptf.wav")
        _write_wav(src)
        return src

    def should_not_call(**_kw):
        raise AssertionError("Should not fall back when Tier 1 succeeded")

    monkeypatch.setattr(spotify_downloader, "_download_source_pytubefix", ok_ptf)
    monkeypatch.setattr(spotify_downloader, "_download_source_ytdlp", should_not_call)

    track = {
        "name": "Fast Song",
        "artist": "Band",
        "album": "LP",
        "album_art": None,
        "track_number": 1,
        "disc_number": 1,
    }
    res = download_single_track(
        "Band Fast Song audio",
        track,
        str(tmp_path),
        format_selected="m4a",
        bitrate="256",
    )
    assert res == "downloaded"
    assert calls == ["pytubefix:https://www.youtube.com/watch?v=studio99"]
    assert os.path.isfile(tmp_path / "Band - Fast Song.m4a")


def test_cancellation_aborts_immediately_before_tier1(tmp_path):
    cancel_ev = threading.Event()
    cancel_ev.set()
    track = {"name": "Song", "artist": "Artist", "album": "", "album_art": None}
    with pytest.raises(DownloadCancelledError):
        download_single_track(
            "Artist Song",
            track,
            str(tmp_path),
            format_selected="mp3",
            bitrate="192",
            cancel_event=cancel_ev,
        )


def test_playlist_2026_item_key_and_tracks_only_param():
    """Verify _fetch_playlist supports Spotify's 2026 'item' key and passes additional_types=('track',)."""
    seen_kwargs = {}

    class FakeSpotify2026:
        def playlist(self, _url):
            return {"name": "My Playlist"}

        def playlist_items(self, _url, **kwargs):
            seen_kwargs.update(kwargs)
            return {
                "items": [
                    {
                        "item": {
                            "name": "Track One",
                            "artists": [{"name": "Artist One"}],
                            "album": {"name": "Album One", "images": [{"url": "https://img/1.jpg"}]},
                            "duration_ms": 200_000,
                            "type": "track",
                        }
                    }
                ],
                "next": None,
            }

    name, tracks = spotify_downloader._fetch_playlist(FakeSpotify2026(), "spotify:playlist:abc123")
    assert name == "My Playlist"
    assert seen_kwargs.get("additional_types") == ("track",)
    assert len(tracks) == 1
    assert tracks[0]["name"] == "Track One"
    assert tracks[0]["artist"] == "Artist One"
    assert tracks[0]["album"] == "Album One"


def test_playlist_403_falls_back_to_spotify_embed_and_enriches(monkeypatch):
    import json

    embed_payload = {
        "props": {
            "pageProps": {
                "state": {
                    "data": {
                        "entity": {
                            "name": "Short playlist ",
                            "coverArt": {"sources": [{"url": "https://img/pl.jpg", "maxWidth": 300}]},
                            "trackList": [
                                {
                                    "uri": "spotify:track:2N3U8uTYhjX2KwGT0pf5x0",
                                    "title": "Everyday",
                                    "subtitle": "A$AP Rocky,\xa0Rod Stewart",
                                    "duration": 260990,
                                    "entityType": "track",
                                },
                                {
                                    "uri": "spotify:episode:ep12345678901234567890",
                                    "title": "Podcast Episode",
                                    "subtitle": "Some Pod",
                                    "duration": 900000,
                                    "entityType": "episode",
                                },
                            ],
                        }
                    }
                }
            }
        }
    }
    html = (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(embed_payload)
        + "</script></html>"
    )

    class FakeResp:
        text = html

        def raise_for_status(self):
            pass

    monkeypatch.setattr(spotify_downloader._DEEZER_SESSION, "get", lambda *a, **kw: FakeResp())

    class ForbiddenPlaylistSpotify:
        def playlist(self, _url):
            return {"name": "Short playlist "}

        def playlist_items(self, _url, **_kw):
            raise RuntimeError("http status: 403, Forbidden")

        def track(self, tid):
            assert tid == "2N3U8uTYhjX2KwGT0pf5x0"
            return {
                "album": {"name": "AT.LONG.LAST.A$AP", "images": [{"url": "https://img/album.jpg"}]},
                "track_number": 14,
                "disc_number": 1,
                "duration_ms": 260990,
            }

    sp = ForbiddenPlaylistSpotify()
    name, tracks = spotify_downloader.get_playlist_tracks(
        sp, "https://open.spotify.com/playlist/3WjFgNcvD33EVukA5VOkVX"
    )
    assert name == "Short playlist"
    assert len(tracks) == 1  # Podcast episode skipped
    t = tracks[0]
    assert t["name"] == "Everyday"
    assert t["artist"] == "A$AP Rocky"
    assert t["spotify_id"] == "2N3U8uTYhjX2KwGT0pf5x0"
    assert t["_needs_enrichment"] is True

    # Lazy enrichment fills exact album & album cover art
    spotify_downloader._enrich_track_metadata(sp, t)
    assert t["album"] == "AT.LONG.LAST.A$AP"
    assert t["album_art"] == "https://img/album.jpg"
    assert t["track_number"] == 14
    assert t["_needs_enrichment"] is False
