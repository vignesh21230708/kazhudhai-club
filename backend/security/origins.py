"""
KAZHUDHAI CLUB — security/origins.py
Centralized, strict origin allowlist for HTTP CORS and Socket.IO/WebSocket validation.

Allowed origins:
1. Official CrazyGames origins (verified from docs.crazygames.com sitelock docs):
   - https://crazygames.com
   - https://*.crazygames.com (portal, games, builds, *.game-files.crazygames.com)
   - https://*.crazygames.dev
   - https://*.1001games.com
   - capacitor://*.crazygames.com (official CrazyGames mobile app wrapper)
2. Standalone production website & Android TWA origin:
   - https://kazhudhai-club.onrender.com
3. Local development origins:
   - http(s)://localhost(:port) and http(s)://127.0.0.1(:port)
4. Optional explicit origins supplied via ALLOWED_ORIGINS env var (comma-separated).
   Wildcard '*' entries are strictly rejected to prevent accidental open CORS.
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlparse

from config import Config

PRODUCTION_ORIGINS: tuple[str, ...] = (
    'https://kazhudhai-club.onrender.com',
)

CRAZYGAMES_EXACT_ORIGINS: frozenset[str] = frozenset({
    'https://crazygames.com',
})

# Strict subdomain regexes — prevent suffix tricks like https://crazygames.com.evil.example
_CRAZYGAMES_ORIGIN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'^https://([a-z0-9-]+\.)+crazygames\.com$', re.IGNORECASE),
    re.compile(r'^https://([a-z0-9-]+\.)+crazygames\.dev$', re.IGNORECASE),
    re.compile(r'^https://([a-z0-9-]+\.)+1001games\.com$', re.IGNORECASE),
    re.compile(r'^capacitor://([a-z0-9-]+\.)*crazygames\.com$', re.IGNORECASE),
)

# Local dev origin matcher — port range strictly validated in [1, 65535]
_LOCAL_ORIGIN_PORT_RE = re.compile(
    r'^https?://(localhost|127\.0\.0\.1)(?::(\d{1,5}))?$',
    re.IGNORECASE,
)

# Exact safe regex for Flask-CORS when local dev mode is enabled (ports 1–65535)
_LOCAL_ORIGIN_CORS_PATTERN = re.compile(
    r'^https?://(localhost|127\.0\.0\.1)(?::(?:[1-9]\d{0,3}|[1-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5]))?$',
    re.IGNORECASE,
)


def is_local_dev_allowed() -> bool:
    """Allow localhost/127.0.0.1 origins ONLY in DEBUG mode or explicit ALLOW_LOCAL_ORIGINS=true."""
    if getattr(Config, 'DEBUG', False):
        return True
    return os.environ.get('ALLOW_LOCAL_ORIGINS', '').lower() in ('true', '1', 'yes')


def normalize_origin(origin: str | None) -> str:
    """Normalize an Origin header value safely (returns '' if invalid)."""
    if not origin or not isinstance(origin, str):
        return ''
    cleaned = origin.strip().rstrip('/')
    if not cleaned or cleaned.lower() == 'null':
        return ''
    return cleaned


def _parse_extra_allowed_origins(raw_env: str | None = None) -> tuple[str, ...]:
    """
    Parse explicit extra origins from ALLOWED_ORIGINS env var.
    Rejects '*' wildcards, path/query fragments, and non-http(s)/capacitor schemes.
    """
    raw = os.environ.get('ALLOWED_ORIGINS', '') if raw_env is None else raw_env
    if not raw or not raw.strip():
        return ()

    valid: list[str] = []
    for item in raw.split(','):
        candidate = normalize_origin(item)
        if not candidate or candidate == '*' or '*' in candidate:
            continue
        parsed = urlparse(candidate)
        if parsed.scheme.lower() not in ('https', 'http', 'capacitor'):
            continue
        if not parsed.hostname or parsed.path or parsed.query or parsed.fragment:
            continue
        valid.append(candidate)
    return tuple(dict.fromkeys(valid))


def is_crazygames_origin(origin: str | None) -> bool:
    """Return True strictly when `origin` matches an official CrazyGames origin."""
    normalized = normalize_origin(origin)
    if not normalized:
        return False
    if normalized.lower() in CRAZYGAMES_EXACT_ORIGINS:
        return True
    return any(p.match(normalized) for p in _CRAZYGAMES_ORIGIN_PATTERNS)


def is_local_dev_origin(origin: str | None) -> bool:
    """Return True strictly for http(s)://localhost or http(s)://127.0.0.1 with valid port 1–65535."""
    normalized = normalize_origin(origin)
    if not normalized:
        return False
    match = _LOCAL_ORIGIN_PORT_RE.match(normalized)
    if not match:
        return False
    port_str = match.group(2)
    if port_str is not None:
        port = int(port_str)
        if port < 1 or port > 65535:
            return False
    return True


def is_allowed_origin(
    origin: str | None,
    extra_origins_env: str | None = None,
    allow_local_dev: bool | None = None,
) -> bool:
    """Return True only for verified CrazyGames, production, explicit ALLOWED_ORIGINS, or dev localhost."""
    normalized = normalize_origin(origin)
    if not normalized:
        return False

    lower = normalized.lower()
    if lower in {o.lower() for o in PRODUCTION_ORIGINS}:
        return True
    if is_crazygames_origin(normalized):
        return True

    local_ok = is_local_dev_allowed() if allow_local_dev is None else bool(allow_local_dev)
    if local_ok and is_local_dev_origin(normalized):
        return True

    extras = _parse_extra_allowed_origins(extra_origins_env)
    if lower in {o.lower() for o in extras}:
        return True

    return False


def get_flask_cors_origins() -> list[re.Pattern[str] | str]:
    """
    Origin list for flask_cors.CORS(..., supports_credentials=False).
    Flask-CORS matches both exact strings and compiled regex patterns.
    Localhost origins are included ONLY when DEBUG=True or ALLOW_LOCAL_ORIGINS=true.
    """
    patterns: list[re.Pattern[str] | str] = [
        *PRODUCTION_ORIGINS,
        *CRAZYGAMES_EXACT_ORIGINS,
        *_CRAZYGAMES_ORIGIN_PATTERNS,
        *_parse_extra_allowed_origins(),
    ]
    if is_local_dev_allowed():
        patterns.append(_LOCAL_ORIGIN_CORS_PATTERN)
    return patterns


def socketio_cors_validator(origin: str) -> bool:
    """Callable origin validator compatible with python-socketio / python-engineio."""
    return is_allowed_origin(origin)
