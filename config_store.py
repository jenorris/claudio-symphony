#!/usr/bin/env python3
"""Shared transactional access to Claudio's global configuration."""
from __future__ import annotations

import copy

import paths
import stateio


DEFAULT_PRESET = "whittle"
# No master_gain here on purpose: the preset's own master_gain governs.
DEFAULT_CONFIG = {
    "preset": DEFAULT_PRESET,
    "drone_gain": 0.0,
    "quant": {"enabled": False, "bpm": 120.0, "grid": 0.5},
    "progression": {"preset": "pop", "steps": ["A", "E", "F#m", "D"],
                    "enabled": True},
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
