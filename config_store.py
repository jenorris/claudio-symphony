#!/usr/bin/env python3
"""Shared transactional access to Claudio's global configuration."""
from __future__ import annotations

import copy

import paths
import stateio


DEFAULT_PRESET = "whittle"
# No master_gain here on purpose: the preset's own master_gain governs.
# No progression or quant.grid either: a key present in config.json is held
# by the user, so the conductor's choices (room_state.effective) apply only
# while these stay unset. room_state.DEFAULT_PROGRESSION is the fallback.
DEFAULT_CONFIG = {
    "preset": DEFAULT_PRESET,
    "drone_gain": 0.0,
    "quant": {"enabled": False, "bpm": 120.0},
}


def defaults():
    return copy.deepcopy(DEFAULT_CONFIG)


def load(path=None):
    cfg = stateio.load_json(path or paths.CONFIG_FILE, None)
    return cfg if isinstance(cfg, dict) else defaults()


def save(data, path=None):
    stateio.save_json(path or paths.CONFIG_FILE, data)
    return data


def update(mutator, path=None):
    return stateio.update_json(path or paths.CONFIG_FILE, defaults(), mutator)


def patch(values=None, remove=(), path=None):
    def mutate(config):
        config.update(values or {})
        for key in remove:
            config.pop(key, None)
    return update(mutate, path)


def active_preset(path=None):
    return load(path).get("preset", DEFAULT_PRESET)


# Sessions idle longer than this drop out of the rail and lose their timeline.
DEFAULT_SESSION_TTL_S = 10 * 60


def session_ttl_s(cfg):
    try:
        return max(60.0, float(cfg.get("session_ttl_s", DEFAULT_SESSION_TTL_S)))
    except (TypeError, ValueError):
        return float(DEFAULT_SESSION_TTL_S)


# "default": a new session plays the global default preset.
# "random": each new session gets its own preset (rules and pins still win).
# "room": sessions share one family of similar presets at different pitches
#         (see rooms.py; rules and pins still win).
NEW_SESSION_MODES = ("default", "random", "room")


def new_session_mode(cfg):
    mode = cfg.get("new_session_preset", "default")
    return mode if mode in NEW_SESSION_MODES else "default"
