"""
KAZHUDHAI CLUB — backend/tests/test_stage2d_ui_fixes.py
Regression tests for Phase L-6 Stage 2D UI bug fixes:
  1. Reconnect UI restoration:
     - When `game_state` arrives BEFORE the `reconnect_session` ack callback
       (while OnlineClient._playerId is still null), the ack callback immediately
       re-renders the authoritative buffered state with the verified player ID —
       restoring opponent slots, `(You)` suffix, and active turn countdown timer
       without waiting for another server broadcast.
     - Hidden opponent card privacy is preserved (only card-back divs rendered).
     - TableUI.init({ isReconnect: true }) does not stop an active turn timer
       or strip an existing `(You)` label.
     - TableUI.init({ isReconnect: false }) still resets cleanly for a new match.
  2. Desktop badge overlap:
     - `.centre-area` reserves bottom padding above the absolute `.turn-indicator`.
     - Compact desktop height media query `(min-width: 601px) and (max-height: 760px)`
       keeps `.played-cards-zone` and `.collected-zone` clear of `.turn-indicator`.
     - `frontend/css/table.css` has balanced braces and no duplicate compact media blocks.
  3. Duplicate card count label:
     - `frontend/index.html` has `<span class="self-card-count" id="self-card-count">0 cards</span>`
       with no trailing duplicate `cards` text node.
     - Rendering 0, 1, 13, and 26 cards produces exact singular/plural text
       (`0 cards`, `1 card`, `13 cards`, `26 cards`) without `cards cards`.
"""
import json
import os
import re
import subprocess
import unittest


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
FRONTEND_DIR = os.path.join(REPO_ROOT, 'frontend')
INDEX_HTML = os.path.join(FRONTEND_DIR, 'index.html')
TABLE_CSS = os.path.join(FRONTEND_DIR, 'css', 'table.css')
TABLE_JS = os.path.join(FRONTEND_DIR, 'js', 'ui', 'table.js')
ONLINE_CLIENT_JS = os.path.join(FRONTEND_DIR, 'js', 'game', 'online-client.js')
GAME_CLIENT_JS = os.path.join(FRONTEND_DIR, 'js', 'game', 'game-client.js')


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ['node', '-e', script],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f'Node harness failed (exit {proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}'
        )
    return json.loads(proc.stdout.strip())


class TestStage2DUIFixes(unittest.TestCase):

    def test_01_duplicate_cards_label_removed_in_html_and_runtime(self):
        """Bug 3: index.html has no duplicate trailing 'cards', and TableUI formats singular/plural once."""
        with open(INDEX_HTML, 'r', encoding='utf-8') as f:
            html = f.read()

        self.assertIn('<span class="self-card-count" id="self-card-count">0 cards</span>', html)
        self.assertNotIn('<span id="self-card-count">0</span> cards', html)

        script = r"""
const fs = require('fs');
const vm = require('vm');
const tableCode = fs.readFileSync(process.env.TABLE_JS, 'utf8');

function makeEl(id = '') {
  const classes = new Set();
  const attrs = {};
  const el = {
    id,
    textContent: '',
    innerHTML: '',
    style: {},
    dataset: {},
    children: [],
    className: '',
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, force) => {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c); else classes.add(c);
        } else if (force) {
          classes.add(c);
        } else {
          classes.delete(c);
        }
      },
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] ?? null,
    appendChild: (child) => { el.children.push(child); return child; },
    querySelectorAll: () => [],
    querySelector: () => null,
    addEventListener: () => {},
    remove: () => {},
  };
  return el;
}

const byId = {};
[
  'opponents-top', 'opponents-left', 'opponents-right', 'hand-row', 'hand-container',
  'played-cards-row', 'common-pile-count', 'hud-room-code', 'hud-deck-count',
  'hud-common-count', 'hud-status', 'turn-text', 'attack-banner', 'attack-sub',
  'self-name', 'self-card-count', 'self-avatar', 'self-collected-zone',
  'self-attack-count', 'self-status-badge', 'self-pos-badge', 'btn-play-card',
  'action-hint', 'ingame-menu', 'ingame-menu-backdrop', 'confirm-exit',
  'btn-table-emoji', 'emoji-picker-panel', 'turn-timer-badge', 'turn-countdown-val',
  'btn-spectator-list', 'hud-spectator-count', 'spectator-list-popover',
  'spectator-popover-count', 'spectator-popover-list', 'btn-ingame-chat',
  'spectator-mode-banner', 'action-bar',
].forEach(id => { byId[id] = makeEl(id); });

const document = {
  getElementById: (id) => byId[id] || null,
  querySelector: (sel) => {
    if (sel === '#player-self-area .self-info-row') return makeEl('self-info-row');
    if (sel === '.game-table' || sel === '.table-inner') return makeEl(sel);
    return null;
  },
  querySelectorAll: () => [],
  createElement: (tag) => makeEl(tag),
  addEventListener: () => {},
};

const ctx = {
  document,
  window: {},
  console,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  Date,
  Math,
  OnlineClient: { getPlayerId: () => 'p1' },
  CardRenderer: {
    createCard: (c) => makeEl('card-' + c.id),
    createOpponentFan: (count) => {
      const fan = makeEl('opp-fan');
      fan.className = 'opponent-hand-fan';
      for (let i = 0; i < Math.min(count, 10); i++) {
        const b = makeEl('back-' + i);
        b.className = 'opponent-card-back';
        fan.appendChild(b);
      }
      return fan;
    },
    suitSymbol: (s) => s,
  },
};
vm.createContext(ctx);
vm.runInContext(tableCode + '\nthis.TableUI = TableUI;', ctx);

const outputs = {};
for (const count of [0, 1, 13, 26]) {
  ctx.TableUI.renderPlayers([
    { id: 'p1', name: 'TestPhone', card_count: count, isActive: false },
    { id: 'p2', name: 'TestLaptop', card_count: 10, isActive: true },
  ], 'p1');
  outputs[String(count)] = byId['self-card-count'].textContent;
}
console.log(JSON.stringify(outputs));
"""
        env = os.environ.copy()
        env['TABLE_JS'] = TABLE_JS
        proc = subprocess.run(['node', '-e', script], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(proc.returncode, 0, f'Node failed:\n{proc.stderr}')
        outputs = json.loads(proc.stdout.strip())
        self.assertEqual(outputs['0'], '0 cards')
        self.assertEqual(outputs['1'], '1 card')
        self.assertEqual(outputs['13'], '13 cards')
        self.assertEqual(outputs['26'], '26 cards')
        for val in outputs.values():
            self.assertNotIn('cards cards', val)
            self.assertNotIn('card cards', val)

    def test_02_desktop_turn_pill_and_common_collected_clearance(self):
        """Bug 2: table.css reserves bottom space in .centre-area above absolute .turn-indicator."""
        with open(TABLE_CSS, 'r', encoding='utf-8') as f:
            css = f.read()

        # Balanced braces across table.css
        self.assertEqual(css.count('{'), css.count('}'), 'Unbalanced braces in table.css')

        # Base .centre-area must reserve bottom padding for the turn pill
        centre_match = re.search(r'\.centre-area\s*\{([^}]*)\}', css)
        self.assertIsNotNone(centre_match)
        pad_match = re.search(r'padding-bottom:\s*(\d+)px', centre_match.group(1))
        self.assertIsNotNone(pad_match, '.centre-area must define padding-bottom')
        self.assertGreaterEqual(int(pad_match.group(1)), 32)

        # Exactly one compact desktop safeguard block
        media_hits = re.findall(r'@media\s*\(min-width:\s*601px\)\s*and\s*\(max-height:\s*760px\)', css)
        self.assertEqual(len(media_hits), 1)

        # .turn-indicator must sit above background elements cleanly
        turn_match = re.search(r'\.turn-indicator\s*\{([^}]*)\}', css)
        self.assertIsNotNone(turn_match)
        self.assertIn('z-index: 25', turn_match.group(1))

    def test_03_reconnect_restores_opponent_you_and_timer_immediately(self):
        """Bug 1: Reconnecting restores opponent slot, '(You)' label, and live timer before any second broadcast."""
        script = r"""
const fs = require('fs');
const vm = require('vm');

const tableCode = fs.readFileSync(process.env.TABLE_JS, 'utf8');
const gameClientCode = fs.readFileSync(process.env.GAME_CLIENT_JS, 'utf8');
const onlineClientCode = fs.readFileSync(process.env.ONLINE_CLIENT_JS, 'utf8');

function makeEl(id = '', tag = 'div') {
  const classes = new Set();
  const attrs = {};
  const el = {
    id,
    tagName: tag.toUpperCase(),
    textContent: '',
    innerHTML: '',
    style: {},
    dataset: {},
    children: [],
    className: '',
    disabled: false,
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, force) => {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c); else classes.add(c);
        } else if (force) {
          classes.add(c);
        } else {
          classes.delete(c);
        }
      },
      contains: (c) => classes.has(c),
    },
    setAttribute: (k, v) => { attrs[k] = String(v); },
    getAttribute: (k) => attrs[k] ?? null,
    appendChild: (child) => { el.children.push(child); return child; },
    querySelectorAll: (sel) => {
      const res = [];
      const walk = (n) => {
        for (const ch of (n.children || [])) {
          if (sel === '.opponent-safe-badge' && ch.className.includes('opponent-safe-badge')) res.push(ch);
          if (sel === '.opponent-card-back' && ch.className.includes('opponent-card-back')) res.push(ch);
          walk(ch);
        }
      };
      walk(el);
      return res;
    },
    querySelector: (sel) => {
      if (sel === '.status-text') return makeEl('status-text');
      if (sel === '.player-status-dot') return makeEl('status-dot');
      return null;
    },
    addEventListener: () => {},
    remove: () => {},
  };
  return el;
}

// Clear children whenever innerHTML = ''
function makeContainer(id) {
  const el = makeEl(id);
  let html = '';
  Object.defineProperty(el, 'innerHTML', {
    get: () => html,
    set: (v) => { html = v; if (v === '') el.children = []; },
  });
  return el;
}

const byId = {};
[
  'opponents-top', 'opponents-left', 'opponents-right', 'hand-row', 'hand-container',
  'played-cards-row', 'common-pile-count', 'hud-room-code', 'hud-deck-count',
  'hud-common-count', 'hud-status', 'turn-text', 'attack-banner', 'attack-sub',
  'self-name', 'self-card-count', 'self-avatar', 'self-collected-zone',
  'self-attack-count', 'self-status-badge', 'self-pos-badge', 'btn-play-card',
  'action-hint', 'ingame-menu', 'ingame-menu-backdrop', 'confirm-exit',
  'btn-table-emoji', 'emoji-picker-panel', 'turn-timer-badge', 'turn-countdown-val',
  'btn-spectator-list', 'hud-spectator-count', 'spectator-list-popover',
  'spectator-popover-count', 'spectator-popover-list', 'btn-ingame-chat',
  'spectator-mode-banner', 'action-bar',
].forEach(id => {
  byId[id] = ['opponents-top', 'opponents-left', 'opponents-right', 'hand-row', 'played-cards-row'].includes(id)
    ? makeContainer(id)
    : makeEl(id);
});

const document = {
  getElementById: (id) => byId[id] || null,
  querySelector: (sel) => {
    if (sel === '#player-self-area .self-info-row') return makeEl('self-info-row');
    if (sel === '.game-table' || sel === '.table-inner') return makeEl(sel);
    return null;
  },
  querySelectorAll: () => [],
  createElement: (tag) => makeEl('', tag),
  addEventListener: () => {},
};

const listeners = {};
let ackFn = null;
const fakeSocket = {
  connected: true,
  id: 'sid_reconn_1',
  on: (evt, fn) => { listeners[evt] = fn; },
  off: () => {},
  emit: (evt, payload, cb) => {
    if (evt === 'reconnect_session') {
      ackFn = cb;
    }
  },
  io: { on: () => {} },
};

const intervals = new Map();
let nextIntervalId = 1;

const ctx = {
  document,
  window: { location: { origin: 'https://kazhudhai-club.pages.dev' } },
  console: { log: () => {}, warn: () => {}, error: () => {} },
  io: () => fakeSocket,
  setTimeout,
  clearTimeout,
  setInterval: (fn) => { const id = nextIntervalId++; intervals.set(id, fn); return id; },
  clearInterval: (id) => { intervals.delete(id); },
  Date,
  Math,
  showToast: () => {},
  Screens: { go: () => {}, current: () => 'screen-game' },
  Storage: { saveActiveSession: () => {}, getTabSession: () => null, clearActiveSession: () => {} },
  MenuUI: { showWaitingRoom: () => {}, updateWaitingRoom: () => {}, hideWaitingRoom: () => {}, clearLobbyChat: () => {} },
  VoiceClient: { startVoice: () => {} },
  CardRenderer: {
    createCard: (c) => makeEl('card-' + c.id),
    createOpponentFan: (count) => {
      const fan = makeEl('opp-fan');
      fan.className = 'opponent-hand-fan';
      for (let i = 0; i < Math.min(count, 10); i++) {
        const b = makeEl('back-' + i);
        b.className = 'opponent-card-back';
        fan.appendChild(b);
      }
      return fan;
    },
    suitSymbol: (s) => s,
  },
};

// Minimal App mirror of main.js renderOnlineState -> _renderState flow
ctx.App = {
  activateGameBackGuard: () => {},
  renderOnlineState: (state) => {
    ctx.GameClient.setState(state);
    const myId = ctx.OnlineClient.getPlayerId();
    ctx.TableUI.renderPlayers(state.players || [], myId);
    const isMyTurn = Boolean(state.current_player_id && myId && state.current_player_id === myId);
    const currentOpp = (state.players || []).find(p => p.id === state.current_player_id);
    ctx.TableUI.setTurn(isMyTurn ? 'Your' : `${currentOpp ? currentOpp.name : 'Opponent'}'s`, isMyTurn);
    ctx.TableUI.updateTurnTimer(state.turn_deadline, state.turn_duration || 30);
    ctx.TableUI.updateCommonPile(state.common_pile_count || 0);
  },
};

vm.createContext(ctx);
vm.runInContext(gameClientCode + '\nthis.GameClient = GameClient;', ctx);
vm.runInContext(tableCode + '\nthis.TableUI = TableUI;', ctx);
vm.runInContext(onlineClientCode + '\nthis.OnlineClient = OnlineClient;', ctx);

ctx.Storage.getActiveSession = () => null;
(async () => {
ctx.OnlineClient.initConnection();
await new Promise(r => setImmediate(r));
// Start reconnect_session while _playerId is still null
await ctx.OnlineClient.reconnectSession('tok_abc123', 'KZEG8E', 'p1');

const earlyState = {
  match_id: 'match_1',
  room_code: 'KZEG8E',
  deck_count: 1,
  status: 'playing',
  current_player_id: 'p2',
  turn_deadline: (Date.now() / 1000) + 22,
  turn_duration: 30,
  common_pile_count: 4,
  players: [
    { id: 'p1', name: 'TestLaptop', card_count: 24, connection_status: 'connected' },
    { id: 'p2', name: 'TestPhone', card_count: 24, connection_status: 'connected' },
  ],
  played_cards: [],
  my_hand: [{ id: 'c1', suit: 'S', rank: '10' }],
};

// Server emits game_state BEFORE ack callback returns!
listeners['game_state'](earlyState);
const beforeAck = {
  oppCountTop: byId['opponents-top'].children.length,
  oppCountLeft: byId['opponents-left'].children.length,
  oppCountRight: byId['opponents-right'].children.length,
};

// Now ack callback returns with verified player_id (NO second game_state emitted!)
ackFn({
  success: true,
  room_code: 'KZEG8E',
  player_id: 'p1',
  player_name: 'TestLaptop',
  is_host: false,
  room_status: 'playing',
  room: { deck_count: 1 },
});

const oppSlot = byId['opponents-top'].children[0] || null;
const oppCountTopAfterAck = byId['opponents-top'].children.length;
const oppBackCount = oppSlot ? oppSlot.querySelectorAll('.opponent-card-back').length : 0;
const oppText = JSON.stringify(oppSlot || {});

// Transient reconnect call to TableUI.init({ isReconnect: true }) must NOT drop (You) or stop timer
const timerCountBeforeReinit = intervals.size;
ctx.TableUI.init({ roomCode: 'KZEG8E', deckCount: 1, playerName: 'TestLaptop', isReconnect: true });
const selfNameAfterReinit = byId['self-name'].textContent;
const selfCardCountAfterReinit = byId['self-card-count'].textContent;
const turnTextAfterReinit = byId['turn-text'].textContent;
const timerHiddenAfterReinit = byId['turn-timer-badge'].classList.contains('hidden');
const timerValueAfterReinit = Number(byId['turn-countdown-val'].textContent);
const commonPileAfterReinit = byId['common-pile-count'].textContent;
const timerCountAfterReinit = intervals.size;

// Fresh match init (isReconnect: false) MUST still reset timer, opponents, and selfName
ctx.TableUI.init({ roomCode: 'NEW123', deckCount: 1, playerName: 'FreshPlayer' });
const timerCountAfterFresh = intervals.size;
const oppCountTopAfterFresh = byId['opponents-top'].children.length;
const selfNameAfterFresh = byId['self-name'].textContent;

console.log(JSON.stringify({
  beforeAck,
  afterAck: {
    oppCountTop: oppCountTopAfterAck,
    oppSlotId: oppSlot ? oppSlot.id : null,
    oppBackCount,
    oppContainsSecretSuit: oppText.includes('"suit"') || oppText.includes('"rank"') || oppText.includes('c1'),
    selfName: selfNameAfterReinit,
    selfCardCount: selfCardCountAfterReinit,
    turnText: turnTextAfterReinit,
    timerHidden: timerHiddenAfterReinit,
    timerValue: timerValueAfterReinit,
    commonPile: commonPileAfterReinit,
    timerCountBeforeReinit,
    timerCountAfterReinit,
    timerCountAfterFresh,
    oppCountTopAfterFresh,
    selfNameAfterFresh,
  },
}));
})().catch((err) => { console.error(err); process.exit(1); });
"""
        env = os.environ.copy()
        env['TABLE_JS'] = TABLE_JS
        env['GAME_CLIENT_JS'] = GAME_CLIENT_JS
        env['ONLINE_CLIENT_JS'] = ONLINE_CLIENT_JS
        proc = subprocess.run(['node', '-e', script], capture_output=True, text=True, env=env, check=False)
        self.assertEqual(proc.returncode, 0, f'Node failed:\n{proc.stderr}')
        data = json.loads(proc.stdout.strip())

        # Pre-ack race reproduced: opponent slot was blank before ack callback
        self.assertEqual(data['beforeAck']['oppCountTop'], 0)
        self.assertEqual(data['beforeAck']['oppCountLeft'], 0)
        self.assertEqual(data['beforeAck']['oppCountRight'], 0)

        # Post-ack immediate restoration (with NO second game_state emitted)
        after = data['afterAck']
        self.assertEqual(after['oppCountTop'], 1)
        self.assertEqual(after['oppSlotId'], 'opp-slot-p2')
        self.assertGreater(after['oppBackCount'], 0)
        self.assertFalse(after['oppContainsSecretSuit'])
        self.assertEqual(after['selfName'], 'TestLaptop (You)')
        self.assertEqual(after['selfCardCount'], '24 cards')
        self.assertIn("TestPhone's", after['turnText'])
        self.assertFalse(after['timerHidden'])
        self.assertGreater(after['timerValue'], 0)
        self.assertEqual(str(after['commonPile']), '4')
        self.assertGreaterEqual(after['timerCountBeforeReinit'], 1)
        self.assertEqual(after['timerCountAfterReinit'], after['timerCountBeforeReinit'])

        # Fresh match init still resets properly
        self.assertEqual(after['timerCountAfterFresh'], 0)
        self.assertEqual(after['oppCountTopAfterFresh'], 0)
        self.assertEqual(after['selfNameAfterFresh'], 'FreshPlayer')


if __name__ == '__main__':
    unittest.main()
