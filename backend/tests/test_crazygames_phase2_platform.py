"""
KAZHUDHAI CLUB — test_crazygames_phase2_platform.py
Regression & validation tests for CrazyGames Phase 2:
  - Isolated static build output (dist/crazygames/)
  - Strictly relative asset paths & excluded PWA/TWA files
  - Official CrazyGames SDK v3 script tag & initialization
  - Platform detection ('crazygames', 'android_twa', 'web')
  - Backend URL resolution (Render HTTPS/WSS for CrazyGames; relative same-origin for web/TWA)
  - Socket.IO config (transports: ['websocket', 'polling'], external cold-start handling)
  - SDK lifecycle hooks (loadingStart/Stop, gameplayStart/Stop)
  - Dynamic settings sync (disableChat, muteAudio) & ad audio mute/restore
  - Safe fallback when SDK is missing, throws, or in 'disabled' environment
  - Optional user/data SDK wrappers with localStorage fallback
  - Existing standalone website & Android TWA preservation
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT_DIR))

from scripts.build_crazygames import (
    CRAZYGAMES_SDK_V3_URL,
    DEFAULT_BACKEND_URL,
    EXCLUDED_TOP_LEVEL,
    FRONTEND_DIR,
    OUTPUT_DIR,
    build_crazygames,
    validate_bundle,
)


class TestCrazyGamesPhase2Platform(unittest.TestCase):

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
        return result.stdout.strip()

    # ── 1. Isolated Build & Relative Asset Path Validation ──

    def test_01_build_crazygames_bundle_is_valid_and_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_out = Path(tmp) / 'crazygames'
            file_count, total_bytes, errors = build_crazygames(
                backend_url=DEFAULT_BACKEND_URL,
                output_dir=tmp_out,
            )
            self.assertEqual(errors, [], f'Bundle validation errors: {errors}')
            self.assertGreater(file_count, 20)
            self.assertLess(total_bytes, 20 * 1024 * 1024)

            # Forbidden PWA / TWA artifacts must not exist in CrazyGames build
            for forbidden in EXCLUDED_TOP_LEVEL:
                self.assertFalse((tmp_out / forbidden).exists(), f'{forbidden} leaked into bundle')

            html = (tmp_out / 'index.html').read_text(encoding='utf-8')
            self.assertIn(CRAZYGAMES_SDK_V3_URL, html)
            self.assertIn(DEFAULT_BACKEND_URL, html)
            self.assertIn("platform: 'crazygames'", html)
            self.assertNotIn('manifest.json', html)
            self.assertNotIn('service-worker.js', html)
            self.assertNotIn('serviceWorker', html)

            # Verify zero root-relative paths in index.html
            for match in re.finditer(r'\b(?:href|src)=["\']([^"\']+)["\']', html, re.IGNORECASE):
                ref = match.group(1).strip()
                if not ref.startswith(('http://', 'https://', 'data:', '#')):
                    self.assertFalse(ref.startswith('/'), f'Found root-relative path: {ref}')

            # Verify existing frontend/ production files remain untouched
            self.assertTrue((FRONTEND_DIR / 'manifest.json').exists())
            self.assertTrue((FRONTEND_DIR / 'service-worker.js').exists())
            self.assertTrue((FRONTEND_DIR / '.well-known' / 'assetlinks.json').exists())
            prod_html = (FRONTEND_DIR / 'index.html').read_text(encoding='utf-8')
            self.assertIn('manifest.json', prod_html)
            self.assertIn('/service-worker.js', prod_html)
            self.assertNotIn('crazygames-sdk-v3.js', prod_html)

    def test_02_validate_bundle_catches_forbidden_files_and_absolute_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_dir = Path(tmp) / 'bad'
            build_crazygames(backend_url=DEFAULT_BACKEND_URL, output_dir=bad_dir)
            # Inject forbidden artifacts and a root-relative path
            (bad_dir / 'service-worker.js').write_text('// bad', encoding='utf-8')
            index_file = bad_dir / 'index.html'
            index_file.write_text(
                index_file.read_text(encoding='utf-8').replace('css/main.css', '/css/main.css'),
                encoding='utf-8',
            )
            errors = validate_bundle(bad_dir, DEFAULT_BACKEND_URL)
            self.assertTrue(any('service-worker.js' in e for e in errors))
            self.assertTrue(any('/css/main.css' in e for e in errors))

    # ── 2. Platform Detection & Backend URL Resolution ──

    def test_03_platform_detection_web_twa_and_crazygames(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync('frontend/js/utils/platform.js', 'utf8');

function loadWith(overrides) {
  const ctx = {
    console,
    window: Object.assign({ location: { hostname: 'kazhudhai-club.onrender.com', protocol: 'https:', host: 'kazhudhai-club.onrender.com' } }, overrides.window || {}),
    document: Object.assign({ referrer: '' }, overrides.document || {}),
    navigator: Object.assign({ userAgent: 'Mozilla/5.0' }, overrides.navigator || {}),
    setTimeout, clearTimeout, Promise, Set, Object, String, Boolean, Error,
  };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(code, ctx);
  return ctx.window.PlatformAdapter;
}

// 1. Standalone web
const web = loadWith({});
if (web.getPlatform() !== 'web' || !web.isStandaloneWeb() || web.isCrazyGames() || web.isTwa()) process.exit(1);
if (web.getApiBaseUrl() !== '') process.exit(2);
if (web.buildApiUrl('/api/offline') !== '/api/offline') process.exit(3);
if (web.getSocketServerUrl() !== undefined) process.exit(4);
if (web.isExternalBackend() !== false) process.exit(5);

// 2. Android TWA (android-app:// referrer)
const twa = loadWith({ document: { referrer: 'android-app://com.kazhudhai.club' } });
if (twa.getPlatform() !== 'android_twa' || !twa.isTwa() || twa.isCrazyGames()) process.exit(6);
if (twa.buildApiUrl('/api/rooms/public') !== '/api/rooms/public') process.exit(7);
if (twa.getSocketServerUrl() !== undefined) process.exit(8);

// 3. CrazyGames isolated build config
const cg = loadWith({
  window: {
    location: { hostname: 'builds.crazygames.com', protocol: 'https:', host: 'builds.crazygames.com' },
    KAZHUDHAI_PLATFORM_CONFIG: { platform: 'crazygames', backendUrl: 'https://kazhudhai-club.onrender.com/', disableChat: false },
  }
});
if (cg.getPlatform() !== 'crazygames' || !cg.isCrazyGames() || cg.isStandaloneWeb()) process.exit(9);
if (cg.getApiBaseUrl() !== 'https://kazhudhai-club.onrender.com') process.exit(10);
if (cg.buildApiUrl('/api/offline') !== 'https://kazhudhai-club.onrender.com/api/offline') process.exit(11);
if (cg.buildApiUrl('/api/rooms/public') !== 'https://kazhudhai-club.onrender.com/api/rooms/public') process.exit(12);
if (cg.getSocketServerUrl() !== 'https://kazhudhai-club.onrender.com') process.exit(13);
if (cg.isExternalBackend() !== true) process.exit(14);

console.log('PLATFORM_DETECT_OK');
"""
        self.assertEqual(self._run_node(script), 'PLATFORM_DETECT_OK')

    # ── 3. CrazyGames SDK v3 Lifecycle, Settings, Audio Mute & Ad Wrappers ──

    def test_04_sdk_v3_lifecycle_settings_and_ad_audio_restore(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const platformJs = fs.readFileSync('frontend/js/utils/platform.js', 'utf8');
const soundJs = fs.readFileSync('frontend/js/utils/sound.js', 'utf8');

const calls = [];
let settingsCb = null;
const ls = new Map();

const mockSdk = {
  environment: 'crazygames',
  init: async () => { calls.push('init'); },
  game: {
    settings: { muteAudio: false, disableChat: false },
    loadingStart: () => calls.push('loadingStart'),
    loadingStop: () => calls.push('loadingStop'),
    gameplayStart: () => calls.push('gameplayStart'),
    gameplayStop: () => calls.push('gameplayStop'),
    addSettingsChangeListener: (cb) => { calls.push('addListener'); settingsCb = cb; },
    removeSettingsChangeListener: () => { calls.push('removeListener'); },
  },
  user: {
    getUser: async () => ({ username: 'CGPlayer' }),
    getUserToken: async () => 'mock-jwt-token',
  },
  data: {
    getItem: (k) => (ls.has(k) ? ls.get(k) : null),
    setItem: (k, v) => ls.set(k, v),
    removeItem: (k) => ls.delete(k),
  },
};

const voiceMutedHistory = [];
const ctx = {
  console,
  window: {
    location: { hostname: 'games.crazygames.com', protocol: 'https:', host: 'games.crazygames.com' },
    KAZHUDHAI_PLATFORM_CONFIG: { platform: 'crazygames', backendUrl: 'https://kazhudhai-club.onrender.com', disableChat: false },
    CrazyGames: { SDK: mockSdk },
  },
  document: { referrer: '' },
  navigator: { userAgent: 'Mozilla/5.0' },
  VoiceClient: { setPlatformMuted: (v) => voiceMutedHistory.push(v) },
  localStorage: { getItem: (k) => ls.get(k) || null, setItem: (k, v) => ls.set(k, v), removeItem: (k) => ls.delete(k) },
  setTimeout, clearTimeout, setInterval, clearInterval, Promise, Set, Map, Object, String, Boolean, Number, Math, Uint8Array, Error,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(soundJs + '\n' + platformJs + '\nglobalThis.Sound = Sound;', ctx);
const P = ctx.window.PlatformAdapter;
const S = ctx.Sound;

(async () => {
  // Verify loading/gameplay are idempotent & deferred until init resolves
  P.loadingStart();
  P.loadingStart();
  await P.init();
  P.loadingStop();
  P.loadingStop();
  P.gameplayStart();
  P.gameplayStart();
  P.gameplayStop();
  P.gameplayStop();

  if (!calls.includes('init') || !calls.includes('addListener')) process.exit(1);
  if (calls.filter(c => c === 'loadingStart').length !== 1) process.exit(2);
  if (calls.filter(c => c === 'loadingStop').length !== 1) process.exit(3);
  if (calls.filter(c => c === 'gameplayStart').length !== 1) process.exit(4);
  if (calls.filter(c => c === 'gameplayStop').length !== 1) process.exit(5);

  // Dynamic settings change: disableChat + muteAudio
  S.setEnabled(true);
  S.setMusicEnabled(true);
  settingsCb({ muteAudio: true, disableChat: true });
  if (!P.isChatDisabled() || ctx.window.KAZHUDHAI_PLATFORM_CONFIG.disableChat !== true) process.exit(6);
  if (!P.isAudioMutedByPlatform() || !S.isPlatformMuted()) process.exit(7);
  if (voiceMutedHistory[voiceMutedHistory.length - 1] !== true) process.exit(8);
  // User preferences remain preserved underneath platform mute!
  if (!S.isEnabled() || !S.isMusicEnabled()) process.exit(9);

  // Ad mute/restore keeps audio muted while platform muteAudio is true, then restores once both clear
  const adCbs = P.wrapAdCallbacks({});
  adCbs.adStarted();
  adCbs.adFinished();
  if (!P.isAudioMutedByPlatform()) process.exit(10); // still muted by global setting
  settingsCb({ muteAudio: false, disableChat: false });
  if (P.isAudioMutedByPlatform() || S.isPlatformMuted()) process.exit(11);
  if (P.isChatDisabled()) process.exit(12);
  // Ad error also restores audio safely
  adCbs.adStarted();
  if (!S.isPlatformMuted()) process.exit(13);
  adCbs.adError('unfilled', {});
  if (S.isPlatformMuted()) process.exit(14);

  // Optional User & Data APIs
  const user = await P.getPlatformUser();
  const token = await P.getPlatformUserToken();
  if (!user || user.username !== 'CGPlayer' || token !== 'mock-jwt-token') process.exit(15);
  P.dataSet('k1', 'v1');
  if (P.dataGet('k1') !== 'v1') process.exit(16);
  P.dataRemove('k1');
  if (P.dataGet('k1') !== null) process.exit(17);

  P.destroy();
  if (!calls.includes('removeListener')) process.exit(18);
  console.log('SDK_V3_LIFECYCLE_OK');
})();
"""
        self.assertEqual(self._run_node(script), 'SDK_V3_LIFECYCLE_OK')

    # ── 4. SDK Unavailable / Disabled Fallback Safety ──

    def test_05_sdk_disabled_and_missing_fallbacks_never_throw(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync('frontend/js/utils/platform.js', 'utf8');

async function testCase(sdkObj, label) {
  const ls = new Map();
  const ctx = {
    console: { info: () => {}, warn: () => {}, log: () => {}, error: () => {} },
    window: {
      location: { hostname: 'example.com', protocol: 'https:', host: 'example.com' },
      KAZHUDHAI_PLATFORM_CONFIG: { platform: 'crazygames', backendUrl: 'https://kazhudhai-club.onrender.com', disableChat: false },
      CrazyGames: sdkObj ? { SDK: sdkObj } : undefined,
    },
    document: { referrer: '' },
    navigator: { userAgent: 'Mozilla/5.0' },
    localStorage: { getItem: (k) => ls.get(k) || null, setItem: (k, v) => ls.set(k, v), removeItem: (k) => ls.delete(k) },
    setTimeout, clearTimeout, Promise, Set, Object, String, Boolean, Error,
  };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(code, ctx);
  const P = ctx.window.PlatformAdapter;
  const info = await P.init();
  if (info.sdkReady !== false) throw new Error(label + ': sdkReady should be false');
  P.loadingStart(); P.loadingStop(); P.gameplayStart(); P.gameplayStop();
  if ((await P.getPlatformUser()) !== null) throw new Error(label + ': user should be null');
  if ((await P.getPlatformUserToken()) !== null) throw new Error(label + ': token should be null');
  P.dataSet('fallback', 'ok');
  if (P.dataGet('fallback') !== 'ok') throw new Error(label + ': localStorage fallback failed');
}

(async () => {
  // Missing SDK
  await testCase(null, 'missing');
  // Disabled environment (calling SDK game methods would throw!)
  await testCase({
    environment: 'disabled',
    init: async () => {},
    game: {
      loadingStart: () => { throw new Error('MUST NOT CALL loadingStart in disabled env'); },
      gameplayStart: () => { throw new Error('MUST NOT CALL gameplayStart in disabled env'); },
    },
  }, 'disabled');
  // Throwing init()
  await testCase({
    environment: 'crazygames',
    init: async () => { throw new Error('network blocked'); },
  }, 'init_error');
  console.log('SDK_FALLBACK_OK');
})();
"""
        self.assertEqual(self._run_node(script), 'SDK_FALLBACK_OK')

    # ── 5. Backend Connectivity: Socket.IO, Offline API & Public Rooms ──

    def test_06_crazygames_api_endpoints_and_socketio_config(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const platformJs = fs.readFileSync('frontend/js/utils/platform.js', 'utf8');
const offlineEngineJs = fs.readFileSync('frontend/js/game/offline-engine.js', 'utf8');
const offlineJs = fs.readFileSync('frontend/js/game/offline-client.js', 'utf8');
const onlineJs = fs.readFileSync('frontend/js/game/online-client.js', 'utf8');

const fetchedUrls = [];
let socketCall = null;

const fakeSocket = {
  connected: true,
  id: 'sid1',
  on: () => {},
  once: () => {},
  off: () => {},
  emit: () => {},
  io: { on: () => {} },
};

const ctx = {
  console,
  crypto: require('crypto').webcrypto,
  fetch: async (url) => {
    fetchedUrls.push(url);
    throw new Error('NETWORK_FORBIDDEN_IN_CRAZYGAMES_OFFLINE');
  },
  XMLHttpRequest: function() { throw new Error('XHR_FORBIDDEN'); },
  WebSocket: function() { throw new Error('WS_FORBIDDEN'); },
  io: (url, opts) => {
    socketCall = { url, opts };
    return fakeSocket;
  },
  window: {
    location: { hostname: 'builds.crazygames.com', protocol: 'https:', host: 'builds.crazygames.com' },
    KAZHUDHAI_PLATFORM_CONFIG: { platform: 'crazygames', backendUrl: 'https://kazhudhai-club.onrender.com', disableChat: false },
    addEventListener: () => {},
  },
  document: { referrer: '', getElementById: () => null, querySelectorAll: () => [] },
  navigator: { userAgent: 'Mozilla/5.0' },
  showToast: () => {},
  setTimeout, clearTimeout, setInterval, clearInterval, AbortController, Promise, Set, Map, Array, Object, String, Number, Boolean, Math, Uint8Array, Uint32Array, Error, Date, encodeURIComponent,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(platformJs + '\n' + offlineEngineJs + '\n' + offlineJs + '\n' + onlineJs + '\nglobalThis.OfflineEngine = OfflineEngine; globalThis.OfflineClient = OfflineClient; globalThis.OnlineClient = OnlineClient;', ctx);

(async () => {
  // Play a complete CrazyGames offline match to finish with ZERO network calls
  let st = await ctx.OfflineClient.startGame({ playerName: 'Alice', playerCount: 4, deckCount: 1, difficulty: 'medium' });
  const firstGameId = ctx.OfflineClient.getGameId();
  if (!firstGameId || st.game_id !== firstGameId) throw new Error('Expected valid local gameId');
  const polled = await ctx.OfflineClient.getState();
  if (!polled || polled.game_id !== firstGameId) throw new Error('Expected valid local getState()');

  let steps = 0;
  while (st.status === 'playing' && steps < 3000) {
    if (st.is_my_turn) {
      const legal = st.legal_suit ? st.my_hand.filter(c => c.suit === st.legal_suit) : st.my_hand;
      const pick = (legal.length ? legal : st.my_hand)[0];
      const res = await ctx.OfflineClient.playCard(pick.id);
      if (!res || res.status !== 'ok') throw new Error('Local playCard failed');
      st = res.state;
    } else {
      const res = await ctx.OfflineClient.step();
      if (!res || res.action_type !== 'ai_play') throw new Error('Local step failed');
      st = res.state;
    }
    steps += 1;
  }
  if (st.status !== 'finished') throw new Error('Offline match did not finish');

  // Reset & restart cleanly
  ctx.OfflineClient.reset();
  if (ctx.OfflineClient.getGameId() !== null) throw new Error('Expected null gameId after reset');
  if ((await ctx.OfflineClient.getState()) !== null) throw new Error('Expected null state after reset');
  const restarted = await ctx.OfflineClient.startGame({ playerName: 'Alice', playerCount: 2, deckCount: 1, difficulty: 'easy' });
  if (!restarted || restarted.status !== 'playing' || restarted.common_pile_count !== 0) {
    throw new Error('Restart failed');
  }
  if (fetchedUrls.length !== 0) {
    throw new Error('Expected ZERO network calls during CrazyGames offline play, got: ' + JSON.stringify(fetchedUrls));
  }

  // Online mode must still connect to Render Socket.IO backend
  await ctx.OnlineClient.initConnection();
  if (!socketCall || socketCall.url !== 'https://kazhudhai-club.onrender.com') {
    throw new Error('Unexpected Socket.IO URL: ' + JSON.stringify(socketCall));
  }
  if (JSON.stringify(socketCall.opts.transports) !== JSON.stringify(['websocket', 'polling'])) {
    throw new Error('Unexpected Socket.IO transports: ' + JSON.stringify(socketCall.opts.transports));
  }
  if (socketCall.opts.reconnection !== true) {
    throw new Error('Socket.IO reconnection must be enabled');
  }
  if (socketCall.opts.timeout < 20000) {
    throw new Error('External Render backend timeout should handle cold starts');
  }

  console.log('CONNECTIVITY_OK');
})();
"""
        self.assertEqual(self._run_node(script), 'CONNECTIVITY_OK')

    def test_07_standalone_web_retains_relative_endpoints_and_same_origin_socket(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const platformJs = fs.readFileSync('frontend/js/utils/platform.js', 'utf8');
const offlineJs = fs.readFileSync('frontend/js/game/offline-client.js', 'utf8');
const onlineJs = fs.readFileSync('frontend/js/game/online-client.js', 'utf8');

let fetchedUrl = null;
let socketCall = null;
const ctx = {
  console,
  fetch: async (url) => { fetchedUrl = url; return { ok: true, json: async () => ({ game_id: 'g2' }) }; },
  io: (url, opts) => {
    socketCall = { url, opts };
    return { connected: true, id: 's2', on: () => {}, once: () => {}, off: () => {}, emit: () => {}, io: { on: () => {} } };
  },
  window: {
    location: { hostname: 'kazhudhai-club.onrender.com', protocol: 'https:', host: 'kazhudhai-club.onrender.com' },
    addEventListener: () => {},
  },
  document: { referrer: '', getElementById: () => null, querySelectorAll: () => [] },
  navigator: { userAgent: 'Mozilla/5.0' },
  showToast: () => {},
  setTimeout, clearTimeout, setInterval, clearInterval, AbortController, Promise, Set, Object, String, Boolean, Error, Date, encodeURIComponent,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(platformJs + '\n' + offlineJs + '\n' + onlineJs + '\nglobalThis.OfflineClient = OfflineClient; globalThis.OnlineClient = OnlineClient;', ctx);

(async () => {
  await ctx.OfflineClient.startGame({ playerName: 'Alice', playerCount: 4, deckCount: 1 });
  if (fetchedUrl !== '/api/offline/start') throw new Error('Expected relative /api/offline/start, got ' + fetchedUrl);
  await ctx.OnlineClient.initConnection();
  if (!socketCall || socketCall.url !== undefined) throw new Error('Expected same-origin undefined socket URL');
  if (JSON.stringify(socketCall.opts.transports) !== JSON.stringify(['websocket', 'polling'])) process.exit(2);
  console.log('STANDALONE_PRESERVED_OK');
})();
"""
        self.assertEqual(self._run_node(script), 'STANDALONE_PRESERVED_OK')

    def test_08_voice_client_platform_mute_preserves_user_deafen_state(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const voiceJs = fs.readFileSync('frontend/js/game/voice-client.js', 'utf8');

const ctx = {
  console,
  window: { addEventListener: () => {} },
  document: { getElementById: () => null, addEventListener: () => {} },
  setTimeout, clearTimeout, setInterval, clearInterval, Promise, Map, Set, Object, String, Boolean, Math, Uint8Array, Error,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(voiceJs + '\nglobalThis.VoiceClient = VoiceClient;', ctx);

const V = ctx.VoiceClient;
if (typeof V.setPlatformMuted !== 'function') process.exit(1);
if (V.isDeafened() !== false || V.isPlatformMuted() !== false) process.exit(2);
V.setPlatformMuted(true);
if (V.isPlatformMuted() !== true || V.isDeafened() !== false) process.exit(3);
V.setPlatformMuted(false);
if (V.isPlatformMuted() !== false || V.isDeafened() !== false) process.exit(4);
console.log('VOICE_MUTE_OK');
"""
        self.assertEqual(self._run_node(script), 'VOICE_MUTE_OK')


    def test_09_menu_public_rooms_and_dynamic_chat_disable_in_crazygames(self):
        script = r"""
const fs = require('fs');
const vm = require('vm');
const platformJs = fs.readFileSync('frontend/js/utils/platform.js', 'utf8');
const menuJs = fs.readFileSync('frontend/js/ui/menu.js', 'utf8');
const tableJs = fs.readFileSync('frontend/js/ui/table.js', 'utf8');
const mainJs = fs.readFileSync('frontend/js/main.js', 'utf8');

class El {
  constructor(tag, id = '') {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.className = '';
    this.textContent = '';
    this.innerHTML = '';
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.value = '';
    this.disabled = false;
    this.classList = {
      add: (...c) => { const s = new Set(this.className.split(/\s+/).filter(Boolean)); c.forEach(x => s.add(x)); this.className = [...s].join(' '); },
      remove: (...c) => { const s = new Set(this.className.split(/\s+/).filter(Boolean)); c.forEach(x => s.delete(x)); this.className = [...s].join(' '); },
      toggle: (c, f) => { const n = f === undefined ? !this.classList.contains(c) : !!f; n ? this.classList.add(c) : this.classList.remove(c); },
      contains: (c) => this.className.split(/\s+/).filter(Boolean).includes(c),
    };
  }
  appendChild(c) { this.children.push(c); return c; }
  addEventListener(e, fn) { this['_on_' + e] = fn; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
}

const byId = {};
const getEl = (id) => (byId[id] || (byId[id] = new El('div', id)));
const fetchedUrls = [];
let settingsCb = null;

const ctx = {
  console,
  fetch: (url) => { fetchedUrls.push(url); return Promise.resolve({ ok: true, json: () => Promise.resolve([]) }); },
  window: {
    location: { hostname: 'builds.crazygames.com', protocol: 'https:', host: 'builds.crazygames.com', href: 'https://builds.crazygames.com/' },
    history: { state: {}, pushState: () => {}, replaceState: () => {}, back: () => {}, go: () => {} },
    KAZHUDHAI_PLATFORM_CONFIG: { platform: 'crazygames', backendUrl: 'https://kazhudhai-club.onrender.com', disableChat: false },
    CrazyGames: {
      SDK: {
        environment: 'crazygames',
        init: async () => {},
        game: {
          settings: { muteAudio: false, disableChat: false },
          loadingStart: () => {},
          loadingStop: () => {},
          gameplayStart: () => {},
          gameplayStop: () => {},
          addSettingsChangeListener: (cb) => { settingsCb = cb; },
          removeSettingsChangeListener: () => {},
        },
      },
    },
    addEventListener: () => {},
  },
  document: {
    referrer: '',
    body: new El('body'),
    getElementById: getEl,
    createElement: (t) => new El(t),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
  navigator: { userAgent: 'Mozilla/5.0' },
  Storage: { getSettings: () => ({ sfx: true, music: false, animations: true, theme: 'green' }), getPlayerName: () => 'Alice', getLastPlayerCount: () => 4, getLastDeckCount: () => 1, getLastDifficulty: () => 'medium', savePlayerName: () => {}, saveSettings: () => {}, saveLastPlayerCount: () => {}, saveLastDeckCount: () => {}, saveLastDifficulty: () => {}, getActiveSession: () => null },
  Sound: { unlock: () => {}, click: () => {}, setEnabled: () => {}, setMusicEnabled: () => {}, setPlatformMuted: () => {} },
  Animations: { setEnabled: () => {} },
  GameClient: { isActive: () => false, getState: () => null, setState: () => {}, reset: () => {} },
  OnlineClient: { getRoomCode: () => 'KZ1234', getCurrentSenderId: () => 'p1', isSpectator: () => false },
  showToast: () => {},
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 1, clearInterval: () => {},
  AbortController: function() { this.signal = {}; this.abort = () => {}; },
  Date, Set, Map, Array, Object, String, Number, Boolean, Math, Error, Promise,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(platformJs + '\n' + menuJs + '\n' + tableJs + '\n' + mainJs + '\nglobalThis.MenuUI = MenuUI; globalThis.TableUI = TableUI; globalThis.App = App;', ctx);

(async () => {
  await ctx.window.PlatformAdapter.init();
  const tabBtn = { dataset: { tab: 'tab-public-rooms' }, classList: new El('b').classList, addEventListener(e, fn) { this._click = fn; } };
  ctx.document.querySelectorAll = (sel) => (sel === '.online-tab-btn' ? [tabBtn] : []);
  ctx.MenuUI.init();
  ctx.App.init();
  tabBtn._click();

  setImmediate(() => {
    if (!fetchedUrls.includes('https://kazhudhai-club.onrender.com/api/rooms/public')) {
      throw new Error('Expected Render public rooms URL in: ' + JSON.stringify(fetchedUrls));
    }
    if (fetchedUrls.includes('https://kazhudhai-club.onrender.com/api/health')) {
      throw new Error('CrazyGames initial startup must NOT poll /api/health: ' + JSON.stringify(fetchedUrls));
    }
    // Dynamic SDK disableChat=true immediately hides lobby chat & blocks in-match drawer
    getEl('lobby-chat-box').classList.remove('hidden');
    getEl('ingame-chat-drawer').classList.remove('hidden');
    settingsCb({ disableChat: true, muteAudio: false });
    if (!getEl('lobby-chat-box').classList.contains('hidden')) throw new Error('lobby-chat-box not hidden');
    if (!getEl('ingame-chat-drawer').classList.contains('hidden')) throw new Error('ingame-chat-drawer not hidden');
    if (!getEl('btn-ingame-chat').classList.contains('hidden')) throw new Error('btn-ingame-chat not hidden');
    console.log('MENU_AND_DYNAMIC_CHAT_OK');
    process.exit(0);
  });
})();
"""
        self.assertIn('MENU_AND_DYNAMIC_CHAT_OK', self._run_node(script))

    def test_10_crazygames_bundle_offline_engine_order_and_no_fallback(self):
        # 1. Verify CrazyGames fails closed instead of falling back to fetch if OfflineEngine missing
        script = r"""
const fs = require('fs');
const vm = require('vm');
const platformJs = fs.readFileSync('frontend/js/utils/platform.js', 'utf8');
const offlineJs = fs.readFileSync('frontend/js/game/offline-client.js', 'utf8');
let fetchCalled = false;
const ctx = {
  console,
  fetch: async () => { fetchCalled = true; return { ok: true, json: async () => ({ game_id: 'bad' }) }; },
  window: {
    location: { hostname: 'builds.crazygames.com', protocol: 'https:', host: 'builds.crazygames.com' },
    KAZHUDHAI_PLATFORM_CONFIG: { platform: 'crazygames', backendUrl: 'https://kazhudhai-club.onrender.com', disableChat: false },
    addEventListener: () => {},
  },
  document: { referrer: '', getElementById: () => null, querySelectorAll: () => [] },
  navigator: { userAgent: 'Mozilla/5.0' },
  setTimeout, clearTimeout, AbortController, Promise, Set, Object, String, Boolean, Error, Date, encodeURIComponent,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(platformJs + '\n' + offlineJs + '\nglobalThis.OfflineClient = OfflineClient;', ctx);
(async () => {
  let threw = false;
  try {
    await ctx.OfflineClient.startGame({ playerName: 'Alice', playerCount: 4, deckCount: 1 });
  } catch (err) {
    threw = true;
  }
  if (!threw) throw new Error('Expected error when OfflineEngine missing on CrazyGames');
  if (fetchCalled) throw new Error('Must NEVER fall back to backend fetch on CrazyGames');
  console.log('NO_FALLBACK_OK');
})();
"""
        self.assertEqual(self._run_node(script), 'NO_FALLBACK_OK')

        # 2. Verify bundle includes js/game/offline-engine.js exactly once BEFORE offline-client.js
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir) / 'crazygames'
            _, _, errors = build_crazygames(backend_url=DEFAULT_BACKEND_URL, output_dir=out_dir)
            self.assertEqual(errors, [])
            html = (out_dir / 'index.html').read_text(encoding='utf-8')
            self.assertEqual(html.count('js/game/offline-engine.js'), 1)
            self.assertLess(html.find('js/game/offline-engine.js'), html.find('js/game/offline-client.js'))
            self.assertTrue((out_dir / 'js' / 'game' / 'offline-engine.js').exists())
            self.assertFalse((out_dir / 'manifest.json').exists())
            self.assertFalse((out_dir / 'service-worker.js').exists())
            # Source frontend/index.html must remain untouched (no offline-engine.js injected)
            src_html = (ROOT_DIR / 'frontend' / 'index.html').read_text(encoding='utf-8')
            self.assertNotIn('js/game/offline-engine.js', src_html)


if __name__ == '__main__':
    unittest.main()
