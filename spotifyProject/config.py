from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

# ── Anchored application roots (NEVER derived from os.getcwd()) ──────────────
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
    PROJECT_ROOT = BASE_DIR
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR)) / "spotifyProject"
else:
    BASE_DIR = Path(__file__).resolve().parent
    PROJECT_ROOT = BASE_DIR.parent
    RESOURCE_DIR = BASE_DIR

DEFAULT_DOWNLOADS_FOLDER_NAME = "SpotiTool Downloads"
_SETTINGS_LOCK = threading.RLock()


def _probe_dir_writable(directory: Path) -> bool:
    """Verify real NTFS/OS write permission by creating and removing a tiny probe file."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd, probe_path = tempfile.mkstemp(prefix=".spotitool_probe_", dir=str(directory))
        try:
            os.close(fd)
        finally:
            try:
                os.unlink(probe_path)
            except OSError:
                pass
        return True
    except OSError:
        return False


def _is_writable_dir(directory: Path) -> bool:
    """Return True if files can actually be created inside ``directory`` (or its nearest parent)."""
    target = directory
    while not target.exists() and target.parent != target:
        target = target.parent
    if not target.exists():
        return False
    try:
        fd, probe_path = tempfile.mkstemp(prefix=".spotitool_probe_", dir=str(target))
        try:
            os.close(fd)
        finally:
            try:
                os.unlink(probe_path)
            except OSError:
                pass
        return True
    except OSError:
        return False


def _fallback_app_data_root() -> Path:
    return Path(os.getenv("LOCALAPPDATA") or Path.home()) / "SpotiTool"


def _resolve_user_data_dir(base_dir: Path) -> Path:
    preferred = base_dir / "user_data"
    if _is_writable_dir(preferred):
        return preferred
    return _fallback_app_data_root() / "user_data"


# Where user accounts and app data are stored
USER_DATA_DIR = _resolve_user_data_dir(BASE_DIR)

# Default spotipy OAuth token cache path (CLI / legacy single-user fallback)
CACHE_PATH = USER_DATA_DIR / ".spotify_cache"


def ensure_user_data_dir() -> Path:
    """Ensure a writable USER_DATA_DIR exists, falling back to %LOCALAPPDATA% or temp if needed."""
    global USER_DATA_DIR, CACHE_PATH
    if _probe_dir_writable(USER_DATA_DIR):
        CACHE_PATH = USER_DATA_DIR / ".spotify_cache"
        return USER_DATA_DIR
    for fallback in (
        _fallback_app_data_root() / "user_data",
        Path(tempfile.gettempdir()) / "SpotiTool" / "user_data",
    ):
        if _probe_dir_writable(fallback):
            USER_DATA_DIR = fallback
            CACHE_PATH = USER_DATA_DIR / ".spotify_cache"
            return USER_DATA_DIR
    return USER_DATA_DIR


def get_default_cache_path() -> Path:
    return ensure_user_data_dir() / ".spotify_cache"


def get_log_file() -> Path:
    return ensure_user_data_dir() / "spotitool.log"


def get_settings_file() -> Path:
    return ensure_user_data_dir() / "settings.json"


def get_temp_dir() -> Path:
    """Return a verified writable temporary directory (never relying on cwd)."""
    try:
        sys_tmp = Path(tempfile.gettempdir())
        if _probe_dir_writable(sys_tmp):
            return sys_tmp
    except Exception:
        pass
    fallback = ensure_user_data_dir() / "tmp"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


# ── Persistent app settings (user_data/settings.json) ────────────────────────

def load_app_settings() -> dict:
    with _SETTINGS_LOCK:
        settings_path = get_settings_file()
        if not settings_path.is_file():
            return {}
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}


def save_app_settings(updates: dict) -> bool:
    with _SETTINGS_LOCK:
        try:
            settings_path = get_settings_file()
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            current = load_app_settings()
            current.update(updates)
            tmp = settings_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(settings_path)
            return True
        except OSError as exc:
            logger.warning("Could not save app settings: %s", exc)
            return False


# ── Anchored Download Directory Resolution ───────────────────────────────────

def get_default_download_dir() -> Path:
    """Default downloads folder anchored to PROJECT_ROOT (or exe dir when frozen)."""
    return PROJECT_ROOT / DEFAULT_DOWNLOADS_FOLDER_NAME


def get_configured_download_dir() -> Path | None:
    """Return the user's saved custom download folder if configured."""
    raw = str(load_app_settings().get("download_dir") or "").strip()
    if not raw:
        return None
    try:
        p = Path(raw).expanduser()
        return p if p.is_absolute() else (PROJECT_ROOT / p)
    except Exception:
        return None


def set_configured_download_dir(folder: str | Path | None) -> bool:
    """Persist a custom download folder (or pass None to reset to default)."""
    if folder is None or not str(folder).strip():
        return save_app_settings({"download_dir": ""})
    resolved = Path(folder).expanduser().resolve()
    return save_app_settings({"download_dir": str(resolved)})


def _download_fallback_candidates() -> list[Path]:
    home = Path.home()
    return list(dict.fromkeys([
        home / "Music" / DEFAULT_DOWNLOADS_FOLDER_NAME,
        home / "Downloads" / DEFAULT_DOWNLOADS_FOLDER_NAME,
        ensure_user_data_dir() / DEFAULT_DOWNLOADS_FOLDER_NAME,
        Path(tempfile.gettempdir()) / DEFAULT_DOWNLOADS_FOLDER_NAME,
    ]))


def resolve_download_dir(override: str | Path | None = None) -> tuple[Path, str | None]:
    """Resolve and verify a writable download folder.

    Never uses ``os.getcwd()``. Checks ``override`` (if supplied), then saved user
    preference, then ``PROJECT_ROOT / 'SpotiTool Downloads'``. If the preferred folder
    is not writable, falls back to ``~/Music/SpotiTool Downloads`` or
    ``~/Downloads/SpotiTool Downloads`` and returns a clear user-facing notice.
    """
    if override is not None and str(override).strip():
        cand = Path(override).expanduser()
        if not cand.is_absolute():
            cand = PROJECT_ROOT / cand
        if _probe_dir_writable(cand):
            return cand, None
        primary_label = str(cand)
    else:
        custom = get_configured_download_dir()
        default_dir = get_default_download_dir()
        if custom is not None:
            if _probe_dir_writable(custom):
                return custom, None
            logger.warning("Configured download folder is not writable: %s", custom)
            if _probe_dir_writable(default_dir):
                notice = (
                    f"Saved download folder '{custom}' is not writable. "
                    f"Using default folder '{default_dir}' instead."
                )
                return default_dir, notice
            primary_label = str(custom)
        else:
            if _probe_dir_writable(default_dir):
                return default_dir, None
            logger.warning("Default download folder is not writable: %s", default_dir)
            primary_label = str(default_dir)

    for fb in _download_fallback_candidates():
        if _probe_dir_writable(fb):
            notice = (
                f"Folder '{primary_label}' is not writable. "
                f"Downloads will be saved to '{fb}' instead."
            )
            logger.warning(notice)
            return fb, notice

    raise PermissionError(
        f"Could not find a writable download folder (tried '{primary_label}', Music, and Downloads)."
    )


_STARTUP_DOWNLOAD_NOTICE: str | None = None


def check_startup_paths() -> tuple[Path, str | None]:
    """Verify runtime data and download folders are writable at startup."""
    global _STARTUP_DOWNLOAD_NOTICE
    ensure_user_data_dir()
    dl_dir, notice = resolve_download_dir()
    _STARTUP_DOWNLOAD_NOTICE = notice
    return dl_dir, notice


def get_startup_download_notice() -> str | None:
    return _STARTUP_DOWNLOAD_NOTICE


# ── Per-user paths ───────────────────────────────────────────────────────────

def _safe_user_slug(username: str) -> str:
    slug = re.sub(r"[^a-z0-9._-]+", "_", username.strip().lower()).strip("._-")
    return slug or "default"


def get_cache_path(username: str | None = None) -> Path:
    """Return the Spotify token cache path, scoped per local account when given."""
    base = USER_DATA_DIR
    if not username or not username.strip():
        return base / ".spotify_cache"
    return base / f".spotify_cache_{_safe_user_slug(username)}"


def get_recent_songs_path(username: str | None = None) -> Path:
    """Return the recent-songs JSON path, scoped per local account when given."""
    base = USER_DATA_DIR
    if not username or not username.strip():
        return base / "recent_songs.json"
    return base / f"recent_songs_{_safe_user_slug(username)}.json"


# ── Spotify Credentials (anchored to app/project dirs, never cwd) ────────────

def _strip_env_value(raw_value: str) -> str:
    value = raw_value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()
    return value


def _load_dotenv_if_present() -> None:
    """Load KEY=VALUE pairs from a .env file anchored to app/project directories."""
    extra = [BASE_DIR.parent / ".env"] if getattr(sys, "frozen", False) else []
    candidates = list(dict.fromkeys([
        BASE_DIR / ".env",
        PROJECT_ROOT / ".env",
        USER_DATA_DIR / ".env",
        *extra,
    ]))
    for env_file in candidates:
        if not env_file.is_file():
            continue
        try:
            for raw_line in env_file.read_text(encoding="utf-8-sig").splitlines():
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
    """Ordered candidate locations for spotify_credentials.json (never cwd)."""
    extra = [BASE_DIR.parent / "spotify_credentials.json"] if getattr(sys, "frozen", False) else []
    return list(dict.fromkeys([
        PROJECT_ROOT / "spotify_credentials.json",
        BASE_DIR / "spotify_credentials.json",
        USER_DATA_DIR / "spotify_credentials.json",
        *extra,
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
                data = json.loads(cred_file.read_text(encoding="utf-8-sig"))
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
