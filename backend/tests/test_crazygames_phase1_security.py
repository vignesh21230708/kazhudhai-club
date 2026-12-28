"""
KAZHUDHAI CLUB — backend/tests/test_crazygames_phase1_security.py
Comprehensive test suite for CrazyGames Phase 1: Security & Moderation.

Covers:
1. Player name validation (normal English & Tamil names, empty/whitespace,
   over-length, control/zero-width/bidi chars, non-string, profanity,
   no silent truncation/mutation).
2. Spectator name & optional room name validation.
3. Harmless English & Tamil names/words never trigger false-positive moderation.
4. Profanity / leetspeak / stretched / spaced-letter evasion detection.
5. Frontend XSS protection in Node VM for public room cards (menu.js),
   activity logs (main.js), chat messages, player names, and spectator names.
6. Chat rate limiting (per-sender sliding window, reconnect persistence,
   per-player isolation, unauthenticated spoofers cannot drain victim quota,
   window expiry resets access).
7. Platform chat-disable preparation (Config.CHAT_DISABLED & room.chat_disabled
   enforced server-side; client flag hides UI cleanly while leaving default
   website/TWA chat untouched).
8. Entry-point coverage: HTTP /api/offline/start, Socket.IO create_room,
   join_room, join_as_spectator, send_lobby_chat, send_chat_message, plus
   online multiplayer / hidden-card privacy / offline AI regression checks.
"""
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import app as app_module
from config import Config
from game_engine.room_manager import room_manager
from security.moderation import (
    MAX_CHAT_MESSAGE_LENGTH,
    MAX_LOBBY_CHAT_LENGTH,
    MAX_PLAYER_NAME_LENGTH,
    MAX_RAW_LENGTH_MULTIPLIER,
    MAX_ROOM_NAME_LENGTH,
    MAX_SPECTATOR_NAME_LENGTH,
    _compile_blocklist_patterns,
    contains_blocked_content,
    validate_chat_message,
    validate_player_name,
    validate_room_name,
    validate_spectator_name,
)
from security.rate_limiter import (
    DEFAULT_MAX_MESSAGES,
    DEFAULT_WINDOW_SECONDS,
    MAX_MAX_MESSAGES,
    MAX_WINDOW_SECONDS,
    MIN_WINDOW_SECONDS,
    SlidingWindowRateLimiter,
    build_chat_rate_limiter,
    chat_rate_limiter,
)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


class TestCrazyGamesPhase1Security(unittest.TestCase):

    def setUp(self):
        self._clients = []
        room_manager.rooms.clear()
        chat_rate_limiter.reset()
        self.http = app_module.app.test_client()

    def tearDown(self):
        for c in self._clients:
            try:
                if c.is_connected():
                    c.disconnect()
            except Exception:
                pass
        self._clients.clear()
        for r in list(room_manager.rooms.values()):
            r.cancel_turn_timer()
        room_manager.rooms.clear()
        chat_rate_limiter.reset()

    def _new_client(self):
        c = app_module.socketio.test_client(app_module.app)
        self._clients.append(c)
        return c

    def _run_node(self, script: str):
        res = subprocess.run(
            ['node', '-e', script],
            cwd=BASE_DIR,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            res.returncode, 0,
            f"Node test failed (rc={res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )
        return res.stdout

    # ── 1. Unit tests: Names & Chat Validation / Moderation ──

    def test_01_valid_english_and_tamil_names_accepted_without_mutation(self):
        valid_names = [
            'Alice', 'Aravind', 'Vignesh', 'Priya', 'Kumar', 'Bala', 'Senthil',
            'Karthik', 'AssamFan', 'ClassKing', 'PassMaster', 'Dickinson',
            'Player 1', "D'Angelo", 'A_B-C.2', 'தமிழ்', 'அரவிந்த்', 'விக்கி',
        ]
        for name in valid_names:
            self.assertEqual(validate_player_name(name), name)
            self.assertEqual(validate_spectator_name(name), name)
        # Leading/trailing whitespace trimmed, interior preserved
        self.assertEqual(validate_player_name('  Ravi Kumar  '), 'Ravi Kumar')
        # Exact max length accepted
        self.assertEqual(validate_player_name('A' * MAX_PLAYER_NAME_LENGTH), 'A' * MAX_PLAYER_NAME_LENGTH)
        self.assertEqual(validate_room_name('Weekend Table 1'), 'Weekend Table 1')
        self.assertEqual(validate_room_name('R' * MAX_ROOM_NAME_LENGTH), 'R' * MAX_ROOM_NAME_LENGTH)

    def test_02_empty_long_control_and_non_string_names_rejected(self):
        bad_names = [
            '', '   ', '\t\n', None, 12345, ['Alice'],
            'A' * (MAX_PLAYER_NAME_LENGTH + 1),
            'Bad\nName', 'Bad\x00Name', 'Bad\u200bName', 'Bad\u202eName',
        ]
        for bad in bad_names:
            with self.assertRaises(ValueError, msg=f"Expected rejection for {bad!r}"):
                validate_player_name(bad)
            with self.assertRaises(ValueError, msg=f"Expected spectator rejection for {bad!r}"):
                validate_spectator_name(bad)

        with self.assertRaises(ValueError):
            validate_room_name('R' * (MAX_ROOM_NAME_LENGTH + 1))
        with self.assertRaises(ValueError):
            validate_room_name('   ')
        with self.assertRaises(ValueError):
            validate_room_name('Room\x07Name')

    def test_03_profanity_and_evasion_blocked_while_harmless_words_pass(self):
        # Blocked terms & evasions
        blocked_samples = [
            'fuck', 'sh!t', 'fuuuuck', 'f u c k', 'what the shit',
            'You @sshole!', 'b1tch', 's.h.i.t', 'kys', 'punda', 'thevdiya',
            'bull\u200bshit', 'MOTHERFUCKER',
        ]
        for sample in blocked_samples:
            self.assertTrue(contains_blocked_content(sample), f"Expected block for {sample!r}")

        # Harmless English & Tamil words/names must NOT false-positive
        harmless_samples = [
            'Hello everyone, good game!',
            'Classic assassin strategy, pass the card please!',
            'Assistant Priya from Assam joined the table',
            'KAZHUDHAI CLUB rocks! Nice attack!',
            'அனைவருக்கும் வணக்கம், விளையாடலாம்!',
            'Super round brother, play again?',
        ]
        for sample in harmless_samples:
            self.assertFalse(contains_blocked_content(sample), f"False positive on {sample!r}")
            self.assertEqual(validate_chat_message(sample), sample)

        # Error message must NOT leak internal blocklist entries
        with self.assertRaises(ValueError) as ctx:
            validate_chat_message('you are an asshole')
        self.assertNotIn('asshole', str(ctx.exception).lower())

        # Optional env blocklist extension works without code edits
        with patch.dict(os.environ, {'MODERATION_EXTRA_BLOCKLIST': 'badcustomword'}):
            self.assertTrue(contains_blocked_content('hello badcustomword there'))
            self.assertFalse(contains_blocked_content('hello friend'))

    # ── 2. HTTP & Socket.IO Entry Points ──

    def test_04_offline_http_start_validates_names_and_preserves_gameplay(self):
        # Empty, too long, control chars, and profanity rejected with 400
        for bad_name in ['', '   ', 'X' * 17, 'Bob\x00', 'fucker']:
            r = self.http.post('/api/offline/start', json={
                'playerName': bad_name, 'playerCount': 4, 'deckCount': 1, 'difficulty': 'medium'
            })
            self.assertEqual(r.status_code, 400, f"Expected 400 for {bad_name!r}, got {r.status_code}: {r.data}")
            self.assertIn('error', r.get_json())

        # Invalid playerCount / deckCount type returns 400 instead of 500
        r_bad_num = self.http.post('/api/offline/start', json={'playerName': 'Ravi', 'playerCount': 'abc'})
        self.assertEqual(r_bad_num.status_code, 400)

        # Valid normal & Tamil offline game still starts cleanly with hidden AI hands
        r_ok = self.http.post('/api/offline/start', json={
            'playerName': 'தமிழ்', 'playerCount': 4, 'deckCount': 1, 'difficulty': 'medium'
        })
        self.assertEqual(r_ok.status_code, 200)
        data = r_ok.get_json()
        self.assertEqual(data['player_name'], 'தமிழ்')
        self.assertEqual(len(data['my_hand']), 13)
        for opp in data['opponents']:
            self.assertNotIn('hand', opp)

    def test_05_socket_create_join_spectate_and_room_name_validation(self):
        c1, c2, spec = self._new_client(), self._new_client(), self._new_client()

        # create_room rejects empty, too-long, control-char, profane playerName & bad roomName
        self.assertFalse(c1.emit('create_room', {'playerName': ''}, callback=True)['success'])
        self.assertFalse(c1.emit('create_room', {'playerName': '   '}, callback=True)['success'])
        self.assertFalse(c1.emit('create_room', {'playerName': 'A' * 17}, callback=True)['success'])
        self.assertFalse(c1.emit('create_room', {'playerName': 'Bad\nName'}, callback=True)['success'])
        self.assertFalse(c1.emit('create_room', {'playerName': 'shit'}, callback=True)['success'])
        self.assertFalse(c1.emit('create_room', {'playerName': 'Alice', 'roomName': 'R' * 33}, callback=True)['success'])
        self.assertFalse(c1.emit('create_room', {'playerName': 'Alice', 'roomName': 'fuck room'}, callback=True)['success'])

        # Valid room creation succeeds with optional roomName
        r1 = c1.emit('create_room', {
            'playerName': 'Alice', 'roomName': 'Friendly Table', 'isPrivate': False, 'maxPlayers': 4, 'deckCount': 1
        }, callback=True)
        self.assertTrue(r1['success'])
        code, id1 = r1['room_code'], r1['player_id']
        self.assertEqual(r1['room']['room_name'], 'Friendly Table')

        # join_room rejects empty, over-long, and profane names
        self.assertFalse(c2.emit('join_room', {'roomCode': code, 'playerName': '   '}, callback=True)['success'])
        self.assertFalse(c2.emit('join_room', {'roomCode': code, 'playerName': 'B' * 17}, callback=True)['success'])
        self.assertFalse(c2.emit('join_room', {'roomCode': code, 'playerName': 'bitch'}, callback=True)['success'])

        # Valid HTML-like name within 16 chars is accepted as literal text (never executed on frontend)
        r2 = c2.emit('join_room', {'roomCode': code, 'playerName': '<b>Bob</b>'}, callback=True)
        self.assertTrue(r2['success'])
        self.assertEqual(r2['player_name'], '<b>Bob</b>')

        # Public room listing reflects the exact literal name safely
        pub = self.http.get('/api/rooms/public').get_json()
        self.assertTrue(any(r['code'] == code for r in pub))

        # join_as_spectator validates spectator names
        self.assertFalse(spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': ''}, callback=True)['success'])
        self.assertFalse(spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'S' * 17}, callback=True)['success'])
        self.assertFalse(spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'bastard'}, callback=True)['success'])
        rs = spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'விக்கி'}, callback=True)
        self.assertTrue(rs['success'])
        self.assertEqual(rs['spectator_name'], 'விக்கி')

    def test_06_chat_moderation_length_limits_and_hidden_card_privacy(self):
        c1, c2, spec = self._new_client(), self._new_client(), self._new_client()
        r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': 1}, callback=True)
        code, id1 = r1['room_code'], r1['player_id']
        r2 = c2.emit('join_room', {'roomCode': code, 'playerName': 'Bob'}, callback=True)
        id2 = r2['player_id']
        rs = spec.emit('join_as_spectator', {'roomCode': code, 'spectatorName': 'Watch'}, callback=True)
        spec_id = rs['spectator_id']

        # Lobby chat >150 rejected (no silent truncation)
        r_long = c1.emit('send_lobby_chat', {
            'roomCode': code, 'playerId': id1, 'message': 'X' * (MAX_LOBBY_CHAT_LENGTH + 1)
        }, callback=True)
        self.assertFalse(r_long['success'])

        # Lobby chat profanity rejected without broadcasting
        c2.get_received()
        r_prof = c1.emit('send_lobby_chat', {
            'roomCode': code, 'playerId': id1, 'message': 'you f.u.c.k'
        }, callback=True)
        self.assertFalse(r_prof['success'])
        self.assertEqual([e for e in c2.get_received() if e['name'] == 'chat_message'], [])

        # Control chars rejected
        self.assertFalse(c1.emit('send_lobby_chat', {
            'roomCode': code, 'playerId': id1, 'message': 'hi\x00there'
        }, callback=True)['success'])

        # Start match and verify in-match moderation + zero hidden-card leakage
        self.assertTrue(c1.emit('start_game', {'roomCode': code, 'playerId': id1}, callback=True)['success'])
        room = room_manager.get_room(code)
        hidden_ids = {c['id'] for p in room.game_state.players for c in p.hand}

        self.assertFalse(spec.emit('send_chat_message', {
            'roomCode': code, 'spectatorId': spec_id, 'stage': 'in_match', 'message': 'shit game'
        }, callback=True)['success'])
        self.assertFalse(c1.emit('send_chat_message', {
            'roomCode': code, 'playerId': id1, 'stage': 'in_match', 'message': 'Y' * (MAX_CHAT_MESSAGE_LENGTH + 1)
        }, callback=True)['success'])

        ok_msg = c1.emit('send_chat_message', {
            'roomCode': code, 'playerId': id1, 'stage': 'in_match', 'message': 'Nice play everyone!'
        }, callback=True)
        self.assertTrue(ok_msg['success'])
        for cid in hidden_ids:
            self.assertNotIn(cid, json.dumps(ok_msg))

    # ── 3. Chat Rate Limiting Tests ──

    def test_07_sliding_window_rate_limiter_unit(self):
        lim = SlidingWindowRateLimiter(max_events=3, window_seconds=5.0)
        self.assertTrue(lim.allow('R1:p1', now=10.0)[0])
        self.assertTrue(lim.allow('R1:p1', now=11.0)[0])
        self.assertTrue(lim.allow('R1:p1', now=12.0)[0])
        allowed, retry = lim.allow('R1:p1', now=12.5)
        self.assertFalse(allowed)
        self.assertGreater(retry, 0.0)
        # Different sender unaffected
        self.assertTrue(lim.allow('R1:p2', now=12.5)[0])
        # Window slides cleanly after 5s
        self.assertTrue(lim.allow('R1:p1', now=15.1)[0])

    def test_08_socket_chat_rate_limiting_reconnect_and_spoof_isolation(self):
        c1, c2, outsider = self._new_client(), self._new_client(), self._new_client()
        r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': 1}, callback=True)
        code, id1, tok1 = r1['room_code'], r1['player_id'], r1['reconnect_token']
        r2 = c2.emit('join_room', {'roomCode': code, 'playerName': 'Bob'}, callback=True)
        id2 = r2['player_id']

        # Outsider spoofing Alice MUST NOT consume Alice's rate limit
        for _ in range(8):
            res_spoof = outsider.emit('send_lobby_chat', {
                'roomCode': code, 'playerId': id1, 'message': 'spoof spam'
            }, callback=True)
            self.assertFalse(res_spoof['success'])

        # Alice can send up to max_events (6), 7th is rate-limited
        for i in range(chat_rate_limiter.max_events):
            res = c1.emit('send_lobby_chat', {
                'roomCode': code, 'playerId': id1, 'message': f'msg {i}'
            }, callback=True)
            self.assertTrue(res['success'], f"Expected msg {i} to pass, got {res}")

        res_limited = c1.emit('send_lobby_chat', {
            'roomCode': code, 'playerId': id1, 'message': 'flooding!'
        }, callback=True)
        self.assertFalse(res_limited['success'])
        self.assertIn('too quickly', res_limited['message'].lower())

        # Reconnecting on a new socket MUST NOT reset Alice's rate limit
        c1.disconnect()
        c1_new = self._new_client()
        self.assertTrue(c1_new.emit('reconnect_session', {'roomCode': code, 'reconnectToken': tok1}, callback=True)['success'])
        res_after_reconn = c1_new.emit('send_lobby_chat', {
            'roomCode': code, 'playerId': id1, 'message': 'bypass after reconnect?'
        }, callback=True)
        self.assertFalse(res_after_reconn['success'])
        self.assertIn('too quickly', res_after_reconn['message'].lower())

        # Bob in the same room is NOT blocked by Alice's flood
        res_bob = c2.emit('send_lobby_chat', {
            'roomCode': code, 'playerId': id2, 'message': 'Hi Bob here!'
        }, callback=True)
        self.assertTrue(res_bob['success'])

    # ── 4. CrazyGames Platform Chat-Disable Preparation ──

    def test_09_server_side_chat_disable_flag_and_room_flag(self):
        c1, c2 = self._new_client(), self._new_client()
        r1 = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': 1}, callback=True)
        code, id1 = r1['room_code'], r1['player_id']
        r2 = c2.emit('join_room', {'roomCode': code, 'playerName': 'Bob'}, callback=True)
        id2 = r2['player_id']

        # Default website/TWA behavior: chat enabled
        self.assertTrue(c1.emit('send_lobby_chat', {'roomCode': code, 'playerId': id1, 'message': 'Hello!'}, callback=True)['success'])

        # Global server flag disables chat cleanly (simulates CrazyGames-restricted deployment)
        with patch.object(Config, 'CHAT_DISABLED', True):
            res_dis = c1.emit('send_lobby_chat', {'roomCode': code, 'playerId': id1, 'message': 'Blocked?'}, callback=True)
            self.assertFalse(res_dis['success'])
            self.assertIn('disabled', res_dis['message'].lower())

        # Room-level chat_disabled blocks both lobby and in-match chat without breaking gameplay
        room = room_manager.get_room(code)
        room.chat_disabled = True
        self.assertTrue(room.to_lobby_summary().get('chat_disabled'))
        self.assertTrue(c1.emit('start_game', {'roomCode': code, 'playerId': id1}, callback=True)['success'])
        self.assertFalse(c1.emit('send_chat_message', {
            'roomCode': code, 'playerId': id1, 'stage': 'in_match', 'message': 'No chat'
        }, callback=True)['success'])
        # Gameplay itself still functions normally
        cp = room.game_state.current_player
        cli = c1 if cp.id == id1 else c2
        self.assertTrue(cli.emit('play_card', {
            'roomCode': code, 'playerId': cp.id, 'cardId': cp.hand[0]['id']
        }, callback=True)['success'])

    # ── 5. Frontend XSS Verification in Real Node VM (menu.js + main.js) ──

    def test_10_frontend_public_rooms_activity_log_and_chat_prevent_xss_in_node(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const menuJs = fs.readFileSync('frontend/js/ui/menu.js', 'utf8');
const mainJs = fs.readFileSync('frontend/js/main.js', 'utf8');

class El {
  constructor(tag, id = '') {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.className = '';
    this._text = '';
    this._innerHTML = '';
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.disabled = false;
    this.value = '';
    this.firstChild = null;
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.classList = {
      add: (...c) => { const s = new Set(this.className.split(/\s+/).filter(Boolean)); c.forEach(x => s.add(x)); this.className = [...s].join(' '); },
      remove: (...c) => { const s = new Set(this.className.split(/\s+/).filter(Boolean)); c.forEach(x => s.delete(x)); this.className = [...s].join(' '); },
      toggle: (c, f) => { const next = f === undefined ? !this.classList.contains(c) : !!f; next ? this.classList.add(c) : this.classList.remove(c); },
      contains: (c) => this.className.split(/\s+/).filter(Boolean).includes(c),
    };
  }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  set textContent(v) { this._text = String(v); this.children = []; this.firstChild = null; }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) {
    // Fail loudly if ANY script/img/onerror payload is ever passed into innerHTML!
    const s = String(v);
    if (/<script|<img|onerror=|onclick=|onload=/i.test(s)) {
      throw new Error('UNSAFE_INNERHTML_XSS: ' + s);
    }
    this._innerHTML = s;
    this.children = [];
    this.firstChild = null;
    this._text = '';
  }
  appendChild(ch) { this.children.push(ch); this.firstChild = this.children[0] || null; return ch; }
  insertBefore(ch) { this.children.unshift(ch); this.firstChild = this.children[0] || null; return ch; }
  remove() {}
  addEventListener(evt, fn) { this['_on_' + evt] = fn; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
}

const byId = {};
const getEl = (id) => (byId[id] || (byId[id] = new El('div', id)));
const ids = [
  'public-room-list', 'tab-public-rooms', 'btn-play-offline', 'btn-play-online',
  'btn-spectate-menu', 'btn-rules', 'btn-settings', 'offline-setup-close',
  'modal-offline-setup', 'btn-start-offline', 'online-lobby-close', 'modal-online-lobby',
  'rules-close', 'modal-rules', 'settings-close', 'modal-settings',
  'setting-sfx', 'setting-music', 'setting-animations', 'offline-player-name',
  'online-player-name', 'spectate-name-input', 'activity-log-list',
  'waiting-activity-list', 'lobby-chat-messages', 'ingame-chat-messages',
  'ingame-chat-drawer', 'ingame-chat-badge', 'chat-recent-toast',
  'chat-recent-sender', 'chat-recent-text',
];
ids.forEach(getEl);

let xssExecuted = false;
const maliciousRooms = [{
  code: '<script>globalThis.__xss()</script>',
  hostName: '<img src=x onerror=globalThis.__xss()>',
  playerCount: 1,
  maxPlayers: 4,
  deckCount: 1,
}];

const ctx = {
  console,
  __xss: () => { xssExecuted = true; },
  fetch: () => Promise.resolve({ json: () => Promise.resolve(maliciousRooms) }),
  window: { history: { state: {}, pushState: () => {}, replaceState: () => {}, back: () => {}, go: () => {} }, location: { href: 'http://localhost/' }, addEventListener: () => {} },
  document: {
    body: new El('body'),
    getElementById: getEl,
    createElement: (tag) => new El(tag),
    querySelector: () => null,
    querySelectorAll: (sel) => (sel === '.online-tab-btn' ? [Object.assign(new El('button'), { dataset: { tab: 'tab-public-rooms' } })] : []),
    addEventListener: () => {},
  },
  Storage: { getSettings: () => ({ sfx: true, music: false, animations: true, theme: 'green' }), getPlayerName: () => 'Alice', getLastPlayerCount: () => 4, getLastDeckCount: () => 1, getLastDifficulty: () => 'medium', savePlayerName: () => {}, saveSettings: () => {}, saveLastPlayerCount: () => {}, saveLastDeckCount: () => {}, saveLastDifficulty: () => {}, getActiveSession: () => null },
  Sound: { unlock: () => {}, click: () => {}, setEnabled: () => {}, setMusicEnabled: () => {} },
  Animations: { setEnabled: () => {} },
  GameClient: { isActive: () => true, getState: () => null, setState: () => {}, reset: () => {} },
  OnlineClient: { getRoomCode: () => 'KZ1234', getCurrentSenderId: () => 'p1', isSpectator: () => false },
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 1, clearInterval: () => {},
  Date, Set, Map, Array, Object, String, Number, Boolean, Math, Error, Promise,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(menuJs + '\n' + mainJs + '\nglobalThis.MenuUI = MenuUI; globalThis.App = App;', ctx);

// 1. Render malicious public room card via _fetchPublicRooms (triggered by tab click)
const tabBtn = { dataset: { tab: 'tab-public-rooms' }, classList: new El('b').classList, addEventListener(e, fn) { this._click = fn; } };
ctx.document.querySelectorAll = (sel) => (sel === '.online-tab-btn' ? [tabBtn] : []);
ctx.MenuUI.init();
tabBtn._click();

setImmediate(() => {
  if (xssExecuted) process.exit(1);
  const pubText = byId['public-room-list'].textContent;
  if (!pubText.includes('<img src=x onerror=globalThis.__xss()>')) process.exit(2);
  if (!pubText.includes('<script>globalThis.__xss()</script>')) process.exit(3);

  // 2. Render malicious activity log message in both game & waiting feeds
  ctx.App.handleActivityLogged({
    icon: '🟢',
    message: '<img src=x onerror=globalThis.__xss()> joined the room.',
    timestamp: '12:00:00 PM',
  });
  if (xssExecuted) process.exit(4);
  if (!byId['activity-log-list'].textContent.includes('<img src=x onerror=globalThis.__xss()>')) process.exit(5);
  if (!byId['waiting-activity-list'].textContent.includes('<img src=x onerror=globalThis.__xss()>')) process.exit(6);

  // 3. Render malicious lobby & in-match chat message
  ctx.App.handleStageChatMessage({
    id: 'm1', room_code: 'KZ1234', stage: 'in_match',
    sender_id: 'p2', sender_name: '<b>Evil</b>', display_name: '<b>Evil</b>', is_spectator: false,
    text: '<script>globalThis.__xss()</script>', timestamp: '12:01 PM',
  });
  if (xssExecuted) process.exit(7);
  if (!byId['ingame-chat-messages'].textContent.includes('<script>globalThis.__xss()</script>')) process.exit(8);
  if (!byId['chat-recent-text'].textContent.includes('<script>globalThis.__xss()</script>')) process.exit(9);

  // 4. Platform disableChat UI flag hides chat notification & blocks toggle cleanly
  ctx.window.KAZHUDHAI_PLATFORM_CONFIG = { disableChat: true };
  byId['ingame-chat-drawer'].classList.add('hidden');
  ctx.App.toggleInMatchChat();
  if (!byId['ingame-chat-drawer'].classList.contains('hidden')) process.exit(10);

  console.log('PHASE1_FRONTEND_XSS_AND_CHAT_PREP_OK');
  process.exit(0);
});
"""
        out = self._run_node(script)
        self.assertIn('PHASE1_FRONTEND_XSS_AND_CHAT_PREP_OK', out)

    # ── 6. Minor Hardening Fixes: Rate-Limiter Config, Regex Cache & Raw Length Guard, Friendly create_room Errors ──

    def test_11_rate_limiter_env_validation_and_bounds(self):
        # Non-finite, non-positive, and non-numeric values safely fall back to defaults
        invalid_envs = [
            {'CHAT_RATE_LIMIT_MAX_MESSAGES': 'abc', 'CHAT_RATE_LIMIT_WINDOW_SECONDS': 'xyz'},
            {'CHAT_RATE_LIMIT_MAX_MESSAGES': '0', 'CHAT_RATE_LIMIT_WINDOW_SECONDS': 'nan'},
            {'CHAT_RATE_LIMIT_MAX_MESSAGES': '-5', 'CHAT_RATE_LIMIT_WINDOW_SECONDS': 'inf'},
            {'CHAT_RATE_LIMIT_MAX_MESSAGES': '10', 'CHAT_RATE_LIMIT_WINDOW_SECONDS': '-inf'},
            {'CHAT_RATE_LIMIT_MAX_MESSAGES': '10', 'CHAT_RATE_LIMIT_WINDOW_SECONDS': '-3'},
        ]
        for env in invalid_envs:
            with patch.dict(os.environ, env, clear=False):
                lim = build_chat_rate_limiter()
                if env['CHAT_RATE_LIMIT_MAX_MESSAGES'] == '10':
                    self.assertEqual(lim.max_events, 10)
                else:
                    self.assertEqual(lim.max_events, DEFAULT_MAX_MESSAGES)
                self.assertEqual(lim.window_seconds, DEFAULT_WINDOW_SECONDS)

        # Out-of-range finite positive values clamp to documented safe bounds
        with patch.dict(os.environ, {
            'CHAT_RATE_LIMIT_MAX_MESSAGES': '999999',
            'CHAT_RATE_LIMIT_WINDOW_SECONDS': '999999',
        }, clear=False):
            lim_high = build_chat_rate_limiter()
            self.assertEqual(lim_high.max_events, MAX_MAX_MESSAGES)
            self.assertEqual(lim_high.window_seconds, MAX_WINDOW_SECONDS)

        with patch.dict(os.environ, {
            'CHAT_RATE_LIMIT_MAX_MESSAGES': '1',
            'CHAT_RATE_LIMIT_WINDOW_SECONDS': '0.1',
        }, clear=False):
            lim_low = build_chat_rate_limiter()
            self.assertEqual(lim_low.max_events, 1)
            self.assertEqual(lim_low.window_seconds, MIN_WINDOW_SECONDS)

        # Valid custom values are honored
        with patch.dict(os.environ, {
            'CHAT_RATE_LIMIT_MAX_MESSAGES': '12',
            'CHAT_RATE_LIMIT_WINDOW_SECONDS': '30.5',
        }, clear=False):
            lim_ok = build_chat_rate_limiter()
            self.assertEqual(lim_ok.max_events, 12)
            self.assertEqual(lim_ok.window_seconds, 30.5)

        # Direct constructor rejects non-finite / bool inputs safely
        lim_bad_ctor = SlidingWindowRateLimiter(max_events=True, window_seconds=float('nan'))
        self.assertEqual(lim_bad_ctor.max_events, DEFAULT_MAX_MESSAGES)
        self.assertEqual(lim_bad_ctor.window_seconds, DEFAULT_WINDOW_SECONDS)

    def test_12_moderation_regex_cache_and_oversized_raw_input_guard(self):
        _compile_blocklist_patterns.cache_clear()
        contains_blocked_content('hello Alice')
        contains_blocked_content('hello விக்கி')
        info1 = _compile_blocklist_patterns.cache_info()
        self.assertEqual(info1.misses, 1)
        self.assertGreaterEqual(info1.hits, 1)

        # Changing MODERATION_EXTRA_BLOCKLIST produces a new cached pattern tuple automatically
        with patch.dict(os.environ, {'MODERATION_EXTRA_BLOCKLIST': 'uniqueextra99'}):
            self.assertTrue(contains_blocked_content('testing uniqueextra99 here'))
            info2 = _compile_blocklist_patterns.cache_info()
            self.assertEqual(info2.misses, 2)

        # Oversized raw strings are rejected BEFORE expensive Unicode normalization
        with patch('security.moderation.unicodedata.normalize') as mock_norm:
            oversized_name = ' ' * (MAX_PLAYER_NAME_LENGTH * MAX_RAW_LENGTH_MULTIPLIER + 1)
            with self.assertRaises(ValueError):
                validate_player_name(oversized_name)
            oversized_msg = ' ' * (MAX_CHAT_MESSAGE_LENGTH * MAX_RAW_LENGTH_MULTIPLIER + 1)
            with self.assertRaises(ValueError):
                validate_chat_message(oversized_msg, truncate=True)
            mock_norm.assert_not_called()

    def test_13_create_room_malformed_counts_return_friendly_error(self):
        c1 = self._new_client()
        malformed_payloads = [
            {'playerName': 'Alice', 'maxPlayers': 'abc', 'deckCount': 1},
            {'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': 'xyz'},
            {'playerName': 'Alice', 'maxPlayers': None, 'deckCount': 1},
            {'playerName': 'Alice', 'maxPlayers': ['4'], 'deckCount': 1},
            {'playerName': 'Alice', 'maxPlayers': True, 'deckCount': 1},
            {'playerName': 'Alice', 'maxPlayers': 4, 'deckCount': False},
        ]
        for payload in malformed_payloads:
            res = c1.emit('create_room', payload, callback=True)
            self.assertFalse(res['success'], f"Expected failure for {payload}")
            self.assertEqual(res['message'], 'Invalid player count or deck count.')
            self.assertNotIn('invalid literal', res['message'].lower())
            self.assertNotIn('ValueError', res['message'])
            self.assertNotIn('TypeError', res['message'])

        # Valid room creation remains completely unchanged
        ok = c1.emit('create_room', {'playerName': 'Alice', 'maxPlayers': 6, 'deckCount': 2}, callback=True)
        self.assertTrue(ok['success'])
        self.assertEqual(ok['room']['max_players'], 6)
        self.assertEqual(ok['room']['deck_count'], 2)


if __name__ == '__main__':
    unittest.main()
