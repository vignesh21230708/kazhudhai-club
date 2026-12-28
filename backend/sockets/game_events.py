"""
KAZHUDHAI CLUB — sockets/game_events.py
SocketIO event handlers for real-time multiplayer.
Handles private/public room creation, joins, card play broadcasts,
authoritative rule execution, zero-leak state delivery,
instant leave/disconnect notifications, connection status tracking,
and real-time game activity history synchronization.
"""
import json
import os
import threading
import time
from flask import request
from flask_socketio import emit, join_room, leave_room
from config import Config
from game_engine.room_manager import STATUS_TO_CHAT_STAGE, room_manager
from game_engine.deck import SUIT_SYMBOLS
from security.crazygames_auth import crazygames_token_verifier
from security.moderation import MAX_CHAT_MESSAGE_LENGTH, MAX_LOBBY_CHAT_LENGTH
from security.rate_limiter import SlidingWindowRateLimiter, chat_rate_limiter

MAX_VOICE_SIGNAL_BYTES = 32 * 1024
_ALLOWED_SIGNAL_KEYS = frozenset({'type', 'sdp', 'candidate', 'sdpMid', 'sdpMLineIndex', 'usernameFragment'})
_ALLOWED_SDP_TYPES = frozenset({'offer', 'answer', 'pranswer', 'rollback'})


def _as_dict(data) -> dict:
    """Safely normalize Socket.IO event payloads to a dict."""
    return data if isinstance(data, dict) else {}


def _validate_voice_signal(signal) -> tuple[bool, str]:
    """Validate WebRTC SDP / ICE candidate signal structure and enforce 32 KB size limit."""
    if not isinstance(signal, dict) or not signal:
        return False, 'Malformed voice signal'
    extra_keys = set(signal.keys()) - _ALLOWED_SIGNAL_KEYS
    if extra_keys:
        return False, 'Unexpected fields in voice signal'
    try:
        serialized = json.dumps(signal, separators=(',', ':'))
    except (TypeError, ValueError):
        return False, 'Unserializable voice signal'
    if len(serialized.encode('utf-8')) > MAX_VOICE_SIGNAL_BYTES:
        return False, 'Voice signal payload too large'

    if 'type' in signal and 'candidate' in signal:
        return False, 'Voice signal cannot contain both SDP type and ICE candidate'

    if 'type' in signal:
        sig_type = signal.get('type')
        if sig_type not in _ALLOWED_SDP_TYPES:
            return False, 'Invalid WebRTC signal type'
        sdp = signal.get('sdp')
        if sdp is not None and not isinstance(sdp, str):
            return False, 'Invalid SDP field'
        return True, ''

    if 'candidate' in signal:
        cand = signal.get('candidate')
        if isinstance(cand, dict):
            inner = cand.get('candidate')
            if not isinstance(inner, str):
                return False, 'Invalid ICE candidate field'
            if set(cand.keys()) - {'candidate', 'sdpMid', 'sdpMLineIndex', 'usernameFragment'}:
                return False, 'Unexpected fields in ICE candidate'
            nested_mid = cand.get('sdpMid')
            if nested_mid is not None and not isinstance(nested_mid, str):
                return False, 'Invalid nested sdpMid field'
            nested_mline = cand.get('sdpMLineIndex')
            if nested_mline is not None and (isinstance(nested_mline, bool) or not isinstance(nested_mline, int)):
                return False, 'Invalid nested sdpMLineIndex field'
            nested_ufrag = cand.get('usernameFragment')
            if nested_ufrag is not None and not isinstance(nested_ufrag, str):
                return False, 'Invalid nested usernameFragment field'
        elif not isinstance(cand, str):
            return False, 'Invalid ICE candidate field'
        sdp_mid = signal.get('sdpMid')
        if sdp_mid is not None and not isinstance(sdp_mid, str):
            return False, 'Invalid sdpMid field'
        sdp_mline = signal.get('sdpMLineIndex')
        if sdp_mline is not None and (isinstance(sdp_mline, bool) or not isinstance(sdp_mline, int)):
            return False, 'Invalid sdpMLineIndex field'
        ufrag = signal.get('usernameFragment')
        if ufrag is not None and not isinstance(ufrag, str):
            return False, 'Invalid usernameFragment field'
        return True, ''

    return False, 'Voice signal must be an SDP description or ICE candidate'


def register_socket_events(socketio):

    _auth_lock = threading.Lock()
    # Maps Socket.IO sid -> server-verified CrazyGames identity dict (never from client claims)
    _verified_platform_sessions: dict[str, dict] = {}
    _auth_rate_limiter = SlidingWindowRateLimiter(max_events=10, window_seconds=60.0)

    def _is_chat_restricted(room) -> bool:
        return bool(Config.CHAT_DISABLED or getattr(room, 'chat_disabled', False))

    def _is_voice_restricted(room) -> bool:
        return bool(
            Config.CRAZYGAMES_VOICE_DISABLED
            or getattr(room, 'voice_disabled', False)
            or getattr(room, 'chat_disabled', False)
        )

    def _safe_error_response(context: str, exc: Exception, fallback_msg: str = 'Unable to process request. Please try again.'):
        if isinstance(exc, ValueError):
            return {'success': False, 'message': str(exc)}
        print(f"[SocketIO] {context} unexpected error ({exc.__class__.__name__})")
        return {'success': False, 'message': fallback_msg}

    def _get_valid_verified_session(sid: str | None) -> dict | None:
        """Return server-verified session for sid if present and not expired; auto-evict expired."""
        if not sid:
            return None
        now = time.time()
        with _auth_lock:
            sess = _verified_platform_sessions.get(sid)
            if not sess:
                return None
            exp = sess.get('expires_at')
            if not isinstance(exp, (int, float)) or exp <= now:
                _verified_platform_sessions.pop(sid, None)
                return None
            return dict(sess)

    def _attach_verified_identity(entity, verified: dict | None) -> None:
        """Copy ONLY server-verified identity onto RoomPlayer or RoomSpectator."""
        if not entity or not verified:
            return
        entity.verified_platform = verified.get('platform')
        entity.verified_user_id = verified.get('user_id')
        entity.verified_username = verified.get('username')
        entity.verified_expires_at = verified.get('expires_at')

    def _clear_verified_identity(entity) -> None:
        if not entity:
            return
        entity.verified_platform = None
        entity.verified_user_id = None
        entity.verified_username = None
        entity.verified_expires_at = None

    def _has_verified_identity_mismatch(existing_uid: str | None, existing_exp, new_sid: str) -> bool:
        """
        Pure pre-mutation check BEFORE changing room ownership or socket SID:
        Returns True when the existing slot has an unexpired verified CrazyGames identity
        and the incoming socket has a DIFFERENT verified CrazyGames identity.
        Never mutates the entity, old_sid, or new_sid.
        """
        if not existing_uid:
            return False
        now = time.time()
        if not isinstance(existing_exp, (int, float)) or existing_exp <= now:
            return False
        new_sess = _get_valid_verified_session(new_sid)
        if not new_sess:
            return False
        return new_sess.get('user_id') != existing_uid

    def _migrate_verified_identity_on_reconnect(entity, old_sid: str | None, new_sid: str) -> dict:
        """
        Securely migrate or invalidate a RoomPlayer/RoomSpectator's verified platform identity
        across socket reconnection:
        - Always invalidates old_sid so the old socket cannot retain active verified state.
        - Rejects transferring a different verified user's identity into this session.
        - Evicts expired verified identities and signals needs_reverification=True.
        - Guests (no verified identity on entity or new_sid) remain unaffected.
        """
        now = time.time()
        with _auth_lock:
            if old_sid and old_sid != new_sid:
                _verified_platform_sessions.pop(old_sid, None)
            new_sess = _verified_platform_sessions.get(new_sid)
            if new_sess:
                exp = new_sess.get('expires_at')
                if not isinstance(exp, (int, float)) or exp <= now:
                    _verified_platform_sessions.pop(new_sid, None)
                    new_sess = None
            new_sess = dict(new_sess) if new_sess else None

        existing_uid = getattr(entity, 'verified_user_id', None)
        existing_exp = getattr(entity, 'verified_expires_at', None)

        if new_sess:
            if existing_uid and new_sess.get('user_id') != existing_uid:
                # Never allow one verified CrazyGames user to overwrite another's session slot
                with _auth_lock:
                    _verified_platform_sessions.pop(new_sid, None)
                return {'platform_auth_status': 'identity_mismatch', 'needs_reverification': True}
            _attach_verified_identity(entity, new_sess)
            return {'platform_auth_status': 'verified', 'needs_reverification': False}

        if existing_uid:
            if isinstance(existing_exp, (int, float)) and existing_exp > now:
                migrated = {
                    'platform':   getattr(entity, 'verified_platform', None) or 'crazygames',
                    'user_id':    existing_uid,
                    'game_id':    getattr(Config, 'CRAZYGAMES_GAME_ID', '') or '',
                    'username':   getattr(entity, 'verified_username', None),
                    'expires_at': int(existing_exp),
                }
                with _auth_lock:
                    _verified_platform_sessions[new_sid] = migrated
                return {'platform_auth_status': 'migrated', 'needs_reverification': False}
            _clear_verified_identity(entity)
            return {'platform_auth_status': 'expired', 'needs_reverification': True}

        return {'platform_auth_status': 'guest', 'needs_reverification': False}

    def _get_authenticated_player(room, player_id):
        """
        Verify that player_id belongs to room.players (never room.spectators)
        and is bound to the current Socket.IO connection (request.sid).
        """
        if not room or not player_id or player_id in room.spectators:
            return None
        player = room.players.get(player_id)
        if not player or not player.sid or player.sid != request.sid:
            return None
        return player

    def _get_authenticated_spectator(room, spectator_id):
        """
        Verify that spectator_id belongs to room.spectators and is bound
        to the current Socket.IO connection (request.sid).
        """
        if not room or not spectator_id:
            return None
        spec = room.spectators.get(spectator_id)
        if not spec or not spec.sid or spec.sid != request.sid:
            return None
        return spec

    def _is_spectator_socket(room):
        """Return True if the current Socket.IO connection is a spectator in room."""
        return bool(room and room.get_spectator_by_sid(request.sid) is not None)

    def _ensure_voice_peers_locked(room):
        """Ensure room.voice_peers exists. Caller MUST hold room.play_lock."""
        if not hasattr(room, 'voice_peers') or room.voice_peers is None:
            room.voice_peers = set()
        return room.voice_peers

    def _clear_voice_peers(room):
        """Safely initialize/clear room.voice_peers under room.play_lock."""
        if not room:
            return
        with room.play_lock:
            _ensure_voice_peers_locked(room).clear()

    def _remove_voice_peer_and_notify(room, player_id):
        """
        Atomically remove player_id from room.voice_peers under room.play_lock.
        Notifies only remaining active voice peers via their Socket.IO sid,
        returning True only when the peer was actually removed (preventing
        duplicate voice_peer_left notifications).
        """
        if not room or not player_id:
            return False
        notify_sids = []
        with room.play_lock:
            voice_peers = _ensure_voice_peers_locked(room)
            if player_id not in voice_peers:
                return False
            voice_peers.discard(player_id)
            for pid in list(voice_peers):
                peer = room.players.get(pid)
                if peer and peer.connected and peer.sid:
                    notify_sids.append(peer.sid)

        for sid in notify_sids:
            emit('voice_peer_left', {'peerId': player_id}, to=sid)
        return True

    @socketio.on('connect')
    def handle_connect():
        # Origin is enforced strictly by Socket.IO CORS for browsers and is NEVER
        # treated as authentication or proof of platform identity.
        pass

    @socketio.on('verify_crazygames_session')
    def handle_verify_crazygames_session(data):
        """
        Verify a CrazyGames SDK v3 user JWT token on the server using RS256.
        - Rate-limited per socket to prevent verification spam / key-refresh DoS.
        - Never logs the raw token.
        - Never trusts client-supplied userId, username, platform, or disableChat flags.
        - Binds verified identity strictly to request.sid.
        """
        allowed, retry_after = _auth_rate_limiter.allow(f"cg_auth:{request.sid}")
        if not allowed:
            return {
                'success':    False,
                'verified':   False,
                'error_code': 'rate_limited',
                'message':    f'Too many verification attempts. Please wait {max(1, int(retry_after))} seconds.',
            }

        data = _as_dict(data)
        token = data.get('token')
        result = crazygames_token_verifier.verify(token)
        if not result.ok or not result.user:
            return {
                'success':    False,
                'verified':   False,
                'error_code': result.error_code or 'invalid_token',
                'message':    result.message or 'Invalid CrazyGames authentication token.',
            }

        user = result.user
        verified_entry = {
            'platform':   'crazygames',
            'user_id':    user.user_id,
            'game_id':    user.game_id,
            'username':   user.username,
            'expires_at': user.expires_at,
        }

        # Prevent binding a different verified user onto an active room slot already owned by someone else
        active_room, active_player = room_manager.get_room_by_sid(request.sid)
        active_spec_room, active_spec = room_manager.get_spectator_by_sid(request.sid)
        active_entity = active_player or active_spec
        if active_entity is not None:
            existing_uid = getattr(active_entity, 'verified_user_id', None)
            if existing_uid and existing_uid != user.user_id:
                return {
                    'success':    False,
                    'verified':   False,
                    'error_code': 'identity_mismatch',
                    'message':    'Verified account does not match the active session.',
                }
            _attach_verified_identity(active_entity, verified_entry)

        with _auth_lock:
            _verified_platform_sessions[request.sid] = verified_entry

        return {
            'success':  True,
            'verified': True,
            'platform': 'crazygames',
            'user': {
                'user_id':             user.user_id,
                'username':            user.username,
                'profile_picture_url': user.profile_picture_url,
            },
        }

    @socketio.on('disconnect')
    def handle_disconnect():
        with _auth_lock:
            _verified_platform_sessions.pop(request.sid, None)
        _auth_rate_limiter.clear_prefix(f"cg_auth:{request.sid}")

        # Stage 4: Check if disconnecting socket belongs to a spectator first
        spec_room, spec = room_manager.handle_spectator_disconnect(request.sid)
        if spec_room and spec:
            emit('spectators_updated', spec_room.get_spectators_summary(), room=spec_room.code)
            if spec_room.status == 'waiting':
                emit('room_updated', spec_room.to_lobby_summary(), room=spec_room.code)
            return

        room, player = room_manager.handle_disconnect(request.sid, reason='disconnected')
        if room and player:
            # Always clean up voice participant state and notify active voice peers
            # even when departure_notified was already set (e.g. client_connection_lost).
            _remove_voice_peer_and_notify(room, player.id)

            # Stage 2: If match is finished, always broadcast updated post-match readiness
            # so Play Again immediately disables when a player disconnects.
            if room.status == 'finished':
                emit('post_match_status', room.get_post_match_status(), room=room.code)

            # Prevent duplicate departure notification if player already called leave_room
            if getattr(player, 'departure_notified', False):
                return
            player.departure_notified = True

            message = f"{player.name} disconnected."
            notice = f"🔴 {player.name} disconnected."

            # Log to activity history
            act = room.add_activity('disconnect', message, player_name=player.name, icon='🔴')

            # 1. Instant Leave/Disconnect notification to all remaining players (5s display)
            emit('player_departure', {
                'player_id': player.id,
                'name':      player.name,
                'reason':    'disconnected',
                'message':   notice,
                'status':    'disconnected',
                'duration':  5000,
            }, room=room.code)

            # 2. Player status update (🔴 Disconnected)
            emit('player_status_change', {
                'player_id': player.id,
                'name':      player.name,
                'connected': False,
                'status':    'disconnected',
            }, room=room.code)

            # 3. Synchronize activity feed across devices
            emit('activity_logged', act, room=room.code)

            if room.status == 'waiting':
                emit('room_updated', room.to_lobby_summary(), room=room.code)
            elif room.status == 'playing':
                _broadcast_personalized_state(room)

    @socketio.on('client_connection_lost')
    def handle_client_connection_lost(data):
        data = _as_dict(data)
        room_code = (data.get('roomCode') or '').strip().upper()
        player_id = data.get('playerId')
        room = room_manager.get_room(room_code)
        player = _get_authenticated_player(room, player_id)
        if not player:
            return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}

        player.connected = False
        player.status = 'reconnecting'
        player.departure_notified = True
        if room.status == 'finished':
            room.post_match_ready[player.id] = False

        message = f"{player.name} lost connection."
        notice  = f"🟡 {player.name} lost connection."

        act = room.add_activity('connection_lost', message, player_name=player.name, icon='🟡')

        emit('player_departure', {
            'player_id': player.id,
            'name':      player.name,
            'reason':    'connection_lost',
            'message':   notice,
            'status':    'reconnecting',
            'duration':  5000,
        }, room=room.code)

        emit('player_status_change', {
            'player_id': player.id,
            'name':      player.name,
            'connected': False,
            'status':    'reconnecting',
        }, room=room.code)

        emit('activity_logged', act, room=room.code)
        if room.status == 'finished':
            emit('post_match_status', room.get_post_match_status(), room=room.code)
        return {'success': True}

    @socketio.on('create_room')
    def handle_create_room(data):
        try:
            data = _as_dict(data)
            player_name = data['playerName'] if 'playerName' in data else 'Player'
            room_name   = data.get('roomName') if 'roomName' in data else None
            is_private  = bool(data.get('isPrivate', True))
            raw_max_players = data.get('maxPlayers', 4)
            raw_deck_count  = data.get('deckCount', 1)
            if isinstance(raw_max_players, bool) or isinstance(raw_deck_count, bool):
                return {'success': False, 'message': 'Invalid player count or deck count.'}
            try:
                max_players = int(raw_max_players)
                deck_count  = int(raw_deck_count)
            except (TypeError, ValueError):
                return {'success': False, 'message': 'Invalid player count or deck count.'}

            room, host = room_manager.create_room(
                host_name=player_name,
                is_private=is_private,
                max_players=max_players,
                deck_count=deck_count,
                sid=request.sid,
                room_name=room_name,
            )
            _attach_verified_identity(host, _get_valid_verified_session(request.sid))
            _clear_voice_peers(room)
            join_room(room.code)

            print(f"[SocketIO] Room created: code={room.code}, host={host.name}, sid={request.sid}")

            # Log initial host join activity
            room.add_activity('join', f"{host.name} joined the room.", player_name=host.name, icon='🟢')

            return {
                'success':         True,
                'room_code':       room.code,
                'player_id':       host.id,
                'player_name':     host.name,
                'is_host':         True,
                'reconnect_token': host.reconnect_token,
                'room':            room.to_lobby_summary(),
            }
        except Exception as e:
            return _safe_error_response('create_room', e, 'Unable to create room. Please try again.')

    @socketio.on('join_room')
    def handle_join_room(data):
        try:
            data = _as_dict(data)
            player_name     = data['playerName'] if 'playerName' in data else 'Player'
            room_code       = (data.get('roomCode') or '').strip().upper()
            reconnect_token = data.get('reconnectToken')

            room_before = room_manager.get_room(room_code)
            existing_by_token = room_before.get_player_by_token(reconnect_token.strip()) if (room_before and isinstance(reconnect_token, str) and reconnect_token.strip()) else None
            old_player_sid = existing_by_token.sid if existing_by_token else None

            if existing_by_token is not None and _has_verified_identity_mismatch(
                existing_by_token.verified_user_id,
                existing_by_token.verified_expires_at,
                request.sid,
            ):
                return {
                    'success':    False,
                    'error_code': 'identity_mismatch',
                    'message':    'Verified account does not match this session.',
                }

            room, player = room_manager.join_room(
                room_code=room_code,
                player_name=player_name,
                sid=request.sid,
                reconnect_token=reconnect_token,
            )
            if existing_by_token is not None and player is existing_by_token:
                _migrate_verified_identity_on_reconnect(player, old_player_sid, request.sid)
            else:
                _attach_verified_identity(player, _get_valid_verified_session(request.sid))
            join_room(room.code)

            print(f"[SocketIO] Player joined: code={room.code}, player={player.name}, sid={request.sid}")

            # Log join activity
            act = room.add_activity('join', f"{player.name} joined the room.", player_name=player.name, icon='🟢')

            if room.status == 'waiting':
                # Broadcast updated lobby to all players in the room
                emit('room_updated', room.to_lobby_summary(), room=room.code)
                emit('activity_logged', act, room=room.code)
            elif room.status == 'playing' and room.game_state:
                # Reconnected to playing match via join_room
                emit('player_status_change', {
                    'player_id': player.id,
                    'name':      player.name,
                    'connected': True,
                    'status':    'connected',
                }, room=room.code)
                emit('activity_logged', act, room=room.code)
                personalized_state = room.game_state.get_state_for_player(player.id)
                personalized_state['match_id'] = room.match_id
                personalized_state['activity_log'] = room.activity_log[::-1]
                emit('game_state', personalized_state, to=request.sid)
                _broadcast_personalized_state(room)
            elif room.status == 'finished':
                emit('player_status_change', {
                    'player_id': player.id,
                    'name':      player.name,
                    'connected': True,
                    'status':    'connected',
                }, room=room.code)
                emit('activity_logged', act, room=room.code)
                emit('post_match_status', room.get_post_match_status(), room=room.code)

            res_payload = {
                'success':         True,
                'room_code':       room.code,
                'player_id':       player.id,
                'player_name':     player.name,
                'is_host':         player.is_host,
                'reconnect_token': player.reconnect_token,
                'room_status':     room.status,
                'room':            room.to_lobby_summary(),
            }
            if room.status == 'finished':
                res_payload['post_match_status'] = room.get_post_match_status()
            return res_payload
        except Exception as e:
            if isinstance(e, ValueError):
                print(f"[SocketIO] join_room error for code '{data.get('roomCode')}': {e}")
                return {'success': False, 'message': str(e)}
            return _safe_error_response('join_room', e, 'Unable to join room. Please try again.')

    @socketio.on('leave_room')
    def handle_leave_room(data):
        try:
            data = _as_dict(data)
            room_code = (data.get('roomCode') or '').strip().upper()
            player_id = data.get('playerId')
            reason    = data.get('reason') or 'left'

            room = room_manager.get_room(room_code)
            if not room:
                leave_room(room_code)
                return {'success': True}

            player = _get_authenticated_player(room, player_id)
            if not player:
                return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}

            leave_room(room_code)
            _remove_voice_peer_and_notify(room, player.id)
            player.departure_notified = True
            message = f"{player.name} left the game."
            notice  = f"🔴 {player.name} left the game."

            act = room.add_activity('leave', message, player_name=player.name, icon='🔴')

            # Immediate departure notification (~5 seconds display)
            emit('player_departure', {
                'player_id': player.id,
                'name':      player.name,
                'reason':    'left',
                'message':   notice,
                'status':    'left',
                'duration':  5000,
            }, room=room.code)

            emit('player_status_change', {
                'player_id': player.id,
                'name':      player.name,
                'connected': False,
                'status':    'left',
            }, room=room.code)

            emit('activity_logged', act, room=room.code)

            updated_room = room_manager.leave_room(room_code, player.id, reason=reason)
            if updated_room:
                if updated_room.status == 'waiting':
                    emit('room_updated', updated_room.to_lobby_summary(), room=room_code)
                elif updated_room.status == 'playing':
                    _broadcast_personalized_state(updated_room)
                elif updated_room.status == 'finished':
                    emit('post_match_status', updated_room.get_post_match_status(), room=room_code)

            return {'success': True}
        except Exception as e:
            return _safe_error_response('socket_event', e)

    def _execute_turn_timeout(room_code: str, expected_sequence: int):
        room = room_manager.get_room(room_code)
        if not room:
            return

        with room.play_lock:
            if room.status != 'playing' or not room.game_state:
                return
            if room.turn_sequence != expected_sequence:
                return

            current_player = room.game_state.current_player
            if not current_player:
                return

            try:
                res = room.game_state.auto_play_current_turn()
                card = res['action']['card']
                suit_sym = SUIT_SYMBOLS.get(card['suit'], card['suit'])
                card_label = f"{card['rank']}{suit_sym}"
                p_name = res['action']['player_name']

                # Activity log
                if res['action']['is_attack']:
                    act = room.add_activity('attack', f"⏰ Turn timeout: ⚔️ Attack by {p_name} with {card_label}!", player_name=p_name, icon='⚔️')
                else:
                    act = room.add_activity('play', f"⏰ Turn timeout: {p_name} auto-played {card_label}.", player_name=p_name, icon='⏳')

                # Broadcast card played to all players in the room
                action_payload = dict(res['action'], match_id=room.match_id)
                socketio.emit('card_played', action_payload, room=room.code)
                socketio.emit('activity_logged', act, room=room.code)

                # Round completion handling
                if res['round_completed']:
                    round_res = res['last_round_result']
                    round_payload = dict(round_res, match_id=room.match_id) if isinstance(round_res, dict) else round_res
                    socketio.emit('round_resolved', round_payload, room=room.code)
                    if round_res and round_res.get('eliminated_players'):
                        for safe_name in round_res['eliminated_players']:
                            act_safe = room.add_activity('safe', f"🎉 {safe_name} is Safe!", player_name=safe_name, icon='🎉')
                            socketio.emit('activity_logged', act_safe, room=room.code)

                # Game finished check
                if room.game_state.status == 'finished':
                    room.enter_post_match()
                    _ensure_voice_peers_locked(room).clear()
                    room.cancel_turn_timer()
                    kazhudhai = next((r for r in room.game_state.rankings if r.get('is_kazhudhai')), None)
                    k_name = kazhudhai['name'] if kazhudhai else 'Unknown'
                    post_status = room.get_post_match_status()
                    spec_summary = room.get_spectators_summary()
                    act_end = room.add_activity('game_over', f"👑 Game ended. {k_name} is KAZHUDHAI!", icon='👑')
                    socketio.emit('activity_logged', act_end, room=room.code)
                    socketio.emit('game_over', {
                        'rankings':          room.game_state.rankings,
                        'kazhudhai_name':    k_name,
                        'room_code':         room.code,
                        'match_id':          room.match_id,
                        'deck_count':        room.last_match_deck_count,
                        'post_match_status': post_status,
                        'spectator_count':   spec_summary['spectator_count'],
                        'spectators':        spec_summary['spectators'],
                    }, room=room.code)
                    socketio.emit('post_match_status', post_status, room=room.code)
                else:
                    # Restart 30s turn timer for next turn
                    room.start_turn_timer(_execute_turn_timeout, timeout_seconds=30.0)

                _broadcast_personalized_state(room)

            except Exception as e:
                print(f"[TurnTimer] Error during auto-play timeout: {e}")

    @socketio.on('start_game')
    def handle_start_game(data):
        try:
            data = _as_dict(data)
            room_code = (data.get('roomCode') or '').strip().upper()
            player_id = data.get('playerId')

            room = room_manager.get_room(room_code)
            if not room:
                return {'success': False, 'message': 'Room not found'}
            if _is_spectator_socket(room) or (player_id and player_id in room.spectators):
                return {'success': False, 'message': 'Spectators cannot start the game'}
            player = _get_authenticated_player(room, player_id)
            if not player:
                return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}

            if room.status == 'finished':
                room = room_manager.restart_game(room_code, player.id)
            else:
                room = room_manager.start_game(room_code, player.id)

            _clear_voice_peers(room)

            # Log game started activity
            act = room.add_activity('start', "Game started.", icon='🚀')

            # Notify room (players + spectators) game has started
            emit('game_started', {
                'room_code':  room.code,
                'match_id':   room.match_id,
                'deck_count': room.deck_count,
                'reason':     'start',
            }, room=room.code)
            emit('activity_logged', act, room=room.code)
            emit('spectators_updated', room.get_spectators_summary(), room=room.code)

            # Start authoritative 30s turn timer
            room.start_turn_timer(_execute_turn_timeout, timeout_seconds=30.0)

            # Send personalized states to players and sanitized state to spectators
            _broadcast_personalized_state(room)

            return {
                'success':    True,
                'room_code':  room.code,
                'match_id':   room.match_id,
                'deck_count': room.deck_count,
            }
        except Exception as e:
            return _safe_error_response('socket_event', e)

    @socketio.on('restart_game')
    def handle_restart_game(data):
        try:
            data = _as_dict(data)
            room_code = (data.get('roomCode') or '').strip().upper()
            player_id = data.get('playerId')

            room = room_manager.get_room(room_code)
            if not room:
                return {'success': False, 'message': 'Room not found'}
            if _is_spectator_socket(room) or (player_id and player_id in room.spectators):
                return {'success': False, 'message': 'Spectators cannot restart the game'}
            player = _get_authenticated_player(room, player_id)
            if not player:
                return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}

            room = room_manager.restart_game(room_code, player.id)
            _clear_voice_peers(room)

            act = room.add_activity('start', "Match restarted (fresh random deck shuffled).", icon='🔄')

            emit('game_started', {
                'room_code':  room.code,
                'match_id':   room.match_id,
                'deck_count': room.deck_count,
                'reason':     'restart',
            }, room=room.code)
            emit('activity_logged', act, room=room.code)
            emit('spectators_updated', room.get_spectators_summary(), room=room.code)

            # Start authoritative 30s turn timer
            room.start_turn_timer(_execute_turn_timeout, timeout_seconds=30.0)

            _broadcast_personalized_state(room)

            return {
                'success':    True,
                'room_code':  room.code,
                'match_id':   room.match_id,
                'deck_count': room.deck_count,
            }
        except Exception as e:
            return _safe_error_response('socket_event', e)

    # ── Stage 2: Post-Match Ready / Not Ready & Play Again ──

    @socketio.on('set_post_match_ready')
    def handle_set_post_match_ready(data):
        try:
            data = _as_dict(data)
            room_code = (data.get('roomCode') or '').strip().upper()
            player_id = data.get('playerId')
            ready     = bool(data.get('ready', False))

            room = room_manager.get_room(room_code)
            if not room:
                return {'success': False, 'message': 'Room not found'}
            if _is_spectator_socket(room) or (player_id and player_id in room.spectators):
                return {'success': False, 'message': 'Spectators cannot set player ready status'}
            player = _get_authenticated_player(room, player_id)
            if not player:
                return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}

            with room.play_lock:
                post_status = room.set_player_ready(player.id, ready)

            emit('post_match_status', post_status, room=room.code)
            return {'success': True, 'post_match_status': post_status}
        except Exception as e:
            return _safe_error_response('socket_event', e)

    @socketio.on('play_again')
    def handle_play_again(data):
        try:
            data = _as_dict(data)
            room_code = (data.get('roomCode') or '').strip().upper()
            player_id = data.get('playerId')

            room = room_manager.get_room(room_code)
            if not room:
                return {'success': False, 'message': 'Room not found'}
            if _is_spectator_socket(room) or (player_id and player_id in room.spectators):
                return {'success': False, 'message': 'Spectators cannot start Play Again'}
            player = _get_authenticated_player(room, player_id)
            if not player:
                return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}

            room = room_manager.play_again(room_code, player.id)
            _clear_voice_peers(room)

            act = room.add_activity('start', "All players ready — new match started!", icon='🔄')

            emit('game_started', {
                'room_code':  room.code,
                'match_id':   room.match_id,
                'deck_count': room.deck_count,
                'reason':     'play_again',
            }, room=room.code)
            emit('activity_logged', act, room=room.code)
            emit('spectators_updated', room.get_spectators_summary(), room=room.code)

            room.start_turn_timer(_execute_turn_timeout, timeout_seconds=30.0)
            _broadcast_personalized_state(room)

            return {
                'success':    True,
                'room_code':  room.code,
                'match_id':   room.match_id,
                'deck_count': room.deck_count,
            }
        except Exception as e:
            return _safe_error_response('socket_event', e)

    @socketio.on('play_card')
    def handle_play_card(data):
        room = None
        verified_player_id = None
        try:
            data = _as_dict(data)
            room_code = (data.get('roomCode') or '').strip().upper()
            player_id = data.get('playerId')
            card_id   = data.get('cardId')

            room = room_manager.get_room(room_code)
            if not room:
                return {'success': False, 'message': 'Room not found'}
            if _is_spectator_socket(room) or (player_id and player_id in room.spectators):
                return {'success': False, 'message': 'Spectators cannot play cards'}
            player = _get_authenticated_player(room, player_id)
            if not player:
                return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}
            verified_player_id = player.id
            if room.status != 'playing' or not room.game_state:
                return {'success': False, 'message': 'Game is not in progress'}

            with room.play_lock:
                # Authoritative game play
                res = room.game_state.play_card(verified_player_id, card_id)
                card = res['action']['card']
                suit_sym = SUIT_SYMBOLS.get(card['suit'], card['suit'])
                card_label = f"{card['rank']}{suit_sym}"
                p_name = res['action']['player_name']

                # Record play in activity history
                if res['action']['is_attack']:
                    act = room.add_activity('attack', f"⚔️ Attack triggered by {p_name} with {card_label}!", player_name=p_name, icon='⚔️')
                else:
                    act = room.add_activity('play', f"{p_name} played {card_label}.", player_name=p_name, icon='🃏')

                # Broadcast the action card played to all table participants
                action_payload = dict(res['action'], match_id=room.match_id)
                emit('card_played', action_payload, room=room.code)
                emit('activity_logged', act, room=room.code)

                # If round resolved, broadcast round completion details
                if res['round_completed']:
                    round_res = res['last_round_result']
                    round_payload = dict(round_res, match_id=room.match_id) if isinstance(round_res, dict) else round_res
                    emit('round_resolved', round_payload, room=room.code)

                    # Record eliminated safe players
                    if round_res and round_res.get('eliminated_players'):
                        for safe_name in round_res['eliminated_players']:
                            act_safe = room.add_activity('safe', f"🎉 {safe_name} is Safe!", player_name=safe_name, icon='🎉')
                            emit('activity_logged', act_safe, room=room.code)

                # If game is finished, transition to post-match and broadcast game over
                if room.game_state.status == 'finished':
                    room.enter_post_match()
                    _ensure_voice_peers_locked(room).clear()
                    room.cancel_turn_timer()
                    kazhudhai = next((r for r in room.game_state.rankings if r.get('is_kazhudhai')), None)
                    k_name = kazhudhai['name'] if kazhudhai else 'Unknown'
                    post_status = room.get_post_match_status()
                    spec_summary = room.get_spectators_summary()

                    act_end = room.add_activity('game_over', f"👑 Game ended. {k_name} is KAZHUDHAI!", icon='👑')
                    emit('activity_logged', act_end, room=room.code)

                    emit('game_over', {
                        'rankings':          room.game_state.rankings,
                        'kazhudhai_name':    k_name,
                        'room_code':         room.code,
                        'match_id':          room.match_id,
                        'deck_count':        room.last_match_deck_count,
                        'post_match_status': post_status,
                        'spectator_count':   spec_summary['spectator_count'],
                        'spectators':        spec_summary['spectators'],
                    }, room=room.code)
                    emit('post_match_status', post_status, room=room.code)
                else:
                    # Advance 30s turn timer for next turn
                    room.start_turn_timer(_execute_turn_timeout, timeout_seconds=30.0)

                # Sync personalized state to players and sanitized state to spectators
                _broadcast_personalized_state(room)

            return {'success': True}
        except Exception as e:
            # Re-emit authoritative personalized state ONLY to the verified owner socket (never spoofed/spectator)
            if (
                room
                and room.game_state
                and verified_player_id
                and _get_authenticated_player(room, verified_player_id) is not None
            ):
                try:
                    resync_state = room.game_state.get_state_for_player(verified_player_id)
                    resync_state['match_id'] = room.match_id
                    emit('game_state', resync_state, to=request.sid)
                except Exception:
                    pass
            return _safe_error_response('play_card', e, 'Unable to play card. Please try again.')

    @socketio.on('get_room_state')
    def handle_get_room_state(data):
        data = _as_dict(data)
        room_code    = (data.get('roomCode') or '').strip().upper()
        player_id    = data.get('playerId')
        spectator_id = data.get('spectatorId')
        room = room_manager.get_room(room_code)
        if not room or not room.game_state:
            return {'success': False, 'message': 'Room not found'}

        # Strict spectator privacy: spectator sockets may ONLY fetch sanitized spectator_state
        # for their own spectator identity, never a player's hidden game_state.
        caller_spec = room.get_spectator_by_sid(request.sid)
        if caller_spec is not None:
            requested_id = spectator_id or player_id
            if requested_id and requested_id != caller_spec.id:
                return {'success': False, 'message': 'Unauthorized: socket does not match spectator identity'}
            spec_state = room.game_state.get_spectator_state()
            spec_state['match_id'] = room.match_id
            spec_state['activity_log'] = room.activity_log[::-1]
            spec_summary = room.get_spectators_summary()
            spec_state['spectator_count'] = spec_summary['spectator_count']
            spec_state['spectators'] = spec_summary['spectators']
            emit('spectator_state', spec_state, to=request.sid)
            return {'success': True, 'is_spectator': True}

        # Strict player ownership: requesting socket must own player_id
        player = _get_authenticated_player(room, player_id)
        if not player:
            return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}

        p_state = room.game_state.get_state_for_player(player.id)
        p_state['match_id'] = room.match_id
        p_state['activity_log'] = room.activity_log[::-1]
        spec_summary = room.get_spectators_summary()
        p_state['spectator_count'] = spec_summary['spectator_count']
        p_state['spectators'] = spec_summary['spectators']
        emit('game_state', p_state, to=request.sid)
        return {'success': True}

    # ── Stage 3: Independent Pre-Match, In-Match, and Post-Match Chat ──

    @socketio.on('send_lobby_chat')
    def handle_send_lobby_chat(data):
        try:
            data = _as_dict(data)
            room_code    = (data.get('roomCode') or '').strip().upper()
            sender_id    = data.get('spectatorId') or data.get('playerId') or data.get('senderId')
            message_text = data.get('message')

            if not isinstance(message_text, str) or not message_text.strip():
                return {'success': False, 'message': 'Message cannot be empty'}

            room = room_manager.get_room(room_code)
            if not room:
                return {'success': False, 'message': 'Room not found'}

            # Strict server-side lobby enforcement: pre-match lobby chat disabled once match starts
            if room.status != 'waiting':
                return {'success': False, 'message': 'Chat is only available in the lobby'}

            if _is_chat_restricted(room):
                return {'success': False, 'message': 'Chat is currently disabled.'}

            caller_spec = room.get_spectator_by_sid(request.sid)
            if caller_spec is not None:
                if sender_id and sender_id != caller_spec.id:
                    return {'success': False, 'message': 'Unauthorized: socket does not match spectator identity'}
                verified_sender_id = caller_spec.id
            else:
                auth_player = _get_authenticated_player(room, sender_id)
                if not auth_player:
                    return {'success': False, 'message': 'Unauthorized: socket does not match sender identity'}
                verified_sender_id = auth_player.id

            # Verify sender is actually active in this room before consuming rate-limit quota
            if verified_sender_id in room.players:
                p_check = room.players[verified_sender_id]
                if not p_check.connected or p_check.status != 'connected':
                    return {'success': False, 'message': 'Player is not active in the room'}
            elif verified_sender_id in room.spectators:
                if not room.spectators[verified_sender_id].connected:
                    return {'success': False, 'message': 'Spectator is not active in the room'}

            allowed, retry_after = chat_rate_limiter.allow(f"{room.code}:{verified_sender_id}")
            if not allowed:
                return {'success': False, 'message': chat_rate_limiter.format_retry_message(retry_after)}

            chat_msg = room.add_stage_chat_message(
                stage='pre_match',
                sender_id=verified_sender_id,
                text=message_text,
                max_length=MAX_LOBBY_CHAT_LENGTH,
                truncate=False,
            )

            emit('lobby_chat_message', chat_msg, room=room.code)
            emit('chat_message', chat_msg, room=room.code)
            return {'success': True, 'message': chat_msg}
        except Exception as e:
            return _safe_error_response('send_lobby_chat', e, 'Unable to send message. Please try again.')

    @socketio.on('send_chat_message')
    def handle_send_chat_message(data):
        try:
            data = _as_dict(data)
            room_code    = (data.get('roomCode') or '').strip().upper()
            sender_id    = data.get('senderId') or data.get('spectatorId') or data.get('playerId')
            stage        = (data.get('stage') or '').strip()
            message_text = data.get('message')

            room = room_manager.get_room(room_code)
            if not room:
                return {'success': False, 'message': 'Room not found'}

            if _is_chat_restricted(room):
                return {'success': False, 'message': 'Chat is currently disabled.'}

            caller_spec = room.get_spectator_by_sid(request.sid)
            if caller_spec is not None:
                if sender_id and sender_id != caller_spec.id:
                    return {'success': False, 'message': 'Unauthorized: socket does not match spectator identity'}
                verified_sender_id = caller_spec.id
            else:
                auth_player = _get_authenticated_player(room, sender_id)
                if not auth_player:
                    return {'success': False, 'message': 'Unauthorized: socket does not match sender identity'}
                verified_sender_id = auth_player.id

            # Verify stage & active membership before consuming rate-limit quota
            expected_stage = STATUS_TO_CHAT_STAGE.get(room.status)
            if stage not in STATUS_TO_CHAT_STAGE.values():
                return {'success': False, 'message': f'Invalid chat stage: {stage}'}
            if expected_stage != stage:
                if stage == 'pre_match':
                    return {'success': False, 'message': 'Chat is available only in the lobby'}
                return {'success': False, 'message': f"Chat stage '{stage}' is not active for room status '{room.status}'"}
            if not isinstance(message_text, str) or not message_text.strip():
                return {'success': False, 'message': 'Message cannot be empty'}
            if verified_sender_id in room.players:
                p_check = room.players[verified_sender_id]
                if not p_check.connected or p_check.status != 'connected':
                    return {'success': False, 'message': 'Player is not active in the room'}
            elif verified_sender_id in room.spectators:
                if not room.spectators[verified_sender_id].connected:
                    return {'success': False, 'message': 'Spectator is not active in the room'}

            allowed, retry_after = chat_rate_limiter.allow(f"{room.code}:{verified_sender_id}")
            if not allowed:
                return {'success': False, 'message': chat_rate_limiter.format_retry_message(retry_after)}

            chat_msg = room.add_stage_chat_message(
                stage=stage,
                sender_id=verified_sender_id,
                text=message_text,
                max_length=MAX_CHAT_MESSAGE_LENGTH,
                truncate=False,
            )

            emit('chat_message', chat_msg, room=room.code)
            if stage == 'pre_match':
                emit('lobby_chat_message', chat_msg, room=room.code)
            return {'success': True, 'message': chat_msg}
        except Exception as e:
            return _safe_error_response('socket_event', e)

    # ── Stage 4: Live Spectator Mode ──

    @socketio.on('join_as_spectator')
    def handle_join_as_spectator(data):
        try:
            data = _as_dict(data)
            room_code = (data.get('roomCode') or '').strip().upper()
            if 'spectatorName' in data:
                spectator_name = data['spectatorName']
            elif 'playerName' in data:
                spectator_name = data['playerName']
            else:
                spectator_name = 'Spectator'

            room, spec = room_manager.join_as_spectator(
                room_code=room_code,
                spectator_name=spectator_name,
                sid=request.sid,
            )
            _attach_verified_identity(spec, _get_valid_verified_session(request.sid))
            join_room(room.code)

            spec_summary = room.get_spectators_summary()
            emit('spectators_updated', spec_summary, room=room.code)

            if room.status == 'waiting':
                emit('room_updated', room.to_lobby_summary(), room=room.code)

            spec_state = None
            if room.status == 'playing' and room.game_state:
                spec_state = room.game_state.get_spectator_state()
                spec_state['match_id'] = room.match_id
                spec_state['activity_log'] = room.activity_log[::-1]
                spec_state['spectator_count'] = spec_summary['spectator_count']
                spec_state['spectators'] = spec_summary['spectators']
                emit('spectator_state', spec_state, to=request.sid)

            return {
                'success':         True,
                'room_code':       room.code,
                'spectator_id':    spec.id,
                'spectator_name':  spec.name,
                'spectator_token': spec.reconnect_token,
                'room_status':     room.status,
                'match_id':        room.match_id,
                'room':            room.to_lobby_summary(),
                'spectators':      spec_summary['spectators'],
                'spectator_count': spec_summary['spectator_count'],
                'spectator_state': spec_state,
            }
        except Exception as e:
            return _safe_error_response('socket_event', e)

    @socketio.on('reconnect_spectator')
    def handle_reconnect_spectator(data):
        try:
            data = _as_dict(data)
            room_code = (data.get('roomCode') or '').strip().upper()
            token     = data.get('spectatorToken')
            if not room_code or not token:
                return {'success': False, 'message': 'Spectator session details missing'}

            old_spec_sid = None
            existing_spec_uid = None
            existing_spec_exp = None
            room_before = room_manager.get_room(room_code)
            if room_before and isinstance(token, str):
                clean_tok = token.strip()
                matched_live = False
                for existing_s in room_before.spectators.values():
                    if existing_s.reconnect_token == clean_tok:
                        old_spec_sid = existing_s.sid
                        existing_spec_uid = existing_s.verified_user_id
                        existing_spec_exp = existing_s.verified_expires_at
                        matched_live = True
                        break
                if not matched_live:
                    saved_spec = room_before.disconnected_spectators.get(clean_tok)
                    if saved_spec:
                        existing_spec_uid = saved_spec.get('verified_user_id')
                        existing_spec_exp = saved_spec.get('verified_expires_at')

            if _has_verified_identity_mismatch(existing_spec_uid, existing_spec_exp, request.sid):
                return {
                    'success':    False,
                    'error_code': 'identity_mismatch',
                    'message':    'Verified account does not match this session.',
                }

            room, spec = room_manager.reconnect_spectator(
                room_code=room_code,
                spectator_token=token,
                new_sid=request.sid,
            )
            if not room or not spec:
                return {'success': False, 'message': 'Spectator session expired or room closed'}

            auth_migration = _migrate_verified_identity_on_reconnect(spec, old_spec_sid, request.sid)
            join_room(room.code)
            spec_summary = room.get_spectators_summary()
            emit('spectators_updated', spec_summary, room=room.code)
            if room.status == 'waiting':
                emit('room_updated', room.to_lobby_summary(), room=room.code)

            spec_state = None
            if room.status == 'playing' and room.game_state:
                spec_state = room.game_state.get_spectator_state()
                spec_state['match_id'] = room.match_id
                spec_state['activity_log'] = room.activity_log[::-1]
                spec_state['spectator_count'] = spec_summary['spectator_count']
                spec_state['spectators'] = spec_summary['spectators']
                emit('spectator_state', spec_state, to=request.sid)

            return {
                'success':         True,
                'room_code':       room.code,
                'spectator_id':    spec.id,
                'spectator_name':  spec.name,
                'spectator_token': spec.reconnect_token,
                'room_status':     room.status,
                'match_id':        room.match_id,
                'room':            room.to_lobby_summary(),
                'spectators':           spec_summary['spectators'],
                'spectator_count':      spec_summary['spectator_count'],
                'spectator_state':      spec_state,
                'platform_auth_status': auth_migration['platform_auth_status'],
                'needs_reverification': auth_migration['needs_reverification'],
            }
        except Exception as e:
            return _safe_error_response('socket_event', e)

    @socketio.on('leave_spectator')
    def handle_leave_spectator(data):
        try:
            data = _as_dict(data)
            room_code    = (data.get('roomCode') or '').strip().upper()
            spectator_id = data.get('spectatorId')

            room = room_manager.get_room(room_code)
            if not room:
                leave_room(room_code)
                return {'success': True}

            spec = _get_authenticated_spectator(room, spectator_id)
            if not spec:
                return {'success': False, 'message': 'Unauthorized: socket does not match spectator identity'}

            leave_room(room_code)
            room, spec = room_manager.leave_spectator(room_code, spec.id)
            if room and spec:
                emit('spectators_updated', room.get_spectators_summary(), room=room.code)
                if room.status == 'waiting':
                    emit('room_updated', room.to_lobby_summary(), room=room.code)
            return {'success': True}
        except Exception as e:
            return _safe_error_response('socket_event', e)

    @socketio.on('get_spectator_list')
    def handle_get_spectator_list(data):
        data = _as_dict(data)
        room_code = (data.get('roomCode') or '').strip().upper()
        room = room_manager.get_room(room_code)
        if not room:
            return {'success': False, 'message': 'Unauthorized: must be a member of this room'}

        # Require caller socket to belong to an active player or spectator in this room
        _, player = room_manager.get_room_by_sid(request.sid)
        is_active_player = bool(player and player.id in room.players and player.sid == request.sid and player.connected)
        spec = room.get_spectator_by_sid(request.sid)
        is_active_spec = bool(spec and spec.connected)
        if not (is_active_player or is_active_spec):
            return {'success': False, 'message': 'Unauthorized: must be a member of this room'}

        return {'success': True, **room.get_spectators_summary()}

    @socketio.on('send_reaction')
    def handle_send_reaction(data):
        try:
            data = _as_dict(data)
            room_code = (data.get('roomCode') or '').strip().upper()
            player_id = data.get('playerId')
            emoji     = (data.get('emoji') or '').strip()
            allowed_emojis = {'😂', '❤️', '👍', '😮', '😎', '👏', '🔥', '😢'}
            if not emoji or emoji not in allowed_emojis:
                return {'success': False, 'message': 'Invalid reaction emoji'}

            room = room_manager.get_room(room_code)
            if not room:
                return {'success': False, 'message': 'Room not found'}
            if _is_spectator_socket(room) or (player_id and player_id in room.spectators):
                return {'success': False, 'message': 'Spectators cannot send player reactions'}
            player = _get_authenticated_player(room, player_id)
            if not player:
                return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}

            # Broadcast reaction to all connected players in the room
            emit('player_reaction', {
                'player_id':   player.id,
                'player_name': player.name,
                'emoji':       emoji,
            }, room=room.code)

            return {'success': True}
        except Exception as e:
            return _safe_error_response('socket_event', e)

    @socketio.on('get_public_rooms')
    def handle_get_public_rooms():
        return room_manager.get_public_rooms()

    @socketio.on('reconnect_session')
    def handle_reconnect(data):
        try:
            data = _as_dict(data)
            token = data.get('reconnectToken')
            room_code = data.get('roomCode')
            player_id = data.get('playerId')
            if not token:
                return {'success': False, 'message': 'Token missing'}

            old_player_sid = None
            existing_p = None
            if isinstance(token, str) and token.strip():
                clean_tok = token.strip()
                if room_code:
                    room_before = room_manager.get_room(room_code)
                    if room_before:
                        existing_p = room_before.get_player_by_token(clean_tok)
                else:
                    for cand_r in list(room_manager.rooms.values()):
                        existing_p = cand_r.get_player_by_token(clean_tok)
                        if existing_p:
                            break
                if existing_p:
                    # Only enforce mismatch if optional player_id agrees (matches reconnect_player slot rules)
                    clean_pid = player_id.strip() if (player_id and isinstance(player_id, str)) else None
                    if not clean_pid or clean_pid == existing_p.id:
                        if _has_verified_identity_mismatch(
                            existing_p.verified_user_id,
                            existing_p.verified_expires_at,
                            request.sid,
                        ):
                            return {
                                'success':    False,
                                'error_code': 'identity_mismatch',
                                'message':    'Verified account does not match this session.',
                            }
                    old_player_sid = existing_p.sid

            room, player = room_manager.reconnect_player(
                token,
                request.sid,
                room_code=room_code,
                player_id=player_id
            )
            if not room or not player:
                return {'success': False, 'message': 'Invalid session or room closed'}

            auth_migration = _migrate_verified_identity_on_reconnect(player, old_player_sid, request.sid)
            print(f"[SocketIO] Reconnected: code={room.code}, player={player.name}, sid={request.sid}")

            player.departure_notified = False
            join_room(room.code)

            message = f"{player.name} reconnected."
            notice  = f"🟢 {player.name} reconnected."

            act = room.add_activity('reconnect', message, player_name=player.name, icon='🟢')

            # Instant reconnected notification (5s display)
            emit('player_departure', {
                'player_id': player.id,
                'name':      player.name,
                'reason':    'reconnected',
                'message':   notice,
                'status':    'connected',
                'duration':  5000,
            }, room=room.code)

            emit('player_status_change', {
                'player_id': player.id,
                'name':      player.name,
                'connected': True,
                'status':    'connected',
            }, room=room.code)

            emit('activity_logged', act, room=room.code)

            # Return room & game info
            if room.status == 'playing' and room.game_state:
                personalized_state = room.game_state.get_state_for_player(player.id)
                personalized_state['match_id'] = room.match_id
                personalized_state['activity_log'] = room.activity_log[::-1]
                emit('game_state', personalized_state, to=request.sid)
                _broadcast_personalized_state(room)
            elif room.status == 'finished':
                emit('post_match_status', room.get_post_match_status(), room=room.code)

            res_data = {
                'success':              True,
                'room_code':            room.code,
                'player_id':            player.id,
                'player_name':          player.name,
                'is_host':              player.is_host,
                'room_status':          room.status,
                'room':                 room.to_lobby_summary(),
                'platform_auth_status': auth_migration['platform_auth_status'],
                'needs_reverification': auth_migration['needs_reverification'],
            }
            if room.status == 'finished':
                kazhudhai = next((r for r in (room.game_state.rankings if room.game_state else []) if r.get('is_kazhudhai')), None)
                res_data['post_match_status'] = room.get_post_match_status()
                res_data['game_over'] = {
                    'rankings':          room.game_state.rankings if room.game_state else [],
                    'kazhudhai_name':    kazhudhai['name'] if kazhudhai else 'Unknown',
                    'room_code':         room.code,
                    'match_id':          room.match_id,
                    'deck_count':        room.last_match_deck_count,
                    'post_match_status': res_data['post_match_status'],
                }
            return res_data
        except Exception as e:
            return _safe_error_response('reconnect_session', e)

    # ── Match-Only WebRTC Voice Chat Signaling ──

    @socketio.on('get_ice_servers')
    def handle_get_ice_servers(data=None):
        """
        Return STUN configuration to all callers.
        Return TURN credentials ONLY to an authenticated active player in an active
        playing room where voice is not restricted (prevents TURN credential harvesting).
        """
        ice_servers = [
            {'urls': [
                'stun:stun.l.google.com:19302',
                'stun:stun1.l.google.com:19302',
            ]}
        ]

        payload = _as_dict(data)
        room_code = (payload.get('roomCode') or '').strip().upper()
        player_id = payload.get('playerId')

        authorized_for_turn = False
        if room_code and player_id:
            room = room_manager.get_room(room_code)
            if (
                room
                and room.status == 'playing'
                and not _is_voice_restricted(room)
                and not _is_spectator_socket(room)
            ):
                player = _get_authenticated_player(room, player_id)
                if player and player.connected is True and player.status == 'connected':
                    authorized_for_turn = True

        if authorized_for_turn:
            turn_url = os.environ.get('TURN_SERVER_URL')
            if turn_url:
                urls = [u.strip() for u in turn_url.split(',') if u.strip()]
                turn_cfg = {'urls': urls if len(urls) > 1 else (urls[0] if urls else turn_url.strip())}
                turn_user = os.environ.get('TURN_USERNAME')
                turn_cred = os.environ.get('TURN_CREDENTIAL')
                if turn_user:
                    turn_cfg['username'] = turn_user
                if turn_cred:
                    turn_cfg['credential'] = turn_cred
                ice_servers.append(turn_cfg)

        return {'success': True, 'iceServers': ice_servers}

    @socketio.on('voice_join')
    def handle_voice_join(data):
        data = _as_dict(data)
        room_code = (data.get('roomCode') or '').strip().upper()
        player_id = data.get('playerId')
        room = room_manager.get_room(room_code)
        if not room or room.status != 'playing':
            return {'success': False, 'message': 'Voice chat is only available during an active match'}
        if _is_voice_restricted(room):
            return {'success': False, 'message': 'Voice chat is currently disabled.'}
        if _is_spectator_socket(room) or (player_id and player_id in room.spectators):
            return {'success': False, 'message': 'Spectators cannot use voice chat'}
        player = _get_authenticated_player(room, player_id)
        if not player:
            return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}

        active_peers = []
        notify_sids = []
        with room.play_lock:
            voice_peers = _ensure_voice_peers_locked(room)

            for pid in list(voice_peers):
                if pid == player.id:
                    continue
                p = room.players.get(pid)
                if p and p.connected and p.status == 'connected':
                    active_peers.append({'peerId': p.id, 'name': p.name})
                    if p.sid:
                        notify_sids.append(p.sid)

            voice_peers.add(player.id)

        for sid in notify_sids:
            emit('voice_peer_joined', {
                'peerId': player.id,
                'name':   player.name,
            }, to=sid)

        return {'success': True, 'peers': active_peers}

    @socketio.on('voice_signal')
    def handle_voice_signal(data):
        data = _as_dict(data)
        room_code      = (data.get('roomCode') or '').strip().upper()
        target_peer_id = data.get('targetPeerId')
        signal         = data.get('signal')
        from_peer_id   = data.get('playerId')

        room = room_manager.get_room(room_code)
        if not room or room.status != 'playing':
            return {'success': False, 'message': 'Voice chat available only during match'}
        if _is_voice_restricted(room):
            return {'success': False, 'message': 'Voice chat is currently disabled.'}
        if _is_spectator_socket(room) or (from_peer_id and from_peer_id in room.spectators):
            return {'success': False, 'message': 'Spectators cannot use voice chat'}
        sender_player = _get_authenticated_player(room, from_peer_id)
        if not sender_player:
            return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}

        sig_ok, sig_err = _validate_voice_signal(signal)
        if not sig_ok:
            return {'success': False, 'message': sig_err}

        target_player = room.players.get(target_peer_id)
        if (
            not target_player
            or not target_player.sid
            or not target_player.connected
            or target_peer_id in room.spectators
            or target_peer_id == sender_player.id
        ):
            return {'success': False, 'message': 'Target peer not connected'}

        emit('voice_signal', {
            'fromPeerId': sender_player.id,
            'signal':     signal,
        }, to=target_player.sid)
        return {'success': True}

    @socketio.on('voice_leave')
    def handle_voice_leave(data):
        data = _as_dict(data)
        room_code = (data.get('roomCode') or '').strip().upper()
        player_id = data.get('playerId')
        room = room_manager.get_room(room_code)
        if not room:
            return {'success': True}
        player = _get_authenticated_player(room, player_id)
        if not player:
            return {'success': False, 'message': 'Unauthorized: socket does not match player identity'}
        _remove_voice_peer_and_notify(room, player.id)
        return {'success': True}

    def _broadcast_personalized_state(room):
        """
        Send strictly personalized state to each player and strictly sanitized
        public-only state to each connected spectator:
        - Players receive only their own cards in 'my_hand' (opponents' hands omitted).
        - Spectators receive 'spectator_state' with ZERO hidden hands, card IDs, or card faces.
        - Synchronize activity log (newest first) and live spectator count/list.
        """
        if not room.game_state:
            return

        activity_history = room.activity_log[::-1]
        spec_summary = room.get_spectators_summary()

        for p in room.players.values():
            if p.sid and p.connected:
                p_state = room.game_state.get_state_for_player(p.id)
                p_state['match_id'] = room.match_id
                p_state['activity_log'] = activity_history
                p_state['spectator_count'] = spec_summary['spectator_count']
                p_state['spectators'] = spec_summary['spectators']
                socketio.emit('game_state', p_state, to=p.sid)

        if room.spectators:
            base_spec_state = room.game_state.get_spectator_state()
            base_spec_state['match_id'] = room.match_id
            base_spec_state['activity_log'] = activity_history
            base_spec_state['spectator_count'] = spec_summary['spectator_count']
            base_spec_state['spectators'] = spec_summary['spectators']
            for s in list(room.spectators.values()):
                if s.sid and s.connected:
                    socketio.emit('spectator_state', base_spec_state, to=s.sid)
