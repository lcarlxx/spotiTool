from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
from datetime import datetime, timezone

from . import config

_INITIAL_DATA_FILE = config.USER_DATA_DIR / 'user_data.json'
DATA_FILE = _INITIAL_DATA_FILE


def _data_file():
    """Return active user_data.json path, honoring monkeypatched DATA_FILE in tests."""
    if DATA_FILE != _INITIAL_DATA_FILE:
        return DATA_FILE
    return config.ensure_user_data_dir() / 'user_data.json'

HASH_ALGORITHM = 'sha256'
HASH_ITERATIONS = 200_000
MAX_HASH_ITERATIONS = 2_000_000
ALLOWED_ALGORITHMS = {'sha256', 'sha384', 'sha512'}
SALT_BYTES = 16

_FILE_LOCK = threading.RLock()


def _normalize_username(username: str) -> str:
    return (username or '').strip().lower()


def _resolve_key(users: dict[str, dict], username: str) -> str | None:
    """Match normalized username first, falling back to legacy mixed-case keys."""
    norm = _normalize_username(username)
    if not norm:
        return None
    if norm in users:
        return norm
    for existing in users:
        if existing.strip().lower() == norm:
            return existing
    return None


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        HASH_ALGORITHM,
        password.encode('utf-8'),
        salt,
        HASH_ITERATIONS,
    )
    return f'pbkdf2_{HASH_ALGORITHM}${HASH_ITERATIONS}${salt.hex()}${digest.hex()}'


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        if not isinstance(stored_hash, str):
            return False
        prefix, iter_str, salt_hex, digest_hex = stored_hash.split('$', 3)
        if not prefix.startswith('pbkdf2_'):
            return False
        algorithm = prefix.removeprefix('pbkdf2_')
        if algorithm not in ALLOWED_ALGORITHMS:
            return False
        iterations = int(iter_str)
        if iterations < 1 or iterations > MAX_HASH_ITERATIONS:
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        if not salt or not expected:
            return False
        candidate = hashlib.pbkdf2_hmac(
            algorithm,
            password.encode('utf-8'),
            salt,
            iterations,
        )
        return hmac.compare_digest(candidate, expected)
    except Exception:
        return False


def load_users() -> dict[str, dict]:
    with _FILE_LOCK:
        target = _data_file()
        if not target.exists():
            return {}
        try:
            data = json.loads(target.read_text(encoding='utf-8-sig'))
        except json.JSONDecodeError:
            try:
                backup_file = target.with_suffix('.json.bak')
                target.replace(backup_file)
            except OSError:
                pass
            return {}
        except OSError:
            return {}

        if not isinstance(data, dict):
            try:
                backup_file = target.with_suffix('.json.bak')
                target.replace(backup_file)
            except OSError:
                pass
            return {}
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}


def save_users(users: dict) -> bool:
    with _FILE_LOCK:
        try:
            target = _data_file()
            target.parent.mkdir(parents=True, exist_ok=True)
            temp_file = target.with_suffix('.json.tmp')
            temp_file.write_text(json.dumps(users, indent=4), encoding='utf-8')
            temp_file.replace(target)
            return True
        except Exception:
            return False


def register_user(username: str, password: str) -> tuple[bool, str]:
    norm_username = _normalize_username(username)
    if not norm_username:
        return False, 'Username cannot be blank.'
    if not password:
        return False, 'Password cannot be blank.'

    with _FILE_LOCK:
        users = load_users()
        if _resolve_key(users, norm_username) is not None:
            return False, 'Username already exists.'
        users[norm_username] = {
            'password_hash': _hash_password(password),
            'spotify_id': None,
            'remember_me': False,
        }
        return (
            (True, 'Account created!')
            if save_users(users)
            else (False, 'Could not save account. Check folder permissions.')
        )


def login_user(username: str, password: str) -> tuple[bool, str]:
    with _FILE_LOCK:
        users = load_users()
        key = _resolve_key(users, username)
        if key is None:
            return False, 'Username not found.'
        password_hash = users[key].get('password_hash')
        if not password_hash:
            return False, 'No password is configured for this account.'
        if _verify_password(password, password_hash):
            return True, 'Login successful.'
        return False, 'Incorrect password.'


def set_remember_me(username: str, enabled: bool) -> None:
    with _FILE_LOCK:
        users = load_users()
        key = _resolve_key(users, username)
        if key is None:
            return
        users[key]['remember_me'] = bool(enabled)
        if enabled:
            users[key]['last_logged_in'] = datetime.now(timezone.utc).isoformat()
        save_users(users)


def get_remembered_user() -> str | None:
    """Return the most recently used account that opted into Remember Me.

    Several accounts can be remembered at once; the newest login wins instead of
    whichever happens to come first in the file.
    """
    users = load_users()
    candidates = [
        (str(data.get('last_logged_in') or ''), _normalize_username(username))
        for username, data in users.items()
        if data.get('remember_me') and data.get('password_hash') and _normalize_username(username)
    ]
    if not candidates:
        return None
    return max(candidates)[1]


def clear_remember_me(username: str) -> None:
    with _FILE_LOCK:
        users = load_users()
        key = _resolve_key(users, username)
        if key is None:
            return
        users[key]['remember_me'] = False
        save_users(users)


def set_user_spotify_id(username: str, spotify_id: str | None) -> bool:
    with _FILE_LOCK:
        users = load_users()
        key = _resolve_key(users, username)
        if key is None:
            return False
        users[key]['spotify_id'] = spotify_id
        return save_users(users)


def get_user_spotify_id(username: str) -> str | None:
    users = load_users()
    key = _resolve_key(users, username)
    if key is None:
        return None
    val = users[key].get('spotify_id')
    return str(val) if val else None


def set_user_playlist(username: str, playlist_uri: str) -> bool:
    with _FILE_LOCK:
        users = load_users()
        key = _resolve_key(users, username)
        if key is None:
            return False
        users[key]['selected_playlist'] = playlist_uri
        return save_users(users)


def get_user_playlist(username: str) -> str | None:
    users = load_users()
    key = _resolve_key(users, username)
    if key is None:
        return None
    return users[key].get('selected_playlist')
