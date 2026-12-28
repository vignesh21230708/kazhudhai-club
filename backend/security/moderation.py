"""
KAZHUDHAI CLUB — security/moderation.py
Centralized server-side input validation and profanity moderation for:
- Player names (max 16 chars)
- Spectator names (max 16 chars)
- Optional room names (max 32 chars)
- Chat messages (max 150 chars for lobby, max 200 chars for staged chat)

Design principles:
- Never silently mutate a user's name into an unexpected value (only strip
  leading/trailing whitespace and apply NFC Unicode normalization so Tamil
  and other international scripts remain intact).
- Reject empty/whitespace-only inputs, control characters, zero-width /
  bidirectional override characters, and over-length values.
- Use a separate normalized check string (NFKC + lowercase + leetspeak/repeat
  folding + zero-width removal) strictly for whole-word blocklist matching.
- Return friendly, generic error messages without exposing moderation internals.
"""
from __future__ import annotations
from functools import lru_cache
import re
import unicodedata
from security.blocklist import get_blocked_terms

MAX_PLAYER_NAME_LENGTH = 16
MAX_SPECTATOR_NAME_LENGTH = 16
MAX_ROOM_NAME_LENGTH = 32
MAX_LOBBY_CHAT_LENGTH = 150
MAX_CHAT_MESSAGE_LENGTH = 200
MAX_RAW_LENGTH_MULTIPLIER = 4


@lru_cache(maxsize=16)
def _compile_blocklist_patterns(terms: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    """Compile and cache whole-word moderation regex patterns keyed by term tuple."""
    return tuple(
        re.compile(r'(?<!\w)' + re.escape(term) + r'(?!\w)', re.UNICODE)
        for term in terms
        if term
    )

# Zero-width & bidi override characters commonly used for spoofing or filter evasion
_HIDDEN_FORMAT_CHARS = frozenset({
    '\u200b', '\u200c', '\u200d', '\u200e', '\u200f',
    '\u202a', '\u202b', '\u202c', '\u202d', '\u202e',
    '\u2060', '\u2066', '\u2067', '\u2068', '\u2069',
    '\ufeff',
})

# Conservative leetspeak translation for moderation inspection only
_LEET_MAP = str.maketrans({
    '@': 'a',
    '4': 'a',
    '3': 'e',
    '1': 'i',
    '!': 'i',
    '0': 'o',
    '$': 's',
    '5': 's',
    '7': 't',
})

_MULTI_REPEAT_RE = re.compile(r'(.)\1{2,}')
_SEPARATOR_RE = re.compile(r'[\s._\-*]+')


def _has_disallowed_control_chars(text: str) -> bool:
    """Return True if text contains ASCII/Unicode control or hidden bidi/zero-width chars."""
    for ch in text:
        if ch in _HIDDEN_FORMAT_CHARS:
            return True
        code = ord(ch)
        if code < 32 or code == 127:
            return True
        if unicodedata.category(ch) == 'Cc':
            return True
    return False


def _normalize_for_moderation(text: str) -> tuple[str, str]:
    """
    Build two lowercase inspection forms (does NOT modify user-facing text):
    1. `spaced`: NFKC + lowercase + hidden-char removal + leetspeak folding
       (preserves word boundaries for accurate whole-word matching).
    2. `collapsed_repeat`: same with 3+ repeated characters collapsed to 2
       (catches evasions like 'fuuuuck' without affecting normal words).
    """
    cleaned = ''.join(ch for ch in text if ch not in _HIDDEN_FORMAT_CHARS)
    nfkc = unicodedata.normalize('NFKC', cleaned).lower()
    # Strip leading/trailing punctuation per token so sentence punctuation like '!'
    # does not corrupt leetspeak folding (e.g. '@sshole!' -> 'asshole', 'sh!t' -> 'shit').
    word_friendly = _SEPARATOR_RE.sub(' ', nfkc)
    stripped_tokens = [tok.strip('!?,;:"\'()[]{}') for tok in word_friendly.split()]
    de_leeted = ' '.join(tok.translate(_LEET_MAP) for tok in stripped_tokens if tok)
    collapsed = _MULTI_REPEAT_RE.sub(r'\1\1', de_leeted)
    # Also build a single-letter-collapsed form for stretched slurs like 'fuuuuck' -> 'fuck'
    single_collapsed = re.sub(r'(.)\1+', r'\1', de_leeted)
    return de_leeted, f"{collapsed} {single_collapsed}"


def contains_blocked_content(text: str) -> bool:
    """Check text against the maintained profanity blocklist using word boundaries."""
    if not text:
        return False

    spaced, folded = _normalize_for_moderation(text)
    raw_lower = unicodedata.normalize('NFKC', text).lower()

    # Check both spaced/raw forms (exact whole words/phrases) and stretched forms
    haystacks = (raw_lower, spaced, folded)

    # Also catch obfuscated single-letter spacing like "f u c k"
    single_char_joined = None
    tokens = spaced.split()
    if len(tokens) >= 3:
        # Join consecutive single-letter tokens into runs (e.g. ['f','u','c','k'] -> 'fuck')
        joined_runs = []
        run = []
        for tok in tokens:
            if len(tok) == 1 and tok.isalpha():
                run.append(tok)
            else:
                if len(run) >= 3:
                    joined_runs.append(''.join(run))
                run = []
        if len(run) >= 3:
            joined_runs.append(''.join(run))
        if joined_runs:
            single_char_joined = ' '.join(joined_runs)

    for pattern in _compile_blocklist_patterns(get_blocked_terms()):
        if any(pattern.search(h) for h in haystacks):
            return True
        if single_char_joined and pattern.search(single_char_joined):
            return True
    return False


def _validate_display_name(raw_value, *, label: str, max_length: int) -> str:
    """Shared strict validator for player names, spectator names, and room names."""
    if not isinstance(raw_value, str):
        raise ValueError(f"{label} must be text.")

    # Reject absurdly oversized raw payloads before Unicode normalization
    if len(raw_value) > max_length * MAX_RAW_LENGTH_MULTIPLIER:
        raise ValueError(f"{label} must be {max_length} characters or fewer.")

    normalized = unicodedata.normalize('NFC', raw_value).strip()
    if not normalized:
        raise ValueError(f"{label} cannot be empty.")

    if _has_disallowed_control_chars(normalized):
        raise ValueError(f"{label} contains invalid characters.")

    if len(normalized) > max_length:
        raise ValueError(f"{label} must be {max_length} characters or fewer.")

    if contains_blocked_content(normalized):
        raise ValueError(f"This {label.lower()} is not allowed. Please choose another.")

    return normalized


def validate_player_name(raw_name, max_length: int = MAX_PLAYER_NAME_LENGTH) -> str:
    """Validate and moderate a player display name."""
    return _validate_display_name(raw_name, label='Player name', max_length=max_length)


def validate_spectator_name(raw_name, max_length: int = MAX_SPECTATOR_NAME_LENGTH) -> str:
    """Validate and moderate a spectator display name."""
    return _validate_display_name(raw_name, label='Spectator name', max_length=max_length)


def validate_room_name(raw_name, max_length: int = MAX_ROOM_NAME_LENGTH) -> str:
    """Validate and moderate an optional room display name."""
    return _validate_display_name(raw_name, label='Room name', max_length=max_length)


def validate_chat_message(raw_text, *, max_length: int = MAX_CHAT_MESSAGE_LENGTH, truncate: bool = False) -> str:
    """
    Validate and moderate a chat message before HTML escaping / broadcast.
    Returns the trimmed NFC-normalized plain-text message.
    """
    if not isinstance(raw_text, str):
        raise ValueError("Message must be text")

    # Reject absurdly oversized raw payloads before Unicode normalization
    if len(raw_text) > max_length * MAX_RAW_LENGTH_MULTIPLIER:
        raise ValueError(f"Message exceeds maximum length of {max_length} characters")

    normalized = unicodedata.normalize('NFC', raw_text).strip()
    if not normalized:
        raise ValueError("Message cannot be empty")

    if _has_disallowed_control_chars(normalized):
        raise ValueError("Message contains invalid characters")

    if len(normalized) > max_length:
        if truncate:
            normalized = normalized[:max_length].rstrip()
        else:
            raise ValueError(f"Message exceeds maximum length of {max_length} characters")

    if contains_blocked_content(normalized):
        raise ValueError("Message contains inappropriate language and was not sent.")

    return normalized
