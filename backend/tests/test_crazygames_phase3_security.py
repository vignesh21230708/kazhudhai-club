"""
KAZHUDHAI CLUB — test_crazygames_phase3_security.py
Comprehensive security & regression tests for CrazyGames Phase 3:
  1. Official CrazyGames RS256 user-token verification (valid, invalid, expired,
     forged, missing, alg:none, HS256 confusion, gameId mismatch, optional iss/aud,
     future iat, key rotation refresh, fail-closed when PyJWT unavailable, zero token logging).
  2. Socket.IO verify_crazygames_session handler & impersonation protection.
  3. Server-side chat & voice restriction enforcement (bypass-resistant against modified clients).
  4. Flask CORS, HTTP security headers, and Socket.IO/WebSocket origin allowlist validation.
  5. Multiplayer authorization, hidden-card privacy, and standalone web/TWA compatibility.
  6. Frontend VoiceClient respect for PlatformAdapter.isChatDisabled().
"""
import base64
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
BACKEND_DIR = ROOT_DIR / 'backend'
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app as app_module
from config import Config
from game_engine.room_manager import room_manager
from security.crazygames_auth import (
    CrazyGamesTokenVerifier,
    crazygames_token_verifier,
)
from security.origins import (
    is_allowed_origin,
    is_crazygames_origin,
    socketio_cors_validator,
)
from security.rate_limiter import chat_rate_limiter


FAKE_PEM = '-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA\n-----END PUBLIC KEY-----'
FAKE_PEM_ROTATED = '-----BEGIN PUBLIC KEY-----\nROTATEDKEYDATA\n-----END PUBLIC KEY-----'


def _make_jwt(header: dict, payload: dict, sig: str = 'valid_sig') -> str:
    def _b64(obj):
        raw = json.dumps(obj, separators=(',', ':')).encode('utf-8')
        return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')

    sig_b64 = base64.urlsafe_b64encode(sig.encode('utf-8')).decode('ascii').rstrip('=')
    return f'{_b64(header)}.{_b64(payload)}.{sig_b64}'


class _FakeExpiredError(Exception):
    pass


class TestCrazyGamesPhase3Security(unittest.TestCase):

    def setUp(self):
        self.flask_app = app_module.app
        self.socketio = app_module.socketio
        self.http_client = self.flask_app.test_client()
        room_manager.rooms.clear()
        chat_rate_limiter.reset()
        self.clients = []

    def tearDown(self):
        for c in self.clients:
            if c.is_connected():
                c.disconnect()
        room_manager.rooms.clear()
        chat_rate_limiter.reset()

    def _new_client(self, headers=None):
        c = self.socketio.test_client(self.flask_app, headers=headers)
        self.clients.append(c)
        return c

    # ── 1. Official CrazyGames Token Verification ──

    def test_01_valid_token_and_safe_identity_mapping(self):
        now = 1_700_000_000.0
        token = _make_jwt(
            {'alg': 'RS256', 'typ': 'JWT'},
            {
                'userId': 'cg_user_123',
                'gameId': 'game_999',
                'username': 'Alice\x00\x07',
                'profilePictureUrl': 'https://images.crazygames.com/userportal/avatars/16.png',
                'iat': int(now) - 10,
                'exp': int(now) + 3600,
            },
        )
        verifier = CrazyGamesTokenVerifier(
            expected_game_id='game_999',
            key_fetcher=lambda _url: FAKE_PEM,
            jwt_decoder=lambda _tok, _key, **_kw: {
                'userId': 'cg_user_123',
                'gameId': 'game_999',
                'username': 'Alice\x00\x07',
                'profilePictureUrl': 'https://images.crazygames.com/userportal/avatars/16.png',
                'iat': int(now) - 10,
                'exp': int(now) + 3600,
            },
            clock=lambda: now,
        )
        res = verifier.verify(token)
        self.assertTrue(res.ok)
        self.assertIsNotNone(res.user)
        self.assertEqual(res.user.user_id, 'cg_user_123')
        self.assertEqual(res.user.game_id, 'game_999')
        self.assertEqual(res.user.username, 'Alice')  # control chars stripped
        self.assertEqual(res.user.profile_picture_url, 'https://images.crazygames.com/userportal/avatars/16.png')

    def test_02_rejects_missing_malformed_and_unsupported_algorithms(self):
        verifier = CrazyGamesTokenVerifier(
            expected_game_id='game_999',
            key_fetcher=lambda _url: FAKE_PEM,
            jwt_decoder=lambda *_a, **_kw: {'userId': 'u1', 'gameId': 'game_999', 'exp': time.time() + 3600},
        )
        for bad in (None, '', '   ', 'not-a-jwt', 'a.b', 'a.b.c.d', 12345, 'x' * 9000):
            res = verifier.verify(bad)
            self.assertFalse(res.ok, f'Should reject {bad!r}')

        alg_none = _make_jwt({'alg': 'none'}, {'userId': 'u1', 'gameId': 'game_999', 'exp': time.time() + 3600})
        res_none = verifier.verify(alg_none)
        self.assertFalse(res_none.ok)
        self.assertEqual(res_none.error_code, 'unsupported_algorithm')

        alg_hs256 = _make_jwt({'alg': 'HS256'}, {'userId': 'u1', 'gameId': 'game_999', 'exp': time.time() + 3600})
        res_hs = verifier.verify(alg_hs256)
        self.assertFalse(res_hs.ok)
        self.assertEqual(res_hs.error_code, 'unsupported_algorithm')

    def test_03_rejects_expired_forged_wrong_game_id_and_future_iat(self):
        now = 1_700_000_000.0
        token = _make_jwt({'alg': 'RS256'}, {'sub': 'secret-token-body'})

        # Expired claim
        v_exp = CrazyGamesTokenVerifier(
            expected_game_id='game_999',
            key_fetcher=lambda _url: FAKE_PEM,
            jwt_decoder=lambda *_a, **_kw: {'userId': 'u1', 'gameId': 'game_999', 'exp': int(now) - 120},
            clock=lambda: now,
        )
        r_exp = v_exp.verify(token)
        self.assertFalse(r_exp.ok)
        self.assertEqual(r_exp.error_code, 'token_expired')
        self.assertNotIn(token, r_exp.message)

        # Decoder raises ExpiredSignatureError -> stops without redundant key refresh
        fetch_count = {'n': 0}

        def _counting_fetch(_url):
            fetch_count['n'] += 1
            return FAKE_PEM

        def _raise_expired(*_a, **_kw):
            raise _FakeExpiredError('expired')

        v_exp_err = CrazyGamesTokenVerifier(
            expected_game_id='game_999',
            key_fetcher=_counting_fetch,
            jwt_decoder=_raise_expired,
            clock=lambda: now,
        )
        r_exp2 = v_exp_err.verify(token)
        self.assertFalse(r_exp2.ok)
        self.assertEqual(r_exp2.error_code, 'token_expired')
        self.assertEqual(fetch_count['n'], 1)

        # Forged signature -> fails cleanly & never leaks token text
        v_forged = CrazyGamesTokenVerifier(
            expected_game_id='game_999',
            key_fetcher=lambda _url: FAKE_PEM,
            jwt_decoder=lambda *_a, **_kw: (_ for _ in ()).throw(ValueError(f'bad sig for {token}')),
            clock=lambda: now,
        )
        r_forged = v_forged.verify(token)
        self.assertFalse(r_forged.ok)
        self.assertEqual(r_forged.error_code, 'invalid_token')
        self.assertNotIn(token, r_forged.message)

        # Cross-game token replay (wrong gameId)
        v_game = CrazyGamesTokenVerifier(
            expected_game_id='game_999',
            key_fetcher=lambda _url: FAKE_PEM,
            jwt_decoder=lambda *_a, **_kw: {'userId': 'u1', 'gameId': 'OTHER_GAME', 'exp': int(now) + 3600},
            clock=lambda: now,
        )
        r_game = v_game.verify(token)
        self.assertFalse(r_game.ok)
        self.assertEqual(r_game.error_code, 'game_id_mismatch')

        # Future iat rejected
        v_iat = CrazyGamesTokenVerifier(
            expected_game_id='game_999',
            key_fetcher=lambda _url: FAKE_PEM,
            jwt_decoder=lambda *_a, **_kw: {
                'userId': 'u1',
                'gameId': 'game_999',
                'iat': int(now) + 600,
                'exp': int(now) + 3600,
            },
            clock=lambda: now,
        )
        r_iat = v_iat.verify(token)
        self.assertFalse(r_iat.ok)
        self.assertEqual(r_iat.error_code, 'invalid_iat')

    def test_04_key_rotation_refresh_and_optional_iss_aud(self):
        now = 1_700_000_000.0
        token = _make_jwt({'alg': 'RS256'}, {'userId': 'u1'})
        keys = [FAKE_PEM, FAKE_PEM_ROTATED]
        idx = {'i': 0}

        def _rotating_fetch(_url):
            val = keys[min(idx['i'], len(keys) - 1)]
            idx['i'] += 1
            return val

        def _decoder(_tok, pem, **_kw):
            if pem != FAKE_PEM_ROTATED:
                raise ValueError('old key rejected')
            return {
                'userId': 'u1',
                'gameId': 'game_999',
                'username': 'RotatedOk',
                'iss': 'https://expected.issuer',
                'aud': 'kazhudhai-club',
                'exp': int(now) + 3600,
            }

        v_ok = CrazyGamesTokenVerifier(
            expected_game_id='game_999',
            expected_issuer='https://expected.issuer',
            expected_audience='kazhudhai-club',
            key_fetcher=_rotating_fetch,
            jwt_decoder=_decoder,
            clock=lambda: now,
        )
        res = v_ok.verify(token)
        self.assertTrue(res.ok)
        self.assertEqual(res.user.username, 'RotatedOk')
        self.assertEqual(idx['i'], 2)

        # Wrong issuer fails when explicitly configured
        v_bad_iss = CrazyGamesTokenVerifier(
            expected_game_id='game_999',
            expected_issuer='https://other.issuer',
            key_fetcher=lambda _url: FAKE_PEM_ROTATED,
            jwt_decoder=_decoder,
            clock=lambda: now,
        )
        res_bad_iss = v_bad_iss.verify(token)
        self.assertFalse(res_bad_iss.ok)
        self.assertEqual(res_bad_iss.error_code, 'invalid_issuer')

    def test_05_fails_closed_when_pyjwt_absent_or_game_id_unconfigured(self):
        token = _make_jwt({'alg': 'RS256'}, {'userId': 'u1', 'gameId': 'game_999', 'exp': time.time() + 3600})
        v_no_game = CrazyGamesTokenVerifier(expected_game_id='')
        res_no_game = v_no_game.verify(token)
        self.assertFalse(res_no_game.ok)
        self.assertEqual(res_no_game.error_code, 'not_configured')

        with patch('security.crazygames_auth.HAS_PYJWT', False), patch('security.crazygames_auth._pyjwt', None):
            v_no_lib = CrazyGamesTokenVerifier(expected_game_id='game_999', key_fetcher=lambda _url: FAKE_PEM)
            res_no_lib = v_no_lib.verify(token)
            self.assertFalse(res_no_lib.ok)
            self.assertEqual(res_no_lib.error_code, 'verifier_unavailable')

    # ── 2. Socket.IO Platform Verification & Impersonation Protection ──

    def test_06_socketio_verify_session_ignores_client_spoofed_identity(self):
        c1 = self._new_client()
        token = _make_jwt({'alg': 'RS256'}, {'secret': 'do-not-leak'})

        # Forged token rejected and token not echoed
        with patch.object(crazygames_token_verifier, 'verify') as mock_verify:
            from security.crazygames_auth import TokenVerificationResult, VerifiedCrazyGamesUser
            mock_verify.return_value = TokenVerificationResult(False, error_code='invalid_token', message='Invalid CrazyGames authentication token.')
            bad_res = c1.emit('verify_crazygames_session', {
                'token': token,
                'userId': 'ADMIN_SPOOF',
                'username': 'FakeAdmin',
                'platform': 'crazygames',
            }, callback=True)
            self.assertFalse(bad_res['success'])
            self.assertFalse(bad_res['verified'])
            self.assertNotIn(token, json.dumps(bad_res))

            # Valid token binds server-verified user (ignores spoofed client userId/username)
            mock_verify.return_value = TokenVerificationResult(
                True,
                user=VerifiedCrazyGamesUser(
                    user_id='verified_cg_42',
                    game_id='game_999',
                    username='RealCGUser',
                    profile_picture_url=None,
                    expires_at=int(time.time()) + 3600,
                ),
            )
            ok_res = c1.emit('verify_crazygames_session', {
                'token': token,
                'userId': 'ADMIN_SPOOF',
                'username': 'FakeAdmin',
            }, callback=True)
            self.assertTrue(ok_res['success'])
            self.assertTrue(ok_res['verified'])
            self.assertEqual(ok_res['user']['user_id'], 'verified_cg_42')
            self.assertEqual(ok_res['user']['username'], 'RealCGUser')
            self.assertNotIn('ADMIN_SPOOF', json.dumps(ok_res))

    # ── 3. Server-Side Chat & Voice Restriction Enforcement ──

    def test_07_server_blocks_direct_chat_and_voice_when_restricted(self):
        c1, c2 = self._new_client(), self._new_client()
        r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': 1}, callback=True)
        code, id1 = r1['room_code'], r1['player_id']
        r2 = c2.emit('join_room', {'roomCode': code, 'playerName': 'Bob'}, callback=True)
        id2 = r2['player_id']

        room = room_manager.get_room(code)

        # Even if a modified client passes disableChat: False, server enforces CHAT_DISABLED
        with patch.object(Config, 'CHAT_DISABLED', True):
            res_lob = c1.emit('send_lobby_chat', {
                'roomCode': code, 'playerId': id1, 'message': 'Bypass attempt', 'disableChat': False,
            }, callback=True)
            self.assertFalse(res_lob['success'])
            self.assertIn('disabled', res_lob['message'].lower())

        # Normal standalone web/TWA room retains chat & voice
        self.assertTrue(c1.emit('send_lobby_chat', {'roomCode': code, 'playerId': id1, 'message': 'Hello!'}, callback=True)['success'])
        self.assertTrue(c1.emit('start_game', {'roomCode': code, 'playerId': id1}, callback=True)['success'])
        self.assertTrue(c1.emit('voice_join', {'roomCode': code, 'playerId': id1}, callback=True)['success'])

        # Room-level chat_disabled blocks BOTH in-match chat and voice_join/voice_signal
        room.chat_disabled = True
        self.assertFalse(c1.emit('send_chat_message', {
            'roomCode': code, 'playerId': id1, 'stage': 'in_match', 'message': 'Direct bypass', 'disableChat': False,
        }, callback=True)['success'])
        self.assertFalse(c2.emit('voice_join', {'roomCode': code, 'playerId': id2}, callback=True)['success'])
        self.assertFalse(c1.emit('voice_signal', {
            'roomCode': code, 'playerId': id1, 'targetPeerId': id2, 'signal': {'type': 'offer'},
        }, callback=True)['success'])

        # Global CRAZYGAMES_VOICE_DISABLED blocks voice even when text chat is allowed
        room.chat_disabled = False
        with patch.object(Config, 'CRAZYGAMES_VOICE_DISABLED', True):
            self.assertFalse(c2.emit('voice_join', {'roomCode': code, 'playerId': id2}, callback=True)['success'])
            self.assertTrue(c1.emit('send_chat_message', {
                'roomCode': code, 'playerId': id1, 'stage': 'in_match', 'message': 'Still chatting',
            }, callback=True)['success'])

    # ── 4. CORS & Socket.IO Origin Allowlist Validation ──

    def test_08_origin_allowlist_and_flask_cors_headers(self):
        allowed = [
            'https://crazygames.com',
            'https://www.crazygames.com',
            'https://games.crazygames.com',
            'https://builds.crazygames.com',
            'https://abc-123.game-files.crazygames.com',
            'https://preview.crazygames.dev',
            'https://www.1001games.com',
            'capacitor://app.crazygames.com',
            'https://kazhudhai-club.onrender.com',
        ]
        for origin in allowed:
            self.assertTrue(is_allowed_origin(origin, allow_local_dev=False), f'Expected allowed: {origin}')
            with patch.object(Config, 'DEBUG', False), patch.dict(os.environ, {'ALLOW_LOCAL_ORIGINS': ''}, clear=False):
                self.assertTrue(socketio_cors_validator(origin), f'Expected Socket.IO allowed: {origin}')

        # L-1: Localhost blocked in production, allowed ONLY in DEBUG or ALLOW_LOCAL_ORIGINS=true with valid port 1-65535
        self.assertFalse(is_allowed_origin('http://localhost:5000', allow_local_dev=False))
        self.assertFalse(is_allowed_origin('http://127.0.0.1:8080', allow_local_dev=False))
        self.assertTrue(is_allowed_origin('http://localhost:5000', allow_local_dev=True))
        self.assertTrue(is_allowed_origin('http://127.0.0.1:65535', allow_local_dev=True))
        self.assertFalse(is_allowed_origin('http://localhost:0', allow_local_dev=True))
        self.assertFalse(is_allowed_origin('http://localhost:65536', allow_local_dev=True))
        self.assertFalse(is_allowed_origin('http://localhost:99999', allow_local_dev=True))

        rejected = [
            '',
            None,
            'null',
            '*',
            'https://evil.example',
            'https://crazygames.com.evil.example',
            'https://notcrazygames.com',
            'http://crazygames.com',  # HTTP downgrade rejected
            'javascript:alert(1)',
        ]
        for origin in rejected:
            self.assertFalse(is_allowed_origin(origin, allow_local_dev=False), f'Expected rejected: {origin!r}')
            self.assertFalse(socketio_cors_validator(origin), f'Expected Socket.IO rejected: {origin!r}')

        self.assertTrue(is_crazygames_origin('https://builds.crazygames.com'))
        self.assertFalse(is_crazygames_origin('https://kazhudhai-club.onrender.com'))

        # Wildcard '*' in ALLOWED_ORIGINS must be ignored
        self.assertFalse(is_allowed_origin('https://evil.example', extra_origins_env='*,https://evil.*.example'))
        self.assertTrue(is_allowed_origin('https://staging.example.com', extra_origins_env='https://staging.example.com'))

        # Flask HTTP CORS response headers check
        r_ok = self.http_client.get('/api/health', headers={'Origin': 'https://builds.crazygames.com'})
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.headers.get('Access-Control-Allow-Origin'), 'https://builds.crazygames.com')
        self.assertIsNone(r_ok.headers.get('Access-Control-Allow-Credentials'))
        self.assertEqual(r_ok.headers.get('X-Content-Type-Options'), 'nosniff')
        self.assertEqual(r_ok.headers.get('Referrer-Policy'), 'strict-origin-when-cross-origin')

        r_evil = self.http_client.get('/api/rooms/public', headers={'Origin': 'https://evil.example'})
        self.assertEqual(r_evil.status_code, 200)
        self.assertIsNone(r_evil.headers.get('Access-Control-Allow-Origin'))

    # ── 5. Multiplayer Auth & Hidden-Card Privacy Regression ──

    def test_09_spoofed_player_and_spectator_hidden_card_privacy(self):
        c1, c2, c_spec = self._new_client(), self._new_client(), self._new_client()
        r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': 1}, callback=True)
        code, id1 = r1['room_code'], r1['player_id']
        r2 = c2.emit('join_room', {'roomCode': code, 'playerName': 'Bob'}, callback=True)
        id2 = r2['player_id']
        rs = c_spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'Watcher'}, callback=True)
        spec_id = rs['spectator_id']

        self.assertTrue(c1.emit('start_game', {'roomCode': code, 'playerId': id1}, callback=True)['success'])
        c1.get_received(); c2.get_received(); c_spec.get_received()

        # Bob attempts to impersonate Alice in chat & state request
        self.assertFalse(c2.emit('send_chat_message', {
            'roomCode': code, 'playerId': id1, 'stage': 'in_match', 'message': 'Impersonated!',
        }, callback=True)['success'])
        c2.emit('get_room_state', {'roomCode': code, 'playerId': id1})
        self.assertEqual(c2.get_received(), [])

        # Spectator cannot join voice, send reactions, or fetch player hands
        self.assertFalse(c_spec.emit('voice_join', {'roomCode': code, 'playerId': spec_id}, callback=True)['success'])
        self.assertFalse(c_spec.emit('send_reaction', {'roomCode': code, 'playerId': spec_id, 'emoji': '👍'}, callback=True)['success'])
        c_spec.emit('get_room_state', {'roomCode': code, 'playerId': id1})
        self.assertEqual(c_spec.get_received(), [])

    # ── 6. Frontend VoiceClient Respects Platform disableChat ──

    def test_10_voice_client_skips_voice_join_when_platform_chat_disabled(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const voiceJs = fs.readFileSync('frontend/js/game/voice-client.js', 'utf8');

const emitted = [];
const hiddenCalls = [];
const el = { classList: { add: (c) => hiddenCalls.push('add:' + c), remove: (c) => hiddenCalls.push('remove:' + c) } };

const ctx = {
  console,
  PlatformAdapter: { isChatDisabled: () => true },
  window: { addEventListener: () => {} },
  document: { getElementById: () => el, addEventListener: () => {} },
  setTimeout, clearTimeout, setInterval, clearInterval, Promise, Map, Set, Object, String, Boolean, Math, Uint8Array, Error,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(voiceJs + '\nglobalThis.VoiceClient = VoiceClient;', ctx);

ctx.VoiceClient.startVoice({ emit: (e) => emitted.push(e), on: () => {}, off: () => {} }, 'KZ1234', 'p1', 'Alice');
if (emitted.length !== 0) throw new Error('voice_join must not emit when disableChat is true: ' + JSON.stringify(emitted));
if (!hiddenCalls.includes('add:hidden')) throw new Error('HUD voice controls must stay hidden');
console.log('VOICE_CHAT_DISABLED_OK');
"""
        result = subprocess.run(['node', '-e', script], cwd=str(ROOT_DIR), capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn('VOICE_CHAT_DISABLED_OK', result.stdout)


    def test_11_h1_turn_credentials_restricted_to_authenticated_playing_players(self):
        c1, c2, c_spec, c_stranger = self._new_client(), self._new_client(), self._new_client(), self._new_client()
        env_turn = {
            'TURN_SERVER_URL': 'turn:relay.kazhudhai.club:3478',
            'TURN_USERNAME': 'turnuser_secret',
            'TURN_CREDENTIAL': 'turncred_secret',
        }

        def _has_turn(res):
            return any('relay.kazhudhai.club' in str(s.get('urls')) for s in res.get('iceServers', []))

        with patch.dict(os.environ, env_turn, clear=False):
            # Unauthenticated & invalid room -> STUN only
            self.assertFalse(_has_turn(c_stranger.emit('get_ice_servers', callback=True)))
            self.assertFalse(_has_turn(c_stranger.emit('get_ice_servers', {'roomCode': 'KZNOPE', 'playerId': 'fake'}, callback=True)))

            r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': 1}, callback=True)
            code, id1 = r1['room_code'], r1['player_id']
            r2 = c2.emit('join_room', {'roomCode': code, 'playerName': 'Bob'}, callback=True)
            id2 = r2['player_id']
            rs = c_spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'Watcher'}, callback=True)
            spec_id = rs['spectator_id']

            # Waiting room -> STUN only even for host
            self.assertFalse(_has_turn(c1.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)))

            # Active playing room: authorized player gets TURN; spectator, spoofed player, and stranger get STUN only
            self.assertTrue(c1.emit('start_game', {'roomCode': code, 'playerId': id1}, callback=True)['success'])
            ok_turn = c1.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)
            self.assertTrue(_has_turn(ok_turn))
            self.assertFalse(_has_turn(c_spec.emit('get_ice_servers', {'roomCode': code, 'playerId': spec_id}, callback=True)))
            self.assertFalse(_has_turn(c_spec.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)))
            self.assertFalse(_has_turn(c2.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)))
            self.assertFalse(_has_turn(c_stranger.emit('get_ice_servers', {'roomCode': code, 'playerId': id2}, callback=True)))

            # Voice restricted -> STUN only even for authenticated playing player
            with patch.object(Config, 'CRAZYGAMES_VOICE_DISABLED', True):
                self.assertFalse(_has_turn(c1.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)))

            # Finished room -> STUN only
            room = room_manager.get_room(code)
            room.status = 'finished'
            self.assertFalse(_has_turn(c1.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)))

        # Verify voice-client.js sends { roomCode, playerId } in get_ice_servers
        js_check = r"""
const fs = require('fs');
const vm = require('vm');
const voiceJs = fs.readFileSync('frontend/js/game/voice-client.js', 'utf8');
let sent = null;
const ctx = {
  console,
  window: { addEventListener: () => {} },
  document: { getElementById: () => null, addEventListener: () => {} },
  setTimeout, clearTimeout, setInterval, clearInterval, Promise, Map, Set, Object, String, Boolean, Math, Uint8Array, Error,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(voiceJs + '\nglobalThis.VoiceClient = VoiceClient;', ctx);
ctx.VoiceClient.startVoice({ emit: (e, d, cb) => { if (e === 'get_ice_servers') sent = d; if (typeof cb === 'function') cb({ success: true, iceServers: [] }); }, on: () => {}, off: () => {} }, 'KZ8888', 'p_alice', 'Alice');
if (!sent || sent.roomCode !== 'KZ8888' || sent.playerId !== 'p_alice') process.exit(1);
ctx.VoiceClient.leaveVoice();
console.log('VOICE_ICE_PAYLOAD_OK');
process.exit(0);
"""
        out = subprocess.run(['node', '-e', js_check], cwd=str(ROOT_DIR), capture_output=True, text=True, timeout=15)
        self.assertEqual(out.returncode, 0, msg=out.stderr)
        self.assertIn('VOICE_ICE_PAYLOAD_OK', out.stdout)

    def test_12_m2_and_l3_key_refresh_cooldown_rate_limit_and_size_cap(self):
        now = {'t': 1_700_000_000.0}
        fetches = {'n': 0}

        def _counting_fetch(_url):
            fetches['n'] += 1
            return FAKE_PEM if fetches['n'] < 3 else FAKE_PEM_ROTATED

        def _always_bad_sig(_tok, _pem, **_kw):
            raise ValueError('bad signature')

        verifier = CrazyGamesTokenVerifier(
            expected_game_id='game_999',
            min_refresh_cooldown_seconds=60.0,
            key_fetcher=_counting_fetch,
            jwt_decoder=_always_bad_sig,
            clock=lambda: now['t'],
        )
        tok = _make_jwt({'alg': 'RS256'}, {'userId': 'u1'})

        # First forged token: cold fetch (1) + first forced refresh (2)
        self.assertFalse(verifier.verify(tok).ok)
        self.assertEqual(fetches['n'], 2)

        # Repeated forged tokens within 60s cooldown MUST NOT fetch again
        for _ in range(10):
            now['t'] += 1.0
            self.assertFalse(verifier.verify(tok).ok)
        self.assertEqual(fetches['n'], 2)

        # After 60s cooldown expires, key rotation refresh proceeds (3)
        now['t'] += 65.0
        self.assertFalse(verifier.verify(tok).ok)
        self.assertEqual(fetches['n'], 3)

        # Socket.IO verify_crazygames_session is rate-limited per socket
        c1 = self._new_client()
        rate_limited_seen = False
        with patch.object(crazygames_token_verifier, 'verify') as mock_v:
            from security.crazygames_auth import TokenVerificationResult
            mock_v.return_value = TokenVerificationResult(False, error_code='invalid_token', message='Invalid.')
            for _ in range(12):
                res = c1.emit('verify_crazygames_session', {'token': tok}, callback=True)
                if res.get('error_code') == 'rate_limited':
                    rate_limited_seen = True
                    break
        self.assertTrue(rate_limited_seen)

        # L-3: fetch_crazygames_public_key rejects oversized responses & non-JSON content types
        from security.crazygames_auth import MAX_PUBLIC_KEY_RESPONSE_BYTES, fetch_crazygames_public_key
        import io

        class _FakeResp:
            def __init__(self, body: bytes, content_type: str = 'application/json'):
                self._buf = io.BytesIO(body)
                self.headers = {'Content-Type': content_type}
            def read(self, n=-1): return self._buf.read(n)
            def __enter__(self): return self
            def __exit__(self, *a): return False

        with patch('security.crazygames_auth.urllib.request.urlopen', return_value=_FakeResp(b'x' * (MAX_PUBLIC_KEY_RESPONSE_BYTES + 10))):
            with self.assertRaises(ValueError):
                fetch_crazygames_public_key()
        with patch('security.crazygames_auth.urllib.request.urlopen', return_value=_FakeResp(b'<html>oops</html>', 'text/html')):
            with self.assertRaises(ValueError):
                fetch_crazygames_public_key()
        with self.assertRaises(ValueError):
            fetch_crazygames_public_key('http://sdk.crazygames.com/publicKey.json')

    def test_13_m4_spectator_list_requires_room_membership(self):
        c1, c_spec, c_outsider = self._new_client(), self._new_client(), self._new_client()
        r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': 1}, callback=True)
        code = r1['room_code']
        c_spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'SecretWatcher'}, callback=True)

        # Outsider & guessed room code denied without leaking spectator names/IDs
        res_out = c_outsider.emit('get_spectator_list', {'roomCode': code}, callback=True)
        self.assertFalse(res_out['success'])
        self.assertNotIn('SecretWatcher', json.dumps(res_out))
        res_guess = c_outsider.emit('get_spectator_list', {'roomCode': 'KZ9999'}, callback=True)
        self.assertFalse(res_guess['success'])

        # Active player and active spectator inside the room are allowed
        res_p = c1.emit('get_spectator_list', {'roomCode': code}, callback=True)
        self.assertTrue(res_p['success'])
        self.assertEqual(res_p['spectator_count'], 1)
        self.assertTrue(c_spec.emit('get_spectator_list', {'roomCode': code}, callback=True)['success'])

    def test_14_l2_and_l4_null_payloads_safe_errors_and_voice_signal_validation(self):
        c1, c2 = self._new_client(), self._new_client()

        # L-2: null / malformed reconnect_session payload never leaks AttributeError
        res_null = c1.emit('reconnect_session', None, callback=True)
        self.assertFalse(res_null['success'])
        self.assertNotIn('AttributeError', res_null['message'])
        self.assertNotIn('NoneType', res_null['message'])

        # Unexpected internal exception returns generic message (not raw secret exception text)
        with patch.object(room_manager, 'create_room', side_effect=RuntimeError('SECRET_DB_DSN=postgres://leak')):
            res_err = c1.emit('create_room', {'playerName': 'Alice'}, callback=True)
            self.assertFalse(res_err['success'])
            self.assertNotIn('SECRET_DB_DSN', res_err['message'])
            self.assertNotIn('RuntimeError', res_err['message'])

        # L-4: voice_signal rejects malformed / oversized / extra-key payloads and allows valid SDP/ICE
        r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 2, 'deckCount': 1}, callback=True)
        code, id1 = r1['room_code'], r1['player_id']
        r2 = c2.emit('join_room', {'roomCode': code, 'playerName': 'Bob'}, callback=True)
        id2 = r2['player_id']
        self.assertTrue(c1.emit('start_game', {'roomCode': code, 'playerId': id1}, callback=True)['success'])

        bad_signals = [
            None,
            {},
            'not-a-dict',
            {'type': 'evil', 'sdp': 'abc'},
            {'type': 'offer', 'sdp': 'abc', 'injected': True},
            {'type': 'offer', 'sdp': 'a' * (33 * 1024)},
            {'candidate': 12345},
            {'candidate': 'cand', 'sdpMLineIndex': True},
        ]
        for bad in bad_signals:
            res = c1.emit('voice_signal', {'roomCode': code, 'playerId': id1, 'targetPeerId': id2, 'signal': bad}, callback=True)
            self.assertFalse(res['success'], f'Expected rejection for bad signal: {type(bad).__name__}')

        # Valid SDP offer & ICE candidate pass
        self.assertTrue(c1.emit('voice_signal', {
            'roomCode': code, 'playerId': id1, 'targetPeerId': id2,
            'signal': {'type': 'offer', 'sdp': 'v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\n'},
        }, callback=True)['success'])
        self.assertTrue(c1.emit('voice_signal', {
            'roomCode': code, 'playerId': id1, 'targetPeerId': id2,
            'signal': {'candidate': 'candidate:1 1 udp 2122260223 127.0.0.1 50000 typ host', 'sdpMid': '0', 'sdpMLineIndex': 0},
        }, callback=True)['success'])


    def test_15_phase31_f04_f05_f06_hardening(self):
        c1, c2, c_spec = self._new_client(), self._new_client(), self._new_client()
        r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 2, 'deckCount': 1}, callback=True)
        code, id1 = r1['room_code'], r1['player_id']
        r2 = c2.emit('join_room', {'roomCode': code, 'playerName': 'Bob'}, callback=True)
        id2 = r2['player_id']
        rs = c_spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'Watcher'}, callback=True)
        spec_id = rs['spectator_id']

        room = room_manager.get_room(code)

        # F-05: Waiting room -> STUN only
        env_turn = {
            'TURN_SERVER_URL': 'turn:relay.kazhudhai.club:3478',
            'TURN_USERNAME': 'turnuser_secret',
            'TURN_CREDENTIAL': 'turncred_secret',
        }

        def _has_turn(res):
            return any('relay.kazhudhai.club' in str(s.get('urls')) for s in res.get('iceServers', []))

        with patch.dict(os.environ, env_turn, clear=False):
            self.assertFalse(_has_turn(c1.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)))

            # Start match
            self.assertTrue(c1.emit('start_game', {'roomCode': code, 'playerId': id1}, callback=True)['success'])

            # Connected active player receives TURN credentials
            self.assertTrue(_has_turn(c1.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)))

            # Spectator receives STUN-only
            self.assertFalse(_has_turn(c_spec.emit('get_ice_servers', {'roomCode': code, 'playerId': spec_id}, callback=True)))

            # Disconnected player (connected=False) receives STUN-only
            p1 = room.players[id1]
            p1.connected = False
            self.assertFalse(_has_turn(c1.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)))
            p1.connected = True

            # Player with non-'connected' status (e.g. 'disconnected') receives STUN-only
            p1.status = 'disconnected'
            self.assertFalse(_has_turn(c1.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)))
            p1.status = 'connected'

            # Finished room receives STUN-only
            room.status = 'finished'
            self.assertFalse(_has_turn(c1.emit('get_ice_servers', {'roomCode': code, 'playerId': id1}, callback=True)))
            room.status = 'playing'

        # F-04: play_card unexpected non-ValueError exception returns generic safe error (no secret leak)
        with patch.object(room.game_state, 'play_card', side_effect=RuntimeError('INTERNAL_SECRET_TRACE=xyz')):
            res_play_err = c1.emit('play_card', {'roomCode': code, 'playerId': id1, 'cardId': 'AS'}, callback=True)
            self.assertFalse(res_play_err['success'])
            self.assertEqual(res_play_err['message'], 'Unable to play card. Please try again.')
            self.assertNotIn('INTERNAL_SECRET_TRACE', res_play_err['message'])
            self.assertNotIn('RuntimeError', res_play_err['message'])

        # F-04: intentional ValueError message is still preserved
        with patch.object(room.game_state, 'play_card', side_effect=ValueError('You must follow the starting suit')):
            res_val_err = c1.emit('play_card', {'roomCode': code, 'playerId': id1, 'cardId': 'AS'}, callback=True)
            self.assertFalse(res_val_err['success'])
            self.assertEqual(res_val_err['message'], 'You must follow the starting suit')

        # F-06: reject mixed type+candidate & invalid nested candidate field types
        bad_signals = [
            {'type': 'offer', 'sdp': 'v=0\r\n', 'candidate': 'candidate:1 ...'},
            {'candidate': {'candidate': 'candidate:1 ...', 'sdpMid': 123}},
            {'candidate': {'candidate': 'candidate:1 ...', 'sdpMLineIndex': True}},
            {'candidate': {'candidate': 'candidate:1 ...', 'sdpMLineIndex': '0'}},
            {'candidate': {'candidate': 'candidate:1 ...', 'usernameFragment': 42}},
            {'candidate': {'candidate': 'candidate:1 ...', 'extraKey': 'nope'}},
        ]
        for bad in bad_signals:
            res = c1.emit('voice_signal', {'roomCode': code, 'playerId': id1, 'targetPeerId': id2, 'signal': bad}, callback=True)
            self.assertFalse(res['success'], f'Expected rejection for signal: {bad!r}')

        # F-06: valid offer, answer, flat ICE candidate, and nested ICE candidate pass
        valid_signals = [
            {'type': 'offer', 'sdp': 'v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\n'},
            {'type': 'answer', 'sdp': 'v=0\r\no=- 3 4 IN IP4 127.0.0.1\r\n'},
            {'candidate': 'candidate:1 1 udp 2122260223 127.0.0.1 50000 typ host', 'sdpMid': '0', 'sdpMLineIndex': 0, 'usernameFragment': 'u1'},
            {'candidate': {'candidate': 'candidate:1 1 udp 2122260223 127.0.0.1 50000 typ host', 'sdpMid': '0', 'sdpMLineIndex': 0, 'usernameFragment': 'u1'}},
            {'candidate': {'candidate': '', 'sdpMid': None, 'sdpMLineIndex': None}},
        ]
        for good in valid_signals:
            res = c1.emit('voice_signal', {'roomCode': code, 'playerId': id1, 'targetPeerId': id2, 'signal': good}, callback=True)
            self.assertTrue(res['success'], f'Expected success for valid signal: {good!r}, got {res}')


if __name__ == '__main__':
    unittest.main()
