"""Tests for the CLI argument parsing and command behavior."""

import pytest

from spotifyProject import cli
from spotifyProject.cli import _prog_name, build_parser


def test_prog_name_is_module_path_from_source():
    assert _prog_name() == "python -m spotifyProject"


@pytest.mark.parametrize(
    "argv, command",
    [
        (["validate"], "validate"),
        (["login"], "login"),
        (["login", "--force"], "login"),
        (["stats"], "stats"),
        (["stats", "--range", "long"], "stats"),
        (["recognize"], "recognize"),
        (["recognize", "--source", "mic", "--duration", "5"], "recognize"),
        (["recognize", "--add", "--user", "alice"], "recognize"),
        (["download", "https://open.spotify.com/track/1CfuBY3BDdKpooQ9L5zgUc"], "download"),
        (["download", "u", "--format", "mp3", "--bitrate", "192"], "download"),
        (["download", "u", "--format", "opus"], "download"),
        (["download", "u", "--format", "ogg"], "download"),
        (["gui"], "gui"),
    ],
)
def test_commands_parse(argv, command):
    args = build_parser().parse_args(argv)
    assert args.command == command
    assert callable(args.func)


def test_defaults():
    parser = build_parser()
    assert parser.parse_args(["recognize"]).source == "system"
    assert parser.parse_args(["recognize"]).duration == 10
    assert parser.parse_args(["stats"]).range == "short"
    assert parser.parse_args(["download", "u"]).format == "flac"
    assert parser.parse_args(["download", "u"]).bitrate == 320


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["nonsense"],
        ["download", "u", "--format", "midi"],
        ["recognize", "--duration", "0"],
        ["recognize", "--duration", "-5"],
        ["recognize", "--duration", "999"],
        ["download", "u", "--bitrate", "0"],
        ["download", "u", "--bitrate", "-128"],
        ["download", "u", "--bitrate", "999"],
    ],
)
def test_invalid_arguments_rejected(bad_argv):
    with pytest.raises(SystemExit):
        build_parser().parse_args(bad_argv)


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as excinfo:
        build_parser().parse_args(["--version"])
    assert excinfo.value.code == 0
    assert "2.0.0" in capsys.readouterr().out


def test_stats_requires_login_instead_of_public_client(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_active_oauth_cache", lambda username=None: None)
    args = build_parser().parse_args(["stats"])
    code = cli.cmd_stats(args)
    out = capsys.readouterr().out
    assert code == 1
    assert "login" in out.lower()


def test_stats_renders_now_playing_and_handles_empty_artists(monkeypatch, tmp_path, capsys):
    fake_cache = tmp_path / ".spotify_cache"
    fake_cache.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli, "_active_oauth_cache", lambda username=None: fake_cache)

    class FakeSpotify:
        def current_playback(self, additional_types=None):
            return {
                "is_playing": True,
                "progress_ms": None,
                "item": {"name": "Mystery Track", "duration_ms": 180000, "artists": []},
            }

        def current_user_top_artists(self, limit=10, time_range="short_term"):
            return {"items": [{"name": "Boards of Canada", "genres": ["ambient", "idm"]}]}

        def current_user_top_tracks(self, limit=10, time_range="short_term"):
            return {"items": [{"name": "Roygbiv", "artists": []}]}

        def current_user_recently_played(self, limit=10):
            return {"items": [{"track": {"name": "Olson", "artists": [{"name": "BoC"}]}}]}

    monkeypatch.setattr(cli, "get_spotify_client", lambda **kw: FakeSpotify())
    args = build_parser().parse_args(["stats"])
    assert cli.cmd_stats(args) == 0
    out = capsys.readouterr().out
    assert "Mystery Track" in out
    assert "Unknown Artist" in out
    assert "Boards of Canada" in out


def test_download_rejects_unsupported_artist_url(capsys):
    args = build_parser().parse_args(["download", "https://open.spotify.com/artist/4Z8W4fKeB5YxbusRsdQVPb"])
    assert cli.cmd_download(args) == 1
    assert "supported Spotify link" in capsys.readouterr().out
