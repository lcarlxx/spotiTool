from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

# Paths
# Writable directory next to the executable (or package dir when running from source),
# falling back to %LOCALAPPDATA%/SpotiTool when installed in a read-only location.
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
    PROJECT_ROOT = BASE_DIR
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR)) / "spotifyProject"
else:
    BASE_DIR = Path(__file__).resolve().parent
    PROJECT_ROOT = BASE_DIR.parent
    RESOURCE_DIR = BASE_DIR


def _is_writable_dir(directory: Path) -> bool:
    """Return True if files can be created inside `directory` (or its parent)."""
    target = directory if directory.exists() else directory.parent
    try:
        return target.exists() and os.access(target, os.W_OK)
    except OSError:
        return False


def _resolve_user_data_dir(base_dir: Path) -> Path:
    preferred = base_dir / "user_data"
    if _is_writable_dir(preferred):
        return preferred
    fallback_root = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "SpotiTool"
    return fallback_root / "user_data"


# Where user accounts and app data are stored
USER_DATA_DIR = _resolve_user_data_dir(BASE_DIR)

# Default spotipy OAuth token cache path (CLI / legacy single-user fallback)
CACHE_PATH = USER_DATA_DIR / ".spotify_cache"


def ensure_user_data_dir() -> Path:
    """Create USER_DATA_DIR lazily when writing runtime data."""
    global USER_DATA_DIR, CACHE_PATH
    try:
        USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
        return USER_DATA_DIR
    except OSError:
        fallback = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "SpotiTool" / "user_data"
        fallback.mkdir(parents=True, exist_ok=True)
        USER_DATA_DIR = fallback
        CACHE_PATH = USER_DATA_DIR / ".spotify_cache"
        return USER_DATA_DIR


def _safe_user_slug(username: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "_", username.strip().lower()).strip("._-")
    return slug or "default"


def get_cache_path(username: str | None = None) -> Path:
    """Return the Spotify token cache path, scoped per local account when given."""
    if not username or not username.strip():
        return CACHE_PATH
    return USER_DATA_DIR / f".spotify_cache_{_safe_user_slug(username)}"


def get_recent_songs_path(username: str | None = None) -> Path:
    """Return the recent-songs JSON path, scoped per local account when given."""
    if not username or not username.strip():
        return USER_DATA_DIR / "recent_songs.json"
    return USER_DATA_DIR / f"recent_songs_{_safe_user_slug(username)}.json"


def _strip_env_value(raw_value: str) -> str:
    value = raw_value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    # Strip trailing inline comments on unquoted values
    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()
    return value


def _load_dotenv_if_present() -> None:
    """Load KEY=VALUE pairs from a .env file next to the app or in the repo root."""
    candidates = list(dict.fromkeys([
        BASE_DIR / ".env",
        PROJECT_ROOT / ".env",
        Path.cwd() / ".env",
    ]))
    for env_file in candidates:
        if not env_file.is_file():
            continue
        try:
            for raw_line in env_file.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].lstrip()
                key, _, raw_val = line.partition("=")
                key = key.strip()
                value = _strip_env_value(raw_val)
                if key and key not in os.environ:
                    os.environ[key] = value
        except OSError:
            pass


def credential_search_paths() -> list[Path]:
    """Ordered candidate locations for spotify_credentials.json."""
    return list(dict.fromkeys([
        PROJECT_ROOT / "spotify_credentials.json",
        BASE_DIR / "spotify_credentials.json",
        USER_DATA_DIR / "spotify_credentials.json",
        Path.cwd() / "spotify_credentials.json",
    ]))


def _load_credentials() -> tuple[str, str, str]:
    """Load Spotify credentials from env vars, .env, or spotify_credentials.json."""
    _load_dotenv_if_present()
    client_id = (
        os.getenv("SPOTIPY_CLIENT_ID")
        or os.getenv("SPOTIFY_CLIENT_ID")
        or ""
    ).strip()
    client_secret = (
        os.getenv("SPOTIPY_CLIENT_SECRET")
        or os.getenv("SPOTIFY_CLIENT_SECRET")
        or ""
    ).strip()
    redirect_uri = (
        os.getenv("SPOTIPY_REDIRECT_URI")
        or os.getenv("SPOTIFY_REDIRECT_URI")
        or ""
    ).strip()

    if not (client_id and client_secret):
        for cred_file in credential_search_paths():
            if not cred_file.is_file():
                continue
            try:
                data = json.loads(cred_file.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                client_id = client_id or str(data.get("client_id") or "").strip()
                client_secret = client_secret or str(data.get("client_secret") or "").strip()
                if not redirect_uri and data.get("redirect_uri"):
                    redirect_uri = str(data.get("redirect_uri")).strip()
                if client_id and client_secret:
                    break
            except (OSError, json.JSONDecodeError):
                pass

    redirect_uri = redirect_uri or "http://127.0.0.1:8888/callback"
    return client_id, client_secret, redirect_uri


# Spotify API Credentials
SPOTIPY_CLIENT_ID, SPOTIPY_CLIENT_SECRET, REDIRECT_URI = _load_credentials()


# Validation
def get_spotify_credentials() -> tuple[str, str, str]:
    """Re-read credentials on demand (picks up env changes made at runtime)."""
    global SPOTIPY_CLIENT_ID, SPOTIPY_CLIENT_SECRET, REDIRECT_URI
    SPOTIPY_CLIENT_ID, SPOTIPY_CLIENT_SECRET, REDIRECT_URI = _load_credentials()
    return SPOTIPY_CLIENT_ID, SPOTIPY_CLIENT_SECRET, REDIRECT_URI


def validate_spotify_credentials() -> None:
    """Raise a clear error if the user forgot to configure their credentials."""
    client_id, client_secret, _ = get_spotify_credentials()
    if not client_id or client_id == "YOUR_CLIENT_ID_HERE":
        raise ValueError(
            "Spotify Client ID is not set.\n"
            "Set the SPOTIPY_CLIENT_ID environment variable (or create a .env / "
            "spotify_credentials.json file).\n"
            "Get credentials at: https://developer.spotify.com/dashboard"
        )
    if not client_secret or client_secret == "YOUR_CLIENT_SECRET_HERE":
        raise ValueError(
            "Spotify Client Secret is not set.\n"
            "Set the SPOTIPY_CLIENT_SECRET environment variable (or create a .env / "
            "spotify_credentials.json file).\n"
            "Get credentials at: https://developer.spotify.com/dashboard"
        )
