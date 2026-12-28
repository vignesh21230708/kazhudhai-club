/**
 * KAZHUDHAI CLUB — offline-client.js
 * Manages offline game session via REST API calls to Flask backend.
 * Full integration with the authoritative Python GameEngine.
 */
const OfflineClient = (() => {

  function _getBase() {
    if (typeof PlatformAdapter !== 'undefined' && typeof PlatformAdapter.buildApiUrl === 'function') {
      return PlatformAdapter.buildApiUrl('/api/offline');
    }
    return '/api/offline';
  }

  function _isExternal() {
    return typeof PlatformAdapter !== 'undefined' && typeof PlatformAdapter.isExternalBackend === 'function' && PlatformAdapter.isExternalBackend();
  }

  async function _fetchWithTimeout(url, options = {}) {
    const timeoutMs = _isExternal() ? 35000 : 12000;
    const controller = (typeof AbortController !== 'undefined') ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
    try {
      const res = await fetch(url, controller ? Object.assign({}, options, { signal: controller.signal }) : options);
      return res;
    } catch (err) {
      if (err && err.name === 'AbortError') {
        throw new Error('Server is taking longer than expected to wake up. Please try again.');
      }
      throw new Error('Unable to reach the game server. Please check your connection and try again.');
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  let _gameId = null;

  /**
   * Start a new offline game session.
   * @param {object} config { playerName, playerCount, deckCount, difficulty }
   * @returns Promise resolving to initial game state
   */
  async function startGame(config) {
    const res = await _fetchWithTimeout(`${_getBase()}/start`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(config),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.error || `Server error: ${res.status}`);
    }
    const data = await res.json();
    _gameId = data.game_id;
    return data;
  }

  /**
   * Play a card.
   * @param {string} cardId
   * @returns Promise with action result and updated game state
   */
  async function playCard(cardId) {
    if (!_gameId) return null;
    const res = await _fetchWithTimeout(`${_getBase()}/play`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ game_id: _gameId, card_id: cardId }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.error || `Play error: ${res.status}`);
    }
    return res.json();
  }

  /**
   * Step the game by executing ONE AI turn.
   * Allows smooth visual animation of each bot move.
   * @returns Promise with step result and updated game state
   */
  async function step() {
    if (!_gameId) return null;
    const res = await _fetchWithTimeout(`${_getBase()}/step`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ game_id: _gameId }),
    });
    if (!res.ok) throw new Error(`Step error: ${res.status}`);
    return res.json();
  }

  /**
   * Poll for current game state.
   */
  async function getState() {
    if (!_gameId) return null;
    const res = await _fetchWithTimeout(`${_getBase()}/state?game_id=${encodeURIComponent(_gameId)}`);
    if (!res.ok) throw new Error(`State error: ${res.status}`);
    return res.json();
  }

  function reset() {
    _gameId = null;
  }

  function getGameId() {
    return _gameId;
  }

  return { startGame, playCard, step, getState, reset, getGameId };
})();
