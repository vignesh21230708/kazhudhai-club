"""
KAZHUDHAI CLUB — test_crazygames_phase4_integration.py
Comprehensive Phase 4 integration & regression tests:
  1. Verified CrazyGames player & spectator identity binding (server-authoritative, zero leakage).
  2. Reconnect identity migration (reconnect_session, join_room token reconnect, reconnect_spectator).
  3. Old socket invalidation, expired token refresh prompt, and cross-user takeover rejection.
  4. Guest users allowed alongside verified users without login walls.
  5. Optional OnlineClient JWT verification flow (skip on web/TWA, guest null token, valid token,
     error/timeout fallback, re-verification trigger on reconnect).
  6. SDK v3 lifecycle isolation (spectators never trigger gameplayStart; disableChat invokes leaveVoice).
  7. Iframe keyboard scroll guard (CrazyGames only; preserves INPUT/TEXTAREA typing; no-op on web/TWA).
  8. Dedicated backend CRAZYGAMES_BACKEND_URL build support & server-side restriction authority.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
BACKEND_DIR = ROOT_DIR / 'backend'
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import app as app_module
from config import Config
from game_engine.room_manager import room_manager
from security.crazygames_auth import (
    TokenVerificationResult,
    VerifiedCrazyGamesUser,
    crazygames_token_verifier,
)
from security.rate_limiter import chat_rate_limiter
from scripts.build_crazygames import build_crazygames


def _verified_result(user_id: str, username: str, ttl_seconds: int = 3600) -> TokenVerificationResult:
    return TokenVerificationResult(
        True,
        user=VerifiedCrazyGamesUser(
            user_id=user_id,
            game_id='cg_game_42',
            username=username,
            profile_picture_url='https://images.crazygames.com/userportal/avatars/1.png',
            expires_at=int(time.time()) + ttl_seconds,
        ),
    )


class TestCrazyGamesPhase4Integration(unittest.TestCase):

    def setUp(self):
        self.flask_app = app_module.app
        self.socketio = app_module.socketio
        room_manager.rooms.clear()
        chat_rate_limiter.reset()
        self.clients = []

    def tearDown(self):
        for c in self.clients:
            if c.is_connected():
                c.disconnect()
        room_manager.rooms.clear()
        chat_rate_limiter.reset()

    def _new_client(self):
        c = self.socketio.test_client(self.flask_app)
        self.clients.append(c)
        return c

    def _run_node(self, script: str) -> str:
        result = subprocess.run(
            ['node', '-e', script],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            self.fail(f'Node script failed (rc={result.returncode}):\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}')
        return result.stdout

    # ── 1. Verified Identity Binding & Privacy ──

    def test_01_verified_player_and_spectator_binding_never_leaks_account_ids(self):
        c_host, c_guest, c_spec = self._new_client(), self._new_client(), self._new_client()

        with patch.object(crazygames_token_verifier, 'verify') as mock_verify:
            # Host verifies as AliceCG; spectator verifies as SpecCG; c_guest stays anonymous guest
            mock_verify.return_value = _verified_result('cg_secret_host_id', 'AliceCG')
            v_host = c_host.emit('verify_crazygames_session', {'token': 'mock-token-a'}, callback=True)
            self.assertTrue(v_host['success'])

            mock_verify.return_value = _verified_result('cg_secret_spec_id', 'SpecCG')
            v_spec = c_spec.emit('verify_crazygames_session', {'token': 'mock-token-s'}, callback=True)
            self.assertTrue(v_spec['success'])

        # Host creates room; guest passes spoofed verified_user_id which MUST be ignored
        r1 = c_host.emit('create_room', {
            'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': 1,
        }, callback=True)
        self.assertTrue(r1['success'])
        code, id_host, tok_host = r1['room_code'], r1['player_id'], r1['reconnect_token']

        r2 = c_guest.emit('join_room', {
            'roomCode': code,
            'playerName': 'GuestBob',
            'verified_user_id': 'SPOOFED_UID',
            'platform': 'crazygames',
        }, callback=True)
        self.assertTrue(r2['success'])
        id_guest = r2['player_id']

        rs = c_spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'Watcher'}, callback=True)
        self.assertTrue(rs['success'])
        spec_id = rs['spectator_id']

        room = room_manager.get_room(code)
        self.assertEqual(room.players[id_host].verified_user_id, 'cg_secret_host_id')
        self.assertEqual(room.players[id_host].verified_platform, 'crazygames')
        self.assertIsNone(room.players[id_guest].verified_user_id)
        self.assertEqual(room.spectators[spec_id].verified_user_id, 'cg_secret_spec_id')

        # Public summaries & game/spectator states must NEVER leak verified account IDs
        self.assertNotIn('cg_secret_host_id', json.dumps(r1))
        self.assertNotIn('cg_secret_host_id', json.dumps(r2))
        self.assertNotIn('cg_secret_spec_id', json.dumps(r2))
        self.assertNotIn('cg_secret_host_id', json.dumps(room.to_lobby_summary()))
        self.assertNotIn('cg_secret_spec_id', json.dumps(room.get_spectators_summary()))

        self.assertTrue(c_host.emit('start_game', {'roomCode': code, 'playerId': id_host}, callback=True)['success'])
        for cli in (c_host, c_guest, c_spec):
            blob = json.dumps(cli.get_received())
            self.assertNotIn('cg_secret_host_id', blob)
            self.assertNotIn('cg_secret_spec_id', blob)

        # Reconnect token remains separate from CrazyGames user ID
        self.assertNotEqual(tok_host, 'cg_secret_host_id')

    # ── 2. Reconnect Identity Migration, Expiry & Cross-User Protection ──

    def test_02_player_reconnect_migrates_verified_identity_and_invalidates_old_sid(self):
        c1, c2 = self._new_client(), self._new_client()
        with patch.object(crazygames_token_verifier, 'verify', return_value=_verified_result('cg_alice', 'AliceCG')):
            self.assertTrue(c1.emit('verify_crazygames_session', {'token': 'tok-a'}, callback=True)['success'])

        r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 2, 'deckCount': 1}, callback=True)
        code, p1_id, p1_tok = r1['room_code'], r1['player_id'], r1['reconnect_token']
        room = room_manager.get_room(code)

        # Disconnect & reconnect on new socket (c2) within grace period
        c1.disconnect()
        rec = c2.emit('reconnect_session', {
            'roomCode': code, 'playerId': p1_id, 'reconnectToken': p1_tok,
        }, callback=True)
        self.assertTrue(rec['success'])
        self.assertEqual(rec['platform_auth_status'], 'migrated')
        self.assertFalse(rec['needs_reverification'])
        self.assertEqual(room.players[p1_id].verified_user_id, 'cg_alice')
        self.assertNotEqual(room.players[p1_id].sid, None)

        # Expired verified identity on reconnect clears stale binding & asks client to re-verify
        c3 = self._new_client()
        room.players[p1_id].verified_expires_at = int(time.time()) - 10
        c2.disconnect()
        rec_exp = c3.emit('reconnect_session', {
            'roomCode': code, 'playerId': p1_id, 'reconnectToken': p1_tok,
        }, callback=True)
        self.assertTrue(rec_exp['success'])
        self.assertEqual(rec_exp['platform_auth_status'], 'expired')
        self.assertTrue(rec_exp['needs_reverification'])
        self.assertIsNone(room.players[p1_id].verified_user_id)

    def test_03_cross_user_verified_identity_transfer_is_blocked(self):
        c_alice, c_eve, c_active_switch = self._new_client(), self._new_client(), self._new_client()
        with patch.object(crazygames_token_verifier, 'verify') as mock_verify:
            mock_verify.return_value = _verified_result('cg_alice', 'AliceCG')
            self.assertTrue(c_alice.emit('verify_crazygames_session', {'token': 'tok-a'}, callback=True)['success'])
            r1 = c_alice.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 2, 'deckCount': 1}, callback=True)
            code, p1_id, p1_tok = r1['room_code'], r1['player_id'], r1['reconnect_token']
            room = room_manager.get_room(code)

            # Active socket already bound to cg_alice cannot re-verify as cg_eve
            mock_verify.return_value = _verified_result('cg_eve', 'EveCG')
            res_switch = c_alice.emit('verify_crazygames_session', {'token': 'tok-e'}, callback=True)
            self.assertFalse(res_switch['success'])
            self.assertEqual(res_switch['error_code'], 'identity_mismatch')
            self.assertEqual(room.players[p1_id].verified_user_id, 'cg_alice')

            # Eve verifies as cg_eve on a separate socket and tries to hijack Alice's slot via reconnect
            c_alice.disconnect()
            self.assertTrue(c_eve.emit('verify_crazygames_session', {'token': 'tok-e'}, callback=True)['success'])
            rec_hijack = c_eve.emit('reconnect_session', {
                'roomCode': code, 'playerId': p1_id, 'reconnectToken': p1_tok,
            }, callback=True)
            self.assertFalse(rec_hijack['success'])
            self.assertEqual(rec_hijack['error_code'], 'identity_mismatch')
            # Alice's verified_user_id and disconnected state must NOT be modified by Eve
            self.assertEqual(room.players[p1_id].verified_user_id, 'cg_alice')
            self.assertIsNone(room.players[p1_id].sid)

            # Valid re-verification by real Alice succeeds on active_switch after reconnect
            c_eve.disconnect()
            mock_verify.return_value = _verified_result('cg_alice', 'AliceCG')
            self.assertTrue(c_active_switch.emit('verify_crazygames_session', {'token': 'tok-a2'}, callback=True)['success'])
            rec_ok = c_active_switch.emit('reconnect_session', {
                'roomCode': code, 'playerId': p1_id, 'reconnectToken': p1_tok,
            }, callback=True)
            self.assertTrue(rec_ok['success'])
            self.assertEqual(rec_ok['platform_auth_status'], 'verified')
            self.assertFalse(rec_ok['needs_reverification'])

    def test_04_spectator_reconnect_migrates_verified_identity_and_handles_expiry(self):
        c_host, c_spec1, c_spec2 = self._new_client(), self._new_client(), self._new_client()
        r1 = c_host.emit('create_room', {'playerName': 'Host', 'maxPlayers': 4, 'deckCount': 1}, callback=True)
        code = r1['room_code']
        with patch.object(crazygames_token_verifier, 'verify', return_value=_verified_result('cg_spec_9', 'WatchCG')):
            self.assertTrue(c_spec1.emit('verify_crazygames_session', {'token': 'tok-s'}, callback=True)['success'])
        rs = c_spec1.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'Watch'}, callback=True)
        spec_id, spec_tok = rs['spectator_id'], rs['spectator_token']
        room = room_manager.get_room(code)

        # Disconnect & reconnect spectator -> verified identity restored & migrated
        c_spec1.disconnect()
        rec_s = c_spec2.emit('reconnect_spectator', {'roomCode': code, 'spectatorToken': spec_tok}, callback=True)
        self.assertTrue(rec_s['success'])
        self.assertEqual(rec_s['platform_auth_status'], 'migrated')
        self.assertFalse(rec_s['needs_reverification'])
        self.assertEqual(room.spectators[spec_id].verified_user_id, 'cg_spec_9')

        # Expired spectator verified session requests fresh verification
        c_spec3 = self._new_client()
        room.spectators[spec_id].verified_expires_at = int(time.time()) - 5
        c_spec2.disconnect()
        rec_s_exp = c_spec3.emit('reconnect_spectator', {'roomCode': code, 'spectatorToken': spec_tok}, callback=True)
        self.assertTrue(rec_s_exp['success'])
        self.assertEqual(rec_s_exp['platform_auth_status'], 'expired')
        self.assertTrue(rec_s_exp['needs_reverification'])
        self.assertIsNone(room.spectators[spec_id].verified_user_id)

    # ── 3. Frontend Optional JWT, Lifecycle & Iframe UX ──

    def test_05_online_client_optional_jwt_guest_and_web_isolation_in_node(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const onlineJs = fs.readFileSync('frontend/js/game/online-client.js', 'utf8');

function makeHarness({ isCG, sdkReady, tokenValue, serverReply }) {
  const emitted = [];
  const socketHandlers = {};
  const fakeSocket = {
    id: 'sid_1',
    connected: true,
    on: (e, fn) => { socketHandlers[e] = fn; },
    once: (e, fn) => { socketHandlers[e] = fn; },
    off: () => {},
    emit: (e, d, cb) => {
      emitted.push({ e, d });
      if (e === 'verify_crazygames_session' && typeof cb === 'function') {
        cb(serverReply || { success: true, verified: true, platform: 'crazygames', user: { user_id: 'u1', username: 'CGUser' } });
      }
    },
    io: { on: () => {} },
  };
  const ctx = {
    console: { log: () => {}, warn: () => {}, error: () => {} },
    PlatformAdapter: {
      isCrazyGames: () => isCG,
      isSdkReady: () => sdkReady,
      isExternalBackend: () => isCG,
      getSocketServerUrl: () => (isCG ? 'https://cg.example.com' : undefined),
      getPlatformUserToken: async () => tokenValue,
    },
    io: () => fakeSocket,
    window: { location: { protocol: 'https:', host: 'example.com' }, addEventListener: () => {} },
    document: { getElementById: () => null, querySelectorAll: () => [] },
    showToast: () => {},
    setTimeout, clearTimeout, setInterval, clearInterval, Promise, Set, Object, String, Boolean, Error, Date,
  };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(onlineJs + '\nglobalThis.OnlineClient = OnlineClient;', ctx);
  return { client: ctx.OnlineClient, emitted, socketHandlers };
}

(async () => {
  // 1. Standalone web/TWA: never emits verify_crazygames_session
  const web = makeHarness({ isCG: false, sdkReady: false, tokenValue: 'never-used' });
  await web.client.initConnection();
  const rWeb = await web.client.verifyPlatformIdentity();
  if (!rWeb.skipped || web.emitted.length !== 0) throw new Error('web must skip JWT');

  // 2. CrazyGames guest (null token): succeeds silently without blocking
  const guest = makeHarness({ isCG: true, sdkReady: true, tokenValue: null });
  await guest.client.initConnection();
  const rGuest = await guest.client.verifyPlatformIdentity();
  if (!rGuest.guest || guest.emitted.length !== 0) throw new Error('guest must not emit JWT');

  // 3. CrazyGames logged-in user: sends ONLY { token }
  const auth = makeHarness({ isCG: true, sdkReady: true, tokenValue: 'jwt.fake.sig' });
  await auth.client.initConnection();
  const rAuth = await auth.client.verifyPlatformIdentity();
  if (!rAuth.verified || auth.emitted.length !== 1) throw new Error('logged-in user must verify');
  if (JSON.stringify(auth.emitted[0].d) !== JSON.stringify({ token: 'jwt.fake.sig' })) throw new Error('unexpected payload');

  // 4. Server rejects forged/unavailable token: degrades gracefully
  const bad = makeHarness({ isCG: true, sdkReady: true, tokenValue: 'bad.jwt.sig', serverReply: { success: false, verified: false, error_code: 'verifier_unavailable' } });
  await bad.client.initConnection();
  const rBad = await bad.client.verifyPlatformIdentity();
  if (rBad.verified !== false || rBad.error !== 'verifier_unavailable') throw new Error('must fail gracefully');

  console.log('PHASE4_ONLINE_JWT_OK');
  process.exit(0);
})();
"""
        self.assertIn('PHASE4_ONLINE_JWT_OK', self._run_node(script))

    def test_06_sdk_lifecycle_spectator_isolation_disable_chat_and_iframe_scroll_guard(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const mainJs = fs.readFileSync('frontend/js/main.js', 'utf8');

class El {
  constructor() {
    this.className = '';
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.classList = {
      add: (...c) => { const s = new Set(this.className.split(/\s+/).filter(Boolean)); c.forEach(x => s.add(x)); this.className = [...s].join(' '); },
      remove: (...c) => { const s = new Set(this.className.split(/\s+/).filter(Boolean)); c.forEach(x => s.delete(x)); this.className = [...s].join(' '); },
      toggle: (c, f) => { const n = f === undefined ? !this.classList.contains(c) : !!f; n ? this.classList.add(c) : this.classList.remove(c); },
      contains: (c) => this.className.split(/\s+/).filter(Boolean).includes(c),
    };
  }
  appendChild(c) { this.children.push(c); return c; }
  addEventListener() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
}

const lifecycle = [];
let leaveVoiceCalled = 0;
let settingsCb = null;
const winListeners = {};
const byId = {};
const getEl = (id) => (byId[id] || (byId[id] = new El()));

const ctx = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  PlatformAdapter: {
    isCrazyGames: () => true,
    isExternalBackend: () => true,
    isChatDisabled: () => false,
    loadingStart: () => lifecycle.push('loadingStart'),
    loadingStop: () => lifecycle.push('loadingStop'),
    gameplayStart: () => lifecycle.push('gameplayStart'),
    gameplayStop: () => lifecycle.push('gameplayStop'),
    onSettingsChange: (cb) => { settingsCb = cb; },
    init: async () => ({ platform: 'crazygames', sdkReady: true }),
    wakeBackend: () => Promise.resolve(true),
  },
  VoiceClient: { leaveVoice: () => { leaveVoiceCalled++; } },
  MenuUI: { init: () => {}, syncPlatformChatUI: () => {}, hideModal: () => {} },
  TableUI: {
    setSpectatorMode: () => {}, setOnlineControlsVisible: () => {}, updateDeckCount: () => {},
    updateSpectatorList: () => {}, renderSpectatorPlayers: () => {}, setTurn: () => {},
    setStatus: () => {}, updateTurnTimer: () => {}, updateCommonPile: () => {},
    syncPlayedCards: () => {}, hideAttackBanner: () => {}, showAttackBanner: () => {},
    updatePlayerStatus: () => {}, renderPlayers: () => {}, renderHand: () => {},
    resetPlayInFlight: () => {}, hideExitConfirm: () => {}, closeInGameMenu: () => {},
  },
  GameClient: { isActive: () => true, getState: () => null, setState: () => {}, reset: () => {} },
  OnlineClient: { getPlayerId: () => 'p1', isSpectator: () => true, getRoomCode: () => 'KZ1', disconnect: () => {} },
  OfflineClient: { reset: () => {} },
  Storage: { getActiveSession: () => null },
  Sound: { click: () => {}, kazhudhai: () => {} },
  Animations: { confettiCelebration: () => {} },
  window: {
    history: { state: {}, pushState: () => {}, replaceState: () => {}, back: () => {}, go: () => {} },
    location: { href: 'https://builds.crazygames.com/' },
    addEventListener: (evt, fn) => { winListeners[evt] = fn; },
  },
  document: {
    body: new El(),
    getElementById: getEl,
    createElement: () => new El(),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 1, clearInterval: () => {},
  Date, Set, Map, Array, Object, String, Number, Boolean, Math, Error, Promise,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(mainJs + '\nglobalThis.App = App;', ctx);

ctx.App.init();

// Spectators rendering active match MUST NOT trigger gameplayStart()
ctx.App.renderSpectatorState({
  match_id: 'm1', status: 'playing', players: [{ id: 'p1', name: 'A' }],
  current_player_id: 'p1', played_cards: [], common_pile_count: 0, deck_count: 1,
});
if (lifecycle.includes('gameplayStart')) throw new Error('spectator must NOT trigger gameplayStart');

// Dynamic disableChat=true immediately calls VoiceClient.leaveVoice()
settingsCb({ disableChat: true, muteAudio: false });
if (leaveVoiceCalled !== 1) throw new Error('disableChat must call VoiceClient.leaveVoice()');

// Iframe scroll guard prevents ArrowDown on body, allows typing in INPUT/TEXTAREA
let preventedBody = false;
let preventedInput = false;
let preventedTextarea = false;
winListeners.keydown({ key: 'ArrowDown', target: { tagName: 'BODY' }, preventDefault: () => { preventedBody = true; } });
winListeners.keydown({ key: ' ', target: { tagName: 'INPUT' }, preventDefault: () => { preventedInput = true; } });
winListeners.keydown({ key: 'ArrowUp', target: { tagName: 'TEXTAREA' }, preventDefault: () => { preventedTextarea = true; } });
if (!preventedBody) throw new Error('ArrowDown on BODY must prevent default');
if (preventedInput || preventedTextarea) throw new Error('INPUT/TEXTAREA must NOT be blocked');

// Exiting to menu triggers gameplayStop
ctx.App.exitToMenu();
if (!lifecycle.includes('gameplayStop')) throw new Error('exitToMenu must trigger gameplayStop');

console.log('PHASE4_LIFECYCLE_AND_IFRAME_OK');
process.exit(0);
"""
        self.assertIn('PHASE4_LIFECYCLE_AND_IFRAME_OK', self._run_node(script))

    def test_07_dedicated_backend_url_build_and_authoritative_restrictions(self):
        # Dedicated CrazyGames backend URL builds cleanly without modifying frontend/
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / 'cg_dedicated'
            custom_url = 'https://kazhudhai-club-cg.example.com'
            file_count, total_bytes, errors = build_crazygames(backend_url=custom_url, output_dir=out_dir)
            self.assertEqual(errors, [])
            self.assertGreater(file_count, 20)
            html = (out_dir / 'index.html').read_text(encoding='utf-8')
            self.assertIn(custom_url, html)
            self.assertNotIn('service-worker.js', html)
            self.assertNotIn('manifest.json', html)

        # Standalone website & TWA files remain intact
        frontend = ROOT_DIR / 'frontend'
        self.assertTrue((frontend / 'manifest.json').exists())
        self.assertTrue((frontend / 'service-worker.js').exists())
        self.assertTrue((frontend / '.well-known' / 'assetlinks.json').exists())

        # Dedicated backend flags remain strictly authoritative against modified client payloads
        c1, c2 = self._new_client(), self._new_client()
        r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 2, 'deckCount': 1}, callback=True)
        code, id1 = r1['room_code'], r1['player_id']
        c2.emit('join_room', {'roomCode': code, 'playerName': 'Bob'}, callback=True)
        self.assertTrue(c1.emit('start_game', {'roomCode': code, 'playerId': id1}, callback=True)['success'])
        with patch.object(Config, 'CHAT_DISABLED', True), patch.object(Config, 'CRAZYGAMES_VOICE_DISABLED', True):
            self.assertFalse(c1.emit('send_chat_message', {
                'roomCode': code, 'playerId': id1, 'stage': 'in_match', 'message': 'bypass', 'disableChat': False,
            }, callback=True)['success'])
            self.assertFalse(c1.emit('voice_join', {'roomCode': code, 'playerId': id1}, callback=True)['success'])


    def test_08_m1_all_three_reconnect_paths_reject_mismatch_and_preserve_owner(self):
        c_alice, c_alice_new, c_eve, c_guest, c_guest_new, c_spec, c_spec_eve = (
            self._new_client() for _ in range(7)
        )
        with patch.object(crazygames_token_verifier, 'verify') as mock_verify:
            # 1. Alice (verified) creates room; Guest (unverified) joins; Spec (verified) joins
            mock_verify.return_value = _verified_result('cg_alice_owner', 'AliceCG')
            self.assertTrue(c_alice.emit('verify_crazygames_session', {'token': 'tok-a'}, callback=True)['success'])
            r1 = c_alice.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': 1}, callback=True)
            code, p1_id, p1_tok = r1['room_code'], r1['player_id'], r1['reconnect_token']
            room = room_manager.get_room(code)
            alice_orig_sid = room.players[p1_id].sid

            r_g = c_guest.emit('join_room', {'roomCode': code, 'playerName': 'GuestBob'}, callback=True)
            pg_id, pg_tok = r_g['player_id'], r_g['reconnect_token']

            mock_verify.return_value = _verified_result('cg_spec_owner', 'SpecCG')
            self.assertTrue(c_spec.emit('verify_crazygames_session', {'token': 'tok-s'}, callback=True)['success'])
            rs = c_spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'Watch'}, callback=True)
            spec_id, spec_tok = rs['spectator_id'], rs['spectator_token']
            spec_orig_sid = room.spectators[spec_id].sid

            # Eve verifies as cg_eve on separate sockets
            mock_verify.return_value = _verified_result('cg_eve', 'EveCG')
            self.assertTrue(c_eve.emit('verify_crazygames_session', {'token': 'tok-e'}, callback=True)['success'])
            self.assertTrue(c_spec_eve.emit('verify_crazygames_session', {'token': 'tok-se'}, callback=True)['success'])

            # Path A: reconnect_session mismatch while Alice is LIVE -> rejected, Alice's seat & SID untouched
            res_rec = c_eve.emit('reconnect_session', {
                'roomCode': code, 'playerId': p1_id, 'reconnectToken': p1_tok,
            }, callback=True)
            self.assertFalse(res_rec['success'])
            self.assertEqual(res_rec['error_code'], 'identity_mismatch')
            self.assertEqual(room.players[p1_id].sid, alice_orig_sid)
            self.assertEqual(room.players[p1_id].verified_user_id, 'cg_alice_owner')

            # Path B: join_room token-reconnect mismatch while Alice is LIVE -> rejected, Alice's seat & SID untouched
            res_join = c_eve.emit('join_room', {
                'roomCode': code, 'playerName': 'Eve', 'reconnectToken': p1_tok,
            }, callback=True)
            self.assertFalse(res_join['success'])
            self.assertEqual(res_join['error_code'], 'identity_mismatch')
            self.assertEqual(room.players[p1_id].sid, alice_orig_sid)
            self.assertEqual(room.players[p1_id].verified_user_id, 'cg_alice_owner')

            # Alice's original live socket still owns the room and can chat normally
            self.assertTrue(c_alice.emit('send_lobby_chat', {
                'roomCode': code, 'playerId': p1_id, 'message': 'Still owner!',
            }, callback=True)['success'])

            # Path C1: reconnect_spectator mismatch while Spec is LIVE -> rejected, Spec's SID untouched
            res_spec_live = c_spec_eve.emit('reconnect_spectator', {
                'roomCode': code, 'spectatorToken': spec_tok,
            }, callback=True)
            self.assertFalse(res_spec_live['success'])
            self.assertEqual(res_spec_live['error_code'], 'identity_mismatch')
            self.assertEqual(room.spectators[spec_id].sid, spec_orig_sid)
            self.assertEqual(room.spectators[spec_id].verified_user_id, 'cg_spec_owner')

            # Path C2: reconnect_spectator mismatch while Spec is DISCONNECTED -> rejected, saved entry preserved
            c_spec.disconnect()
            self.assertIn(spec_tok, room.disconnected_spectators)
            res_spec_disc = c_spec_eve.emit('reconnect_spectator', {
                'roomCode': code, 'spectatorToken': spec_tok,
            }, callback=True)
            self.assertFalse(res_spec_disc['success'])
            self.assertEqual(res_spec_disc['error_code'], 'identity_mismatch')
            self.assertIn(spec_tok, room.disconnected_spectators)
            self.assertEqual(room.disconnected_spectators[spec_tok]['verified_user_id'], 'cg_spec_owner')

            # Duplicate live-socket reconnect by SAME verified Alice succeeds & invalidates old socket!
            mock_verify.return_value = _verified_result('cg_alice_owner', 'AliceCG')
            self.assertTrue(c_alice_new.emit('verify_crazygames_session', {'token': 'tok-a-new'}, callback=True)['success'])
            res_dup = c_alice_new.emit('reconnect_session', {
                'roomCode': code, 'playerId': p1_id, 'reconnectToken': p1_tok,
            }, callback=True)
            self.assertTrue(res_dup['success'])
            self.assertEqual(res_dup['platform_auth_status'], 'verified')
            self.assertNotEqual(room.players[p1_id].sid, alice_orig_sid)
            # Old socket (c_alice) is now rejected on authenticated player events
            self.assertFalse(c_alice.emit('send_lobby_chat', {
                'roomCode': code, 'playerId': p1_id, 'message': 'Stale socket!',
            }, callback=True)['success'])

            # Guest reconnect remains unaffected (no verified identity required)
            c_guest.disconnect()
            res_g_rec = c_guest_new.emit('reconnect_session', {
                'roomCode': code, 'playerId': pg_id, 'reconnectToken': pg_tok,
            }, callback=True)
            self.assertTrue(res_g_rec['success'])
            self.assertEqual(res_g_rec['platform_auth_status'], 'guest')
            self.assertFalse(res_g_rec['needs_reverification'])

    def test_09_l1_l2_sdk_ready_race_single_retry_and_dead_code_removed(self):
        # L-1: verify dead needs_reverification check was removed from joinAsSpectator
        online_src = (ROOT_DIR / 'frontend' / 'js' / 'game' / 'online-client.js').read_text(encoding='utf-8')
        join_spec_slice = online_src.split('async function joinAsSpectator', 1)[1].split('function leaveSpectator', 1)[0]
        self.assertNotIn('needs_reverification', join_spec_slice)
        # While reconnectSpectator retains legitimate re-verification retry
        rec_spec_slice = online_src.split('function reconnectSpectator', 1)[1].split('async function reconnectSession', 1)[0]
        self.assertIn('needs_reverification', rec_spec_slice)

        # L-2: SDK-ready race, single retry, concurrent dedup, init failure, web/TWA isolation
        script = r"""
const fs = require('fs');
const vm = require('vm');
const onlineJs = fs.readFileSync('frontend/js/game/online-client.js', 'utf8');

function makeHarness(isCG, initialReady, tokenVal) {
  let ready = initialReady;
  let verifyCount = 0;
  const ctx = {
    console: { log: () => {}, warn: () => {}, error: () => {} },
    PlatformAdapter: {
      isCrazyGames: () => isCG,
      isSdkReady: () => ready,
      isExternalBackend: () => isCG,
      getSocketServerUrl: () => (isCG ? 'https://cg.example.com' : undefined),
      getPlatformUserToken: async () => tokenVal,
    },
    io: () => ({
      id: 's1',
      connected: true,
      on: () => {},
      once: () => {},
      off: () => {},
      emit: (e, d, cb) => {
        if (e === 'verify_crazygames_session') {
          verifyCount++;
          setTimeout(() => cb && cb({ success: true, verified: true, platform: 'crazygames', user: { user_id: 'u1' } }), 5);
        }
      },
      io: { on: () => {} },
    }),
    window: { location: { protocol: 'https:', host: 'example.com' }, addEventListener: () => {} },
    document: { getElementById: () => null, querySelectorAll: () => [] },
    showToast: () => {},
    setTimeout, clearTimeout, setInterval, clearInterval, Promise, Set, Object, String, Boolean, Error, Date,
  };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(onlineJs + '\nglobalThis.OnlineClient = OnlineClient;', ctx);
  return { client: ctx.OnlineClient, setReady: (v) => { ready = v; }, getCount: () => verifyCount };
}

(async () => {
  // 1. Socket connects BEFORE SDK readiness -> skips initially, retries ONCE when SDK becomes ready
  const h1 = makeHarness(true, false, 'jwt.ready.later');
  await h1.client.initConnection();
  const initial = await h1.client.verifyPlatformIdentity(false);
  if (!initial.skipped || h1.getCount() !== 0) throw new Error('should skip before SDK ready');
  h1.setReady(true);
  const [a, b, c] = await Promise.all([
    h1.client.onPlatformSdkReady(),
    h1.client.onPlatformSdkReady(),
    h1.client.onPlatformSdkReady(),
  ]);
  await h1.client.onPlatformSdkReady();
  if (h1.getCount() !== 1) throw new Error('expected exactly 1 verification attempt, got ' + h1.getCount());
  if (!a.verified) throw new Error('first retry should verify');

  // 2. SDK initialization fails (stays not ready) -> 0 verification calls, no throw
  const h2 = makeHarness(true, false, 'jwt.never');
  await h2.client.initConnection();
  const failRes = await h2.client.onPlatformSdkReady();
  if (!failRes.skipped || h2.getCount() !== 0) throw new Error('failed SDK init must skip cleanly');

  // 3. Standalone web / Android TWA never invokes verification even if ready=true
  const h3 = makeHarness(false, true, 'jwt.web');
  await h3.client.initConnection();
  const webRes = await h3.client.onPlatformSdkReady();
  if (!webRes.skipped || h3.getCount() !== 0) throw new Error('web/TWA must never invoke CG verify');

  console.log('PHASE41_L1_L2_OK');
  process.exit(0);
})();
"""
        self.assertIn('PHASE41_L1_L2_OK', self._run_node(script))


if __name__ == '__main__':
    unittest.main()
