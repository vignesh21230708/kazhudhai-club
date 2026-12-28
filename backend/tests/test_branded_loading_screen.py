"""
KAZHUDHAI CLUB — tests/test_branded_loading_screen.py
Phase L-2: Branded Loading Screen UI, Controller & Platform Lifecycle Tests.

Verifies:
  1. Inline critical CSS + inline existing icon-192.svg logo + accessible status/Retry UI
     (zero Render branding/URLs, zero fake percentage progress, prefers-reduced-motion).
  2. Initial loader visibility before initialization completes.
  3. Loader does NOT hide when /api/health succeeds before frontend/menu init finishes.
  4. Website/TWA background /api/health polling, waking-up message, bounded backoff,
     no overlapping polls, and duplicate-init prevention.
  5. Timeout & backend failure show truthful Retry UI; Retry re-polls cleanly.
  6. CrazyGames startup waits for SDK init (with timeout cap), performs ZERO /api/health
     requests, hides loader cleanly even when fetch throws, and leaves OfflineEngine ready.
  7. Service worker caches /js/utils/platform.js with bumped CACHE_NAME and excludes
     /api/, /socket.io/, /.well-known/, and cross-origin responses.
"""
from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
INDEX_HTML = ROOT_DIR / 'frontend' / 'index.html'
MAIN_CSS = ROOT_DIR / 'frontend' / 'css' / 'main.css'
MAIN_JS = ROOT_DIR / 'frontend' / 'js' / 'main.js'
PLATFORM_JS = ROOT_DIR / 'frontend' / 'js' / 'utils' / 'platform.js'
OFFLINE_ENGINE_JS = ROOT_DIR / 'frontend' / 'js' / 'game' / 'offline-engine.js'
OFFLINE_CLIENT_JS = ROOT_DIR / 'frontend' / 'js' / 'game' / 'offline-client.js'
SW_JS = ROOT_DIR / 'frontend' / 'service-worker.js'


def _run_node(script: str) -> str:
    proc = subprocess.run(
        ['node'],
        input=script,
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node test failed (exit {proc.returncode}):\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
    return proc.stdout.strip()


class TestBrandedLoadingScreen(unittest.TestCase):

    def test_01_index_html_inline_loader_svg_accessibility_and_no_render_branding(self):
        html = INDEX_HTML.read_text(encoding='utf-8')
        css = MAIN_CSS.read_text(encoding='utf-8')

        # Critical inline style & overlay markup
        self.assertIn('<style id="critical-loader-css">', html)
        self.assertIn('id="app-loading-screen"', html)
        self.assertIn('id="app-loading-status"', html)
        self.assertIn('id="app-loading-retry"', html)
        self.assertIn('role="status"', html)
        self.assertIn('aria-live="polite"', html)
        self.assertIn('#061a0b', html)
        self.assertIn('Preparing your table…', html)

        # Inline Ace-of-Spades SVG logo reused directly (no external image needed)
        self.assertIn('viewBox="0 0 192 192"', html)
        self.assertIn('M 96,62 C 90,78', html)

        # Reduced-motion support in both inline critical CSS and main.css
        self.assertIn('prefers-reduced-motion:reduce', html)
        self.assertIn('prefers-reduced-motion: reduce', css)

        # Zero Render branding, raw Render URLs, or fake percentage progress
        loader_start = html.index('id="app-loading-screen"')
        loader_end = html.index('SCREEN: MAIN MENU', loader_start)
        loader_block = html[loader_start:loader_end]
        self.assertNotIn('render', loader_block.lower())
        # No fake percentage progress text inside visible loader elements
        text_only = loader_block.replace(loader_block[loader_block.index('<svg'):loader_block.index('</svg>') + 6], '')
        self.assertNotIn('%', text_only)

    def test_02_loader_waits_for_all_gates_before_hiding(self):
        script = f"""
const fs = require('fs');
const vm = require('vm');
const mainJs = fs.readFileSync({json.dumps(str(MAIN_JS))}, 'utf8');

class El {{
  constructor(id) {{
    this.id = id; this.className = id === 'app-loading-retry' ? 'hidden' : '';
    this.textContent = ''; this.attrs = {{}}; this.listeners = {{}};
    this.classList = {{
      add: (...c) => {{ const s = new Set(this.className.split(/\\s+/).filter(Boolean)); c.forEach(x => s.add(x)); this.className = [...s].join(' '); }},
      remove: (...c) => {{ const s = new Set(this.className.split(/\\s+/).filter(Boolean)); c.forEach(x => s.delete(x)); this.className = [...s].join(' '); }},
      toggle: (c, f) => {{ const n = f === undefined ? !this.classList.contains(c) : !!f; n ? this.classList.add(c) : this.classList.remove(c); }},
      contains: (c) => this.className.split(/\\s+/).filter(Boolean).includes(c),
    }};
  }}
  setAttribute(k, v) {{ this.attrs[k] = v; }}
  addEventListener(e, fn) {{ this.listeners[e] = fn; }}
  removeEventListener(e) {{ delete this.listeners[e]; }}
  focus() {{ this.focused = true; }}
}}

const els = {{
  'app-loading-screen': new El('app-loading-screen'),
  'app-loading-status': new El('app-loading-status'),
  'app-loading-retry': new El('app-loading-retry'),
}};
const timers = [];
const ctx = {{
  console,
  window: {{ addEventListener: () => {{}} }},
  document: {{
    getElementById: (id) => els[id] || null,
    addEventListener: () => {{}},
    querySelectorAll: () => [],
  }},
  setTimeout: (fn) => {{ timers.push(fn); return timers.length; }},
  clearTimeout: () => {{}},
  Date, Set, Map, Array, Object, String, Number, Boolean, Math, Error, Promise,
}};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(mainJs, ctx);

const L = ctx.window.LoadingScreen;
L.start('web');
if (L.getState().hidden) throw new Error('Should be visible initially');

// Backend ready alone must NOT hide loader!
L.markBackendReady();
if (L.getState().hidden || els['app-loading-screen'].classList.contains('is-hidden')) {{
  throw new Error('Loader hid before frontend & menu were ready');
}}

L.markMenuReady();
if (L.getState().hidden) throw new Error('Loader hid before frontend init completed');

L.markFrontendReady();
if (!L.getState().hidden) throw new Error('Loader should transition to hidden once all gates complete');
if (els['app-loading-status'].textContent !== L.MSG_READY) throw new Error('Expected ready message');
timers.forEach((fn) => fn());
if (!els['app-loading-screen'].classList.contains('is-hidden')) throw new Error('Overlay missing is-hidden');
if (els['app-loading-screen'].attrs['aria-hidden'] !== 'true') throw new Error('Expected aria-hidden=true');
console.log('GATES_OK');
"""
        self.assertEqual(_run_node(script), 'GATES_OK')

    def test_03_website_health_polling_no_overlap_timeout_and_retry(self):
        script = f"""
const fs = require('fs');
const vm = require('vm');
const mainJs = fs.readFileSync({json.dumps(str(MAIN_JS))}, 'utf8');

class El {{
  constructor(id) {{
    this.id = id; this.className = id === 'app-loading-retry' ? 'hidden' : '';
    this.textContent = ''; this.attrs = {{}}; this.listeners = {{}}; this.focused = false;
    this.classList = {{
      add: (...c) => {{ const s = new Set(this.className.split(/\\s+/).filter(Boolean)); c.forEach(x => s.add(x)); this.className = [...s].join(' '); }},
      remove: (...c) => {{ const s = new Set(this.className.split(/\\s+/).filter(Boolean)); c.forEach(x => s.delete(x)); this.className = [...s].join(' '); }},
      toggle: (c, f) => {{ const n = f === undefined ? !this.classList.contains(c) : !!f; n ? this.classList.add(c) : this.classList.remove(c); }},
      contains: (c) => this.className.split(/\\s+/).filter(Boolean).includes(c),
    }};
  }}
  setAttribute(k, v) {{ this.attrs[k] = v; }}
  addEventListener(e, fn) {{ this.listeners[e] = fn; }}
  removeEventListener(e) {{ delete this.listeners[e]; }}
  focus() {{ this.focused = true; }}
}}

const els = {{
  'app-loading-screen': new El('app-loading-screen'),
  'app-loading-status': new El('app-loading-status'),
  'app-loading-retry': new El('app-loading-retry'),
}};
let fakeNow = 1000;
let fetchCount = 0;
let mode = 'fail';
let pendingResolve = null;

const ctx = {{
  console,
  fetch: (url) => {{
    if (url !== '/api/health') throw new Error('Unexpected URL: ' + url);
    fetchCount += 1;
    if (mode === 'hold') {{
      return new Promise((r) => {{ pendingResolve = r; }});
    }}
    if (mode === 'ok') {{
      return Promise.resolve({{ ok: true }});
    }}
    return Promise.reject(new Error('network down'));
  }},
  window: {{ addEventListener: () => {{}} }},
  document: {{
    getElementById: (id) => els[id] || null,
    addEventListener: () => {{}},
    querySelectorAll: () => [],
  }},
  AbortController: function() {{ this.signal = {{}}; this.abort = () => {{}}; }},
  setTimeout: (fn, ms) => {{
    if (ms === 12000) return 1;
    fakeNow += ms;
    return global.setTimeout(fn, 1);
  }},
  clearTimeout: (id) => global.clearTimeout(id),
  Date: {{ now: () => fakeNow }},
  Set, Map, Array, Object, String, Number, Boolean, Math, Error, Promise,
}};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(mainJs, ctx);

(async () => {{
  const L = ctx.window.LoadingScreen;
  L.start('web');
  L.markMenuReady();
  L.markFrontendReady();

  // 1. Overlapping call guard
  mode = 'hold';
  const pHold = L.startBackendHealthCheck({{ timeoutMs: 20000 }});
  await L.startBackendHealthCheck({{ timeoutMs: 20000 }});
  if (fetchCount !== 1) throw new Error('Expected no overlapping health requests, got ' + fetchCount);
  L.destroy();
  if (pendingResolve) pendingResolve({{ ok: false }});
  await pHold;

  // 2. Timeout -> error state + visible focused Retry button
  mode = 'fail';
  fetchCount = 0;
  fakeNow = 1000;
  const ok = await L.startBackendHealthCheck({{ timeoutMs: 8000 }});
  if (ok !== false) throw new Error('Expected timeout failure');
  if (!L.getState().isError) throw new Error('Expected error state');
  if (els['app-loading-status'].textContent !== L.MSG_FAILURE) throw new Error('Unexpected failure message');
  if (els['app-loading-retry'].classList.contains('hidden')) throw new Error('Retry button must be visible');
  if (!els['app-loading-retry'].focused) throw new Error('Retry button should receive focus');
  if (els['app-loading-status'].textContent.toLowerCase().includes('render')) throw new Error('Must not expose Render');

  // 3. Retry succeeds cleanly without duplicating setup
  mode = 'ok';
  L.startBackendHealthCheck({{ timeoutMs: 8000 }});
  await new Promise((r) => global.setTimeout(r, 20));
  if (!L.getState().backendReady || !L.getState().hidden) throw new Error('Retry did not complete readiness');
  console.log('POLL_AND_RETRY_OK');
}})();
"""
        self.assertEqual(_run_node(script), 'POLL_AND_RETRY_OK')

    def test_04_crazygames_startup_skips_health_check_and_offline_works(self):
        script = f"""
const fs = require('fs');
const vm = require('vm');
const platformJs = fs.readFileSync({json.dumps(str(PLATFORM_JS))}, 'utf8');
const offlineEngineJs = fs.readFileSync({json.dumps(str(OFFLINE_ENGINE_JS))}, 'utf8');
const offlineJs = fs.readFileSync({json.dumps(str(OFFLINE_CLIENT_JS))}, 'utf8');
const mainJs = fs.readFileSync({json.dumps(str(MAIN_JS))}, 'utf8');

class El {{
  constructor(id) {{
    this.id = id; this.className = id === 'app-loading-retry' ? 'hidden' : '';
    this.textContent = ''; this.attrs = {{}}; this.listeners = {{}};
    this.classList = {{
      add: (...c) => {{ const s = new Set(this.className.split(/\\s+/).filter(Boolean)); c.forEach(x => s.add(x)); this.className = [...s].join(' '); }},
      remove: (...c) => {{ const s = new Set(this.className.split(/\\s+/).filter(Boolean)); c.forEach(x => s.delete(x)); this.className = [...s].join(' '); }},
      toggle: (c, f) => {{ const n = f === undefined ? !this.classList.contains(c) : !!f; n ? this.classList.add(c) : this.classList.remove(c); }},
      contains: (c) => this.className.split(/\\s+/).filter(Boolean).includes(c),
    }};
  }}
  setAttribute(k, v) {{ this.attrs[k] = v; }}
  addEventListener(e, fn) {{ this.listeners[e] = fn; }}
  removeEventListener(e) {{ delete this.listeners[e]; }}
  focus() {{}}
}}

const els = {{
  'app-loading-screen': new El('app-loading-screen'),
  'app-loading-status': new El('app-loading-status'),
  'app-loading-retry': new El('app-loading-retry'),
  'screen-menu': new El('screen-menu'),
}};
let fetchCalls = 0;
let loadingStopped = false;
const ctx = {{
  console,
  crypto: require('crypto').webcrypto,
  fetch: () => {{ fetchCalls += 1; throw new Error('BACKEND_UNAVAILABLE'); }},
  window: {{
    location: {{ hostname: 'builds.crazygames.com', protocol: 'https:', host: 'builds.crazygames.com' }},
    KAZHUDHAI_PLATFORM_CONFIG: {{ platform: 'crazygames', backendUrl: 'https://kazhudhai-club.onrender.com', disableChat: false }},
    CrazyGames: {{
      SDK: {{
        environment: 'crazygames',
        init: async () => {{}},
        game: {{
          settings: {{ muteAudio: false, disableChat: false }},
          loadingStart: () => {{}},
          loadingStop: () => {{ loadingStopped = true; }},
          gameplayStart: () => {{}},
          gameplayStop: () => {{}},
          addSettingsChangeListener: () => {{}},
        }},
      }},
    }},
    addEventListener: () => {{}},
  }},
  document: {{
    referrer: '',
    getElementById: (id) => els[id] || null,
    addEventListener: () => {{}},
    querySelectorAll: () => [],
  }},
  navigator: {{ userAgent: 'Mozilla/5.0' }},
  MenuUI: {{ init: () => {{}}, syncPlatformChatUI: () => {{}} }},
  Storage: {{ getActiveSession: () => null }},
  VoiceClient: {{ setPlatformMuted: () => {{}} }},
  Sound: {{ setPlatformMuted: () => {{}} }},
  setTimeout: (fn) => global.setTimeout(fn, 1),
  clearTimeout: (id) => global.clearTimeout(id),
  AbortController: function() {{ this.signal = {{}}; this.abort = () => {{}}; }},
  Date, Set, Map, Array, Object, String, Number, Boolean, Math, Uint8Array, Uint32Array, Error, Promise,
}};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(platformJs + '\\n' + offlineEngineJs + '\\n' + offlineJs + '\\n' + mainJs + '\\nglobalThis.App = App; globalThis.OfflineClient = OfflineClient;', ctx);

(async () => {{
  ctx.App.init();
  // Calling init() a second time must be a safe no-op
  ctx.App.init();
  await new Promise((r) => global.setTimeout(r, 30));
  if (fetchCalls !== 0) throw new Error('CrazyGames startup must make 0 fetch calls, got ' + fetchCalls);
  if (!loadingStopped) throw new Error('Expected PlatformAdapter.loadingStop()');
  if (!ctx.window.LoadingScreen.getState().hidden) throw new Error('Expected loader hidden after SDK init');
  const st = await ctx.OfflineClient.startGame({{ playerName: 'Guest', playerCount: 4, deckCount: 1 }});
  if (!st || st.status !== 'playing' || fetchCalls !== 0) throw new Error('Offline game must start with 0 fetch calls');
  console.log('CRAZYGAMES_STARTUP_OK');
}})();
"""
        self.assertIn('CRAZYGAMES_STARTUP_OK', _run_node(script))

    def test_05_service_worker_caches_platform_js_and_excludes_dynamic_traffic(self):
        sw = SW_JS.read_text(encoding='utf-8')
        self.assertIn("const CACHE_NAME = 'kazhudhai-club-v5'", sw)
        self.assertIn("'/js/utils/platform.js'", sw)
        self.assertIn("url.origin !== self.location.origin", sw)
        self.assertIn("url.pathname.startsWith('/api/')", sw)
        self.assertIn("url.pathname.startsWith('/socket.io/')", sw)
        self.assertIn("url.pathname.startsWith('/.well-known/')", sw)


if __name__ == '__main__':
    unittest.main()
