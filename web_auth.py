"""Authentication, SQLite persistence, rate limiting, and activity logging for FAA Plate Enhancer Web UI."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, Optional, Set, Tuple

APP_VERSION = "2.0.0"
TERMS_VERSION = "2026-12-04"
TERMS_LAST_UPDATED = "December 4, 2026"
PRIVACY_VERSION = "2026-12-04"
PRIVACY_LAST_UPDATED = "December 4, 2026"

SESSION_COOKIE_NAME = "faa_plates_session"
SESSION_REMEMBER_SECONDS = 30 * 24 * 3600  # 30 days
SESSION_SHORT_SECONDS = 24 * 3600  # 24 hours

VALID_FEEDBACK_CATEGORIES = {"general", "feature", "bug", "support"}

_EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_AIRPORT_REGEX = re.compile(r"^[A-Za-z0-9]{3,4}$")
_PW_SPECIAL_REGEX = re.compile(r"[!@#$%^&*()_+\-=\[\]{};':\"\\|,.<>\/?]")

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_SCRYPT_DKLEN = 32

_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: Set[str] = set()

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: Dict[Tuple[str, str], list[float]] = {}

_SECRET_LOCK = threading.Lock()
_LOGGER_LOCK = threading.Lock()

_SCANNER_PROBE_PREFIXES = (
    "/wp-admin",
    "/wp-login",
    "/wp-content",
    "/wp-includes",
    "/.env",
    "/.git",
    "/phpmyadmin",
    "/cgi-bin",
)


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def get_data_dir(base_dir: Path) -> Path:
    """Resolve the persistent data directory dynamically from `PLATES_DATA_DIR`."""
    raw = os.environ.get("PLATES_DATA_DIR", "").strip()
    target = Path(raw) if raw else (base_dir / "data")
    target.mkdir(parents=True, exist_ok=True)
    return target


def get_db_path(base_dir: Path) -> Path:
    """Return the SQLite database path inside the active data directory."""
    return get_data_dir(base_dir) / "plate_enhancer.db"


def cookie_secure_enabled() -> bool:
    """Return whether session cookies should set the `Secure` flag."""
    return os.environ.get("PLATES_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes")


def get_secret_key(data_dir: Path) -> bytes:
    """Return HMAC signing key from env or persisted `<data_dir>/.secret_key`."""
    env_key = (
        os.environ.get("PLATES_SECRET_KEY", "").strip()
        or os.environ.get("SECRET_KEY", "").strip()
    )
    if env_key:
        return env_key.encode("utf-8")

    key_file = data_dir / ".secret_key"
    with _SECRET_LOCK:
        if key_file.is_file():
            stored = key_file.read_text(encoding="utf-8").strip()
            if stored:
                return stored.encode("utf-8")
        generated = secrets.token_hex(32)
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(generated, encoding="utf-8")
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass
        return generated.encode("utf-8")


# ---------------------------------------------------------------------------
# Password Hashing & Signed Session Tokens
# ---------------------------------------------------------------------------
def hash_password(password: str) -> str:
    """Hash a password with scrypt using a 16-byte random salt."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt:{_SCRYPT_N}:{_SCRYPT_R}:{_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(stored_hash: str, password: str) -> bool:
    """Verify a plaintext password against a stored `scrypt` hash in constant time."""
    if not stored_hash or not password or not isinstance(stored_hash, str):
        return False
    try:
        scheme, salt_hex, dk_hex = stored_hash.split("$", 2)
        parts = scheme.split(":")
        if len(parts) != 4 or parts[0] != "scrypt":
            return False
        n_val, r_val, p_val = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(salt_hex)
        expected_dk = bytes.fromhex(dk_hex)
        computed = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n_val,
            r=r_val,
            p=p_val,
            maxmem=_SCRYPT_MAXMEM,
            dklen=len(expected_dk),
        )
        return hmac.compare_digest(computed, expected_dk)
    except Exception:
        return False


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def create_session_token(user_id: str, secret: bytes, remember_me: bool = True) -> str:
    """Create an HMAC-SHA256 signed base64url session token."""
    ttl = SESSION_REMEMBER_SECONDS if remember_me else SESSION_SHORT_SECONDS
    payload = {
        "uid": user_id,
        "exp": int(time.time()) + ttl,
        "rem": bool(remember_me),
    }
    raw_payload = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    encoded_payload = _b64url_encode(raw_payload)
    sig = hmac.new(secret, encoded_payload.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded_payload}.{_b64url_encode(sig)}"


def verify_session_token(token: str, secret: bytes) -> Optional[str]:
    """Verify signature and expiration of a session token, returning `user_id` or `None`."""
    if not token or not isinstance(token, str) or "." not in token:
        return None
    try:
        encoded_payload, encoded_sig = token.split(".", 1)
        expected_sig = hmac.new(secret, encoded_payload.encode("ascii"), hashlib.sha256).digest()
        provided_sig = _b64url_decode(encoded_sig)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        payload = json.loads(_b64url_decode(encoded_payload).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        uid = payload.get("uid")
        exp = int(payload.get("exp", 0))
        if not uid or not isinstance(uid, str) or exp < int(time.time()):
            return None
        return uid
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Input Validators
# ---------------------------------------------------------------------------
def validate_email_address(email: Any) -> Tuple[bool, str]:
    """Validate and normalize an email address."""
    if not email or not isinstance(email, str):
        return False, "Email address is required."
    clean = email.strip()
    if len(clean) > 254:
        return False, "Email address is too long."
    if not _EMAIL_REGEX.match(clean):
        return False, "Please enter a valid email address."
    return True, clean.lower()


def validate_password_strength(password: Any) -> Tuple[bool, Optional[str]]:
    """Enforce strong password complexity matching standard requirements."""
    if not password or not isinstance(password, str):
        return False, "Password is required."
    if len(password) < 8:
        return False, "Password must be at least 8 characters long."
    if not re.search(r"[A-Z]", password):
        return False, "Password must contain at least one uppercase letter (A-Z)."
    if not re.search(r"[a-z]", password):
        return False, "Password must contain at least one lowercase letter (a-z)."
    if not re.search(r"[0-9]", password):
        return False, "Password must contain at least one number (0-9)."
    if not _PW_SPECIAL_REGEX.search(password):
        return False, "Password must contain at least one special character (!@#$%^&* etc.)."
    return True, None


def validate_home_airport(raw: Any) -> Tuple[bool, str]:
    """Validate optional 3-4 character ICAO/FAA airport identifier."""
    if raw is None:
        return True, ""
    if not isinstance(raw, str):
        return False, "Home airport must be a 3-4 character airport identifier (e.g., E16, KSJC)."
    clean = raw.strip().upper()
    if not clean:
        return True, ""
    if not _AIRPORT_REGEX.match(clean):
        return False, "Home airport must be 3-4 letters or numbers (e.g., E16, KSJC)."
    return True, clean


# ---------------------------------------------------------------------------
# SQLite Persistence Layer
# ---------------------------------------------------------------------------
def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def ensure_db_initialized(db_path: Path) -> None:
    """Create schema tables and indexes idempotently for `db_path`."""
    resolved = str(db_path.resolve())
    with _INIT_LOCK:
        if resolved in _INITIALIZED_DBS and db_path.is_file():
            return
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with _connect(db_path) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    home_airport TEXT NOT NULL DEFAULT '',
                    password_hash TEXT NOT NULL,
                    terms_accepted_at TEXT,
                    terms_version TEXT,
                    created_at TEXT NOT NULL,
                    last_login_at TEXT
                );

                CREATE TABLE IF NOT EXISTS feedback (
                    id TEXT PRIMARY KEY,
                    user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
                    email TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'general',
                    message TEXT NOT NULL,
                    app_version TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_feedback_created
                    ON feedback(created_at DESC);

                CREATE TABLE IF NOT EXISTS download_logs (
                    id TEXT PRIMARY KEY,
                    user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
                    email TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    item_name TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_download_logs_user_created
                    ON download_logs(user_id, created_at DESC);
                """
            )
        _INITIALIZED_DBS.add(resolved)


def _row_to_user(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return {
        "id": row["id"],
        "email": row["email"],
        "displayName": row["display_name"] or "",
        "homeAirport": row["home_airport"] or "",
        "passwordHash": row["password_hash"],
        "termsAcceptedAt": row["terms_accepted_at"] or "",
        "termsVersion": row["terms_version"] or "",
        "createdAt": row["created_at"],
        "lastLoginAt": row["last_login_at"] or "",
    }


def public_user(user: Optional[Dict[str, Any]], is_admin: bool = False) -> Optional[Dict[str, Any]]:
    """Strip sensitive fields and return public user metadata."""
    if not user:
        return None
    return {
        "id": user["id"],
        "email": user["email"],
        "displayName": user.get("displayName") or "",
        "homeAirport": user.get("homeAirport") or "",
        "createdAt": user.get("createdAt") or "",
        "lastLoginAt": user.get("lastLoginAt") or "",
        "termsVersion": user.get("termsVersion") or "",
        "isAdmin": bool(is_admin),
    }


def create_user(
    db_path: Path,
    email: str,
    password_hash: str,
    display_name: str = "",
    home_airport: str = "",
    terms_version: str = TERMS_VERSION,
) -> Dict[str, Any]:
    ensure_db_initialized(db_path)
    now = _utc_now()
    user_id = str(uuid.uuid4())
    clean_email = email.strip().lower()
    clean_name = display_name.strip()[:80]
    clean_airport = home_airport.strip().upper()[:8]
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO users (
                id, email, display_name, home_airport, password_hash,
                terms_accepted_at, terms_version, created_at, last_login_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                clean_email,
                clean_name,
                clean_airport,
                password_hash,
                now,
                terms_version,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _row_to_user(row) or {}


def get_user_by_email(db_path: Path, email: str) -> Optional[Dict[str, Any]]:
    clean_email = (email or "").strip().lower()
    if not clean_email:
        return None
    ensure_db_initialized(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (clean_email,)).fetchone()
    return _row_to_user(row)


def get_user_by_id(db_path: Path, user_id: str) -> Optional[Dict[str, Any]]:
    if not user_id:
        return None
    ensure_db_initialized(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _row_to_user(row)


def touch_user_login(db_path: Path, user_id: str) -> None:
    ensure_db_initialized(db_path)
    now = _utc_now()
    with _connect(db_path) as conn:
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, user_id))


def update_user_profile(
    db_path: Path,
    user_id: str,
    display_name: str,
    home_airport: str,
) -> Optional[Dict[str, Any]]:
    ensure_db_initialized(db_path)
    clean_name = (display_name or "").strip()[:80]
    clean_airport = (home_airport or "").strip().upper()[:8]
    with _connect(db_path) as conn:
        cur = conn.execute(
            "UPDATE users SET display_name = ?, home_airport = ? WHERE id = ?",
            (clean_name, clean_airport, user_id),
        )
        if cur.rowcount == 0:
            return None
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _row_to_user(row)


def update_user_password(db_path: Path, user_id: str, password_hash: str) -> bool:
    ensure_db_initialized(db_path)
    with _connect(db_path) as conn:
        cur = conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (password_hash, user_id),
        )
    return cur.rowcount > 0


def delete_user_account(db_path: Path, user_id: str) -> bool:
    ensure_db_initialized(db_path)
    with _connect(db_path) as conn:
        cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return cur.rowcount > 0


def create_feedback(
    db_path: Path,
    user_id: Optional[str],
    email: str,
    category: str,
    message: str,
    app_version: str = APP_VERSION,
) -> Dict[str, Any]:
    ensure_db_initialized(db_path)
    now = _utc_now()
    fb_id = f"fb-{uuid.uuid4().hex[:12]}"
    clean_cat = (category or "general").strip().lower()
    if clean_cat not in VALID_FEEDBACK_CATEGORIES:
        clean_cat = "general"
    clean_msg = (message or "").strip()[:2000]
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO feedback (id, user_id, email, category, message, app_version, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (fb_id, user_id, email, clean_cat, clean_msg, app_version, now),
        )
    return {
        "id": fb_id,
        "userId": user_id,
        "email": email,
        "category": clean_cat,
        "message": clean_msg,
        "appVersion": app_version,
        "createdAt": now,
    }


def record_download(
    db_path: Path,
    user_id: Optional[str],
    email: str,
    kind: str,
    item_name: str,
) -> None:
    ensure_db_initialized(db_path)
    now = _utc_now()
    dl_id = f"dl-{uuid.uuid4().hex[:12]}"
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO download_logs (id, user_id, email, kind, item_name, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (dl_id, user_id, email, str(kind)[:32], str(item_name)[:200], now),
        )


def count_user_downloads(db_path: Path, user_id: str) -> int:
    ensure_db_initialized(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM download_logs WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return int(row["cnt"]) if row else 0


# ---------------------------------------------------------------------------
# Rate Limiting & Rotating Activity Logger
# ---------------------------------------------------------------------------
def is_rate_limited(bucket: str, key: str, max_requests: int, window_seconds: int) -> bool:
    """Sliding-window in-memory rate limiter (bypassed when DISABLE_RATE_LIMIT is truthy)."""
    if os.environ.get("DISABLE_RATE_LIMIT", "").strip().lower() in ("1", "true", "yes"):
        return False
    now = time.time()
    bucket_key = (bucket, key)
    with _RATE_LOCK:
        recent = [t for t in _RATE_BUCKETS.get(bucket_key, []) if now - t < window_seconds]
        if len(recent) >= max_requests:
            _RATE_BUCKETS[bucket_key] = recent
            return True
        recent.append(now)
        _RATE_BUCKETS[bucket_key] = recent
    return False


def reset_rate_limits() -> None:
    """Clear all in-memory rate-limit buckets (useful in tests)."""
    with _RATE_LOCK:
        _RATE_BUCKETS.clear()


def is_scanner_probe_path(path: str) -> bool:
    """Return True for common automated CMS/exploit scanner paths."""
    norm = (path or "").strip().lower()
    if not norm:
        return False
    return norm.endswith(".php") or any(norm.startswith(prefix) for prefix in _SCANNER_PROBE_PREFIXES)


def get_activity_logger(data_dir: Path) -> logging.Logger:
    """Create or reuse a rotating file logger bound to `<data_dir>/plate_enhancer.log`."""
    log_path = (data_dir / "plate_enhancer.log").resolve()
    logger_name = f"faa_plates.activity.{log_path}"
    with _LOGGER_LOCK:
        act_logger = logging.getLogger(logger_name)
        act_logger.setLevel(logging.INFO)
        act_logger.propagate = False
        has_handler = any(
            isinstance(h, RotatingFileHandler)
            and Path(getattr(h, "baseFilename", "")).resolve() == log_path
            for h in act_logger.handlers
        )
        if not has_handler:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                str(log_path),
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            handler.setFormatter(
                logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
            )
            act_logger.addHandler(handler)
        return act_logger
