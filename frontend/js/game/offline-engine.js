/**
 * KAZHUDHAI CLUB — offline-engine.js
 * Pure vanilla JavaScript port of the authoritative Python game engine:
 *   - backend/game_engine/deck.py
 *   - backend/game_engine/distributor.py
 *   - backend/game_engine/player.py
 *   - backend/game_engine/round_engine.py
 *   - backend/game_engine/ai_player.py
 *   - backend/game_engine/game_state.py
 *   - backend/api/offline_routes.py (session formatting & AI names)
 *
 * Guarantees:
 * - Zero external dependencies.
 * - Zero network requests (no fetch, XMLHttpRequest, WebSocket, or Socket.IO).
 * - Supports 2–10 players and 1–6 decks with exactly ONE A♠ across all decks.
 * - Uses browser cryptographic randomness (crypto.getRandomValues) in production.
 * - Accepts injectable `rng` and `idGenerator` hooks for deterministic parity testing.
 * - Does NOT carry over the unused Python restart() typo (`common_collected`).
 */
const OfflineEngine = (() => {
  'use strict';

  // ═══════════════════════════════════════════════════
  // 1. CONSTANTS & RANDOMNESS HELPERS
  // ═══════════════════════════════════════════════════

  const HUMAN_PLAYER_ID = 'human';
  const MAX_PLAYER_NAME_LENGTH = 16;

  const AI_NAMES = Object.freeze([
    'Bot Ravi', 'Bot Priya', 'Bot Kumar', 'Bot Leela', 'Bot Arjun',
    'Bot Deepa', 'Bot Meena', 'Bot Vikram', 'Bot Divya',
  ]);

  const RANKS = Object.freeze(['2', '3', '4', '5', '6', '7', '8', '9', '10', 'J', 'Q', 'K', 'A']);
  const SUITS = Object.freeze(['S', 'H', 'D', 'C']); // Spades, Hearts, Diamonds, Clubs

  // Rank numerical values: '2'=0, '3'=1, ..., 'K'=11, 'A'=12
  const RANK_ORDER = Object.freeze(
    RANKS.reduce((acc, r, i) => { acc[r] = i; return acc; }, {})
  );

  // Display order for suits in a player's hand (Spades, Hearts, Diamonds, Clubs)
  const SUIT_ORDER = Object.freeze({ S: 0, H: 1, D: 2, C: 3 });

  const SUIT_SYMBOLS = Object.freeze({ S: '♠', H: '♥', D: '♦', C: '♣' });

  const HIDDEN_FORMAT_CHARS = new Set([
    '\u200b', '\u200c', '\u200d', '\u200e', '\u200f',
    '\u202a', '\u202b', '\u202c', '\u202d', '\u202e',
    '\u2060', '\u2066', '\u2067', '\u2068', '\u2069',
    '\ufeff',
  ]);

  let _lastShuffledOrder = null;

  function _getCryptoObj() {
    if (typeof globalThis !== 'undefined' && globalThis.crypto) {
      return globalThis.crypto;
    }
    if (typeof window !== 'undefined' && window.crypto) {
      return window.crypto;
    }
    return null;
  }

  function _secureRandBelow(bound) {
    const max = Math.floor(bound);
    if (max <= 1) return 0;
    const cryptoObj = _getCryptoObj();
    if (cryptoObj && typeof cryptoObj.getRandomValues === 'function') {
      // Unbiased rejection sampling in [0, max)
      const range = 0x100000000; // 2^32
      const limit = range - (range % max);
      const buf = new Uint32Array(1);
      let x = 0;
      do {
        cryptoObj.getRandomValues(buf);
        x = buf[0];
      } while (x >= limit);
      return x % max;
    }
    return Math.floor(Math.random() * max);
  }

  function _randBelow(bound, rng) {
    const max = Math.floor(bound);
    if (max <= 1) return 0;
    if (typeof rng === 'function') {
      const val = Number(rng());
      if (Number.isFinite(val)) {
        const clamped = Math.max(0, Math.min(0.9999999999999999, val));
        return Math.floor(clamped * max);
      }
    }
    return _secureRandBelow(max);
  }

  function _randomChoice(arr, rng) {
    if (!Array.isArray(arr) || arr.length === 0) return null;
    if (arr.length === 1) return arr[0];
    return arr[_randBelow(arr.length, rng)];
  }

  function _defaultUuid() {
    const cryptoObj = _getCryptoObj();
    if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
      return cryptoObj.randomUUID();
    }
    if (cryptoObj && typeof cryptoObj.getRandomValues === 'function') {
      const bytes = new Uint8Array(16);
      cryptoObj.getRandomValues(bytes);
      bytes[6] = (bytes[6] & 0x0f) | 0x40;
      bytes[8] = (bytes[8] & 0x3f) | 0x80;
      const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
      return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
    }
    // Fallback strictly for restricted runtimes without Web Crypto
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
      const r = Math.floor(Math.random() * 16);
      const v = c === 'x' ? r : ((r & 0x3) | 0x8);
      return v.toString(16);
    });
  }

  function _hasDisallowedControlChars(text) {
    for (let i = 0; i < text.length; i += 1) {
      const ch = text[i];
      if (HIDDEN_FORMAT_CHARS.has(ch)) return true;
      const code = ch.charCodeAt(0);
      if (code < 32 || code === 127 || (code >= 0x80 && code <= 0x9f)) return true;
    }
    return false;
  }

  function validatePlayerName(rawName, maxLength = MAX_PLAYER_NAME_LENGTH) {
    if (typeof rawName !== 'string') {
      throw new Error('Player name must be text.');
    }
    if (rawName.length > maxLength * 4) {
      throw new Error(`Player name must be ${maxLength} characters or fewer.`);
    }
    const normalized = (typeof rawName.normalize === 'function' ? rawName.normalize('NFC') : rawName).trim();
    if (!normalized) {
      throw new Error('Player name cannot be empty.');
    }
    if (_hasDisallowedControlChars(normalized)) {
      throw new Error('Player name contains invalid characters.');
    }
    if (normalized.length > maxLength) {
      throw new Error(`Player name must be ${maxLength} characters or fewer.`);
    }
    return normalized;
  }

  function _validateIntRange(val, min, max, fallback) {
    if (typeof val === 'boolean') return fallback;
    const parsed = Number(val);
    if (!Number.isFinite(parsed)) {
      throw new Error('Invalid player count or deck count.');
    }
    const intVal = Math.trunc(parsed);
    if (intVal !== parsed) {
      throw new Error('Invalid player count or deck count.');
    }
    return Math.max(min, Math.min(max, intVal));
  }

  // ═══════════════════════════════════════════════════
  // 2. DECK MODULE (port of backend/game_engine/deck.py)
  // ═══════════════════════════════════════════════════

  function expectedCardCount(numDecks) {
    const n = Number(numDecks);
    if (!Number.isInteger(n) || n < 1 || n > 6) {
      throw new Error(`num_decks must be 1-6, got ${numDecks}`);
    }
    return 52 * n - (n - 1);
  }

  function isAceOfSpades(card) {
    return !!(card && card.rank === 'A' && card.suit === 'S');
  }

  function findAceOfSpades(cards) {
    if (!Array.isArray(cards)) return null;
    for (let i = 0; i < cards.length; i += 1) {
      if (isAceOfSpades(cards[i])) {
        return cards[i];
      }
    }
    return null;
  }

  function compareRanks(rankA, rankB) {
    return RANK_ORDER[rankA] - RANK_ORDER[rankB];
  }

  function sortHand(cards) {
    if (!Array.isArray(cards)) return [];
    return cards.slice().sort((a, b) => {
      const suitDiff = SUIT_ORDER[a.suit] - SUIT_ORDER[b.suit];
      if (suitDiff !== 0) return suitDiff;
      return RANK_ORDER[b.rank] - RANK_ORDER[a.rank];
    });
  }

  function cardDisplayName(card) {
    if (!card) return '';
    return `${card.rank}${SUIT_SYMBOLS[card.suit] || card.suit}`;
  }

  function shuffleDeck(cards, options = {}) {
    const list = cards.slice();
    const n = list.length;
    if (n <= 1) return list;

    const rng = (options && typeof options.rng === 'function') ? options.rng : null;
    const isDeterministic = rng !== null;
    const beforeIds = list.map((c) => c.id);

    const runFisherYates = () => {
      for (let i = n - 1; i > 0; i -= 1) {
        const j = _randBelow(i + 1, rng);
        const tmp = list[i];
        list[i] = list[j];
        list[j] = tmp;
      }
    };

    if (isDeterministic) {
      runFisherYates();
    } else {
      // Production CSPRNG shuffle: guard against identical factory order or repeating previous match
      let attempts = 0;
      do {
        runFisherYates();
        attempts += 1;
        if (n <= 10 || attempts >= 5) break;
        const differsFromFactory = list.some((c, idx) => c.id !== beforeIds[idx]);
        const sig = list.map((c) => `${c.rank}${c.suit}`).join(',');
        const differsFromLast = (_lastShuffledOrder === null || sig !== _lastShuffledOrder);
        if (differsFromFactory && differsFromLast) {
          _lastShuffledOrder = sig;
          break;
        }
      } while (attempts < 5);

      if (n > 10 && _lastShuffledOrder === null) {
        _lastShuffledOrder = list.map((c) => `${c.rank}${c.suit}`).join(',');
      }
    }

    // Invariant checks matching deck.py
    if (list.length !== beforeIds.length) {
      throw new Error('Card count must be preserved during shuffle');
    }
    const afterSet = new Set(list.map((c) => c.id));
    if (afterSet.size !== beforeIds.length) {
      throw new Error('All physical cards must be preserved during shuffle');
    }

    return list;
  }

  function buildDeck(numDecks, options = {}) {
    const expected = expectedCardCount(numDecks);
    const shouldShuffle = options.shuffle !== false;
    const rng = (options && typeof options.rng === 'function') ? options.rng : null;
    const idGenerator = (options && typeof options.idGenerator === 'function')
      ? options.idGenerator
      : _defaultUuid;

    let cards = [];
    let aceSpadesRetained = false;

    for (let deckIdx = 0; deckIdx < numDecks; deckIdx += 1) {
      for (let sIdx = 0; sIdx < SUITS.length; sIdx += 1) {
        const suit = SUITS[sIdx];
        for (let rIdx = 0; rIdx < RANKS.length; rIdx += 1) {
          const rank = RANKS[rIdx];
          if (rank === 'A' && suit === 'S') {
            if (aceSpadesRetained) {
              continue; // Retain exactly ONE A♠ across all decks
            }
            aceSpadesRetained = true;
          }
          cards.push({
            id: String(idGenerator()),
            rank: rank,
            suit: suit,
            deck_index: deckIdx,
          });
        }
      }
    }

    if (cards.length !== expected) {
      throw new Error(`Deck size mismatch: expected ${expected} for ${numDecks} decks, got ${cards.length}`);
    }

    let aceCount = 0;
    const idSet = new Set();
    for (let i = 0; i < cards.length; i += 1) {
      if (isAceOfSpades(cards[i])) aceCount += 1;
      idSet.add(cards[i].id);
    }
    if (aceCount !== 1) {
      throw new Error(`Expected exactly 1 A♠, found ${aceCount}`);
    }
    if (idSet.size !== cards.length) {
      throw new Error('All physical cards must have unique internal IDs');
    }

    if (shouldShuffle) {
      cards = shuffleDeck(cards, { rng });
    }

    return cards;
  }

  function getLastShuffledOrder() {
    return _lastShuffledOrder;
  }

  function resetShuffleHistory() {
    _lastShuffledOrder = null;
  }

  const Deck = Object.freeze({
    RANKS,
    SUITS,
    RANK_ORDER,
    SUIT_ORDER,
    SUIT_SYMBOLS,
    expectedCardCount,
    buildDeck,
    shuffleDeck,
    getLastShuffledOrder,
    resetShuffleHistory,
    isAceOfSpades,
    findAceOfSpades,
    compareRanks,
    sortHand,
    cardDisplayName,
  });

  // ═══════════════════════════════════════════════════
  // 3. DISTRIBUTOR MODULE (port of backend/game_engine/distributor.py)
  // ═══════════════════════════════════════════════════

  function calculateExpectedDistribution(numDecks, numPlayers) {
    const pCount = Number(numPlayers);
    if (!Number.isInteger(pCount) || pCount < 2 || pCount > 10) {
      throw new Error(`num_players must be 2-10, got ${numPlayers}`);
    }
    const total = expectedCardCount(numDecks);
    const base = Math.floor(total / pCount);
    const remain = total % pCount;
    const counts = new Array(pCount).fill(base);
    for (let i = 0; i < remain; i += 1) {
      counts[i] += 1;
    }
    return counts;
  }

  function distribute(cards, numPlayers, sortHands = false) {
    const pCount = Number(numPlayers);
    if (!Number.isInteger(pCount) || pCount < 2 || pCount > 10) {
      throw new Error(`num_players must be 2-10, got ${numPlayers}`);
    }

    const total = cards.length;
    const base = Math.floor(total / pCount);
    const remain = total % pCount;

    const hands = [];
    for (let p = 0; p < pCount; p += 1) {
      hands.push([]);
    }

    // 1. Distribute base equal share round-robin
    let cardIdx = 0;
    for (let r = 0; r < base; r += 1) {
      for (let p = 0; p < pCount; p += 1) {
        hands[p].push(cards[cardIdx]);
        cardIdx += 1;
      }
    }

    // 2. Distribute remaining cards one by one starting from Player 1 (index 0)
    for (let p = 0; p < remain; p += 1) {
      hands[p].push(cards[cardIdx]);
      cardIdx += 1;
    }

    if (cardIdx !== total) {
      throw new Error(`Expected to distribute ${total} cards, distributed ${cardIdx}`);
    }
    for (let p = 0; p < pCount; p += 1) {
      const expectedLen = base + (p < remain ? 1 : 0);
      if (hands[p].length !== expectedLen) {
        throw new Error(`Player ${p + 1} expected ${expectedLen} cards, got ${hands[p].length}`);
      }
    }

    if (sortHands) {
      return hands.map((h) => sortHand(h));
    }
    return hands;
  }

  const Distributor = Object.freeze({
    calculateExpectedDistribution,
    distribute,
  });

  // ═══════════════════════════════════════════════════
  // 4. PLAYER CLASS (port of backend/game_engine/player.py)
  // ═══════════════════════════════════════════════════

  class Player {
    constructor({ id, name, is_ai = false, hand = [], is_safe = false, attack_pile = [], connection_status = 'connected' }) {
      this.id = id;
      this.name = name;
      this.is_ai = Boolean(is_ai);
      this.hand = Array.isArray(hand) ? hand.slice() : [];
      this.is_safe = Boolean(is_safe);
      this.attack_pile = Array.isArray(attack_pile) ? attack_pile.slice() : [];
      this.connection_status = connection_status || 'connected';
    }

    get cardCount() {
      return this.hand.length;
    }

    get card_count() {
      return this.hand.length;
    }

    get isActive() {
      return !this.is_safe;
    }

    get is_active() {
      return !this.is_safe;
    }

    hasSuit(suit) {
      return this.hand.some((c) => c && c.suit === suit);
    }

    getCardsOfSuit(suit) {
      return this.hand.filter((c) => c && c.suit === suit);
    }

    hasCard(cardId) {
      if (cardId === undefined || cardId === null || cardId === '') return false;
      const targetId = String(cardId);
      return this.hand.some((c) => c && typeof c === 'object' && String(c.id) === targetId);
    }

    countCardId(cardId) {
      const targetId = String(cardId);
      let count = 0;
      for (let i = 0; i < this.hand.length; i += 1) {
        const c = this.hand[i];
        if (c && typeof c === 'object' && String(c.id) === targetId) {
          count += 1;
        }
      }
      return count;
    }

    removeCard(cardId) {
      if (cardId === undefined || cardId === null || cardId === '') return null;
      const targetId = String(cardId);
      let removed = null;
      for (let i = 0; i < this.hand.length; i += 1) {
        const c = this.hand[i];
        if (c && typeof c === 'object' && String(c.id) === targetId) {
          removed = this.hand.splice(i, 1)[0];
          break;
        }
      }
      // Invariant: prevent duplicate physical card ID from remaining in hand
      if (removed !== null) {
        this.hand = this.hand.filter((c) => !(c && typeof c === 'object' && String(c.id) === targetId));
      }
      return removed;
    }

    addCards(cards) {
      if (!Array.isArray(cards) || cards.length === 0) return;
      const existingIds = new Set();
      for (let i = 0; i < this.hand.length; i += 1) {
        const c = this.hand[i];
        if (c && typeof c === 'object' && 'id' in c) {
          existingIds.add(String(c.id));
        }
      }
      for (let i = 0; i < cards.length; i += 1) {
        const card = cards[i];
        if (card && typeof card === 'object' && 'id' in card) {
          const cid = String(card.id);
          if (!existingIds.has(cid)) {
            this.hand.push(card);
            existingIds.add(cid);
          }
        } else if (!this.hand.includes(card)) {
          this.hand.push(card);
        }
      }
    }

    toPublicDict() {
      return {
        id: this.id,
        name: this.name,
        is_ai: this.is_ai,
        isAI: this.is_ai,
        card_count: this.card_count,
        cardCount: this.card_count,
        is_safe: this.is_safe,
        isSafe: this.is_safe,
        is_active: this.is_active,
        isActive: this.is_active,
        connection_status: this.connection_status,
      };
    }

    toPrivateDict() {
      return Object.assign({}, this.toPublicDict(), { hand: this.hand.slice() });
    }
  }

  // ═══════════════════════════════════════════════════
  // 5. ROUND ENGINE (port of backend/game_engine/round_engine.py)
  // ═══════════════════════════════════════════════════

  class RoundEngine {
    constructor(activePlayers, startingPlayerIndex) {
      this.activePlayers = activePlayers.slice();
      this.startIdx = startingPlayerIndex;
      this.playedCards = []; // [{ player, card, is_attack, play_order }]
      this.startingSuit = null;
      this.isAttack = false;
      this.attackerPlayer = null;
      this.isComplete = false;
      this._playOrder = [];
      this._nextIdx = 0;

      const n = this.activePlayers.length;
      for (let i = 0; i < n; i += 1) {
        this._playOrder.push(this.activePlayers[(startingPlayerIndex + i) % n]);
      }
    }

    // Snake_case compatibility getters for Python parity checks
    get played_cards() { return this.playedCards; }
    get starting_suit() { return this.startingSuit; }
    get is_attack() { return this.isAttack; }
    get attacker_player() { return this.attackerPlayer; }
    get is_complete() { return this.isComplete; }
    get _play_order() { return this._playOrder; }

    get currentPlayer() {
      if (this.isComplete || this._nextIdx >= this._playOrder.length) {
        return null;
      }
      return this._playOrder[this._nextIdx];
    }

    get current_player() {
      return this.currentPlayer;
    }

    get legalSuit() {
      return this.startingSuit;
    }

    get legal_suit() {
      return this.startingSuit;
    }

    canPlay(player, card) {
      if (this.isComplete) {
        return { valid: false, reason: 'Round is already complete' };
      }
      if (player !== this.currentPlayer) {
        return { valid: false, reason: "It is not this player's turn" };
      }

      const cardId = (card && typeof card === 'object' && card.id !== undefined && card.id !== null)
        ? card.id
        : null;
      if (cardId !== null) {
        if (!player.hasCard(cardId)) {
          return { valid: false, reason: 'Player does not have this card' };
        }
      } else if (!player.hand.includes(card)) {
        return { valid: false, reason: 'Player does not have this card' };
      }

      // First card of round: any card is valid
      if (this.startingSuit === null) {
        return { valid: true, reason: '' };
      }

      // Must follow starting suit if player holds it
      if (player.hasSuit(this.startingSuit) && card.suit !== this.startingSuit) {
        return { valid: false, reason: `Must follow ${this.startingSuit} suit` };
      }

      return { valid: true, reason: '' };
    }

    playCard(player, card) {
      const check = this.canPlay(player, card);
      if (!check.valid) {
        throw new Error(check.reason);
      }

      const cardId = (card && typeof card === 'object' && card.id !== undefined && card.id !== null)
        ? card.id
        : null;
      let removed = cardId !== null ? player.removeCard(cardId) : null;
      if (removed === null) {
        const idx = player.hand.indexOf(card);
        if (idx !== -1) {
          removed = player.hand.splice(idx, 1)[0];
        } else {
          throw new Error("Card not found in player's hand");
        }
      }

      let isAttack = false;
      if (this.startingSuit === null) {
        this.startingSuit = removed.suit;
      } else if (removed.suit !== this.startingSuit) {
        isAttack = true;
        this.isAttack = true;
        this.attackerPlayer = player;
      }

      this.playedCards.push({
        player: player,
        card: removed,
        is_attack: isAttack,
        play_order: this.playedCards.length,
      });

      this._nextIdx += 1;

      if (isAttack) {
        this.isComplete = true;
      } else if (this._nextIdx >= this._playOrder.length) {
        this.isComplete = true;
      }

      return {
        is_attack: isAttack,
        is_complete: this.isComplete,
        played_card: removed,
        player_id: player.id,
        player_name: player.name,
      };
    }

    resolve() {
      if (!this.isComplete) {
        throw new Error('Cannot resolve: round is not complete');
      }

      const startingSuitPlays = this.playedCards.filter((p) => p.card.suit === this.startingSuit);
      // Highest rank of starting suit wins; earliest play_order wins ties
      startingSuitPlays.sort((a, b) => {
        const rankDiff = RANK_ORDER[b.card.rank] - RANK_ORDER[a.card.rank];
        if (rankDiff !== 0) return rankDiff;
        return a.play_order - b.play_order;
      });

      const winnerPlay = startingSuitPlays[0];
      const winner = winnerPlay.player;

      // Deduplicate collected cards by unique physical card ID
      const seenIds = new Set();
      const allCards = [];
      for (let i = 0; i < this.playedCards.length; i += 1) {
        const c = this.playedCards[i].card;
        const cid = (c && typeof c === 'object' && 'id' in c) ? String(c.id) : null;
        if (cid) {
          if (!seenIds.has(cid)) {
            seenIds.add(cid);
            allCards.push(c);
          }
        } else {
          allCards.push(c);
        }
      }

      if (this.isAttack) {
        return {
          winner: winner,
          cards_collected: allCards,
          collection_type: 'winner_hand',
          is_attack: true,
          attacker: this.attackerPlayer,
          winning_card: winnerPlay.card,
        };
      }

      return {
        winner: winner,
        cards_collected: allCards,
        collection_type: 'common',
        is_attack: false,
        attacker: null,
        winning_card: winnerPlay.card,
      };
    }
  }

  // ═══════════════════════════════════════════════════
  // 6. AI PLAYER (port of backend/game_engine/ai_player.py)
  // ═══════════════════════════════════════════════════

  function _minByRank(cards) {
    let best = cards[0];
    let bestRank = RANK_ORDER[best.rank];
    for (let i = 1; i < cards.length; i += 1) {
      const r = RANK_ORDER[cards[i].rank];
      if (r < bestRank) {
        best = cards[i];
        bestRank = r;
      }
    }
    return best;
  }

  function _maxByRank(cards) {
    let best = cards[0];
    let bestRank = RANK_ORDER[best.rank];
    for (let i = 1; i < cards.length; i += 1) {
      const r = RANK_ORDER[cards[i].rank];
      if (r > bestRank) {
        best = cards[i];
        bestRank = r;
      }
    }
    return best;
  }

  function _countSuitsInOrder(hand) {
    // JS Map strictly preserves insertion order, matching Python collections.Counter
    const counts = new Map();
    for (let i = 0; i < hand.length; i += 1) {
      const suit = hand[i].suit;
      counts.set(suit, (counts.get(suit) || 0) + 1);
    }
    return counts;
  }

  function _chooseLeadingCard(player, difficulty, rng) {
    const hand = player.hand;
    if (!hand || hand.length === 0) return null;

    if (difficulty === 'easy') {
      return _randomChoice(hand, rng);
    }
    if (difficulty === 'medium') {
      return _minByRank(hand);
    }

    // Hard difficulty: voiding strategy (lead lowest card of shortest suit; insertion-order tie-break)
    const suitCounts = _countSuitsInOrder(hand);
    let shortestSuit = null;
    let shortestCount = Infinity;
    suitCounts.forEach((count, suit) => {
      if (count < shortestCount) {
        shortestCount = count;
        shortestSuit = suit;
      }
    });
    const shortSuitCards = hand.filter((c) => c.suit === shortestSuit);
    return _minByRank(shortSuitCards);
  }

  function _chooseFollowingCard(suitCards, difficulty, currentRound, legalSuit, rng) {
    if (difficulty === 'easy') {
      return _randomChoice(suitCards, rng);
    }
    if (difficulty === 'medium') {
      return _minByRank(suitCards);
    }

    // Hard difficulty: tactical evaluation when last player in a non-attack round
    if (currentRound && currentRound.playedCards && currentRound.playedCards.length > 0) {
      const tableSuitPlays = [];
      for (let i = 0; i < currentRound.playedCards.length; i += 1) {
        const card = currentRound.playedCards[i].card;
        if (card.suit === legalSuit) {
          tableSuitPlays.push(card);
        }
      }
      if (tableSuitPlays.length > 0) {
        let tableHighestRank = -1;
        for (let i = 0; i < tableSuitPlays.length; i += 1) {
          const r = RANK_ORDER[tableSuitPlays[i].rank];
          if (r > tableHighestRank) tableHighestRank = r;
        }
        const isLastPlayer = (currentRound.playedCards.length === currentRound._playOrder.length - 1);
        if (isLastPlayer && !currentRound.isAttack) {
          const winningCards = suitCards.filter((c) => RANK_ORDER[c.rank] > tableHighestRank);
          if (winningCards.length > 0) {
            return _minByRank(winningCards);
          }
        }
      }
    }

    // Default hard: conserve higher cards
    return _minByRank(suitCards);
  }

  function _chooseAttackCard(hand, difficulty, rng) {
    if (difficulty === 'easy') {
      return _randomChoice(hand, rng);
    }
    if (difficulty === 'medium') {
      return _maxByRank(hand);
    }

    // Hard difficulty: discard highest card from longest suit (insertion-order tie-break)
    const suitCounts = _countSuitsInOrder(hand);
    let longestSuit = null;
    let longestCount = -1;
    suitCounts.forEach((count, suit) => {
      if (count > longestCount) {
        longestCount = count;
        longestSuit = suit;
      }
    });
    const longSuitCards = hand.filter((c) => c.suit === longestSuit);
    return _maxByRank(longSuitCards);
  }

  const AIPlayer = Object.freeze({
    chooseCard(player, legalSuit, difficulty = 'medium', currentRound = null, rng = null) {
      if (!player || !Array.isArray(player.hand) || player.hand.length === 0) {
        return null;
      }
      const diff = String(difficulty || 'medium').toLowerCase();

      if (legalSuit === null || legalSuit === undefined) {
        return _chooseLeadingCard(player, diff, rng);
      }

      const suitCards = player.getCardsOfSuit(legalSuit);
      if (suitCards.length > 0) {
        return _chooseFollowingCard(suitCards, diff, currentRound, legalSuit, rng);
      }

      return _chooseAttackCard(player.hand, diff, rng);
    },

    chooseStartingCard(player, difficulty = 'medium', rng = null) {
      return AIPlayer.chooseCard(player, null, difficulty, null, rng);
    },
  });

  // ═══════════════════════════════════════════════════
  // 7. GAME STATE (port of backend/game_engine/game_state.py)
  // ═══════════════════════════════════════════════════

  class GameState {
    constructor(gameId, playerConfigs, numDecks = 1, difficulty = 'medium', options = {}) {
      this.gameId = gameId;
      this.numDecks = numDecks;
      this.difficulty = difficulty || 'medium';
      this.status = GameState.STATUS_WAITING;

      this._rng = (options && typeof options.rng === 'function') ? options.rng : null;
      this._idGenerator = (options && typeof options.idGenerator === 'function') ? options.idGenerator : _defaultUuid;

      this.players = playerConfigs.map((pc) => new Player({
        id: pc.id,
        name: pc.name,
        is_ai: Boolean(pc.is_ai),
      }));

      this.commonPile = []; // Permanently removed cards
      this.roundNumber = 0;
      this.currentRound = null;
      this.currentPlayerIdx = 0;
      this.rankings = [];
      this.lastRoundResult = null;
      this.lastAction = null;
      this.turnDeadline = null;
      this.turnDuration = 30.0;
    }

    get activePlayers() {
      return this.players.filter((p) => p.isActive);
    }

    get currentPlayer() {
      if (this.currentRound && !this.currentRound.isComplete) {
        return this.currentRound.currentPlayer;
      }
      const ap = this.activePlayers;
      if (ap.length === 0) return null;
      return ap[this.currentPlayerIdx % ap.length];
    }

    setup(providedDeck = null) {
      const cards = Array.isArray(providedDeck)
        ? providedDeck.map((c) => Object.assign({}, c))
        : buildDeck(this.numDecks, {
            shuffle: true,
            rng: this._rng,
            idGenerator: this._idGenerator,
          });

      const hands = distribute(cards, this.players.length, false);
      for (let i = 0; i < this.players.length; i += 1) {
        this.players[i].hand = hands[i];
      }

      // Rule 5: Player holding A♠ starts Round 1
      let starterFound = false;
      for (let i = 0; i < this.players.length; i += 1) {
        if (findAceOfSpades(this.players[i].hand)) {
          this.currentPlayerIdx = i;
          starterFound = true;
          break;
        }
      }
      if (!starterFound) {
        this.currentPlayerIdx = 0;
      }

      // Sort hands by suit (♠, ♥, ♦, ♣) and descending rank (A down to 2)
      for (let i = 0; i < this.players.length; i += 1) {
        this.players[i].hand = sortHand(this.players[i].hand);
      }

      this.status = GameState.STATUS_PLAYING;
      this.roundNumber = 1;
      this.lastRoundResult = null;
      this.lastAction = null;
      this._startNewRound();
    }

    restart(providedDeck = null) {
      // Cleanly resets ALL match state (intentionally omits Python's unused `common_collected` typo)
      for (let i = 0; i < this.players.length; i += 1) {
        const p = this.players[i];
        p.hand = [];
        p.is_safe = false;
        p.attack_pile = [];
      }
      this.commonPile = [];
      this.rankings = [];
      this.currentRound = null;
      this.currentPlayerIdx = 0;
      this.lastRoundResult = null;
      this.lastAction = null;
      this.turnDeadline = null;
      this.setup(providedDeck);
    }

    _startNewRound() {
      const ap = this.activePlayers;
      if (ap.length <= 1) {
        this._endGame();
        return;
      }
      this.currentRound = new RoundEngine(ap, this.currentPlayerIdx % ap.length);
    }

    playCard(playerId, cardId) {
      if (this.status !== GameState.STATUS_PLAYING) {
        throw new Error('Game is not in progress');
      }

      const player = this._getPlayer(playerId);
      if (!player) {
        throw new Error('Player not found');
      }

      const cp = this.currentPlayer;
      if (!cp || cp.id !== player.id) {
        throw new Error("It is not this player's turn");
      }

      const card = this._getCardFromHand(player, cardId);
      if (!card) {
        throw new Error("Card not in player's hand");
      }

      if (!this.currentRound) {
        throw new Error('No active round');
      }

      const playRes = this.currentRound.playCard(player, card);

      this.lastAction = {
        player_id: player.id,
        player_name: player.name,
        card: card,
        is_attack: playRes.is_attack,
        round_complete: playRes.is_complete,
      };

      let roundResolvedData = null;
      if (this.currentRound.isComplete) {
        roundResolvedData = this._resolveRound();
      }

      return {
        action: this.lastAction,
        round_completed: playRes.is_complete,
        last_round_result: roundResolvedData,
        state: this._buildState(playerId),
      };
    }

    _resolveRound() {
      const resolution = this.currentRound.resolve();
      const winner = resolution.winner;
      const cardsCollected = resolution.cards_collected;
      const isAttack = resolution.is_attack;

      if (resolution.collection_type === 'common') {
        for (let i = 0; i < cardsCollected.length; i += 1) {
          const c = cardsCollected[i];
          const cid = (c && typeof c === 'object' && 'id' in c) ? String(c.id) : null;
          if (!cid || !this.commonPile.some((x) => x && typeof x === 'object' && String(x.id) === cid)) {
            this.commonPile.push(c);
          }
        }
      } else {
        winner.addCards(cardsCollected);
        winner.hand = sortHand(winner.hand);
      }

      // Section 8: Check eliminations STRICTLY AFTER collection, with winner priority
      const newlySafe = this._checkEliminations(winner);

      const completedPlayedCards = this.currentRound.playedCards.map((p) => ({
        player_id: p.player.id,
        player_name: p.player.name,
        card: p.card,
        is_attack: p.is_attack,
      }));

      const resultSummary = {
        round_number: this.roundNumber,
        starting_suit: this.currentRound.startingSuit,
        is_attack: isAttack,
        attacker_id: resolution.attacker ? resolution.attacker.id : null,
        attacker_name: resolution.attacker ? resolution.attacker.name : null,
        winner_id: winner.id,
        winner_name: winner.name,
        winning_card: resolution.winning_card,
        collection_type: resolution.collection_type,
        cards_collected: cardsCollected,
        cards_count: cardsCollected.length,
        played_cards: completedPlayedCards,
        eliminated_players: newlySafe.map((p) => p.name),
      };
      this.lastRoundResult = resultSummary;

      const ap = this.activePlayers;
      if (ap.length <= 1) {
        this._endGame();
        resultSummary.game_finished = true;
        return resultSummary;
      }

      resultSummary.game_finished = false;

      const nextStarterIdx = this._getNextStarterAfter(winner);
      this.currentPlayerIdx = nextStarterIdx;
      this.roundNumber += 1;
      this._startNewRound();

      return resultSummary;
    }

    _getNextStarterAfter(winner) {
      const ap = this.activePlayers;
      if (ap.length === 0) return 0;

      if (!winner.is_safe && ap.includes(winner)) {
        return this._findActiveIndex(winner);
      }

      const winTableIdx = this.players.indexOf(winner);
      if (winTableIdx === -1) return 0;

      const n = this.players.length;
      for (let step = 1; step < n; step += 1) {
        const candidate = this.players[(winTableIdx + step) % n];
        if (candidate.isActive) {
          return this._findActiveIndex(candidate);
        }
      }
      return 0;
    }

    _checkEliminations(roundWinner = null) {
      const newlySafe = [];
      const playersToCheck = [];

      if (roundWinner && !roundWinner.is_safe && roundWinner.cardCount === 0) {
        playersToCheck.push(roundWinner);
      }

      for (let i = 0; i < this.players.length; i += 1) {
        const p = this.players[i];
        if (!playersToCheck.includes(p) && !p.is_safe && p.cardCount === 0) {
          playersToCheck.push(p);
        }
      }

      for (let i = 0; i < playersToCheck.length; i += 1) {
        const player = playersToCheck[i];
        player.is_safe = true;
        newlySafe.push(player);
        const rank = this.players.filter((p) => p.is_safe).length;
        this.rankings.push({
          player_id: player.id,
          name: player.name,
          rank: rank,
          is_kazhudhai: false,
        });
      }

      return newlySafe;
    }

    _endGame() {
      this.status = GameState.STATUS_FINISHED;
      const remaining = this.players.filter((p) => !p.is_safe);
      for (let i = 0; i < remaining.length; i += 1) {
        const p = remaining[i];
        p.is_safe = true;
        const rank = this.rankings.length + 1;
        this.rankings.push({
          player_id: p.id,
          name: p.name,
          rank: rank,
          is_kazhudhai: true,
        });
      }
    }

    stepAiTurn() {
      if (this.status !== GameState.STATUS_PLAYING) {
        return { action_type: 'game_finished', state: this._buildState(null) };
      }

      const player = this.currentPlayer;
      if (!player || !player.is_ai) {
        return { action_type: 'waiting_human', state: this._buildState(null) };
      }

      const legalSuit = this.currentRound ? this.currentRound.legalSuit : null;
      let card = AIPlayer.chooseCard(player, legalSuit, this.difficulty, this.currentRound, this._rng);

      if (!card) {
        return { action_type: 'no_card', state: this._buildState(null) };
      }

      const cardId = (typeof card === 'object' && 'id' in card) ? String(card.id) : null;
      if (cardId && !player.hasCard(cardId)) {
        const validCards = (legalSuit && player.hasSuit(legalSuit))
          ? player.getCardsOfSuit(legalSuit)
          : player.hand;
        if (validCards.length > 0) {
          card = validCards[0];
        } else {
          return { action_type: 'no_card', state: this._buildState(null) };
        }
      }

      const playRes = this.currentRound.playCard(player, card);

      this.lastAction = {
        player_id: player.id,
        player_name: player.name,
        card: card,
        is_attack: playRes.is_attack,
        round_complete: playRes.is_complete,
      };

      let roundResolvedData = null;
      if (this.currentRound.isComplete) {
        roundResolvedData = this._resolveRound();
      }

      return {
        action_type: 'ai_play',
        action: this.lastAction,
        round_completed: playRes.is_complete,
        last_round_result: roundResolvedData,
        state: this._buildState(null),
      };
    }

    static selectAutoPlayCard(player, currentRound, roundNumber = 1, rng = null) {
      const hand = player.hand;
      if (!hand || hand.length === 0) {
        throw new Error(`Player ${player.name} has no cards in hand`);
      }

      if (roundNumber === 1 && (!currentRound || !currentRound.startingSuit)) {
        const aSpades = findAceOfSpades(hand);
        if (aSpades) return aSpades;
      }

      if (currentRound && currentRound.startingSuit) {
        const startingSuit = currentRound.startingSuit;
        const suitCards = hand.filter((c) => c && typeof c === 'object' && c.suit === startingSuit);
        if (suitCards.length > 0) {
          const maxRank = suitCards.reduce((m, c) => Math.max(m, RANK_ORDER[c.rank] ?? -1), -1);
          const tied = suitCards.filter((c) => (RANK_ORDER[c.rank] ?? -1) === maxRank);
          return _randomChoice(tied, rng);
        }
      }

      const maxRank = hand.reduce((m, c) => Math.max(m, RANK_ORDER[c.rank] ?? -1), -1);
      const tied = hand.filter((c) => c && typeof c === 'object' && (RANK_ORDER[c.rank] ?? -1) === maxRank);
      return _randomChoice(tied, rng);
    }

    autoPlayCurrentTurn() {
      if (this.status !== GameState.STATUS_PLAYING) {
        throw new Error('Game is not in progress');
      }
      const player = this.currentPlayer;
      if (!player) {
        throw new Error('No active current player');
      }
      const card = GameState.selectAutoPlayCard(player, this.currentRound, this.roundNumber, this._rng);
      const res = this.playCard(player.id, String(card.id));
      res.is_auto_play = true;
      if (res.action) {
        res.action.is_auto_play = true;
      }
      return res;
    }

    _buildState(requestingPlayerId) {
      const cp = this.currentPlayer;
      const playedCards = this.currentRound
        ? this.currentRound.playedCards.map((entry) => ({
            player_id: entry.player.id,
            player_name: entry.player.name,
            card: entry.card,
            is_attack: entry.is_attack,
          }))
        : [];

      const playersData = this.players.map((p, idx) => {
        const pd = p.toPublicDict();
        pd.position = idx + 1;
        pd.seat_index = idx;
        pd.is_active = Boolean(cp && cp.id === p.id);
        pd.isActive = pd.is_active;
        return pd;
      });

      const state = {
        game_id: this.gameId,
        status: this.status,
        round_number: this.roundNumber,
        current_player_id: cp ? cp.id : null,
        starting_suit: this.currentRound ? this.currentRound.startingSuit : null,
        is_attack: this.currentRound ? this.currentRound.isAttack : false,
        attacker_name: (this.currentRound && this.currentRound.attackerPlayer)
          ? this.currentRound.attackerPlayer.name
          : null,
        played_cards: playedCards,
        common_pile_count: this.commonPile.length,
        players: playersData,
        rankings: this.rankings.slice(),
        deck_count: this.numDecks,
        last_round_result: this.lastRoundResult,
        last_action: this.lastAction,
        turn_deadline: this.turnDeadline,
        turn_duration: this.turnDuration,
      };

      if (requestingPlayerId) {
        const reqPlayer = this._getPlayer(requestingPlayerId);
        if (reqPlayer) {
          state.my_hand = sortHand(reqPlayer.hand);
          state.is_my_turn = Boolean(cp && cp.id === requestingPlayerId);
          state.legal_suit = (this.currentRound && state.is_my_turn)
            ? this.currentRound.legalSuit
            : null;
        }
      }

      if (this.status === GameState.STATUS_FINISHED) {
        const kazhudhai = this.rankings.find((r) => r && r.is_kazhudhai);
        state.kazhudhai_name = kazhudhai ? kazhudhai.name : '?';
      }

      return state;
    }

    getStateForPlayer(playerId) {
      return this._buildState(playerId);
    }

    getSpectatorState() {
      const state = this._buildState(null);
      delete state.my_hand;
      state.is_spectator = true;
      state.is_my_turn = false;
      state.legal_suit = null;
      return state;
    }

    _getPlayer(playerId) {
      for (let i = 0; i < this.players.length; i += 1) {
        if (this.players[i].id === playerId) return this.players[i];
      }
      return null;
    }

    _getCardFromHand(player, cardId) {
      const targetId = String(cardId);
      for (let i = 0; i < player.hand.length; i += 1) {
        const c = player.hand[i];
        if (c && typeof c === 'object' && String(c.id) === targetId) {
          return c;
        }
      }
      return null;
    }

    _findActiveIndex(player) {
      const ap = this.activePlayers;
      for (let i = 0; i < ap.length; i += 1) {
        if (ap[i].id === player.id) return i;
      }
      return 0;
    }
  }

  GameState.STATUS_WAITING = 'waiting';
  GameState.STATUS_PLAYING = 'playing';
  GameState.STATUS_FINISHED = 'finished';

  // ═══════════════════════════════════════════════════
  // 8. SESSION FORMATTER & CONTROLLER (port of offline_routes.py)
  // ═══════════════════════════════════════════════════

  let _activeGame = null;
  let _gameId = null;

  function _getHumanName(gs) {
    const p = gs.players.find((pl) => pl.id === HUMAN_PLAYER_ID);
    return p ? p.name : 'Player';
  }

  function _buildOpponents(gs, excludeId) {
    const cp = gs.currentPlayer;
    const result = [];
    for (let i = 0; i < gs.players.length; i += 1) {
      const p = gs.players[i];
      if (p.id === excludeId) continue;
      result.push({
        id: p.id,
        name: p.name,
        cardCount: p.cardCount,
        isAI: p.is_ai,
        isActive: Boolean(cp && cp.id === p.id),
        isSafe: p.is_safe,
      });
    }
    return result;
  }

  function _formatPlayerState(gs) {
    const state = gs.getStateForPlayer(HUMAN_PLAYER_ID);
    state.player_name = _getHumanName(gs);
    state.room_code = 'OFFLINE';
    state.opponents = _buildOpponents(gs, HUMAN_PLAYER_ID);
    state.is_demo = false;
    return state;
  }

  function startGame(config = {}) {
    const opts = (config && typeof config === 'object') ? config : {};
    const rawName = Object.prototype.hasOwnProperty.call(opts, 'playerName')
      ? opts.playerName
      : 'Player';
    const playerName = validatePlayerName(rawName);

    const playerCount = _validateIntRange(
      opts.playerCount !== undefined ? opts.playerCount : 4,
      2, 10, 4
    );
    const numDecks = _validateIntRange(
      opts.deckCount !== undefined ? opts.deckCount : 1,
      1, 6, 1
    );
    const difficulty = String(opts.difficulty || 'medium').toLowerCase();

    const playerConfigs = [{ id: HUMAN_PLAYER_ID, name: playerName, is_ai: false }];
    for (let i = 0; i < playerCount - 1; i += 1) {
      playerConfigs.push({
        id: `ai_${i + 1}`,
        name: AI_NAMES[i % AI_NAMES.length],
        is_ai: true,
      });
    }

    const idGenerator = typeof opts.idGenerator === 'function' ? opts.idGenerator : _defaultUuid;
    const gameId = opts.gameId ? String(opts.gameId) : String(idGenerator());
    const gs = new GameState(gameId, playerConfigs, numDecks, difficulty, {
      rng: typeof opts.rng === 'function' ? opts.rng : null,
      idGenerator: idGenerator,
    });

    gs.setup(Array.isArray(opts.deck) ? opts.deck : null);
    _activeGame = gs;
    _gameId = gameId;

    return _formatPlayerState(gs);
  }

  function playCard(cardId) {
    if (!_activeGame) {
      throw new Error('Game not found');
    }
    const playResult = _activeGame.playCard(HUMAN_PLAYER_ID, cardId);
    return {
      status: 'ok',
      action: playResult.action,
      round_completed: playResult.round_completed,
      last_round_result: playResult.last_round_result,
      state: _formatPlayerState(_activeGame),
    };
  }

  function step() {
    if (!_activeGame) {
      return null;
    }

    if (_activeGame.status !== GameState.STATUS_PLAYING) {
      return {
        status: 'finished',
        action_type: 'game_finished',
        state: _formatPlayerState(_activeGame),
      };
    }

    const cp = _activeGame.currentPlayer;
    if (!cp || !cp.is_ai) {
      return {
        status: 'ok',
        action_type: 'waiting_human',
        state: _formatPlayerState(_activeGame),
      };
    }

    const stepResult = _activeGame.stepAiTurn();
    return {
      status: 'ok',
      action_type: stepResult.action_type,
      action: stepResult.action,
      round_completed: Boolean(stepResult.round_completed),
      last_round_result: stepResult.last_round_result || null,
      state: _formatPlayerState(_activeGame),
    };
  }

  function getState() {
    if (!_activeGame) return null;
    return _formatPlayerState(_activeGame);
  }

  function restart(providedDeck = null) {
    if (!_activeGame) {
      throw new Error('Game not found');
    }
    _activeGame.restart(providedDeck);
    return _formatPlayerState(_activeGame);
  }

  function reset() {
    _activeGame = null;
    _gameId = null;
  }

  function getGameId() {
    return _gameId;
  }

  return {
    // Session API (matches OfflineClient contract)
    startGame,
    playCard,
    step,
    getState,
    restart,
    reset,
    getGameId,

    // Pure engine modules & helpers (for direct testing / Phase O-2 parity suite)
    HUMAN_PLAYER_ID,
    AI_NAMES,
    validatePlayerName,
    Deck,
    Distributor,
    Player,
    RoundEngine,
    AIPlayer,
    GameState,
  };
})();

if (typeof window !== 'undefined') {
  window.OfflineEngine = OfflineEngine;
}
if (typeof module !== 'undefined' && module.exports) {
  module.exports = OfflineEngine;
}
