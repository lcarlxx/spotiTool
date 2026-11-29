"""Regression tests for bugs identified in the repository audit."""

import json
import logging
from logging.handlers import RotatingFileHandler

import pytest

from spotifyProject import config, logging_setup, music_recognition, spotify_auth, spotify_downloader


class TestPlaylistUrlHandling:
    @pytest.mark.parametrize(
        "playlist_ref",
        [
            "https://open.spotify.com/playlist/0ZyG7KYBa5cT8oJua0V4jJ?si=abc123",
            "https://open.spotify.com/intl-fr/playlist/0ZyG7KYBa5cT8oJua0V4jJ",
            "spotify:playlist:0ZyG7KYBa5cT8oJua0V4jJ",
            "0ZyG7KYBa5cT8oJua0V4jJ",
        ],
    )
    def test_add_song_to_playlist_accepts_full_urls(self, playlist_ref):
        """Regression: https:// playlist URLs used to split on ':' into '//open.spotify.com/...'."""
        calls = []

        class FakeSpotify:
            def playlist_add_items(self, playlist_id, items):
                calls.append((playlist_id, items))

        used_id = spotify_auth.add_song_to_playlist(
            FakeSpotify(),
            "https://open.spotify.com/track/1CfuBY3BDdKpooQ9L5zgUc",
            playlist_uri=playlist_ref,
        )
        assert used_id == "0ZyG7KYBa5cT8oJua0V4jJ"
        assert calls == [("0ZyG7KYBa5cT8oJua0V4jJ", ["spotify:track:1CfuBY3BDdKpooQ9L5zgUc"])]

    def test_add_song_rejects_non_playlist_url(self):
        class FakeSpotify:
            pass

        with pytest.raises(ValueError):
            spotify_auth.add_song_to_playlist(
                FakeSpotify(),
                "spotify:track:1CfuBY3BDdKpooQ9L5zgUc",
                playlist_uri="https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy",
            )


class TestConfigResolution:
    def test_loads_credentials_from_project_root_outside_cwd(self, tmp_path, monkeypatch):
        """Regression: PROJECT_ROOT/spotify_credentials.json was ignored when cwd differed."""
        for key in (
            "SPOTIPY_CLIENT_ID",
            "SPOTIFY_CLIENT_ID",
            "SPOTIPY_CLIENT_SECRET",
            "SPOTIFY_CLIENT_SECRET",
        ):
            monkeypatch.delenv(key, raising=False)

        fake_root = tmp_path / "repo"
        fake_pkg = fake_root / "spotifyProject"
        other_cwd = tmp_path / "elsewhere"
        fake_pkg.mkdir(parents=True)
        other_cwd.mkdir(parents=True)

        # Partial JSON in BASE_DIR must not stop lookup in PROJECT_ROOT
        (fake_pkg / "spotify_credentials.json").write_text("{}", encoding="utf-8")
        (fake_root / "spotify_credentials.json").write_text(
            json.dumps({"client_id": "cid_from_root", "client_secret": "sec_from_root"}),
            encoding="utf-8",
        )

        monkeypatch.setattr(config, "PROJECT_ROOT", fake_root)
        monkeypatch.setattr(config, "BASE_DIR", fake_pkg)
        monkeypatch.setattr(config, "USER_DATA_DIR", fake_pkg / "user_data")
        monkeypatch.chdir(other_cwd)

        cid, csec, ruri = config.get_spotify_credentials()
        assert cid == "cid_from_root"
        assert csec == "sec_from_root"
        assert ruri == "http://127.0.0.1:8888/callback"

    def test_strip_env_value_handles_quotes_and_inline_comments(self):
        assert config._strip_env_value('"my-id"') == "my-id"
        assert config._strip_env_value("'my-secret'") == "my-secret"
        assert config._strip_env_value("abc123 # inline comment") == "abc123"


class TestAudioAndRecentSongs:
    def test_find_system_audio_device_matches_what_u_hear_and_requires_inputs(self, monkeypatch):
        fake_devices = [
            {"name": "Speakers (Loopback Output Only)", "max_input_channels": 0},
            {"name": "What U Hear (Sound Blaster)", "max_input_channels": 2},
        ]
        monkeypatch.setattr(music_recognition.sd, "query_devices", lambda: fake_devices)
        assert music_recognition._find_system_audio_device() == 1

    def test_is_same_song_does_not_wipe_unmatched_uris(self):
        """Regression: two different songs with empty URI used to collide and overwrite each other."""
        existing = {"title": "Song One", "artist": "Artist A", "uri": ""}
        assert music_recognition._is_same_song(existing, "Song Two", "Artist B", "") is False
        assert music_recognition._is_same_song(existing, "song one", "artist a", "") is True


class TestDownloaderRegressions:
    def test_fuzzy_token_match_rejects_empty_and_tiny_substrings(self):
        assert spotify_downloader._fuzzy_token_match("imagine", "") is False
        assert spotify_downloader._fuzzy_token_match("steve lacy", "eve") is False
        assert spotify_downloader._fuzzy_token_match("shut up and dance", "up") is False
        assert spotify_downloader._fuzzy_token_match("up", "up") is True
        assert spotify_downloader._fuzzy_token_match("daft punk", "daft punk") is True

    def test_track_url_with_playlist_context_routes_to_track(self):
        """Regression: '?context=spotify:playlist:...' on a track URL used to call _fetch_playlist."""
        called = []

        class FakeSpotify:
            def track(self, uri):
                called.append(uri)
                return {
                    "name": "Veridis Quo",
                    "artists": [{"name": "Daft Punk"}],
                    "album": {"name": "Discovery", "images": []},
                    "track_number": 11,
                    "disc_number": 1,
                }

        url = (
            "https://open.spotify.com/track/1CfuBY3BDdKpooQ9L5zgUc"
            "?context=spotify%3Aplaylist%3A0ZyG7KYBa5cT8oJua0V4jJ"
        )
        name, tracks = spotify_downloader.get_playlist_tracks(FakeSpotify(), url)
        assert called == ["spotify:track:1CfuBY3BDdKpooQ9L5zgUc"]
        assert name == "Veridis Quo"
        assert len(tracks) == 1

    def test_download_track_preserves_summary_when_some_skipped_and_one_failed(
        self, tmp_path, monkeypatch
    ):
        """Regression: 1 skipped + 1 failed used to raise RuntimeError('All 1 download(s) failed')."""
        monkeypatch.setattr(
            spotify_downloader,
            "get_playlist_tracks",
            lambda sp, url: (
                "My Playlist",
                [
                    {"name": "Existing", "artist": "A"},
                    {"name": "Broken", "artist": "B"},
                ],
            ),
        )
        monkeypatch.setattr(spotify_downloader, "build_search_query", lambda t: t["name"])

        def fake_single(query, track, output_dir, **kwargs):
            if track["name"] == "Existing":
                return "skipped"
            raise RuntimeError("403 Forbidden")

        monkeypatch.setattr(spotify_downloader, "download_single_track", fake_single)
        res = spotify_downloader.download_track(
            None,
            "https://open.spotify.com/playlist/0ZyG7KYBa5cT8oJua0V4jJ",
            output_dir=str(tmp_path),
        )
        assert res["skipped"] == 1
        assert res["failed"] == 1
        assert res["success"] == 0
        assert res["target_dir"].endswith("My Playlist")

    def test_single_track_album_still_creates_album_subfolder(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            spotify_downloader,
            "get_playlist_tracks",
            lambda sp, url: ("Single Release", [{"name": "Only Song", "artist": "Artist"}]),
        )
        monkeypatch.setattr(spotify_downloader, "build_search_query", lambda t: t["name"])
        monkeypatch.setattr(
            spotify_downloader, "download_single_track", lambda *a, **kw: "downloaded"
        )

        res = spotify_downloader.download_track(
            None,
            "https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy",
            output_dir=str(tmp_path),
        )
        assert res["target_dir"].endswith("Single Release")


class TestLoggingSetup:
    def test_rotating_file_handler_configured(self, tmp_path):
        logger = logging.Logger("spotitool_test_isolated")
        log_path = tmp_path / "logs" / "spotitool.log"
        # Exercise RotatingFileHandler directly via setup_logging on a fresh root state
        root = logging.getLogger()
        prev_flag = getattr(root, "_spotitool_configured", False)
        prev_handlers = list(root.handlers)
        try:
            root._spotitool_configured = False
            logging_setup.setup_logging(log_file=log_path)
            rotating = [
                h for h in root.handlers
                if isinstance(h, RotatingFileHandler) and h.baseFilename == str(log_path)
            ]
            assert len(rotating) == 1
            for h in rotating:
                h.close()
                root.removeHandler(h)
        finally:
            root.handlers[:] = prev_handlers
            root._spotitool_configured = prev_flag
            del logger
