"""Single-user login: PBKDF2 password hash in the settings table, signed session cookie."""

import hashlib
import hmac
import secrets
import threading
import time

from . import config, settings

_ITERATIONS = 600_000  # OWASP 2023 recommendation for PBKDF2-HMAC-SHA256
_MAX_FAILURES = 5
_LOCKOUT_S = 15 * 60

_failures: dict[str, list[float]] = {}
_failures_lock = threading.Lock()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), _ITERATIONS).hex()
    return f"pbkdf2_sha256${_ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt, digest = stored.split("$")
    except ValueError:
        return False
    if algorithm != "pbkdf2_sha256":
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations)).hex()
    return hmac.compare_digest(candidate, digest)


def user_exists() -> bool:
    return bool(settings.get_internal("_auth_user"))


def username() -> str:
    return settings.get_internal("_auth_user", "")


def set_credentials(user: str, password: str):
    settings.set_internal("_auth_user", user.strip())
    settings.set_internal("_auth_hash", hash_password(password))
    # Rotating the session version logs out every other browser.
    settings.set_internal("_auth_session_version", secrets.token_hex(8))


def session_version() -> str:
    return settings.get_internal("_auth_session_version", "")


def check_login(user: str, password: str) -> bool:
    stored_user = settings.get_internal("_auth_user", "")
    stored_hash = settings.get_internal("_auth_hash", "")
    # Always run the hash so response time does not reveal whether the user exists.
    ok = verify_password(password, stored_hash or hash_password("x"))
    return ok and hmac.compare_digest(user.strip(), stored_user)


def locked_out(client_ip: str) -> int:
    """Seconds until ``client_ip`` may try again; 0 if not locked."""
    now = time.time()
    with _failures_lock:
        recent = [t for t in _failures.get(client_ip, []) if now - t < _LOCKOUT_S]
        _failures[client_ip] = recent
        if len(recent) >= _MAX_FAILURES:
            return int(_LOCKOUT_S - (now - recent[0])) + 1
    return 0


def record_failure(client_ip: str):
    with _failures_lock:
        _failures.setdefault(client_ip, []).append(time.time())


def clear_failures(client_ip: str):
    with _failures_lock:
        _failures.pop(client_ip, None)


def session_secret() -> str:
    path = config.SESSION_SECRET_FILE
    if path.is_file():
        return path.read_text().strip()
    secret = secrets.token_hex(32)
    path.write_text(secret)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return secret
