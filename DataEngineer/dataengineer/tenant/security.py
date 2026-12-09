"""Password and login-token primitives for the tenant system.

- Passwords are stored as bcrypt hashes (salted, adaptive); never plain text or MD5.
- Login tokens are 32 random bytes (``secrets``); MySQL stores only their SHA-256,
  so a dump of ``login_tokens`` cannot be used to sign in.
"""

import hashlib
import hmac
import re
import secrets
import threading
from typing import Optional

import bcrypt

USERNAME_MIN, USERNAME_MAX = 3, 32
PASSWORD_MIN, PASSWORD_MAX = 8, 64  # bcrypt only uses the first 72 bytes; cap well below it

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

# Used for a dummy verification when the username does not exist, so that
# "unknown user" and "wrong password" take the same amount of time.
# Built on first use to keep module import cheap.
_dummy_hash: Optional[bytes] = None
_dummy_lock = threading.Lock()


def validate_username(username: str) -> Optional[str]:
    """Return a Chinese error message when the username is invalid, else ``None``."""
    if not isinstance(username, str) or not (USERNAME_MIN <= len(username) <= USERNAME_MAX):
        return f"用户名长度需在 {USERNAME_MIN}～{USERNAME_MAX} 个字符之间"
    if not _USERNAME_RE.match(username):
        return "用户名只能包含字母、数字、下划线、点和横线"
    return None


def validate_password(password: str) -> Optional[str]:
    """Return a Chinese error message when the password is invalid, else ``None``."""
    if not isinstance(password, str) or not (PASSWORD_MIN <= len(password) <= PASSWORD_MAX):
        return f"密码长度需在 {PASSWORD_MIN}～{PASSWORD_MAX} 个字符之间"
    return None


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        return False


def dummy_verify() -> None:
    """Burn the same CPU time as a real password check (timing equalisation)."""
    global _dummy_hash
    if _dummy_hash is None:
        with _dummy_lock:
            if _dummy_hash is None:
                _dummy_hash = bcrypt.hashpw(b"dummy-password-for-timing", bcrypt.gensalt(rounds=12))
    bcrypt.checkpw(b"dummy-password-for-timing", _dummy_hash)


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_matches(token: str, token_hash: str) -> bool:
    return hmac.compare_digest(hash_token(token), token_hash)
