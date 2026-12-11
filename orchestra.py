#!/usr/bin/env python3
"""The orchestra: one band per room; the room's sessions are its players.

Room mode used to give every session a whole preset, a kit of 10-16 voices
with its own melody line, so two sessions were two unrelated pieces playing
at once. Now the room's family is one ensemble (rooms.ensemble: the family's
presets, today's anchor first) and each active session plays a role in it,
by when it joined:

  lead     the anchor preset's full event map: the one-session sound
  counter  the second preset's melody voice, a third or sixth under the
           lead's last note (voice-led from its own last note)
  bass     the first bass voice in the ensemble, on the chord root, then
           the fifth
  bells    the third preset's bell voice on chord tones

More sessions cycle counter, bells. Alerts (permission prompts,
notifications, failures) and lifecycle events always play the lead kit, so
"the agent needs you" sounds the same whoever asks.

Swells: the room's intensity (its event rate, fast attack, slow release)
sets each role's level, and how much it plays. Added roles enter softly and
grow with the work; at low intensity the bells rest and the counter answers
only tool ends. Within a tool motif the level rises over the three notes.

Pure functions plus a small thread-safe state object. `current` is set only
in the receiver; elsewhere room events play the lead kit.
"""
from __future__ import annotations

import math
import threading
import time

ROLE_ORDER = ("lead", "counter", "bass", "bells")
ACTIVE_S = 120.0                  # a session with an event this recently plays
RATE_FULL = 40.0                  # events/min across the room = intensity 1
RATE_WINDOW_S = 30.0
ATTACK_S, RELEASE_S = 4.0, 25.0   # intensity smoothing time constants
LEAD_FRESH_S = 10.0               # the counter answers a lead note this recent, once
LEVELS = {                        # role level at intensity 0 and 1
    "lead": (0.85, 1.0),
    "counter": (0.5, 0.85),
    "bass": (0.55, 0.85),
    "bells": (0.35, 0.75),
}
COUNTER_PRE_AT = 0.4              # below this the counter skips tool starts
BELLS_AT = 0.25                   # below this the bells play cadences only
PHRASE = (0.92, 1.0, 1.08)        # level over a motif's three notes
MELODIC_SLOTS = frozenset({"PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit"})
CADENCE_SLOTS = frozenset({"Stop", "UserPromptSubmit"})
HARMONY_INTERVALS = (3, 4, 8, 9)  # thirds and sixths below the lead
OPEN_INTERVALS = (5, 7)           # fourth or fifth: when the scale has no third/sixth
KIT = "kit"                       # plan(): play the lead kit's own mapping
current = None


def role_for(rank):
    if rank < len(ROLE_ORDER):
        return ROLE_ORDER[rank]
    return ("counter", "bells")[rank % 2]


def level(role, intensity):
    lo, hi = LEVELS.get(role, LEVELS["lead"])
    i = max(0.0, min(1.0, float(intensity)))
    return lo + (hi - lo) * i


def phrase_gain(steer):
    if steer and steer[0] == "motif" and len(steer) > 2 and steer[2] is not None:
        return PHRASE[int(steer[2]) % len(PHRASE)]
    return 1.0


def voice_roles(defaults, ranges):
    """Role voices of one preset. `defaults` maps an event slot to the
    preset's default voice for it; `ranges` maps every voice to its pitched
    sample range (lo, hi) or None when unpitched."""
    pitched = {v: r for v, r in ranges.items() if r}
    melody = defaults.get("PostToolUse")
    if melody not in pitched:
        mids = sorted((v for v, r in pitched.items() if r[0] >= 55), key=lambda v: pitched[v][0])
        melody = mids[0] if mids else melody
    lows = sorted((v for v, r in pitched.items() if r[1] <= 64), key=lambda v: pitched[v][0])
    return {"pulse": defaults.get("PreToolUse"), "melody": melody,
            "bell": defaults.get("Stop") or melody, "bass": lows[0] if lows else None}


def plan(role, slot, intensity, ensemble):
    """What a room event plays. `ensemble` is a list of (preset name, roles)
    in ensemble order. Returns KIT (the lead kit's own mapping), None (rest),
    or (preset name, voice, kind) with kind "harmony", "root" or "cadence"
    (the conductor's cadence steer) or None (the free melodic walk)."""
    if role in (None, "lead") or slot not in MELODIC_SLOTS or not ensemble:
        return KIT
    cadence = slot in CADENCE_SLOTS

    def at(i):
        return ensemble[i % len(ensemble)]

    if role == "counter":
        name, roles = at(1)
        if slot == "PreToolUse" and intensity < COUNTER_PRE_AT:
            return None
        return (name, roles["melody"], "cadence" if cadence else "harmony")
    if role == "bass":
        if slot == "PreToolUse":
            return None
        for name, roles in ensemble:
            if roles.get("bass"):
                return (name, roles["bass"], "root")
        name, roles = at(0)
        return (name, roles["melody"], "root")
    if role == "bells":
        name, roles = at(2)
        if slot == "PreToolUse" or (not cadence and intensity < BELLS_AT):
            return None
        return (name, roles["bell"], "cadence" if cadence else None)
    return KIT


def harmony_target(ref, pool, near=None):
    """A pool note a third or sixth below `ref` (any octave if none sits
    within the octave below), closest to `near`, the voice's last note. A
    pentatonic has no third or sixth under some degrees (B in A pentatonic),
    so those take a fourth or fifth below instead."""
    if ref is None or not pool:
        return None
    hits = []
    for intervals in (HARMONY_INTERVALS, OPEN_INTERVALS):
        hits = [m for m in pool if (ref - m) % 12 in intervals and m != ref]
        if hits:
            break
    if not hits:
        return None
    aim = near if near is not None else ref - 4
    return min(hits, key=lambda m: (0 if ref - 12 <= m < ref else 1, abs(m - aim), m))


PAGE_STEPS = (0, 7, 14, 12)       # root, fifth, ninth (ends open); octave = "more than one"
PAGE_STEPS_COMPACT = (0, 5, 7, 12)  # root, fourth, fifth: for voices without room for a ninth


def page_target(step, pool, roots):
    """The page figure's note `step` over the live chord: the root in the
    middle of the pool, then a fifth and a ninth above it (a question that
    does not resolve), and, for a 4th note, the octave."""
    if not pool or not roots:
        return None
    mid = pool[len(pool) // 3]
    roots_in = [m for m in pool if m % 12 == roots[0]]
    # One shape per voice, whatever the chord, so the page stays recognisable:
    # the full figure when the voice fits a ninth over any root, else compact.
    steps = PAGE_STEPS if pool[-1] - pool[0] >= max(PAGE_STEPS) + 11 else PAGE_STEPS_COMPACT
    fits = [m for m in roots_in if m + max(steps) <= pool[-1]] or roots_in
    base = min(fits, key=lambda m: (abs(m - mid), m)) if fits else mid
    want = base + steps[int(step) % len(steps)]
    return min(pool, key=lambda m: (abs(m - want), m))


def root_target(fifth, pool, roots, near=None):
    """The chord root (or its fifth) in the pool, nearest `near`, else lowest."""
    if not pool or not roots:
        return None
    pc = roots[1] if fifth and len(roots) > 1 else roots[0]
    hits = [m for m in pool if m % 12 == pc]
    if not hits:
        return None
    if near is None:
        return hits[0]
    return min(hits, key=lambda m: (abs(m - near), m))


class Orchestra:
    """Who is playing, how hard the room is working, and the lead's last note."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.players = {}           # session -> [joined, last seen]
        self.onsets = []
        self.intensity_value = 0.0
        self.intensity_at = clock()
        self.lead_note = None       # (midi before the room key offset, time, seq)
        self.answered = {}          # session -> seq of the lead note it answered
        self.flips = {}             # session -> next root/fifth toggle
        self.last_onset = clock()   # the bed ebbs from here (see quiet_s)

    def _smooth(self, now):
        recent = sum(1 for t in self.onsets if now - t < RATE_WINDOW_S)
        target = min(1.0, recent * (60.0 / RATE_WINDOW_S) / RATE_FULL)
        dt = max(0.0, now - self.intensity_at)
        tau = ATTACK_S if target > self.intensity_value else RELEASE_S
        self.intensity_value += (target - self.intensity_value) * (1.0 - math.exp(-dt / tau))
        self.intensity_at = now
        return self.intensity_value

    def observe(self, session, ranked=True):
        """One room event. `ranked` sessions take a role; others only add to
        the intensity."""
        now = self.clock()
        with self.lock:
            self._smooth(now)
            self.onsets = [t for t in self.onsets if now - t < RATE_WINDOW_S] + [now]
            self.last_onset = now
            if ranked and session:
                p = self.players.get(session)
                if p is None or now - p[1] > ACTIVE_S:
                    self.players[session] = [now, now]
                else:
                    p[1] = now
            for sid, (_, last) in list(self.players.items()):
                if now - last > ACTIVE_S:
                    del self.players[sid]
                    self.flips.pop(sid, None)
                    self.answered.pop(sid, None)
            self._smooth(now)

    def intensity(self):
        with self.lock:
            return self._smooth(self.clock())

    def quiet_s(self):
        """Seconds since the room's last event (or since start)."""
        with self.lock:
            return max(0.0, self.clock() - self.last_onset)

    def role(self, session):
        now = self.clock()
        with self.lock:
            live = sorted((j, sid) for sid, (j, last) in self.players.items()
                          if now - last <= ACTIVE_S)
        for rank, (_, sid) in enumerate(live):
            if sid == session:
                return role_for(rank)
        return "lead"

    def roster(self):
        now = self.clock()
        with self.lock:
            live = sorted((j, sid) for sid, (j, last) in self.players.items()
                          if now - last <= ACTIVE_S)
        return {sid: role_for(rank) for rank, (_, sid) in enumerate(live)}

    def heard_lead(self, midi):
        with self.lock:
            seq = self.lead_note[2] + 1 if self.lead_note else 1
            self.lead_note = (int(midi), self.clock(), seq)

    def lead_ref(self, session=None):
        """The lead's last note if it is fresh and `session` has not answered
        it yet (then it has). None: walk freely instead of repeating."""
        with self.lock:
            n = self.lead_note
            if not n or self.clock() - n[1] > LEAD_FRESH_S or self.answered.get(session) == n[2]:
                return None
            self.answered[session] = n[2]
            return n[0]

    def flip(self, session):
        """Alternates False, True, ... per session (bass: root, fifth)."""
        with self.lock:
            out = self.flips.get(session, False)
            self.flips[session] = not out
            return out
