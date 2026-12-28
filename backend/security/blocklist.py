"""
KAZHUDHAI CLUB — security/blocklist.py
Maintainable profanity / abusive-term blocklist, intentionally separated from
game engine logic and socket handlers.

Guidelines:
- Keep entries focused on clear abusive profanity/slurs to avoid false
  positives on ordinary English, Tamil, or international names and chat.
- Matching uses word boundaries so substrings inside harmless words
  (e.g. 'class', 'assistant', 'pass', 'Aravind', 'Vignesh') are NOT blocked.
- Additional terms can be supplied via the MODERATION_EXTRA_BLOCKLIST
  environment variable (comma-separated) without modifying code.
- Never expose this list or matched internal patterns to clients.
"""
from __future__ import annotations
import os

# Core lowercase blocklist terms (matched as whole words or exact normalized phrases)
BASE_BLOCKED_TERMS: tuple[str, ...] = (
    # Severe English profanity & slurs
    'fuck', 'fucker', 'fucking', 'motherfucker', 'fuk', 'fck',
    'shit', 'bullshit', 'shitty',
    'bitch', 'bitches', 'sonofabitch',
    'bastard',
    'asshole', 'arsehole',
    'dickhead', 'cocksucker',
    'cunt',
    'slut', 'whore',
    'nigger', 'nigga', 'faggot', 'retard',
    'kys', 'kill yourself',
    # Common abusive Tamil/Tanglish transliterations (unambiguous whole words)
    'thevdiya', 'thevidiya', 'otha', 'punda', 'pundai',
    'sunni', 'soothu', 'koothi', 'poolu', 'mayiru',
)


def get_blocked_terms() -> tuple[str, ...]:
    """Return active blocked terms (base list + optional env override)."""
    extra_raw = os.environ.get('MODERATION_EXTRA_BLOCKLIST', '')
    if not extra_raw.strip():
        return BASE_BLOCKED_TERMS
    extra = [
        item.strip().lower()
        for item in extra_raw.split(',')
        if item.strip()
    ]
    if not extra:
        return BASE_BLOCKED_TERMS
    return BASE_BLOCKED_TERMS + tuple(extra)
