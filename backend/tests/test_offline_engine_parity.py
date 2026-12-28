"""
KAZHUDHAI CLUB — tests/test_offline_engine_parity.py
Phase O-2: Automated Python vs JavaScript OfflineEngine Parity Test Suite.

Feeds identical deterministic decks, card IDs, and RNG streams into both:
  1. Authoritative Python engine (backend/game_engine/* + api/offline_routes.py)
  2. Client-side JS engine (frontend/js/game/offline-engine.js via Node.js)

Compares normalized state snapshots after EVERY gameplay action across:
  A. Deck creation (1–6 decks) & player distribution (2–10 players)
  B. Core rules (A♠ starter, suit-follow, illegal rejection, attack, tie-break,
     common vs winner-hand collection, post-collection elimination, winner priority,
     circular next-round starter, KAZHUDHAI ranking)
  C. AI parity (Easy, Medium, Hard across lead, follow, attack, last-player win,
     equal suit-count tie-breaking via Counter vs Map insertion order)
  D. Full-match simulations (2p/1d, 4p/1d, 5p/3d, 10p/6d) with card conservation
     and zero duplicate physical IDs verified on every single action
  E. Name validation parity (empty, whitespace, max/over-limit, NFC, ASCII Cc,
     C1 controls U+0080–U+009F, zero-width, bidi formatting, Tamil & English)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parent.parent
ROOT_DIR = BACKEND_DIR.parent
JS_ENGINE_PATH = ROOT_DIR / 'frontend' / 'js' / 'game' / 'offline-engine.js'

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from api.offline_routes import HUMAN_PLAYER_ID, _format_player_state
from game_engine.ai_player import AIPlayer
from game_engine.deck import build_deck, expected_card_count, sort_hand
from game_engine.distributor import calculate_expected_distribution, distribute
from game_engine.game_state import GameState
from game_engine.player import Player
from game_engine.round_engine import RoundEngine
from security.moderation import validate_player_name

AI_NAMES = [
    'Bot Ravi', 'Bot Priya', 'Bot Kumar', 'Bot Leela', 'Bot Arjun',
    'Bot Deepa', 'Bot Meena', 'Bot Vikram', 'Bot Divya',
]


def _run_node(js_body: str) -> dict:
    """Execute a Node.js snippet with OfflineEngine loaded and return parsed JSON."""
    wrapper = f"""
const fs = require('fs');
const vm = require('vm');
const crypto = require('crypto');

const src = fs.readFileSync({json.dumps(str(JS_ENGINE_PATH))}, 'utf8');
const ctx = {{
  console,
  crypto: crypto.webcrypto,
  window: {{}},
  fetch: () => {{ throw new Error('NETWORK_FORBIDDEN'); }},
  XMLHttpRequest: function() {{ throw new Error('NETWORK_FORBIDDEN'); }},
  WebSocket: function() {{ throw new Error('NETWORK_FORBIDDEN'); }},
}};
vm.createContext(ctx);
vm.runInContext(src, ctx);
const E = ctx.window.OfflineEngine;
const result = (() => {{
{js_body}
}})();
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        ['node'],
        input=wrapper,
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Node.js parity runner failed (exit {proc.returncode}):\n"
            f"STDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
        )
    return json.loads(proc.stdout)


def _make_deterministic_deck(num_decks: int, seed: int) -> list[dict]:
    """Build a deterministic shuffled deck with stable sequential physical card IDs."""
    cards = build_deck(num_decks, shuffle=True, seed=seed)
    out = []
    for idx, c in enumerate(cards):
        out.append({
            'id': f'card_{idx}',
            'rank': c['rank'],
            'suit': c['suit'],
            'deck_index': c['deck_index'],
        })
    return out


def _normalize_card(c: dict | None) -> dict | None:
    if c is None:
        return None
    return {
        'id': str(c['id']),
        'rank': c['rank'],
        'suit': c['suit'],
        'deck_index': c.get('deck_index', 0),
    }


def _normalize_state(state: dict) -> dict:
    """Normalize a formatted player state snapshot for strict cross-engine comparison."""
    lrr = state.get('last_round_result')
    norm_lrr = None
    if lrr is not None:
        norm_lrr = {
            'round_number': lrr.get('round_number'),
            'starting_suit': lrr.get('starting_suit'),
            'is_attack': bool(lrr.get('is_attack')),
            'attacker_id': lrr.get('attacker_id'),
            'attacker_name': lrr.get('attacker_name'),
            'winner_id': lrr.get('winner_id'),
            'winner_name': lrr.get('winner_name'),
            'winning_card': _normalize_card(lrr.get('winning_card')),
            'collection_type': lrr.get('collection_type'),
            'cards_collected': [_normalize_card(c) for c in (lrr.get('cards_collected') or [])],
            'cards_count': lrr.get('cards_count'),
            'eliminated_players': list(lrr.get('eliminated_players') or []),
            'game_finished': bool(lrr.get('game_finished')),
        }

    la = state.get('last_action')
    norm_la = None
    if la is not None:
        norm_la = {
            'player_id': la.get('player_id'),
            'player_name': la.get('player_name'),
            'card': _normalize_card(la.get('card')),
            'is_attack': bool(la.get('is_attack')),
            'round_complete': bool(la.get('round_complete')),
        }

    return {
        'game_id': state.get('game_id'),
        'status': state.get('status'),
        'round_number': state.get('round_number'),
        'current_player_id': state.get('current_player_id'),
        'starting_suit': state.get('starting_suit'),
        'is_attack': bool(state.get('is_attack')),
        'attacker_name': state.get('attacker_name'),
        'played_cards': [
            {
                'player_id': pc['player_id'],
                'player_name': pc['player_name'],
                'card': _normalize_card(pc['card']),
                'is_attack': bool(pc['is_attack']),
            }
            for pc in (state.get('played_cards') or [])
        ],
        'common_pile_count': state.get('common_pile_count'),
        'players': [
            {
                'id': p['id'],
                'name': p['name'],
                'is_ai': bool(p['is_ai']),
                'card_count': p['card_count'],
                'is_safe': bool(p['is_safe']),
                'is_active': bool(p['is_active']),
                'position': p['position'],
                'seat_index': p['seat_index'],
            }
            for p in (state.get('players') or [])
        ],
        'rankings': list(state.get('rankings') or []),
        'deck_count': state.get('deck_count'),
        'my_hand': [_normalize_card(c) for c in (state.get('my_hand') or [])],
        'is_my_turn': bool(state.get('is_my_turn')),
        'legal_suit': state.get('legal_suit'),
        'opponents': list(state.get('opponents') or []),
        'player_name': state.get('player_name'),
        'room_code': state.get('room_code'),
        'is_demo': bool(state.get('is_demo')),
        'kazhudhai_name': state.get('kazhudhai_name'),
        'last_round_result': norm_lrr,
        'last_action': norm_la,
    }


def _assert_card_conservation(testcase: unittest.TestCase, gs: GameState, expected_total: int, step_label: str):
    """Verify zero lost or duplicated physical card IDs across hands + table + common pile."""
    all_ids: list[str] = []
    for p in gs.players:
        for c in p.hand:
            all_ids.append(str(c['id']))
    if gs.current_round and not gs.current_round.is_complete:
        for entry in gs.current_round.played_cards:
            all_ids.append(str(entry['card']['id']))
    for c in gs.common_pile:
        all_ids.append(str(c['id']))

    testcase.assertEqual(
        len(all_ids), expected_total,
        f"Card conservation violated at {step_label}: got {len(all_ids)}, expected {expected_total}"
    )
    testcase.assertEqual(
        len(set(all_ids)), expected_total,
        f"Duplicate physical card ID detected at {step_label}"
    )


class TestOfflineEngineParity(unittest.TestCase):
    """Strict Python vs JavaScript OfflineEngine parity test suite."""

    # ── A. Deck & Distribution Parity ──

    def test_deck_creation_counts_and_single_ace_of_spades(self):
        py_results = {}
        for d in range(1, 7):
            deck = build_deck(d, shuffle=False)
            py_results[str(d)] = {
                'expected': expected_card_count(d),
                'count': len(deck),
                'ace_spades': sum(1 for c in deck if c['rank'] == 'A' and c['suit'] == 'S'),
                'unique_ids': len({c['id'] for c in deck}),
                'ordered_sig': [f"{c['deck_index']}:{c['suit']}:{c['rank']}" for c in deck],
            }

        js_results = _run_node("""
const out = {};
for (let d = 1; d <= 6; d += 1) {
  let idN = 0;
  const deck = E.Deck.buildDeck(d, { shuffle: false, idGenerator: () => 'id_' + (++idN) });
  out[String(d)] = {
    expected: E.Deck.expectedCardCount(d),
    count: deck.length,
    ace_spades: deck.filter(c => c.rank === 'A' && c.suit === 'S').length,
    unique_ids: new Set(deck.map(c => c.id)).size,
    ordered_sig: deck.map(c => `${c.deck_index}:${c.suit}:${c.rank}`),
  };
}
return out;
""")
        self.assertEqual(js_results, py_results)
        self.assertEqual(
            [py_results[str(d)]['count'] for d in range(1, 7)],
            [52, 103, 154, 205, 256, 307],
        )

    def test_distribution_all_player_and_deck_combinations(self):
        cases = []
        py_out = {}
        for d in range(1, 7):
            deck = _make_deterministic_deck(d, seed=100 + d)
            for p in range(2, 11):
                key = f'{d}d_{p}p'
                cases.append({'key': key, 'd': d, 'p': p, 'deck': deck})
                exp_counts = calculate_expected_distribution(d, p)
                hands = distribute(deck, p, sort_hands=False)
                py_out[key] = {
                    'expected_counts': exp_counts,
                    'actual_counts': [len(h) for h in hands],
                    'hand_ids': [[c['id'] for c in h] for h in hands],
                }

        js_out = _run_node(f"""
const cases = {json.dumps(cases)};
const out = {{}};
for (const tc of cases) {{
  const expCounts = E.Distributor.calculateExpectedDistribution(tc.d, tc.p);
  const hands = E.Distributor.distribute(tc.deck, tc.p, false);
  out[tc.key] = {{
    expected_counts: expCounts,
    actual_counts: hands.map(h => h.length),
    hand_ids: hands.map(h => h.map(c => c.id)),
  }};
}}
return out;
""")
        self.assertEqual(js_out, py_out)

    # ── B. Core Game Rules Parity ──

    def test_ace_of_spades_starter_selection_positions(self):
        # Put A♠ in slot 0, slot 1, and last slot of a 4-player deck
        base_cards = _make_deterministic_deck(1, seed=42)
        ace_idx = next(i for i, c in enumerate(base_cards) if c['rank'] == 'A' and c['suit'] == 'S')

        scenarios = []
        py_starters = {}
        for target_idx in (0, 1, 3):
            cards = [dict(c) for c in base_cards]
            cards[target_idx], cards[ace_idx] = cards[ace_idx], cards[target_idx]
            cfgs = [{'id': f'p{i}', 'name': f'P{i}', 'is_ai': False} for i in range(4)]
            gs = GameState(f'g_{target_idx}', cfgs, num_decks=1)
            gs.setup()
            # Replace hands via exact distribute of custom deck
            hands = distribute(cards, 4, sort_hands=False)
            for i, p in enumerate(gs.players):
                p.hand = sort_hand(hands[i])
            gs.current_player_idx = target_idx
            gs.current_round = None
            gs._start_new_round()
            py_starters[str(target_idx)] = gs.current_player.id
            scenarios.append({'key': str(target_idx), 'deck': cards, 'cfgs': cfgs})

        js_starters = _run_node(f"""
const scenarios = {json.dumps(scenarios)};
const out = {{}};
for (const sc of scenarios) {{
  const gs = new E.GameState('g_' + sc.key, sc.cfgs, 1, 'medium');
  gs.setup(sc.deck);
  out[sc.key] = gs.currentPlayer.id;
}}
return out;
""")
        self.assertEqual(js_starters, py_starters)
        self.assertEqual(js_starters, {'0': 'p0', '1': 'p1', '3': 'p3'})

    def test_suit_follow_attack_tie_break_and_collection_rules(self):
        # 1. Legal & illegal suit-follow
        # 2. Mid-round attack ends round immediately & winner gets all cards (winner_hand)
        # 3. Normal round puts all cards into common pile
        # 4. Multi-deck tie: earliest play_order wins
        py_res = {}

        # Case 1: Illegal off-suit when holding starting suit
        p1 = Player('p1', 'P1', hand=[{'id': 'c1', 'rank': 'K', 'suit': 'S'}])
        p2 = Player('p2', 'P2', hand=[{'id': 'c2', 'rank': '2', 'suit': 'S'}, {'id': 'c3', 'rank': 'A', 'suit': 'H'}])
        r = RoundEngine([p1, p2], 0)
        r.play_card(p1, p1.hand[0])
        ok_bad, reason_bad = r.can_play(p2, p2.hand[1])
        ok_good, reason_good = r.can_play(p2, p2.hand[0])
        r.play_card(p2, p2.hand[0])
        norm_resolve = r.resolve()
        py_res['follow_and_normal'] = {
            'ok_bad': ok_bad, 'reason_bad': reason_bad,
            'ok_good': ok_good, 'reason_good': reason_good,
            'winner_id': norm_resolve['winner'].id,
            'collection_type': norm_resolve['collection_type'],
            'cards_ids': [c['id'] for c in norm_resolve['cards_collected']],
        }

        # Case 2: Attack ends 3-player round immediately (p3 skipped)
        a1 = Player('a1', 'A1', hand=[{'id': 'x1', 'rank': 'Q', 'suit': 'D'}])
        a2 = Player('a2', 'A2', hand=[{'id': 'x2', 'rank': '2', 'suit': 'C'}])
        a3 = Player('a3', 'A3', hand=[{'id': 'x3', 'rank': 'A', 'suit': 'D'}])
        ar = RoundEngine([a1, a2, a3], 0)
        ar.play_card(a1, a1.hand[0])
        ap2 = ar.play_card(a2, a2.hand[0])
        ares = ar.resolve()
        py_res['attack'] = {
            'is_attack': ap2['is_attack'],
            'is_complete': ap2['is_complete'],
            'winner_id': ares['winner'].id,
            'collection_type': ares['collection_type'],
            'attacker_id': ares['attacker'].id,
            'cards_ids': [c['id'] for c in ares['cards_collected']],
            'skipped_player_still_has_card': len(a3.hand) == 1,
        }

        # Case 3: Multi-deck tie — earliest play_order wins
        t1 = Player('t1', 'T1', hand=[{'id': 't_1', 'rank': 'K', 'suit': 'H'}])
        t2 = Player('t2', 'T2', hand=[{'id': 't_2', 'rank': 'K', 'suit': 'H'}])
        t3 = Player('t3', 'T3', hand=[{'id': 't_3', 'rank': '10', 'suit': 'H'}])
        tr = RoundEngine([t1, t2, t3], 0)
        tr.play_card(t1, t1.hand[0])
        tr.play_card(t2, t2.hand[0])
        tr.play_card(t3, t3.hand[0])
        tres = tr.resolve()
        py_res['tie_break'] = {
            'winner_id': tres['winner'].id,
            'winning_card_id': tres['winning_card']['id'],
        }

        js_res = _run_node("""
const out = {};

// Case 1
const p1 = new E.Player({ id: 'p1', name: 'P1', hand: [{ id: 'c1', rank: 'K', suit: 'S' }] });
const p2 = new E.Player({ id: 'p2', name: 'P2', hand: [{ id: 'c2', rank: '2', suit: 'S' }, { id: 'c3', rank: 'A', suit: 'H' }] });
const r = new E.RoundEngine([p1, p2], 0);
r.playCard(p1, p1.hand[0]);
const bad = r.canPlay(p2, p2.hand[1]);
const good = r.canPlay(p2, p2.hand[0]);
r.playCard(p2, p2.hand[0]);
const normResolve = r.resolve();
out.follow_and_normal = {
  ok_bad: bad.valid, reason_bad: bad.reason,
  ok_good: good.valid, reason_good: good.reason,
  winner_id: normResolve.winner.id,
  collection_type: normResolve.collection_type,
  cards_ids: normResolve.cards_collected.map(c => c.id),
};

// Case 2
const a1 = new E.Player({ id: 'a1', name: 'A1', hand: [{ id: 'x1', rank: 'Q', suit: 'D' }] });
const a2 = new E.Player({ id: 'a2', name: 'A2', hand: [{ id: 'x2', rank: '2', suit: 'C' }] });
const a3 = new E.Player({ id: 'a3', name: 'A3', hand: [{ id: 'x3', rank: 'A', suit: 'D' }] });
const ar = new E.RoundEngine([a1, a2, a3], 0);
ar.playCard(a1, a1.hand[0]);
const ap2 = ar.playCard(a2, a2.hand[0]);
const ares = ar.resolve();
out.attack = {
  is_attack: ap2.is_attack,
  is_complete: ap2.is_complete,
  winner_id: ares.winner.id,
  collection_type: ares.collection_type,
  attacker_id: ares.attacker.id,
  cards_ids: ares.cards_collected.map(c => c.id),
  skipped_player_still_has_card: a3.hand.length === 1,
};

// Case 3
const t1 = new E.Player({ id: 't1', name: 'T1', hand: [{ id: 't_1', rank: 'K', suit: 'H' }] });
const t2 = new E.Player({ id: 't2', name: 'T2', hand: [{ id: 't_2', rank: 'K', suit: 'H' }] });
const t3 = new E.Player({ id: 't3', name: 'T3', hand: [{ id: 't_3', rank: '10', suit: 'H' }] });
const tr = new E.RoundEngine([t1, t2, t3], 0);
tr.playCard(t1, t1.hand[0]);
tr.playCard(t2, t2.hand[0]);
tr.playCard(t3, t3.hand[0]);
const tres = tr.resolve();
out.tie_break = {
  winner_id: tres.winner.id,
  winning_card_id: tres.winning_card.id,
};

return out;
""")
        self.assertEqual(js_res, py_res)

    def test_elimination_after_collection_winner_priority_and_next_starter(self):
        # Scenario A: Winner plays last card, non-winner attacks -> winner collects cards back (NOT safe!), attacker hits 0 (IS safe!)
        # Scenario B: Winner plays last card on normal round -> winner IS safe, priority rank 1, next active player in table order leads
        py_out = {}

        # Scenario A
        cfgs = [
            {'id': 'p0', 'name': 'P0', 'is_ai': False},
            {'id': 'p1', 'name': 'P1', 'is_ai': False},
            {'id': 'p2', 'name': 'P2', 'is_ai': False},
        ]
        gs_a = GameState('elim_a', cfgs, num_decks=1)
        gs_a.status = GameState.STATUS_PLAYING
        gs_a.round_number = 1
        gs_a.players[0].hand = [{'id': 'a_0', 'rank': 'K', 'suit': 'S'}]
        gs_a.players[1].hand = [{'id': 'a_1', 'rank': '2', 'suit': 'H'}]
        gs_a.players[2].hand = [{'id': 'a_2', 'rank': '5', 'suit': 'S'}, {'id': 'a_3', 'rank': '6', 'suit': 'C'}]
        gs_a.current_player_idx = 0
        gs_a._start_new_round()
        gs_a.play_card('p0', 'a_0')
        res_a = gs_a.play_card('p1', 'a_1')
        py_out['attack_rescues_winner'] = {
            'eliminated': res_a['last_round_result']['eliminated_players'],
            'p0_cards': len(gs_a.players[0].hand),
            'p0_safe': gs_a.players[0].is_safe,
            'p1_safe': gs_a.players[1].is_safe,
            'next_starter': gs_a.current_player.id,
            'rankings': gs_a.rankings,
        }

        # Scenario B: Winner & non-winner both reach 0 in normal round -> winner gets priority rank 1
        gs_b = GameState('elim_b', cfgs, num_decks=1)
        gs_b.status = GameState.STATUS_PLAYING
        gs_b.round_number = 1
        gs_b.players[0].hand = [{'id': 'b_0', 'rank': '2', 'suit': 'S'}]
        gs_b.players[1].hand = [{'id': 'b_1', 'rank': 'K', 'suit': 'S'}]
        gs_b.players[2].hand = [{'id': 'b_2', 'rank': '3', 'suit': 'S'}, {'id': 'b_3', 'rank': '4', 'suit': 'C'}]
        gs_b.current_player_idx = 0
        gs_b._start_new_round()
        gs_b.play_card('p0', 'b_0')
        gs_b.play_card('p1', 'b_1')
        res_b = gs_b.play_card('p2', 'b_2')
        py_out['winner_priority_and_kazhudhai'] = {
            'status': gs_b.status,
            'eliminated': res_b['last_round_result']['eliminated_players'],
            'rankings': gs_b.rankings,
            'common_pile_count': len(gs_b.common_pile),
        }

        js_out = _run_node("""
const cfgs = [
  { id: 'p0', name: 'P0', is_ai: false },
  { id: 'p1', name: 'P1', is_ai: false },
  { id: 'p2', name: 'P2', is_ai: false },
];

// Scenario A
const gsA = new E.GameState('elim_a', cfgs, 1);
gsA.status = E.GameState.STATUS_PLAYING;
gsA.roundNumber = 1;
gsA.players[0].hand = [{ id: 'a_0', rank: 'K', suit: 'S' }];
gsA.players[1].hand = [{ id: 'a_1', rank: '2', suit: 'H' }];
gsA.players[2].hand = [{ id: 'a_2', rank: '5', suit: 'S' }, { id: 'a_3', rank: '6', suit: 'C' }];
gsA.currentPlayerIdx = 0;
gsA._startNewRound();
gsA.playCard('p0', 'a_0');
const resA = gsA.playCard('p1', 'a_1');

// Scenario B
const gsB = new E.GameState('elim_b', cfgs, 1);
gsB.status = E.GameState.STATUS_PLAYING;
gsB.roundNumber = 1;
gsB.players[0].hand = [{ id: 'b_0', rank: '2', suit: 'S' }];
gsB.players[1].hand = [{ id: 'b_1', rank: 'K', suit: 'S' }];
gsB.players[2].hand = [{ id: 'b_2', rank: '3', suit: 'S' }, { id: 'b_3', rank: '4', suit: 'C' }];
gsB.currentPlayerIdx = 0;
gsB._startNewRound();
gsB.playCard('p0', 'b_0');
gsB.playCard('p1', 'b_1');
const resB = gsB.playCard('p2', 'b_2');

return {
  attack_rescues_winner: {
    eliminated: resA.last_round_result.eliminated_players,
    p0_cards: gsA.players[0].hand.length,
    p0_safe: gsA.players[0].is_safe,
    p1_safe: gsA.players[1].is_safe,
    next_starter: gsA.currentPlayer.id,
    rankings: gsA.rankings,
  },
  winner_priority_and_kazhudhai: {
    status: gsB.status,
    eliminated: resB.last_round_result.eliminated_players,
    rankings: gsB.rankings,
    common_pile_count: gsB.commonPile.length,
  },
};
""")
        self.assertEqual(js_out, py_out)
        # Winner P1 MUST rank #1 before P0, and P2 must be KAZHUDHAI (#3)
        self.assertEqual(py_out['winner_priority_and_kazhudhai']['eliminated'], ['P1', 'P0'])
        self.assertTrue(py_out['winner_priority_and_kazhudhai']['rankings'][-1]['is_kazhudhai'])
        self.assertEqual(py_out['winner_priority_and_kazhudhai']['rankings'][-1]['player_id'], 'p2')

    # ── C. AI Parity (Easy, Medium, Hard + Counter vs Map Tie-Breaking) ──

    def test_ai_decision_parity_all_difficulties_and_tie_orders(self):
        test_cases = [
            # Lead with equal suit counts (insertion-order tie: D appears before C before H)
            {
                'name': 'lead_equal_suits_D_C_H',
                'hand': [
                    {'id': 'h1', 'rank': '9', 'suit': 'D'},
                    {'id': 'h2', 'rank': '4', 'suit': 'D'},
                    {'id': 'h3', 'rank': '3', 'suit': 'C'},
                    {'id': 'h4', 'rank': '7', 'suit': 'C'},
                    {'id': 'h5', 'rank': 'K', 'suit': 'H'},
                    {'id': 'h6', 'rank': '2', 'suit': 'H'},
                ],
                'legal_suit': None,
                'table_cards': [],
                'total_players': 4,
                'is_attack': False,
                'rng_val': 0.52,
            },
            # Attack with equal longest suit counts (S before H)
            {
                'name': 'attack_equal_longest_S_H',
                'hand': [
                    {'id': 'a1', 'rank': 'K', 'suit': 'S'},
                    {'id': 'a2', 'rank': '5', 'suit': 'S'},
                    {'id': 'a3', 'rank': 'A', 'suit': 'H'},
                    {'id': 'a4', 'rank': '2', 'suit': 'H'},
                    {'id': 'a5', 'rank': '9', 'suit': 'C'},
                ],
                'legal_suit': 'D',
                'table_cards': [{'id': 'td', 'rank': 'Q', 'suit': 'D'}],
                'total_players': 3,
                'is_attack': False,
                'rng_val': 0.79,
            },
            # Follow: LAST player in non-attack round, can win with minimum winning card (10 beats 9, saves A)
            {
                'name': 'follow_last_player_win_min',
                'hand': [
                    {'id': 'f1', 'rank': '3', 'suit': 'S'},
                    {'id': 'f2', 'rank': '10', 'suit': 'S'},
                    {'id': 'f3', 'rank': 'A', 'suit': 'S'},
                ],
                'legal_suit': 'S',
                'table_cards': [{'id': 'ts1', 'rank': '5', 'suit': 'S'}, {'id': 'ts2', 'rank': '9', 'suit': 'S'}],
                'total_players': 3,
                'is_attack': False,
                'rng_val': 0.34,
            },
            # Follow: NOT last player -> hard AI plays lowest card instead of winning
            {
                'name': 'follow_not_last_player',
                'hand': [
                    {'id': 'f1', 'rank': '3', 'suit': 'S'},
                    {'id': 'f2', 'rank': '10', 'suit': 'S'},
                    {'id': 'f3', 'rank': 'A', 'suit': 'S'},
                ],
                'legal_suit': 'S',
                'table_cards': [{'id': 'ts1', 'rank': '9', 'suit': 'S'}],
                'total_players': 4,
                'is_attack': False,
                'rng_val': 0.12,
            },
            # Follow: LAST player, cannot beat table highest -> plays lowest legal card
            {
                'name': 'follow_last_cannot_win',
                'hand': [
                    {'id': 'f1', 'rank': '4', 'suit': 'H'},
                    {'id': 'f2', 'rank': '8', 'suit': 'H'},
                ],
                'legal_suit': 'H',
                'table_cards': [{'id': 'th1', 'rank': 'K', 'suit': 'H'}, {'id': 'th2', 'rank': '2', 'suit': 'H'}],
                'total_players': 3,
                'is_attack': False,
                'rng_val': 0.91,
            },
            # Follow: LAST player in an already-attacked round -> must NOT try to win (plays lowest)
            {
                'name': 'follow_last_already_attacked',
                'hand': [
                    {'id': 'f1', 'rank': '3', 'suit': 'S'},
                    {'id': 'f2', 'rank': 'A', 'suit': 'S'},
                ],
                'legal_suit': 'S',
                'table_cards': [{'id': 'ts1', 'rank': '9', 'suit': 'S'}, {'id': 'tc1', 'rank': '2', 'suit': 'C'}],
                'total_players': 3,
                'is_attack': True,
                'rng_val': 0.05,
            },
        ]

        py_choices = {}
        for tc in test_cases:
            for diff in ('easy', 'medium', 'hard'):
                key = f"{tc['name']}__{diff}"
                pl = Player('ai_1', 'AI', is_ai=True, hand=[dict(c) for c in tc['hand']])
                rnd = None
                if tc['legal_suit'] is not None:
                    dummy_players = [Player(f'dp{i}', f'DP{i}') for i in range(tc['total_players'])]
                    rnd = RoundEngine(dummy_players, 0)
                    rnd.starting_suit = tc['legal_suit']
                    rnd.is_attack = tc['is_attack']
                    for idx, card in enumerate(tc['table_cards']):
                        rnd.played_cards.append({
                            'player': dummy_players[idx],
                            'card': dict(card),
                            'is_attack': False,
                            'play_order': idx,
                        })
                u = tc['rng_val']
                with patch('game_engine.ai_player.random.choice', side_effect=lambda seq, _u=u: seq[int(_u * len(seq))]):
                    chosen = AIPlayer.choose_card(pl, tc['legal_suit'], diff, current_round=rnd)
                py_choices[key] = chosen['id'] if chosen else None

        js_choices = _run_node(f"""
const cases = {json.dumps(test_cases)};
const out = {{}};
for (const tc of cases) {{
  for (const diff of ['easy', 'medium', 'hard']) {{
    const key = tc.name + '__' + diff;
    const pl = new E.Player({{ id: 'ai_1', name: 'AI', is_ai: true, hand: tc.hand.map(c => Object.assign({{}}, c)) }});
    let rnd = null;
    if (tc.legal_suit !== null) {{
      const dummyPlayers = Array.from({{ length: tc.total_players }}, (_, i) => new E.Player({{ id: 'dp' + i, name: 'DP' + i }}));
      rnd = new E.RoundEngine(dummyPlayers, 0);
      rnd.startingSuit = tc.legal_suit;
      rnd.isAttack = tc.is_attack;
      tc.table_cards.forEach((card, idx) => {{
        rnd.playedCards.push({{ player: dummyPlayers[idx], card: Object.assign({{}}, card), is_attack: false, play_order: idx }});
      }});
    }}
    const chosen = E.AIPlayer.chooseCard(pl, tc.legal_suit, diff, rnd, () => tc.rng_val);
    out[key] = chosen ? chosen.id : null;
  }}
}}
return out;
""")
        self.assertEqual(js_choices, py_choices)

    # ── D. Full-Match Simulations (State-by-State Parity) ──

    def _run_full_match_parity(self, player_count: int, deck_count: int, difficulty: str, seed: int):
        deck = _make_deterministic_deck(deck_count, seed=seed)
        expected_total = expected_card_count(deck_count)
        cfgs = [{'id': HUMAN_PLAYER_ID, 'name': 'Tester', 'is_ai': False}]
        for i in range(player_count - 1):
            cfgs.append({'id': f'ai_{i + 1}', 'name': AI_NAMES[i % len(AI_NAMES)], 'is_ai': True})

        # Deterministic RNG float stream for Easy AI
        rng_state = {'val': (seed * 0.1731) % 1.0}
        def next_rng():
            rng_state['val'] = (rng_state['val'] + 0.3719) % 1.0
            return rng_state['val']

        # Build Python GameState with exact deterministic deck
        py_gs = GameState(f'sim_{player_count}p_{deck_count}d', cfgs, num_decks=deck_count, difficulty=difficulty)
        py_hands = distribute([dict(c) for c in deck], player_count, sort_hands=False)
        starter_idx = 0
        for i, h in enumerate(py_hands):
            py_gs.players[i].hand = h
            if any(c['rank'] == 'A' and c['suit'] == 'S' for c in h):
                starter_idx = i
        for p in py_gs.players:
            p.hand = sort_hand(p.hand)
        py_gs.current_player_idx = starter_idx
        py_gs.status = GameState.STATUS_PLAYING
        py_gs.round_number = 1
        py_gs._start_new_round()

        py_states: list[dict] = [_normalize_state(_format_player_state(py_gs))]
        py_actions: list[dict] = []
        _assert_card_conservation(self, py_gs, expected_total, 'initial')

        max_steps = 5000
        steps = 0
        with patch('game_engine.ai_player.random.choice', side_effect=lambda seq: seq[int(next_rng() * len(seq))]):
            while py_gs.status == GameState.STATUS_PLAYING and steps < max_steps:
                cp = py_gs.current_player
                if cp.id == HUMAN_PLAYER_ID:
                    legal_suit = py_gs.current_round.legal_suit if py_gs.current_round else None
                    hand = sort_hand(cp.hand)
                    candidates = [c for c in hand if c['suit'] == legal_suit] if legal_suit else hand
                    pick = candidates[0] if candidates else hand[0]
                    py_gs.play_card(HUMAN_PLAYER_ID, pick['id'])
                    py_actions.append({'type': 'human', 'card_id': pick['id']})
                else:
                    res = py_gs.step_ai_turn()
                    self.assertEqual(res['action_type'], 'ai_play')
                    py_actions.append({'type': 'ai'})
                steps += 1
                _assert_card_conservation(self, py_gs, expected_total, f'step_{steps}')
                py_states.append(_normalize_state(_format_player_state(py_gs)))

        self.assertEqual(py_gs.status, GameState.STATUS_FINISHED, f'Python match did not finish within {max_steps} steps')
        self.assertEqual(len(py_gs.rankings), player_count)
        self.assertEqual(sum(1 for r in py_gs.rankings if r['is_kazhudhai']), 1)

        # Replay exact same deck, RNG sequence, and human card picks in JS OfflineEngine
        js_states_raw = _run_node(f"""
const deck = {json.dumps(deck)};
const actions = {json.dumps(py_actions)};
let rngVal = {(seed * 0.1731) % 1.0};
const rng = () => {{ rngVal = (rngVal + 0.3719) % 1.0; return rngVal; }};

const s0 = E.startGame({{
  playerName: 'Tester',
  playerCount: {player_count},
  deckCount: {deck_count},
  difficulty: {json.dumps(difficulty)},
  gameId: {json.dumps(f'sim_{player_count}p_{deck_count}d')},
  deck: deck,
  rng: rng,
}});

const snapshots = [s0];
for (let i = 0; i < actions.length; i += 1) {{
  const act = actions[i];
  if (act.type === 'human') {{
    const res = E.playCard(act.card_id);
    snapshots.push(res.state);
  }} else {{
    const res = E.step();
    if (res.action_type !== 'ai_play') throw new Error('Expected ai_play at step ' + i + ', got ' + res.action_type);
    snapshots.push(res.state);
  }}
}}
return snapshots;
""")
        js_states = [_normalize_state(s) for s in js_states_raw]
        self.assertEqual(len(js_states), len(py_states))
        for i, (py_s, js_s) in enumerate(zip(py_states, js_states)):
            self.assertEqual(js_s, py_s, f"State mismatch in {player_count}p/{deck_count}d ({difficulty}) at step {i}")

        return steps, py_states[-1]['kazhudhai_name']

    def test_full_match_2p_1d_easy(self):
        self._run_full_match_parity(2, 1, 'easy', seed=11)

    def test_full_match_4p_1d_medium(self):
        self._run_full_match_parity(4, 1, 'medium', seed=22)

    def test_full_match_5p_3d_hard(self):
        self._run_full_match_parity(5, 3, 'hard', seed=33)

    def test_full_match_10p_6d_hard(self):
        self._run_full_match_parity(10, 6, 'hard', seed=44)

    # ── E. Name Validation Parity ──

    def test_name_validation_parity(self):
        test_names = [
            '',
            '   ',
            'Alice',
            'A' * 16,
            'A' * 17,
            'e\u0301',           # decomposed é -> NFC normalizes to 1 char
            'தமிழ்',              # Tamil word
            'விக்னேஷ்',            # Tamil name
            'Ravi Kumar',
            'Bad\x00Name',       # ASCII control NUL
            'Bad\nName',         # ASCII control LF
            'Bad\x7fName',       # ASCII DEL
            'Bad\u0080Name',     # C1 control PAD
            'Bad\u0085Name',     # C1 control NEL
            'Bad\u009fName',     # C1 control APC
            'Bad\u200bName',     # Zero-width space
            'Bad\u200dName',     # Zero-width joiner
            'Bad\u202eName',     # Bidi RLO override
            'Bad\u2066Name',     # Bidi LRI isolate
            'Bad\ufeffName',     # BOM
            123,                 # non-string
        ]

        py_results = []
        for raw in test_names:
            try:
                val = validate_player_name(raw)
                py_results.append({'ok': True, 'value': val})
            except ValueError as exc:
                py_results.append({'ok': False, 'error': str(exc)})

        js_results = _run_node(f"""
const inputs = {json.dumps(test_names)};
return inputs.map((raw) => {{
  try {{
    return {{ ok: true, value: E.validatePlayerName(raw) }};
  }} catch (err) {{
    return {{ ok: false, error: err.message }};
  }}
}});
""")
        for raw, py_r, js_r in zip(test_names, py_results, js_results):
            self.assertEqual(js_r, py_r, f"Name validation mismatch for {raw!r}: py={py_r} js={js_r}")


if __name__ == '__main__':
    unittest.main()
