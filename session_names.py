#!/usr/bin/env python3
"""Stable per-session identity: a readable slug and a random-mode preset.

Both derive from a hash of the session id, so the engine (per-event process)
and the web console agree without sharing state, and a session keeps its name
and preset for its whole life.
"""
from __future__ import annotations

import hashlib

ADJECTIVES = (
    "amber", "ashen", "brass", "bright", "calm", "cedar", "copper", "dusky",
    "ember", "fallow", "gilded", "hazel", "hollow", "ivory", "jade", "lilac",
    "low", "mellow", "misty", "mossy", "olive", "pale", "quiet", "russet",
    "sable", "silver", "slate", "soft", "tawny", "umber", "velvet", "willow",
)
NOUNS = (
    "alto", "anvil", "bell", "brook", "cello", "chime", "choir", "cove",
    "drum", "echo", "fable", "fern", "flute", "gong", "harp", "heron",
    "hymn", "lark", "loom", "lute", "lyre", "marsh", "oboe", "organ",
    "reed", "rook", "sitar", "stave", "tabla", "thrush", "viola", "wren",
)

# Jukebox song kits: drum-and-bass voicings meant for MIDI playback, not for
# ambient session cues. Random mode skips them.
SONG_KITS = frozenset({"studio", "dnb", "synthwave", "lofi"})


def _digest(session_id: str) -> int:
    return int.from_bytes(hashlib.sha1(str(session_id).encode()).digest()[:8], "big")


def slug(session_id: str) -> str:
    """Readable name such as 'amber-heron' (1,024 combinations)."""
    if not session_id:
        return "—"
    h = _digest(session_id)
    return f"{ADJECTIVES[h % len(ADJECTIVES)]}-{NOUNS[(h >> 16) % len(NOUNS)]}"


def random_preset(session_id: str, names) -> str | None:
    """Preset this session gets in random mode, or None if no candidates."""
    pool = sorted(n for n in names if n not in SONG_KITS) or sorted(names)
    if not session_id or not pool:
        return None
    return pool[(_digest(session_id) >> 32) % len(pool)]
