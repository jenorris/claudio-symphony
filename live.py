#!/usr/bin/env python3
"""The receiver's live event bus: what the score view and the room visual draw.

Everything here happens inside the receiver process. Producers (the bed's
mixer, the note path, the pager) call publish(); the console server's stream
handlers wait on since(). Events carry `at`, the wall-clock time (epoch
seconds) at which the sound reaches the speakers, so a client can draw a note
exactly when it is heard even though the mixer runs ahead of the ear.

A thread-local context lets the note path say *why* a note plays (which
session, which part, which event) without threading arguments through every
call between event.handle_span and the mixer.
"""
from __future__ import annotations

import collections
import contextlib
import itertools
import threading
import time

RING = 512                       # events kept for late or reconnecting readers


class Bus:
    def __init__(self, ring=RING, clock=time.time):
        self.events = collections.deque(maxlen=ring)
        self.cond = threading.Condition()
        self.seq = itertools.count(1)
        self.last = 0
        self.clock = clock
        self.latest = {}             # kind -> the last event of that kind (song, wait)

    def publish(self, kind, **data):
        with self.cond:
            ev = {"seq": next(self.seq), "kind": kind, "t": self.clock(), **data}
            self.last = ev["seq"]
            self.events.append(ev)
            self.latest[kind] = ev
            self.cond.notify_all()
            return ev

    def since(self, seq, timeout=15.0):
        """Events after `seq`, waiting up to `timeout` for the first one."""
        with self.cond:
            if self.last <= seq:
                self.cond.wait(timeout)
            return [e for e in self.events if e["seq"] > seq]


BUS = Bus()
_ctx = threading.local()


def publish(kind, **data):
    return BUS.publish(kind, **data)


@contextlib.contextmanager
def context(**kw):
    """Tag every note played inside the block (session, role, event, tool)."""
    prev = getattr(_ctx, "data", None)
    _ctx.data = {**(prev or {}), **{k: v for k, v in kw.items() if v is not None}}
    try:
        yield
    finally:
        _ctx.data = prev


def current():
    return dict(getattr(_ctx, "data", None) or {})


def tag(**kw):
    """Add to the current context (inside a context() block)."""
    data = getattr(_ctx, "data", None)
    if data is not None:
        data.update({k: v for k, v in kw.items() if v is not None})
