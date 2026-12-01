from __future__ import annotations

import shutil
from pathlib import Path
from urllib.parse import urlparse

import spotipy
from spotipy.cache_handler import CacheFileHandler, MemoryCacheHandler
from spotipy.oauth2 import SpotifyClientCredentials, SpotifyOAuth

from .config import (
    get_cache_path,
    get_default_cache_path,
    get_spotify_credentials,
    validate_spotify_credentials,
)

SCOPE = (
    'user-read-playback-state '
    'user-read-currently-playing '
    'playlist-modify-public '
    'playlist-modify-private '
    'playlist-read-private '
    'playlist-read-collaborative '
    'user-top-read '
    'user-read-recently-played '
    'user-library-read'
)

_SPOTIFY_HOSTS = {'open.spotify.com', 'play.spotify.com'}
_SPOTIFY_KINDS = {'track', 'album', 'playlist', 'artist', 'episode', 'show'}


def parse_spotify_resource(raw_url_or_uri: str, default_type: str | None = 'playlist') -> tuple[str, str] | None:
    """Parse a Spotify URL, spotify:... URI, or 22-char base62 ID into (kind, id).

    Handles regional `/intl-xx/`, `/embed/`, and legacy `/user/<uid>/playlist/<id>`
    paths while rejecting non-Spotify domains.
    """
    raw = (raw_url_or_uri or '').strip()
    if not raw:
        return None

    if raw.startswith('spotify:'):
        parts = [p for p in raw.split(':') if p]
        # Legacy URI: spotify:user:<uid>:playlist:<id>
        if len(parts) >= 5 and parts[1] == 'user' and parts[3] in _SPOTIFY_KINDS and parts[4].isalnum():
            return parts[3], parts[4]
        if len(parts) >= 3 and parts[1] in _SPOTIFY_KINDS and parts[2].isalnum():
            return parts[1], parts[2]
        return None

    if '://' in raw or raw.startswith(('open.spotify.com/', 'play.spotify.com/')):
        candidate = raw if '://' in raw else f'https://{raw}'
        try:
            parsed = urlparse(candidate)
        except Exception:
            return None
        host = (parsed.netloc or '').lower().split(':', 1)[0]
        if host.startswith('www.'):
            host = host[4:]
        if host not in _SPOTIFY_HOSTS:
            return None

        segments = [seg for seg in parsed.path.split('/') if seg]
        # Strip leading /embed or /intl-<locale> prefixes
        while segments and (segments[0] == 'embed' or segments[0].startswith('intl-')):
            segments.pop(0)
        # Strip legacy /user/<uid>/playlist/<id>
        if len(segments) >= 4 and segments[0] == 'user' and segments[2] in _SPOTIFY_KINDS:
            segments = segments[2:]

        if len(segments) >= 2 and segments[0] in _SPOTIFY_KINDS:
            resource_id = segments[1].split('?', 1)[0]
            if resource_id and resource_id.isalnum():
                return segments[0], resource_id
        return None

    if default_type and len(raw) == 22 and raw.isalnum():
        return default_type, raw

    return None


def extract_spotify_uri(url: str, default_type: str | None = 'playlist') -> str | None:
    """Convert a Spotify link, URI, or bare ID into canonical `spotify:<kind>:<id>`."""
    parsed = parse_spotify_resource(url, default_type=default_type)
    if not parsed:
        return None
    kind, resource_id = parsed
    return f'spotify:{kind}:{resource_id}'


def resolve_cache_path(username: str | None = None, seed_from_default: bool = False) -> Path:
    """Resolve the OAuth cache file for `username`, optionally seeding from default cache."""
    default_cache = get_default_cache_path()
    target = get_cache_path(username)
    if seed_from_default and target != default_cache and not target.exists() and default_cache.exists():
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(default_cache, target)
        except OSError:
            pass
    return target


def sync_default_cache(source_cache: Path) -> None:
    """Keep the default cache updated with the active GUI session so CLI commands work out of the box."""
    default_cache = get_default_cache_path()
    if source_cache == default_cache or not source_cache.exists():
        return
    try:
        default_cache.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_cache, default_cache)
    except OSError:
        pass


def get_spotify_client(
    force_reauth: bool = False,
    username: str | None = None,
    cache_path: Path | None = None,
    open_browser: bool = True,
) -> spotipy.Spotify:
    validate_spotify_credentials()
    client_id, client_secret, redirect_uri = get_spotify_credentials()
    resolved_cache = cache_path if cache_path is not None else get_cache_path(username)

    cache_handler = None
    try:
        resolved_cache.parent.mkdir(parents=True, exist_ok=True)
        if force_reauth and resolved_cache.exists():
            resolved_cache.unlink()
        cache_handler = CacheFileHandler(cache_path=str(resolved_cache))
    except OSError:
        cache_handler = MemoryCacheHandler()

    auth_manager = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        scope=SCOPE,
        cache_handler=cache_handler,
        open_browser=open_browser,
        show_dialog=force_reauth,
        requests_timeout=18,
    )
    return spotipy.Spotify(
        auth_manager=auth_manager,
        requests_timeout=18,
        retries=3,
        backoff_factor=0.5,
    )


def get_public_spotify_client() -> spotipy.Spotify:
    validate_spotify_credentials()
    client_id, client_secret, _ = get_spotify_credentials()
    return spotipy.Spotify(
        auth_manager=SpotifyClientCredentials(
            client_id=client_id,
            client_secret=client_secret,
            cache_handler=MemoryCacheHandler(),
            requests_timeout=18,
        ),
        requests_timeout=18,
        retries=3,
        backoff_factor=0.5,
    )


def get_or_create_playlist(sp: spotipy.Spotify, playlist_name: str = 'ProjectSongs') -> str:
    user_id = sp.current_user()['id']
    playlists = sp.current_user_playlists(limit=50)
    while playlists:
        for playlist in playlists.get('items', []):
            if playlist and playlist.get('name') == playlist_name:
                return playlist['id']
        playlists = sp.next(playlists) if playlists.get('next') else None
    new_playlist = sp.user_playlist_create(
        user_id,
        playlist_name,
        public=False,
        description='Songs found using SpotiTool Music recognition!',
    )
    return new_playlist['id']


def add_song_to_playlist(sp: spotipy.Spotify, track_uri: str, playlist_uri: str | None = None) -> str:
    parsed_track = parse_spotify_resource(track_uri, default_type='track')
    if not parsed_track or parsed_track[0] != 'track':
        raise ValueError(f'Invalid Spotify track reference: {track_uri}')
    canonical_track_uri = f'spotify:track:{parsed_track[1]}'

    if playlist_uri:
        parsed_playlist = parse_spotify_resource(playlist_uri, default_type='playlist')
        if not parsed_playlist or parsed_playlist[0] != 'playlist':
            raise ValueError(
                'Invalid Spotify playlist link or ID. '
                'Expected https://open.spotify.com/playlist/<id>, spotify:playlist:<id>, or a 22-character ID.'
            )
        playlist_id = parsed_playlist[1]
    else:
        playlist_id = get_or_create_playlist(sp)

    sp.playlist_add_items(playlist_id, [canonical_track_uri])
    return playlist_id
