"""
KAZHUDHAI CLUB — security/crazygames_auth.py
Server-side CrazyGames SDK v3 user-token (JWT) verification.

Official specification (docs.crazygames.com):
- Client obtains a short-lived (1h) JWT via `window.CrazyGames.SDK.user.getUserToken()`.
- Server fetches CrazyGames' RSA public key from:
      https://sdk.crazygames.com/publicKey.json
- Token algorithm MUST be strictly RS256 (rejects 'none', 'HS256', etc.).
- Token `exp` (expiration) MUST be verified and in the future.
- Token `gameId` claim MUST match the server's configured CRAZYGAMES_GAME_ID
  to prevent cross-game token replay/spoofing.
- Official claims: userId, gameId, username, profilePictureUrl, iat, exp.
- Note on `iss` / `aud`: CrazyGames docs do not mandate issuer/audience claims.
  If CRAZYGAMES_EXPECTED_ISSUER or CRAZYGAMES_EXPECTED_AUDIENCE env vars are
  explicitly configured, they are verified as well; otherwise none are invented.

Security guarantees:
- Fails CLOSED when PyJWT / cryptography are unavailable (never falls back to
  unsigned decoding or verify_signature=False).
- Never logs raw JWT tokens, signatures, or sensitive credentials.
- Never trusts client-supplied userId, username, platform, or disableChat flags.
- Supports dynamic key rotation: retries once with a forced public-key refresh
  if signature verification fails against a cached key.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import threading
import time
from typing import Callable
import urllib.error
import urllib.request

from config import Config

try:
    import jwt as _pyjwt  # type: ignore[import-not-found]
    HAS_PYJWT = True
except ImportError:
    _pyjwt = None
    HAS_PYJWT = False

DEFAULT_PUBLIC_KEY_URL = 'https://sdk.crazygames.com/publicKey.json'
ALLOWED_ALGORITHMS = ('RS256',)
PUBLIC_KEY_CACHE_TTL_SECONDS = 3600.0
MIN_KEY_REFRESH_COOLDOWN_SECONDS = 60.0
MAX_PUBLIC_KEY_RESPONSE_BYTES = 65536
DEFAULT_CLOCK_SKEW_SECONDS = 30
MAX_FUTURE_IAT_SKEW_SECONDS = 300
MAX_TOKEN_LENGTH = 8192
MAX_USERNAME_LENGTH = 64
MAX_USER_ID_LENGTH = 128


@dataclass(frozen=True)
class VerifiedCrazyGamesUser:
    user_id: str
    game_id: str
    username: str
    profile_picture_url: str | None
    expires_at: int


@dataclass(frozen=True)
class TokenVerificationResult:
    ok: bool
    user: VerifiedCrazyGamesUser | None = None
    error_code: str | None = None
    message: str = ''


def _decode_jwt_header_unverified(token: str) -> dict | None:
    """Safely inspect ONLY the JWT header segment to reject non-RS256 tokens early."""
    parts = token.split('.')
    if len(parts) != 3 or not all(parts):
        return None
    header_b64 = parts[0]
    pad = '=' * (-len(header_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode((header_b64 + pad).encode('ascii'))
        header = json.loads(raw.decode('utf-8'))
        return header if isinstance(header, dict) else None
    except (ValueError, UnicodeDecodeError):
        return None


def _sanitize_username(raw_name) -> str:
    """Remove control characters and enforce safe length on verified username."""
    if not isinstance(raw_name, str):
        return 'CrazyGamesPlayer'
    cleaned = ''.join(ch for ch in raw_name if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not cleaned:
        return 'CrazyGamesPlayer'
    return cleaned[:MAX_USERNAME_LENGTH]


def _extract_public_key_pem(payload) -> str | None:
    """
    Extract PEM RSA public key from CrazyGames publicKey.json payload.
    Handles standard `{"publicKey": "-----BEGIN PUBLIC KEY-----..."}` as well
    as raw PEM string defensively.
    """
    if isinstance(payload, str) and 'BEGIN PUBLIC KEY' in payload:
        return payload.strip()
    if isinstance(payload, dict):
        key = payload.get('publicKey')
        if isinstance(key, str) and 'BEGIN PUBLIC KEY' in key:
            return key.strip()
    return None


def fetch_crazygames_public_key(url: str = DEFAULT_PUBLIC_KEY_URL, timeout: float = 5.0) -> str:
    """
    Fetch CrazyGames' official RSA public key via HTTPS using stdlib urllib.
    Enforces a 64 KB response cap, JSON Content-Type validation, and PEM extraction.
    """
    if not url.startswith('https://'):
        raise ValueError('Public key URL must use HTTPS')
    req = urllib.request.Request(
        url,
        headers={'Accept': 'application/json', 'User-Agent': 'KazhudhaiClub-Server/1.0'},
        method='GET',
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        content_type = ''
        if getattr(resp, 'headers', None) is not None:
            content_type = str(resp.headers.get('Content-Type', '')).lower()
        if content_type and 'json' not in content_type:
            raise ValueError('Unexpected publicKey response content type')
        raw_bytes = resp.read(MAX_PUBLIC_KEY_RESPONSE_BYTES + 1)
    if len(raw_bytes) > MAX_PUBLIC_KEY_RESPONSE_BYTES:
        raise ValueError('publicKey response exceeds maximum allowed size')
    parsed = json.loads(raw_bytes.decode('utf-8'))
    if not isinstance(parsed, (dict, str)):
        raise ValueError('Invalid publicKey.json structure')
    pem = _extract_public_key_pem(parsed)
    if not pem:
        raise ValueError('Invalid publicKey.json payload')
    return pem


class CrazyGamesTokenVerifier:
    """
    Thread-safe verifier for official CrazyGames SDK v3 user JWT tokens.
    """

    def __init__(
        self,
        expected_game_id: str | None = None,
        public_key_url: str = DEFAULT_PUBLIC_KEY_URL,
        expected_issuer: str | None = None,
        expected_audience: str | None = None,
        cache_ttl_seconds: float = PUBLIC_KEY_CACHE_TTL_SECONDS,
        min_refresh_cooldown_seconds: float = MIN_KEY_REFRESH_COOLDOWN_SECONDS,
        key_fetcher: Callable[[str], str] | None = None,
        jwt_decoder: Callable[..., dict] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self._explicit_game_id = expected_game_id
        self._public_key_url = public_key_url
        self._explicit_issuer = expected_issuer
        self._explicit_audience = expected_audience
        self._cache_ttl = max(60.0, float(cache_ttl_seconds))
        self._min_refresh_cooldown = max(1.0, float(min_refresh_cooldown_seconds))
        self._key_fetcher = key_fetcher or fetch_crazygames_public_key
        self._jwt_decoder = jwt_decoder
        self._clock = clock

        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._cached_key: str | None = None
        self._cached_at: float = 0.0
        self._last_force_refresh_at: float = 0.0

    def _get_expected_game_id(self) -> str:
        if self._explicit_game_id is not None:
            return str(self._explicit_game_id).strip()
        return str(getattr(Config, 'CRAZYGAMES_GAME_ID', '') or '').strip()

    def _get_expected_issuer(self) -> str:
        if self._explicit_issuer is not None:
            return str(self._explicit_issuer).strip()
        return str(getattr(Config, 'CRAZYGAMES_EXPECTED_ISSUER', '') or '').strip()

    def _get_expected_audience(self) -> str:
        if self._explicit_audience is not None:
            return str(self._explicit_audience).strip()
        return str(getattr(Config, 'CRAZYGAMES_EXPECTED_AUDIENCE', '') or '').strip()

    def _get_public_key(self, force_refresh: bool = False) -> str:
        now = self._clock()
        with self._lock:
            cache_valid = bool(self._cached_key and (now - self._cached_at) < self._cache_ttl)
            if not force_refresh and cache_valid:
                return self._cached_key
            if (
                force_refresh
                and self._cached_key
                and self._last_force_refresh_at > 0
                and (now - self._last_force_refresh_at) < self._min_refresh_cooldown
            ):
                # Enforce minimum cooldown against forced-refresh DoS amplification
                return self._cached_key

        # Serialize outbound refreshes so concurrent forged requests cause at most 1 fetch
        with self._refresh_lock:
            now = self._clock()
            with self._lock:
                cache_valid = bool(self._cached_key and (now - self._cached_at) < self._cache_ttl)
                if not force_refresh and cache_valid:
                    return self._cached_key
                if (
                    force_refresh
                    and self._cached_key
                    and self._last_force_refresh_at > 0
                    and (now - self._last_force_refresh_at) < self._min_refresh_cooldown
                ):
                    return self._cached_key
                if force_refresh:
                    self._last_force_refresh_at = now

            fetched = self._key_fetcher(self._public_key_url)
            pem = _extract_public_key_pem(fetched)
            if not pem:
                raise ValueError('Fetched key is not a valid PEM public key')

            with self._lock:
                self._cached_key = pem
                self._cached_at = now
            return pem

    def _decode_with_rs256(self, token: str, public_key_pem: str) -> dict:
        issuer = self._get_expected_issuer() or None
        audience = self._get_expected_audience() or None

        if self._jwt_decoder is not None:
            return self._jwt_decoder(
                token,
                public_key_pem,
                algorithms=list(ALLOWED_ALGORITHMS),
                issuer=issuer,
                audience=audience,
            )

        if not HAS_PYJWT or _pyjwt is None:
            raise RuntimeError('verifier_unavailable')

        kwargs: dict = {
            'algorithms': list(ALLOWED_ALGORITHMS),
            'leeway': DEFAULT_CLOCK_SKEW_SECONDS,
            'options': {
                'verify_signature': True,
                'verify_exp': True,
                'verify_iat': True,
                'verify_iss': bool(issuer),
                'verify_aud': bool(audience),
                'require': ['exp', 'gameId', 'userId'],
            },
        }
        if issuer:
            kwargs['issuer'] = issuer
        if audience:
            kwargs['audience'] = audience
        return _pyjwt.decode(token, public_key_pem, **kwargs)

    def _validate_claims(self, claims: dict, expected_game_id: str) -> TokenVerificationResult:
        if not isinstance(claims, dict):
            return TokenVerificationResult(False, error_code='invalid_claims', message='Invalid token claims.')

        now = self._clock()

        exp = claims.get('exp')
        if not isinstance(exp, (int, float)) or isinstance(exp, bool):
            return TokenVerificationResult(False, error_code='missing_exp', message='Token expiration missing.')
        if exp + DEFAULT_CLOCK_SKEW_SECONDS <= now:
            return TokenVerificationResult(False, error_code='token_expired', message='CrazyGames session token has expired.')

        iat = claims.get('iat')
        if iat is not None:
            if not isinstance(iat, (int, float)) or isinstance(iat, bool) or iat > now + MAX_FUTURE_IAT_SKEW_SECONDS:
                return TokenVerificationResult(False, error_code='invalid_iat', message='Invalid token issue time.')

        token_game_id = claims.get('gameId')
        if not isinstance(token_game_id, str) or not token_game_id.strip():
            return TokenVerificationResult(False, error_code='missing_game_id', message='Token gameId claim missing.')
        if token_game_id.strip() != expected_game_id:
            return TokenVerificationResult(False, error_code='game_id_mismatch', message='Token does not belong to this game.')

        issuer = self._get_expected_issuer()
        if issuer and claims.get('iss') != issuer:
            return TokenVerificationResult(False, error_code='invalid_issuer', message='Token issuer mismatch.')

        audience = self._get_expected_audience()
        if audience:
            aud = claims.get('aud')
            if isinstance(aud, list):
                if audience not in aud:
                    return TokenVerificationResult(False, error_code='invalid_audience', message='Token audience mismatch.')
            elif aud != audience:
                return TokenVerificationResult(False, error_code='invalid_audience', message='Token audience mismatch.')

        user_id = claims.get('userId')
        if not isinstance(user_id, str) or not user_id.strip() or len(user_id.strip()) > MAX_USER_ID_LENGTH:
            return TokenVerificationResult(False, error_code='invalid_user_id', message='Invalid token userId claim.')

        pic = claims.get('profilePictureUrl')
        safe_pic = pic if (isinstance(pic, str) and pic.startswith('https://')) else None

        user = VerifiedCrazyGamesUser(
            user_id=user_id.strip(),
            game_id=token_game_id.strip(),
            username=_sanitize_username(claims.get('username')),
            profile_picture_url=safe_pic,
            expires_at=int(exp),
        )
        return TokenVerificationResult(True, user=user)

    def verify(self, token) -> TokenVerificationResult:
        """
        Verify a CrazyGames user JWT token. Never raises and never logs the token.
        """
        if not isinstance(token, str) or not token.strip():
            return TokenVerificationResult(False, error_code='missing_token', message='Authentication token is required.')

        clean_token = token.strip()
        if len(clean_token) > MAX_TOKEN_LENGTH:
            return TokenVerificationResult(False, error_code='malformed_token', message='Invalid token format.')

        # Strictly require RS256 in header BEFORE any key fetch or decode attempt
        header = _decode_jwt_header_unverified(clean_token)
        if not header or header.get('alg') != 'RS256':
            return TokenVerificationResult(False, error_code='unsupported_algorithm', message='Invalid token algorithm.')

        expected_game_id = self._get_expected_game_id()
        if not expected_game_id:
            return TokenVerificationResult(False, error_code='not_configured', message='CrazyGames verification is not configured on the server.')

        # Fail closed if no cryptographic RS256 decoder is available
        if self._jwt_decoder is None and (not HAS_PYJWT or _pyjwt is None):
            return TokenVerificationResult(
                False,
                error_code='verifier_unavailable',
                message='Server JWT verification dependency is not installed.',
            )

        # Fetch public key and decode; retry ONCE with forced key refresh on signature error
        last_error: Exception | None = None
        for attempt in range(2):
            force_refresh = attempt == 1
            try:
                pub_key = self._get_public_key(force_refresh=force_refresh)
            except (urllib.error.URLError, TimeoutError, ValueError, OSError):
                return TokenVerificationResult(
                    False,
                    error_code='public_key_unavailable',
                    message='Unable to retrieve CrazyGames verification key.',
                )

            try:
                claims = self._decode_with_rs256(clean_token, pub_key)
                return self._validate_claims(claims, expected_game_id)
            except RuntimeError:
                return TokenVerificationResult(
                    False,
                    error_code='verifier_unavailable',
                    message='Server JWT verification dependency is not installed.',
                )
            except Exception as exc:
                last_error = exc
                err_name = exc.__class__.__name__
                # Expired tokens won't become valid on key refresh
                if 'Expired' in err_name:
                    return TokenVerificationResult(False, error_code='token_expired', message='CrazyGames session token has expired.')
                # Retry once on possible key rotation
                if attempt == 0:
                    continue

        err_name = last_error.__class__.__name__ if last_error else ''
        if 'Expired' in err_name:
            return TokenVerificationResult(False, error_code='token_expired', message='CrazyGames session token has expired.')
        return TokenVerificationResult(False, error_code='invalid_token', message='Invalid CrazyGames authentication token.')


crazygames_token_verifier = CrazyGamesTokenVerifier()
