"""
KAZHUDHAI CLUB — config.py
Application configuration for production and local development.
"""
import os
import secrets
import sys

class Config:
    # ── Security & Secret Key ──
    # Reads SECRET_KEY from environment. If unset, generates a cryptographically
    # secure random key per instance to prevent predictable secret vulnerabilities.
    _env_secret = os.environ.get('SECRET_KEY')
    SECRET_KEY = _env_secret if _env_secret else secrets.token_hex(32)

    # ── Environment & Debug Mode ──
    # Defaults to False in production for safety unless explicitly enabled.
    DEBUG = os.environ.get('DEBUG', 'false').lower() in ('true', '1', 'yes')

    # ── Hosting Platform Port Binding ──
    PORT = int(os.environ.get('PORT', 5000))

    # ── Database: SQLite for development, PostgreSQL for cloud deployment ──
    _raw_db_url = os.environ.get('DATABASE_URL')
    if _raw_db_url and _raw_db_url.startswith('postgres://'):
        # Fix legacy Heroku/Render dialect scheme
        _raw_db_url = _raw_db_url.replace('postgres://', 'postgresql://', 1)

    DB_PATH = os.environ.get('DB_PATH', 'kazhudhai.db')
    DATABASE_URL = _raw_db_url
    SQLALCHEMY_DATABASE_URI = _raw_db_url or f'sqlite:///{DB_PATH}'
    IS_POSTGRES = bool(_raw_db_url and _raw_db_url.startswith('postgresql://'))

    # ── SocketIO Async Worker Mode ──
    # Modern Flask-SocketIO uses 'threading' powered by 'simple-websocket'
    # which works seamlessly across Gunicorn gthread workers on Linux (Render)
    # and local development on Windows without monkey-patching or C-extension issues.
    _env_async = os.environ.get('SOCKETIO_ASYNC_MODE')
    if _env_async:
        ASYNC_MODE = _env_async
    else:
        ASYNC_MODE = 'threading'

    # ── Game Engine Constraints ──
    MIN_PLAYERS = 2
    MAX_PLAYERS = 10
    MIN_DECKS   = 1
    MAX_DECKS   = 6

    # ── Platform Chat Control Preparation (CrazyGames Phase 1) ──
    # Defaults to False so existing website & Android TWA retain full chat.
    # Set CRAZYGAMES_CHAT_DISABLED=true (or CHAT_DISABLED=true) on a dedicated
    # server deployment or as a kill-switch to enforce server-side chat disable.
    CHAT_DISABLED = (
        os.environ.get('CRAZYGAMES_CHAT_DISABLED', '').lower() in ('true', '1', 'yes')
        or os.environ.get('CHAT_DISABLED', '').lower() in ('true', '1', 'yes')
    )

    # ── CrazyGames Phase 3: Server-Side Platform Verification & Security ──
    CRAZYGAMES_GAME_ID = os.environ.get('CRAZYGAMES_GAME_ID', '').strip()
    CRAZYGAMES_PUBLIC_KEY_URL = 'https://sdk.crazygames.com/publicKey.json'
    # Optional — only enforced if explicitly set (official docs do not mandate iss/aud)
    CRAZYGAMES_EXPECTED_ISSUER = os.environ.get('CRAZYGAMES_EXPECTED_ISSUER', '').strip()
    CRAZYGAMES_EXPECTED_AUDIENCE = os.environ.get('CRAZYGAMES_EXPECTED_AUDIENCE', '').strip()
    # Optional kill-switch for voice chat on CrazyGames-dedicated deployments (default False)
    CRAZYGAMES_VOICE_DISABLED = (
        os.environ.get('CRAZYGAMES_VOICE_DISABLED', '').lower() in ('true', '1', 'yes')
    )
    # Optional comma-separated explicit origins (wildcards rejected in security/origins.py)
    ALLOWED_ORIGINS = os.environ.get('ALLOWED_ORIGINS', '').strip()
