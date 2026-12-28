/**
 * KAZHUDHAI CLUB — platform.js
 * Isolated platform adapter supporting:
 *   1. 'crazygames'   — Official CrazyGames HTML5 SDK v3 environment
 *   2. 'android_twa'  — Android Trusted Web Activity (Play Store app)
 *   3. 'web'          — Standalone web browser
 *
 * Design guarantees:
 * - Zero breaking changes when CrazyGames SDK is absent, slow, or in 'disabled' mode.
 * - Standalone website & Android TWA never require the CrazyGames SDK and retain
 *   identical relative backend URLs, chat, audio, and PWA behavior.
 * - Uses ONLY verified CrazyGames SDK v3 APIs:
 *     - SDK.init()
 *     - SDK.environment ('crazygames' | 'local' | 'disabled')
 *     - SDK.game.loadingStart() / loadingStop()
 *     - SDK.game.gameplayStart() / gameplayStop()
 *     - SDK.game.settings ({ muteAudio, disableChat })
 *     - SDK.game.addSettingsChangeListener(cb) / removeSettingsChangeListener(cb)
 *     - SDK.user.getUser() / getUserToken()   (optional)
 *     - SDK.data.getItem() / setItem() / removeItem() / clear() (optional)
 * - No ad requests or monetization calls are triggered in Phase 2.
 *   Ad audio mute/restore hooks are provided strictly for clean audio handling.
 */
const PlatformAdapter = (() => {

  const DEFAULT_SDK_URL = 'https://sdk.crazygames.com/crazygames-sdk-v3.js';

  let _platform = 'web';
  let _sdkEnv = 'absent';       // 'crazygames' | 'local' | 'disabled' | 'absent'
  let _sdkReady = false;
  let _initPromise = null;
  let _loadingActive = false;
  let _gameplayActive = false;
  let _platformMuteAudio = false;
  let _adMuteActive = false;
  let _sdkDisableChat = false;
  let _settingsListener = null;
  let _settingsCallbacks = new Set();

  function _getRawConfig() {
    if (typeof window !== 'undefined' && window.KAZHUDHAI_PLATFORM_CONFIG && typeof window.KAZHUDHAI_PLATFORM_CONFIG === 'object') {
      return window.KAZHUDHAI_PLATFORM_CONFIG;
    }
    return {};
  }

  function _getHostname() {
    try {
      return (typeof window !== 'undefined' && window.location && window.location.hostname)
        ? String(window.location.hostname).toLowerCase()
        : '';
    } catch {
      return '';
    }
  }

  function _isCrazyGamesHost(hostname) {
    if (!hostname) return false;
    return (
      hostname === 'crazygames.com' ||
      hostname.endsWith('.crazygames.com') ||
      hostname.endsWith('.crazygames.dev') ||
      hostname.endsWith('.1001games.com')
    );
  }

  function _isAndroidTwa() {
    try {
      if (typeof document !== 'undefined' && typeof document.referrer === 'string' && document.referrer.startsWith('android-app://')) {
        return true;
      }
      if (typeof window !== 'undefined') {
        const ua = (typeof navigator !== 'undefined' && navigator.userAgent) ? navigator.userAgent : '';
        const isAndroid = /android/i.test(ua);
        const isStandalone = (
          typeof window.matchMedia === 'function' &&
          window.matchMedia('(display-mode: standalone)').matches
        );
        if (isAndroid && isStandalone) {
          return true;
        }
      }
    } catch {
      // Ignore detection errors
    }
    return false;
  }

  function _detectPlatform() {
    const cfg = _getRawConfig();
    if (cfg.platform === 'crazygames') {
      return 'crazygames';
    }
    if (cfg.platform === 'android_twa') {
      return 'android_twa';
    }
    if (_isCrazyGamesHost(_getHostname())) {
      return 'crazygames';
    }
    if (_isAndroidTwa()) {
      return 'android_twa';
    }
    return 'web';
  }

  _platform = _detectPlatform();

  function _getSdk() {
    if (typeof window !== 'undefined' && window.CrazyGames && window.CrazyGames.SDK) {
      return window.CrazyGames.SDK;
    }
    return null;
  }

  function _canUseSdkGameMethods() {
    return _sdkReady && (_sdkEnv === 'crazygames' || _sdkEnv === 'local') && !!_getSdk();
  }

  function _normalizeBackendUrl(rawUrl) {
    if (typeof rawUrl !== 'string') return '';
    const trimmed = rawUrl.trim().replace(/\/+$/, '');
    if (!trimmed) return '';
    // Allow HTTPS/HTTP URLs only; never emit unexpected schemes
    if (/^https?:\/\//i.test(trimmed)) {
      return trimmed;
    }
    return '';
  }

  /**
   * Returns configured remote backend origin (e.g. 'https://kazhudhai-club.onrender.com')
   * for isolated builds like CrazyGames, or '' (same-origin) for standalone web & TWA.
   */
  function getApiBaseUrl() {
    const cfg = _getRawConfig();
    return _normalizeBackendUrl(cfg.backendUrl || '');
  }

  /**
   * Resolve an API path cleanly against the active backend origin.
   */
  function buildApiUrl(path) {
    const base = getApiBaseUrl();
    const cleanPath = String(path || '');
    if (!base) return cleanPath;
    if (/^https?:\/\//i.test(cleanPath)) return cleanPath;
    return base + (cleanPath.startsWith('/') ? cleanPath : '/' + cleanPath);
  }

  /**
   * Returns the Socket.IO server URL:
   * - Configured remote HTTPS URL (Socket.IO negotiates WSS with polling fallback)
   * - 'http://localhost:5000' when opened via file://
   * - undefined (same-origin) for standalone website & Android TWA
   */
  function getSocketServerUrl() {
    const base = getApiBaseUrl();
    if (base) return base;
    try {
      if (typeof window !== 'undefined' && (window.location.protocol === 'file:' || !window.location.host)) {
        return 'http://localhost:5000';
      }
    } catch {
      // Ignore
    }
    return undefined;
  }

  function isExternalBackend() {
    return !!getApiBaseUrl();
  }

  function getPlatform() {
    return _platform;
  }

  function isCrazyGames() {
    return _platform === 'crazygames';
  }

  function isTwa() {
    return _platform === 'android_twa';
  }

  function isStandaloneWeb() {
    return _platform === 'web';
  }

  function getSdkEnvironment() {
    return _sdkEnv;
  }

  function isSdkReady() {
    return _sdkReady;
  }

  function isChatDisabled() {
    const cfg = _getRawConfig();
    return !!(cfg.disableChat === true || _sdkDisableChat === true);
  }

  function isAudioMutedByPlatform() {
    return !!(_platformMuteAudio || _adMuteActive);
  }

  function _notifySettingsChanged() {
    const effectiveMuted = isAudioMutedByPlatform();
    const effectiveDisableChat = isChatDisabled();

    // Sync Sound & VoiceClient platform mute overrides without overwriting user settings
    if (typeof Sound !== 'undefined' && typeof Sound.setPlatformMuted === 'function') {
      Sound.setPlatformMuted(effectiveMuted);
    }
    if (typeof VoiceClient !== 'undefined' && typeof VoiceClient.setPlatformMuted === 'function') {
      VoiceClient.setPlatformMuted(effectiveMuted);
    }

    const payload = {
      platform: _platform,
      sdkEnv: _sdkEnv,
      muteAudio: effectiveMuted,
      disableChat: effectiveDisableChat,
    };

    _settingsCallbacks.forEach((cb) => {
      try {
        cb(payload);
      } catch (err) {
        console.warn('[PlatformAdapter] Settings listener callback error:', err);
      }
    });
  }

  function _applySdkSettings(settings) {
    if (!settings || typeof settings !== 'object') return;
    if (typeof settings.muteAudio === 'boolean') {
      _platformMuteAudio = settings.muteAudio;
    }
    if (typeof settings.disableChat === 'boolean') {
      _sdkDisableChat = settings.disableChat;
      // Keep shared Phase 1 config flag aligned for any code inspecting it directly
      if (typeof window !== 'undefined' && window.KAZHUDHAI_PLATFORM_CONFIG && typeof window.KAZHUDHAI_PLATFORM_CONFIG === 'object') {
        try {
          window.KAZHUDHAI_PLATFORM_CONFIG.disableChat = _sdkDisableChat;
        } catch {
          // Ignore if host froze config object
        }
      }
    }
    _notifySettingsChanged();
  }

  function onSettingsChange(callback) {
    if (typeof callback === 'function') {
      _settingsCallbacks.add(callback);
    }
    return () => _settingsCallbacks.delete(callback);
  }

  /**
   * Apply temporary audio mute for advertisements without altering user preferences.
   * Restores audio when `active` is false (unless global platform muteAudio is true).
   */
  function applyAdAudioMute(active) {
    _adMuteActive = !!active;
    _notifySettingsChanged();
  }

  /**
   * Build safe CrazyGames SDK ad callback wrappers that guarantee audio mute/restore.
   * Note: Phase 2 does NOT trigger ad requests automatically.
   */
  function wrapAdCallbacks(userCallbacks = {}) {
    return {
      adStarted: () => {
        applyAdAudioMute(true);
        gameplayStop();
        if (typeof userCallbacks.adStarted === 'function') userCallbacks.adStarted();
      },
      adFinished: () => {
        applyAdAudioMute(false);
        if (typeof userCallbacks.adFinished === 'function') userCallbacks.adFinished();
      },
      adError: (error, errorData) => {
        applyAdAudioMute(false);
        if (typeof userCallbacks.adError === 'function') userCallbacks.adError(error, errorData);
      },
    };
  }

  /**
   * Initialize platform adapter.
   * - On 'web' and 'android_twa', resolves immediately with zero external calls.
   * - On 'crazygames', initializes CrazyGames SDK v3 safely and attaches settings listener.
   */
  function init() {
    if (_initPromise) return _initPromise;

    _platform = _detectPlatform();

    if (_platform !== 'crazygames') {
      _sdkEnv = 'absent';
      _sdkReady = false;
      _initPromise = Promise.resolve({
        platform: _platform,
        sdkReady: false,
        sdkEnv: _sdkEnv,
      });
      return _initPromise;
    }

    const sdk = _getSdk();
    if (!sdk || typeof sdk.init !== 'function') {
      _sdkEnv = 'absent';
      _sdkReady = false;
      console.info('[PlatformAdapter] CrazyGames SDK v3 not present; continuing with safe fallback.');
      _initPromise = Promise.resolve({
        platform: _platform,
        sdkReady: false,
        sdkEnv: _sdkEnv,
      });
      return _initPromise;
    }

    _initPromise = (async () => {
      try {
        await sdk.init();
        const env = (typeof sdk.environment === 'string' && sdk.environment) ? sdk.environment : 'disabled';
        _sdkEnv = env;

        if (env === 'crazygames' || env === 'local') {
          _sdkReady = true;

          // Read initial platform settings & subscribe to dynamic changes
          if (sdk.game) {
            if (sdk.game.settings) {
              _applySdkSettings(sdk.game.settings);
            }
            if (typeof sdk.game.addSettingsChangeListener === 'function') {
              _settingsListener = (newSettings) => _applySdkSettings(newSettings);
              try {
                sdk.game.addSettingsChangeListener(_settingsListener);
              } catch (err) {
                console.warn('[PlatformAdapter] addSettingsChangeListener failed:', err);
              }
            }
          }

          // If loadingStart was called before init completed, forward it safely now
          if (_loadingActive && sdk.game && typeof sdk.game.loadingStart === 'function') {
            try { sdk.game.loadingStart(); } catch {}
          }
          // If gameplay started before init finished, sync now
          if (_gameplayActive && sdk.game && typeof sdk.game.gameplayStart === 'function') {
            try { sdk.game.gameplayStart(); } catch {}
          }
        } else {
          // On 'disabled' environment, never call SDK game/user/data methods (they throw).
          _sdkReady = false;
          console.info('[PlatformAdapter] CrazyGames SDK environment is disabled; skipping SDK calls.');
        }
      } catch (err) {
        _sdkEnv = 'disabled';
        _sdkReady = false;
        console.warn('[PlatformAdapter] CrazyGames SDK init failed; continuing safely:', err);
      }

      return {
        platform: _platform,
        sdkReady: _sdkReady,
        sdkEnv: _sdkEnv,
      };
    })();

    return _initPromise;
  }

  function loadingStart() {
    if (_loadingActive) return;
    _loadingActive = true;
    if (_canUseSdkGameMethods()) {
      const sdk = _getSdk();
      if (sdk.game && typeof sdk.game.loadingStart === 'function') {
        try { sdk.game.loadingStart(); } catch {}
      }
    }
  }

  function loadingStop() {
    if (!_loadingActive) return;
    _loadingActive = false;
    if (_canUseSdkGameMethods()) {
      const sdk = _getSdk();
      if (sdk.game && typeof sdk.game.loadingStop === 'function') {
        try { sdk.game.loadingStop(); } catch {}
      }
    }
  }

  function gameplayStart() {
    if (_gameplayActive) return;
    _gameplayActive = true;
    if (_canUseSdkGameMethods()) {
      const sdk = _getSdk();
      if (sdk.game && typeof sdk.game.gameplayStart === 'function') {
        try { sdk.game.gameplayStart(); } catch {}
      }
    }
  }

  function gameplayStop() {
    if (!_gameplayActive) return;
    _gameplayActive = false;
    if (_canUseSdkGameMethods()) {
      const sdk = _getSdk();
      if (sdk.game && typeof sdk.game.gameplayStop === 'function') {
        try { sdk.game.gameplayStop(); } catch {}
      }
    }
  }

  /**
   * Optional CrazyGames User API: returns logged-in user object or null.
   */
  async function getPlatformUser() {
    if (!_canUseSdkGameMethods()) return null;
    const sdk = _getSdk();
    if (!sdk.user || typeof sdk.user.getUser !== 'function') return null;
    try {
      return await sdk.user.getUser();
    } catch (err) {
      console.warn('[PlatformAdapter] user.getUser unavailable:', err);
      return null;
    }
  }

  /**
   * Optional CrazyGames User Token API: returns JWT string for server-side verification, or null.
   */
  async function getPlatformUserToken() {
    if (!_canUseSdkGameMethods()) return null;
    const sdk = _getSdk();
    if (!sdk.user || typeof sdk.user.getUserToken !== 'function') return null;
    try {
      return await sdk.user.getUserToken();
    } catch (err) {
      console.warn('[PlatformAdapter] user.getUserToken unavailable:', err);
      return null;
    }
  }

  /**
   * Optional CrazyGames Data API wrappers with localStorage fallback.
   */
  function dataGet(key) {
    if (_canUseSdkGameMethods()) {
      const sdk = _getSdk();
      if (sdk.data && typeof sdk.data.getItem === 'function') {
        try {
          return sdk.data.getItem(key);
        } catch {
          // e.g. dataModuleDisabled -> fall back to localStorage
        }
      }
    }
    try {
      return (typeof localStorage !== 'undefined') ? localStorage.getItem(key) : null;
    } catch {
      return null;
    }
  }

  function dataSet(key, value) {
    const strVal = String(value);
    if (_canUseSdkGameMethods()) {
      const sdk = _getSdk();
      if (sdk.data && typeof sdk.data.setItem === 'function') {
        try {
          sdk.data.setItem(key, strVal);
          return;
        } catch {
          // e.g. dataModuleDisabled -> fall back to localStorage
        }
      }
    }
    try {
      if (typeof localStorage !== 'undefined') localStorage.setItem(key, strVal);
    } catch {}
  }

  function dataRemove(key) {
    if (_canUseSdkGameMethods()) {
      const sdk = _getSdk();
      if (sdk.data && typeof sdk.data.removeItem === 'function') {
        try {
          sdk.data.removeItem(key);
          return;
        } catch {}
      }
    }
    try {
      if (typeof localStorage !== 'undefined') localStorage.removeItem(key);
    } catch {}
  }

  /**
   * Best-effort non-blocking wake-up ping for external backends (e.g. Render cold start).
   */
  function wakeBackend() {
    if (!isExternalBackend() || typeof fetch !== 'function') {
      return Promise.resolve(false);
    }
    const controller = (typeof AbortController !== 'undefined') ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), 30000) : null;
    return fetch(buildApiUrl('/api/health'), {
      method: 'GET',
      signal: controller ? controller.signal : undefined,
    })
      .then((res) => {
        if (timer) clearTimeout(timer);
        return !!(res && res.ok);
      })
      .catch(() => {
        if (timer) clearTimeout(timer);
        return false;
      });
  }

  function destroy() {
    if (_settingsListener) {
      const sdk = _getSdk();
      if (sdk && sdk.game && typeof sdk.game.removeSettingsChangeListener === 'function') {
        try { sdk.game.removeSettingsChangeListener(_settingsListener); } catch {}
      }
      _settingsListener = null;
    }
    _settingsCallbacks.clear();
  }

  return {
    DEFAULT_SDK_URL,
    init,
    destroy,
    getPlatform,
    isCrazyGames,
    isTwa,
    isStandaloneWeb,
    getSdkEnvironment,
    isSdkReady,
    getApiBaseUrl,
    buildApiUrl,
    getSocketServerUrl,
    isExternalBackend,
    isChatDisabled,
    isAudioMutedByPlatform,
    onSettingsChange,
    applyAdAudioMute,
    wrapAdCallbacks,
    loadingStart,
    loadingStop,
    gameplayStart,
    gameplayStop,
    getPlatformUser,
    getPlatformUserToken,
    dataGet,
    dataSet,
    dataRemove,
    wakeBackend,
  };
})();

if (typeof window !== 'undefined') {
  window.PlatformAdapter = PlatformAdapter;
}
