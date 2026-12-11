#!/usr/bin/env python3
"""
Claudio Symphony — preset-aware hook entry with per-session routing.

Reads JSON from stdin, resolves the preset to use for this event using
(in order):
  1. explicit pin on this session_id (state/sessions.json)
  2. first-matching rule (state/rules.json): cwd pattern, time, idle, attrs
  3. new-session mode (config.json -> new_session_preset):
     "room" seats it in the current family (rooms.py), "random" picks one
  4. global default (config.json -> preset)

Then maps the event through the preset's mapping table, applies per-voice
MIOI rate-limiting + pressure accumulation, and launches the audio backend
(audio.py) detached — afplay on macOS, ffplay/etc. on Linux/Windows.

Always exits 0.
"""
import sys, os, json, time, fnmatch, random, re
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import quant as quant_mod  # noqa: E402  (sibling module, must come after sys.path)
import audio  # noqa: E402  (cross-platform playback backend; same path insert)
import timeline as timeline_mod  # noqa: E402  (owns the timeline dir + safe_sid; reader must match this writer)
import hook_events  # noqa: E402  (normalizes Claude/Codex/Gemini lifecycle names)
import hook_adapter  # noqa: E402  (adapter: agent hook payloads → SpanEvent)
import spans  # noqa: E402  (the normalized event the engine consumes)
import stateio  # noqa: E402  (cross-process JSON transactions)
import config_store  # noqa: E402
import music  # noqa: E402
import paths  # noqa: E402
import preset_store  # noqa: E402
import session_names  # noqa: E402
import rooms as rooms_mod  # noqa: E402
import room_state  # noqa: E402  (mute, volume, key, harmony, quant: one resolver)
import orchestra  # noqa: E402  (room mode: sessions as players in one band)
PRESETS = paths.BUILTIN_PRESETS_DIR
STATE = paths.STATE_DIR
LOGS = paths.LOG_DIR
CONFIG = paths.CONFIG_FILE
SESSIONS_FILE = paths.SESSIONS_FILE
RULES_FILE = paths.RULES_FILE
RENDER_WORKER = HERE / "render_worker.py"
LOG = LOGS / "event.log"
TIMELINE = timeline_mod.TIMELINE                      # shared with timeline.py so writer/reader can't drift
TIMELINE_MAX_EVENTS = 20000                          # cap a marathon session's file growth
STATE.mkdir(exist_ok=True); LOGS.mkdir(exist_ok=True)

# Out-of-box config lives in config_store so hooks, CLI, web, and installer
# can't drift.
DEFAULT_PRESET = config_store.DEFAULT_PRESET
DEFAULT_CONFIG = config_store.DEFAULT_CONFIG

def log(msg):
    try:
        stateio.rotate(LOG)
        with LOG.open("a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass

# ---------- session timeline capture (symbolic; audio capture lives in audio.py) ----------

def _timeline_log(session, event, tool, fail):
    """Always-on: append one compact line per handled event to this session's
    score. This is the cheap symbolic timeline (no audio) that powers replay,
    the heavy-traffic sparkline, and shareable .score.json exports. One atomic
    O_APPEND of a sub-PIPE_BUF line, so concurrent hook processes never clobber."""
    sid = timeline_mod.safe_sid(session)
    if not sid:
        return
    try:
        TIMELINE.mkdir(parents=True, exist_ok=True)
        f = TIMELINE / f"{sid}.ndjson"
        try:
            if f.exists() and f.stat().st_size > TIMELINE_MAX_EVENTS * 48:
                return            # marathon session — stop growing the file
        except Exception:
            pass
        rec = {"t": round(time.time(), 3), "e": event}
        if tool: rec["tool"] = tool
        if fail: rec["f"] = 1
        with f.open("a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception:
        pass

# ---------- atomic JSON helpers ----------

def _load(p, default):
    try:
        if p.exists():
            return json.loads(p.read_text())
    except Exception:
        pass
    return default

def _save(p, d):
    stateio.save_json(p, d, indent=2, newline=False)

def read_config(): return config_store.load(CONFIG)

root_offset = room_state.root_offset   # live transpose off A; see room_state
def load_sessions(): return _load(SESSIONS_FILE, {"active": {}})
def save_sessions(d): _save(SESSIONS_FILE, d)
def load_rules(): return _load(RULES_FILE, {"rules": []})

def active_preset_name():
    return read_config().get("preset", DEFAULT_PRESET)

def load_preset(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name):
        log(f"invalid preset name: {name!r}")
        return None
    p = preset_store.preset_path(name)
    if p is None:
        log(f"preset.json missing for {name}")
        return None
    try:
        return json.loads(p.read_text())
    except Exception as e:
        log(f"preset {name} parse error: {e}")
        return None

def ensure_rendered(name):
    """True if `name`'s samples exist (ready to play). Samples are generated,
    not shipped, so the first time a preset is needed without them we kick ONE
    detached render (via audio, which uses the running interpreter) and return
    False so this event stays silent — later events play once it lands. Fast
    path scans for a WAV before treating the preset as ready; the marker remains
    diagnostic state rather than a potentially stale source of truth."""
    sd = preset_store.sample_read_dir(name)
    sdir = preset_state_dir(name)
    if sd.is_dir() and next(sd.rglob("*.wav"), None) is not None:
        try: (sdir / ".rendered").write_text("1")
        except Exception: pass
        return True
    # no samples — start one render, guarded so we don't respawn every event.
    # The guard is time-based: if a prior render didn't produce samples within
    # ~90s (it crashed, e.g. numpy wasn't installed yet), we retry — so once
    # numpy lands the bed renders without needing a fresh session.
    spawn_mark = sdir / ".rendering"
    try:
        with stateio.file_lock(spawn_mark, timeout=1.0):
            try:
                fresh = spawn_mark.exists() and (time.time() - float(spawn_mark.read_text() or 0) < 90)
            except Exception:
                fresh = spawn_mark.exists()
            if not fresh:
                render = preset_store.render_path(name)
                if render is None:
                    return False
                spawn_mark.write_text(str(time.time()))
                audio.spawn_python(RENDER_WORKER, [name], cwd=str(HERE), detached=True)
    except Exception as e:
        log(f"render spawn failed for {name}: {e}")
    return False

def preset_state_dir(name):
    d = STATE / name
    d.mkdir(parents=True, exist_ok=True)
    return d

# ---------- preset resolution ----------

def cwd_rule_match(cwd, pattern):
    """Glob if pattern has wildcards; otherwise prefix match on path components.
    Empty/missing pattern matches any cwd (for time-only or idle-only rules)."""
    if not pattern or pattern == "*":
        return True
    if any(c in pattern for c in "*?["):
        return fnmatch.fnmatch(cwd, pattern)
    pat = pattern.rstrip("/")
    return cwd == pat or cwd.startswith(pat + "/")

def _parse_hhmm(s):
    """Parse 'HH:MM' → minutes since midnight; None on bad input."""
    try:
        h, m = s.split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return None

def _in_time_window(now, window):
    """`window` is 'HH:MM-HH:MM'. End-before-start means overnight (e.g.,
    21:00-09:00 spans midnight). Match precision is the minute, not the second
    — avoids second-boundary flapping when bursts straddle the rule edge."""
    try:
        start_s, end_s = window.split("-")
    except ValueError:
        return False
    start = _parse_hhmm(start_s.strip())
    end = _parse_hhmm(end_s.strip())
    if start is None or end is None:
        return False
    cur = now.hour * 60 + now.minute
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end

def _idle_match(idle_after_s):
    """Return True if last hook event was longer than `idle_after_s` ago,
    using the heartbeat file already written on every event."""
    try:
        hb = (STATE / "heartbeat").read_text().strip()
        return (time.time() - float(hb)) >= float(idle_after_s)
    except Exception:
        # No heartbeat file yet — consider the system idle (covers fresh installs).
        return True

def _attrs_match(want, span):
    """`want` is {attribute: value}; each must equal the span's attribute or
    resource attribute (e.g. {"deployment.environment.name": "work"})."""
    if not isinstance(want, dict) or not want:
        return True
    if span is None:
        return False
    return all(str(span.attr(k)) == str(v) for k, v in want.items())

def _rule_match(rule, cwd, now_dt, span=None):
    """All conditions on a rule are AND-combined. Empty rule → always matches."""
    if "attrs" in rule and not _attrs_match(rule["attrs"], span):
        return False
    pat = rule.get("pattern", "")
    if pat and not cwd_rule_match(cwd, pat):
        return False
    if "time" in rule and not _in_time_window(now_dt, rule["time"]):
        return False
    if "idle_after_s" in rule and not _idle_match(rule["idle_after_s"]):
        return False
    return True

def resolve_preset(session_id, cwd, span=None):
    sessions = load_sessions().get("active", {})
    sess = sessions.get(session_id, {})
    if sess.get("preset_pinned"):
        return sess["preset_pinned"], "pin"
    import datetime
    now_dt = datetime.datetime.now()
    for r in load_rules().get("rules", []):
        if _rule_match(r, cwd or "", now_dt, span):
            tag = r.get("pattern") or "*"
            extras = []
            if "time" in r: extras.append(f"time={r['time']}")
            if "idle_after_s" in r: extras.append(f"idle={r['idle_after_s']}s")
            for k, v in (r.get("attrs") or {}).items(): extras.append(f"{k}={v}")
            label = ",".join([tag] + extras) if extras else tag
            return r.get("preset"), f"rule:{label}"
    mode = config_store.new_session_mode(read_config())
    if mode == "room" and session_id:
        seat = room_seat(session_id, sess)
        if seat:
            return seat["preset"], "room"
    if mode == "random":
        pick = sess.get("preset_random")
        if not pick or not preset_store.source_dir(pick):
            pick = session_names.random_preset(session_id, preset_store.list_names())
        if pick:
            return pick, "random"
    return active_preset_name(), "default"

def room_seat(session_id, sess=None):
    """This session's room seat, allocating one (under the sessions lock) the
    first time. Returns {"family", "preset", "transpose"} or None."""
    out = {}
    def mutate(doc):
        rec = doc.setdefault("active", {}).setdefault(session_id, {})
        if rec.get("room_seat") and not preset_store.source_dir(rec["room_seat"].get("preset", "")):
            rec.pop("room_seat")            # preset was deleted: take a fresh seat
        now = time.time()
        rec.setdefault("first_seen", now)
        rec.setdefault("last_seen", now)
        out["seat"] = rooms_mod.allocate(doc, session_id, rooms_mod.load(),
                                         preset_store.list_names(), now,
                                         config_store.session_ttl_s(read_config()))
    try: stateio.update_json(SESSIONS_FILE, {"active": {}}, mutate)
    except Exception as e: log(f"room seat: {e}")
    return out.get("seat")

def session_transpose(session_id, source):
    """Semitones to shift this session's notes: its room seat's, else 0."""
    if source != "room":
        return 0
    seat = load_sessions().get("active", {}).get(session_id, {}).get("room_seat") or {}
    try:
        return max(-12, min(12, int(seat.get("transpose", 0) or 0)))
    except (TypeError, ValueError):
        return 0

def update_session_record(session_id, cwd, event_name, resolved_preset, source, role=None):
    if not session_id:
        return
    def mutate(sessions):
        active = sessions.setdefault("active", {})
        cutoff = time.time() - config_store.session_ttl_s(read_config())
        for sid in list(active.keys()):
            if active[sid].get("last_seen", 0) < cutoff and sid != session_id:
                del active[sid]
                try: (TIMELINE / f"{timeline_mod.safe_sid(sid)}.ndjson").unlink()
                except Exception: pass
        rec = active.setdefault(session_id, {})
        now = time.time()
        rec.setdefault("first_seen", now)
        rec["last_seen"] = now
        if cwd: rec["cwd"] = cwd
        rec["preset_resolved"] = resolved_preset
        rec["preset_source"] = source
        if source == "random":
            rec.setdefault("preset_random", resolved_preset)
        if event_name == "SessionEnd":
            rec["ended"] = True
        if rec.get("room_seat"):
            rooms_mod.touch(sessions, now)
            if role:
                rec["room_seat"]["role"] = role
    try: stateio.update_json(SESSIONS_FILE, {"active": {}}, mutate)
    except Exception as e: log(f"sessions write: {e}")

# ---------- sample selection + playback ----------

_SAMPLES_CACHE = {}   # (preset, voice_dir) -> (dir_mtime, [paths])

def list_samples(preset_name, voice_dir):
    """Sorted .wav paths for a voice, memoized by the sample dir's mtime. The
    per-hook process calls this once (negligible), but the jukebox/replay loops
    call it per note — caching avoids re-scanning the directory every note.
    Keyed on dir mtime so adding/removing samples invalidates; a regen that
    rewrites same-named WAVs keeps paths valid (audio reads content at play time)."""
    d = preset_store.sample_asset(preset_name, str(voice_dir))
    try:
        mtime = d.stat().st_mtime
    except OSError:
        return []
    key = (preset_name, voice_dir)
    hit = _SAMPLES_CACHE.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    samples = sorted(p for p in d.iterdir() if p.suffix == ".wav")
    _SAMPLES_CACHE[key] = (mtime, samples)
    return samples

# ---------- melodic picker ----------
#
# Replaces simple round-robin with a Markov-weighted shuffled bag that
# parses midi from filenames "NN_m{midi}.wav". Successive picks favor
# stepwise motion (2nds, 3rds), occasional skips (5ths, 6ths), and every
# ~7 notes drift toward A or E to land a phrase. Result: the sequence
# sounds like an actual melody wandering through the scale, never repeats
# the same pitch back-to-back, and never produces the literal ascending
# scale that pure round-robin gives.

_MIDI_PATTERN = re.compile(r'_m(\d+)\.wav$')

# Weight by interval (semitones) from previous pitch. Tuned for both the
# pentatonic and Lydian voices in the shipped presets — prefers stepwise,
# allows musical leaps, never repeats, never tritones (which won't occur
# in our scales anyway but defensive).
# Pitch-class scales for per-session overrides. Each entry is (pcs, roots).
# pcs = which pitch classes (mod 12) belong to this scale.
# roots = preferred phrase landings (typically tonic + dominant).
# All A-rooted so switching mid-session stays continuous with the shipping presets.
SCALES = music.SCALES
CHORDS = music.CHORDS
PROGRESSIONS = music.PROGRESSIONS
chord_step = music.chord_step

def resolve_chord():
    """(pcs, roots, label) for the live chord; see room_state.chord."""
    return room_state.chord()


def resolve_scale(session_id):
    """(pcs, roots, name) for a scale override; see room_state.scale."""
    return room_state.scale(session_id)


expand_pcs_to_midis = music.expand_pcs_to_midis

_INTERVAL_WEIGHTS = {
    0: 0.00,   # exact repeat — never
    1: 0.20,   # minor 2nd — awkward in major-family scales
    2: 1.50,   # major 2nd — favored (scale step)
    3: 1.40,   # minor 3rd — favored
    4: 1.20,   # major 3rd
    5: 1.00,   # perfect 4th
    6: 0.00,   # tritone — never
    7: 1.00,   # perfect 5th — meaningful leap, not default step (was 1.40, lowered after review)
    8: 0.40,   # minor 6th — uncommon in pentatonic
    9: 1.10,   # major 6th
    10: 0.30,  # minor 7th
    11: 0.20,  # major 7th
    12: 0.80,  # octave — fine
}

def _normalize_weights(raw):
    """JSON dict has str keys; convert to int-keyed for interval lookup."""
    if not raw: return None
    try:
        return {int(k): float(v) for k, v in raw.items()}
    except (ValueError, TypeError):
        return None

def _interval_weight(prev_midi, next_midi, table=None):
    table = table or _INTERVAL_WEIGHTS
    interval = abs(next_midi - prev_midi)
    if interval == 0:
        return 0.0
    if interval > 12:
        base = table.get(interval % 12, 0.5)
        oct_jumps = interval // 12
        return base * (0.7 ** (oct_jumps - 1))   # bigger leap, smaller weight
    return table.get(interval, 0.5)

def _parse_midi(filename):
    m = _MIDI_PATTERN.search(filename)
    return int(m.group(1)) if m else None

def _melody_state_file(preset_name, voice):
    return preset_state_dir(preset_name) / f"melody-{voice}.json"

def _load_state(p):
    return stateio.load_json(p, {})

def _save_state(p, d):
    stateio.save_json(p, d, indent=None, newline=False)

def _nearest_pitched(pitched, target_midi):
    """pitched = [(midi, path), ...]; return (path, semitone_shift) for the
    sample whose midi is closest to target. Shift is target-sample so playback
    rate = 2**(shift/12) lands the chosen sample on the requested pitch."""
    best = min(pitched, key=lambda mp: abs(mp[0] - target_midi))
    return best[1], target_midi - best[0]


def _markov_pitch(candidates, state, weight_table, roots):
    """Pick a target MIDI from `candidates` using the same Markov weighting
    + phrase-landing logic as the main picker. Returns (chosen_midi, updated_state).
    Used by the pitched mode AND by the tonal-overlay mode for unpitched voices
    (wood/bird/mokugyo) that get rate-shifted onto scale pitches."""
    last = state.get("last_pitches", [])
    phrase = state.get("phrase_count", 0)
    weights = []
    for midi in candidates:
        w = 1.0
        for i, recent in enumerate(reversed(last[-3:])):
            if midi == recent:
                w *= (0.05, 0.30, 0.55)[min(i, 2)]
        if last:
            w *= _interval_weight(last[-1], midi, weight_table)
        if phrase >= 6:
            pc = midi % 12
            if len(roots) > 0 and pc == roots[0]: w *= 2.5
            elif len(roots) > 1 and pc == roots[1]: w *= 2.0
            elif len(roots) > 2 and pc == roots[2]: w *= 1.6
        weights.append(w)
    total = sum(weights)
    if total <= 0:
        idx = random.randrange(len(candidates))
    else:
        r = random.random() * total
        acc = 0.0
        idx = len(candidates) - 1
        for i, w in enumerate(weights):
            acc += w
            if acc >= r:
                idx = i; break
    chosen = int(candidates[idx])
    new_last = (last + [chosen])[-4:]
    landed = (phrase >= 6) and (chosen % 12 in roots)
    new_phrase = 0 if landed else phrase + 1
    return chosen, {"last_pitches": new_last, "phrase_count": new_phrase}


def _steer_target(steer, pool, roots, near):
    """MIDI the conductor asks for (a tool motif note or a cadence), or None."""
    import conductor
    pool = sorted(set(int(m) for m in pool))
    if steer[0] == "motif":
        degree = steer[3] if len(steer) > 3 else 0
        register = steer[4] if len(steer) > 4 else 0
        return conductor.motif_target(steer[1], steer[2], pool, degree, register)
    if steer[0] == "harmony":
        return orchestra.harmony_target(steer[1], pool, near)
    if steer[0] == "root":
        return orchestra.root_target(steer[1], pool, roots, near)
    if steer[0] == "page":
        return orchestra.page_target(steer[1], pool, roots)
    if steer[0] == "cadence":
        return conductor.cadence_target(steer[1], pool, roots, near)
    return None


def _motif_pcs(override_pcs):
    """Pitch classes a tool motif walks: a scale override as is, but over a
    bare chord (3-4 notes) the A pentatonic, so motifs keep their shape."""
    if override_pcs is None:
        return None
    if len(override_pcs) >= 5:
        return list(override_pcs)
    return list(music.SCALES["A_pent"][0])


def _steered_state(state, target, roots):
    last = state.get("last_pitches", [])
    landed = target % 12 in roots
    return {"last_pitches": (last + [target])[-4:],
            "phrase_count": 0 if landed else state.get("phrase_count", 0) + 1}


def melodic_pick(preset_name, voice, voice_dir,
                  interval_weights=None, phrase_roots=None,
                  scale_pitches=None, tonal_anchor=None, tonal_range=12,
                  scale_override_pcs=None, scale_override_roots=None, steer=None):
    """Pick the next sample for this voice. Returns (sample_path, shift_semitones).
    shift_semitones is non-zero when a steered or tonal-overlay pitch falls
    between samples (the residual is a playback-rate shift).

    Two modes:
      - **Markov mode** (default): stepwise motion, occasional leaps, phrase
        landings, no immediate repeats.
      - **bag mode**: voices whose samples don't carry midi in filenames just
        get a shuffled bag (cluster, sparkle, bloom, swell, breath, wood, etc.).

    `interval_weights`: optional per-preset semitone→weight dict (already
        normalized to int keys). Falls back to the global `_INTERVAL_WEIGHTS`.
    `phrase_roots`: optional list of pitch classes that the picker pulls
        toward when a phrase has run ~7 notes. Defaults to [9, 4] (A, E).
    """
    weight_table = interval_weights or _INTERVAL_WEIGHTS
    motif_pcs = _motif_pcs(scale_override_pcs)
    preset_scale = scale_pitches
    # Phrase roots: scale override wins over preset default.
    roots = scale_override_roots or phrase_roots or [9, 4]
    # Scale-pitches for tonal-overlay voices: scale override expands to a midi
    # list within the preset's existing scale range; otherwise use preset's
    # scale_pitches as-is.
    if scale_override_pcs is not None:
        if scale_pitches:
            low, high = min(scale_pitches), max(scale_pitches)
        else:
            low, high = 57, 88
        scale_pitches = expand_pcs_to_midis(scale_override_pcs, low, high)
    samples = list_samples(preset_name, voice_dir)
    if not samples: return None, 0

    pitched = []
    for s in samples:
        m = _parse_midi(s.name)
        if m is not None: pitched.append((m, s))

    # Scale override: filter pitched bag to only midis whose pitch class is in
    # the override scale. Falls through to unfiltered if no in-scale samples
    # exist (rather than going silent).
    all_pitched = pitched
    if pitched and scale_override_pcs is not None:
        in_scale = [(m, p) for m, p in pitched if m % 12 in scale_override_pcs]
        if in_scale:
            pitched = in_scale

    state_file = _melody_state_file(preset_name, voice)
    # The selection and state advance are one transaction.  Without holding
    # the lock across both, simultaneous hooks can choose the same bag entry
    # and overwrite each other's phrase history even with atomic file writes.
    with stateio.edit_json(state_file, {}, indent=None, newline=False) as state:
        # Tonal-overlay mode for unpitched voices: a noise-burst voice (wood,
        # bird, mokugyo) opts in by setting `tonal_anchor_midi` in preset.json.
        if not pitched and tonal_anchor is not None and scale_pitches:
            anchor = int(tonal_anchor)
            rng = int(tonal_range) if tonal_range else 12
            candidates = [p for p in scale_pitches if abs(int(p) - anchor) <= rng]
            if not candidates:
                candidates = list(scale_pitches)
            bag = state.get("bag", [])
            if not bag or any(b >= len(samples) for b in bag):
                bag = list(range(len(samples)))
                random.shuffle(bag)
            sample_idx = bag[0]
            last = state.get("last_pitches") or [None]
            pool = candidates
            if steer and steer[0] in ("motif", "harmony") and motif_pcs is not None:
                lo, hi = (min(preset_scale), max(preset_scale)) if preset_scale else (57, 88)
                wide = [p for p in expand_pcs_to_midis(motif_pcs, lo, hi) if abs(p - anchor) <= rng]
                pool = wide or candidates
            target = _steer_target(steer, pool, roots, last[-1]) if steer else None
            if target is not None:
                mstate = _steered_state(state, target, roots)
            else:
                target, mstate = _markov_pitch(candidates, state, weight_table, roots)
            state.clear()
            state.update({"bag": bag[1:], **mstate})
            return samples[sample_idx], target - anchor

        # Unpitched voice without tonal-overlay (cluster, sparkle, bloom, etc.).
        if not pitched:
            bag = state.get("bag", [])
            if not bag or any(b >= len(samples) for b in bag):
                bag = list(range(len(samples)))
                random.shuffle(bag)
            chosen = bag[0]
            state.clear()
            state["bag"] = bag[1:]
            return samples[chosen], 0

        # Pitched voice — Markov-weighted pick from the shuffled bag.
        last = state.get("last_pitches", [])
        bag = state.get("bag", [])
        phrase = state.get("phrase_count", 0)
        if not bag or any(b >= len(pitched) for b in bag):
            bag = list(range(len(pitched)))
            random.shuffle(bag)

        # Conductor intent (tool motif, turn cadence) beats the Markov walk;
        # the Markov history still advances so the melody stays continuous.
        if steer:
            source = pitched
            if steer[0] in ("motif", "harmony") and motif_pcs is not None:
                source = [(m, p) for m, p in all_pitched if m % 12 in motif_pcs] or pitched
            pool = [m for m, _ in source]
            if steer[0] in ("harmony", "root", "page"):
                # Ensemble parts need exact chord/scale degrees, and a voice
                # has only 5-11 samples: aim at any in-scale pitch within its
                # range and shift the nearest sample there (a few semitones).
                mids = [m for m, _ in all_pitched]
                pcs = (list(range(12)) if steer[0] in ("root", "page")
                       else motif_pcs or scale_override_pcs or sorted({m % 12 for m in mids}))
                pool = expand_pcs_to_midis(pcs, min(mids) - 2, max(mids) + 2)
                source = all_pitched
            target = _steer_target(steer, pool, roots, last[-1] if last else None)
            if target is not None:
                sample, shift = _nearest_pitched(source, target)
                upd = _steered_state(state, target, roots)
                state.clear()
                state.update({"bag": bag, **upd})
                return sample, shift

        weights = []
        for idx in bag:
            midi, _ = pitched[idx]
            w = 1.0
            for i, recent in enumerate(reversed(last[-3:])):
                if midi == recent:
                    w *= (0.05, 0.30, 0.55)[min(i, 2)]
            if last:
                w *= _interval_weight(last[-1], midi, weight_table)
            if phrase >= 6:
                pc = midi % 12
                if len(roots) > 0 and pc == roots[0]: w *= 2.5
                elif len(roots) > 1 and pc == roots[1]: w *= 2.0
                elif len(roots) > 2 and pc == roots[2]: w *= 1.6
            weights.append(w)

        total = sum(weights)
        if total <= 0:
            chosen_bag_idx = random.randrange(len(bag))
        else:
            r = random.random() * total
            acc = 0.0
            chosen_bag_idx = len(bag) - 1
            for i, w in enumerate(weights):
                acc += w
                if acc >= r:
                    chosen_bag_idx = i
                    break

        sample_idx = bag[chosen_bag_idx]
        midi, sample = pitched[sample_idx]
        new_bag = bag[:chosen_bag_idx] + bag[chosen_bag_idx+1:]
        new_last = (last + [midi])[-4:]
        landed = (phrase >= 6) and (midi % 12 in roots)
        state.clear()
        state.update({
            "last_pitches": new_last,
            "bag": new_bag,
            "phrase_count": 0 if landed else phrase + 1,
        })
        return sample, 0

# Backward-compat alias — older code paths may still reference round_robin_pick
def round_robin_pick(preset_name, voice, voice_dir):
    return melodic_pick(preset_name, voice, voice_dir)

def check_mioi(preset_name, voice, mioi_s):
    sd = preset_state_dir(preset_name)
    last_file = sd / f"last-{voice}.txt"
    pressure_file = sd / f"pressure-{voice}.txt"
    # Serialize the timestamp + pressure pair: these are one logical state
    # transition and hooks for the same voice routinely overlap.
    with stateio.file_lock(last_file, timeout=1.0):
        now = time.time()
        try: last = float(last_file.read_text().strip())
        except Exception: last = 0.0
        if now - last < mioi_s:
            try: p = int(pressure_file.read_text().strip())
            except Exception: p = 0
            pressure_file.write_text(str(p + 1))
            return False, 0.0
        try: p = int(pressure_file.read_text().strip())
        except Exception: p = 0
        pressure_file.write_text("0")
        last_file.write_text(str(now))
        # Busy voices play softer, not louder: each hit the rate limit
        # swallowed takes 0.5 dB off the next one, down to -3 dB.
        pressure_db = -min(3.0, 0.5 * p)
        return True, pressure_db

def play(sample_path, gain_linear, shift_semitones=0, delay_s=0.0,
          rate_jitter=False, echo=None):
    """Launch a detached play via the cross-platform backend (audio.play).
    `shift_semitones` triggers a playback-rate shift (afplay's -r on macOS,
    the equivalent on other players) so steered notes land on the requested
    pitch even when the nearest sampled pitch is off. `delay_s` (used by
    quantization) defers playback via a detached sleep-trampoline so the hook
    returns immediately and the play lands on the next grid boundary.
    `rate_jitter` adds ±0.4% (≈±7 cents) of pitch wobble — below conscious
    pitch perception, but the ear reads it as 'this is alive' rather than
    'mechanical recall'. Opt-in per voice via preset.json `rate_jitter: true`.
    NEVER enable on bell/bowl/pad/bloom/sparkle/drone — sustained voices accumulate
    audible drift, and chord-based voices beat against each other.

    `echo` is an optional dict {ms, feedback, count} that spawns N additional
    afplay copies at decreasing gain spaced by `ms` — gives a feedback-delay
    feel at trigger time WITHOUT re-rendering. Per-event-mapping, so different
    alert types (Stop, SubagentStop, Notification) can have different echoes."""
    # All afplay/-r/-v/sh-trampoline/echo mechanics now live in audio.py so
    # the same call works on macOS, Linux, and Windows. The musical math
    # (rate from semitones, jitter, gain clamp, echo decay) is unchanged —
    # audio.play() reproduces it exactly, and on macOS emits the identical
    # afplay argv this function used to build. Recording capture (when a
    # `claudio record` window is open) lives in audio._spawn_one, so every
    # tag="note" play — hook events, jukebox, and session replay — is mixed
    # into the clip, just as it was when this function did the spawning.
    gain_linear = room_state.note_gain(sample_path, gain_linear)
    audio.play(sample_path, gain_linear, shift_semitones=shift_semitones,
               delay_s=delay_s, rate_jitter=rate_jitter, echo=echo)

def trigger(preset_name, preset, voice, quant_override=None,
             scale_override_pcs=None, scale_override_roots=None,
             event_effect=None, gain_scale=1.0, extra_delay_s=0.0, answer_to=None,
             transpose=0, steer=None, rate_limit=True):
    """Play one note. Returns the MIDI pitch played when the sample is pitched
    (named NN_m<midi>.wav), else None. `answer_to` (a MIDI pitch) nudges this
    note by up to 2 semitones onto a third or fifth above it, so a tool's end
    sound resolves its start sound; `extra_delay_s` spaces the pair.
    `transpose` (semitones) is the session's room-seat offset. `rate_limit`
    False skips the per-voice MIOI (a multi-note figure such as a page)."""
    if voice is None: return
    voices = preset.get("voices", {})
    cfg = voices.get(voice)
    if cfg is None:
        log(f"unknown voice '{voice}' in preset {preset_name}")
        return
    if rate_limit:
        ok, pressure_db = check_mioi(preset_name, voice, cfg.get("mioi", 0.5))
        if not ok: return
    else:
        pressure_db = 0.0
    iw = _normalize_weights(preset.get("interval_weights"))
    pr = preset.get("phrase_roots")
    # Tonal-overlay opt-in: voice has tonal_anchor_midi and preset has scale_pitches.
    # Lets noise-burst voices (wood/bird/mokugyo) land on key.
    scale = preset.get("scale_pitches") if cfg.get("tonal_anchor_midi") is not None else None
    anchor = cfg.get("tonal_anchor_midi")
    trange = cfg.get("tonal_range", 12)
    sample, shift = melodic_pick(
        preset_name, voice, cfg.get("dir", voice),
        interval_weights=iw,
        phrase_roots=pr,
        scale_pitches=scale,
        tonal_anchor=anchor,
        tonal_range=trange,
        scale_override_pcs=scale_override_pcs,
        scale_override_roots=scale_override_roots,
        steer=steer,
    )
    if sample is None: return
    gcfg = read_config()     # global config; `cfg` stays the voice's own settings
    master = room_state.master(preset, gcfg)
    # Live root transpose (mic-jam, `claudio root`, conductor) folds into every
    # note's shift so the whole room re-keys with no re-render.
    # Key and seat offsets stack; fold them to -6..+5 (same pitch class) so a
    # sample is never stretched by more than a tritone.
    import conductor
    offset = conductor.fold_offset(room_state.root_offset(gcfg) + int(transpose or 0))
    shift += offset
    base_lin = (float(cfg.get("gain", 0.5)) * master * float(gain_scale)
                * room_state.NOTE_MAKEUP)
    pressure_lin = 10 ** (pressure_db / 20.0)
    delay = quant_mod.quant_delay_for(quant_override if quant_override is not None
                                     else room_state.quant(preset))
    rate_jitter = bool(cfg.get("rate_jitter", False))
    # Per-event-mapping echo (delay): events block in preset.json may carry
    # an `effect.delay` dict like {ms: 320, feedback: 0.30, count: 3}.
    # Applied at trigger time so the same voice can have different feels for
    # different alerts (e.g. Stop with long echo, PreToolUse with none).
    echo = None
    if event_effect and isinstance(event_effect, dict):
        d = event_effect.get("delay")
        if isinstance(d, dict):
            echo = d
    # Per-VOICE delay fallback: a voice may carry its own `delay` dict
    # ({ms, feedback, count}) in preset.json, applied live at playback (no
    # re-render). An event-mapping echo, if present, takes precedence so a
    # voice can still feel different per alert.
    if echo is None:
        vd = cfg.get("delay")
        if isinstance(vd, dict):
            echo = vd
    m = _MIDI_PATTERN.search(str(sample))
    played = int(m.group(1)) + shift if m else None
    if played is not None and answer_to is not None:
        pool = scale_override_pcs or [int(p) % 12 for p in (preset.get("scale_pitches") or [])]
        allowed = {(int(pc) + offset) % 12 for pc in pool} or None
        nudge = answer_nudge(played, int(answer_to), allowed=allowed)
        shift += nudge
        played += nudge
    play(sample, base_lin * pressure_lin, shift_semitones=shift,
         delay_s=delay + max(0.0, float(extra_delay_s)),
         rate_jitter=rate_jitter, echo=echo)
    return played

ANSWER_INTERVALS = (4, 7, 3, 9, 8)   # thirds, fifth, sixths above the call

def answer_nudge(note, call, max_move=2, allowed=None):
    """Smallest shift (|shift| <= max_move) that puts `note` a consonant
    interval above `call` (mod octave) and keeps it on a pitch class in
    `allowed` (the live pool); 0 if none is close."""
    best = None
    for iv in ANSWER_INTERVALS:
        for d in range(-max_move, max_move + 1):
            if (note + d - call - iv) % 12:
                continue
            if allowed is not None and (note + d) % 12 not in allowed:
                continue
            if best is None or abs(d) < abs(best):
                best = d
    return best or 0

# ---------- event mapping ----------

is_failure = hook_adapter.is_failure   # back-compat alias

def mapping_event_name(event_name):
    """Reuse the existing PostToolUse mapping for Claude's failure event.

    Current Claude Code emits PostToolUse only after success and emits
    PostToolUseFailure separately.  Presets predate that split and already
    carry an ``on_failure`` override under PostToolUse, so preserve the preset
    format while accepting the current hook surface.
    """
    return music.mapping_event_name(event_name)

def resolve_voice(preset, span, payload=None):
    """Pick the voice a span plays. ``span`` is a ``spans.SpanEvent``; the
    legacy ``(preset, hook_event_name, payload)`` form is adapted first."""
    if not isinstance(span, spans.SpanEvent):
        span = hook_adapter.to_span(dict(payload or {}, hook_event_name=span))
    slot = spans.slot(span)
    events = preset.get("events", {})
    spec = hook_events.event_spec(events, mapping_event_name(slot))
    if not spec:
        return None
    if (span.failed or slot == "PostToolUseFailure") and mapping_event_name(slot) == "PostToolUse":
        return spec.get("on_failure") or spec.get("default")
    by_tool = spec.get("by_tool") or {}
    runtime_tool, tool = span.runtime_tool, span.tool
    if runtime_tool and runtime_tool in by_tool:
        return by_tool[runtime_tool]
    if tool and tool in by_tool:
        return by_tool[tool]
    return spec.get("default")

# ---------- main handler ----------

def handle(payload):
    """Hook entry point: adapt an agent hook payload, then play it."""
    handle_span(hook_adapter.to_span(payload))

def handle_span(span, extra_delay_s=0.0, answer_to=None):
    """Play one normalized event. Every adapter ends here."""
    event = spans.label(span)
    slot = spans.slot(span)
    tool = span.tool
    session = span.session
    cwd = span.cwd

    # Global mute — short-circuit before any work (audio.play gates it too).
    if room_state.muted():
        return

    preset_name, source = resolve_preset(session, cwd, span)
    preset = load_preset(preset_name)
    orch = orchestra.current
    role = None
    if orch is not None:
        orch.observe(session, ranked=source == "room")
        role = orch.role(session) if source == "room" else None
    update_session_record(session, cwd, event, preset_name, source, role)

    if preset is None:
        log(f"no preset loaded ({preset_name}); silent")
        return

    # Render-on-demand: a preset's samples are generated, not shipped (esp. when
    # a fresh install). The first time we'd play a preset that
    # has none, kick a one-time detached render and stay silent this round — the
    # next events play once it lands. Covers every path (preset switch, pin,
    # rule, default), not just the active preset at SessionStart.
    if not ensure_rendered(preset_name):
        log(f"[{preset_name}] no samples yet — started a background render; silent this round")
        return

    log(f"[{preset_name}/{source}] event={event} tool={tool} session={session[:8]}"
        + (f" role={role}" if role else "")
        + (f" gap=+{extra_delay_s:.2f}s" if extra_delay_s else "")
        + (f" answers={answer_to}" if answer_to is not None else ""))
    try:
        (STATE / "heartbeat").write_text(str(time.time()))
    except Exception:
        pass
    # Per-event activity marker — lets the TUI show a growing dot when each
    # event TYPE fires (mirrors the per-voice last-<voice>.txt). Written on
    # every handled event, even if it maps to silence, so unmapped events
    # still light up and can be mapped.
    activity_event = mapping_event_name(event)
    try:
        _ed = STATE / preset_name
        _ed.mkdir(parents=True, exist_ok=True)
        (_ed / f"evt-{activity_event}.txt").write_text(str(time.time()))
        # Frequency counter: append one byte so the file SIZE == fire count.
        # O_APPEND of a single byte is atomic, so concurrent hook processes
        # never clobber each other (a read-modify-write counts.json would).
        with (_ed / f"cnt-{activity_event}.bin").open("ab") as _cf:
            _cf.write(b"\x01")
    except Exception:
        pass

    # Always-on session score: a compact symbolic timeline of this session, so
    # you can replay your whole workflow through any preset, spot the heavy
    # traffic, and share a few-KB file instead of a WAV. (Audio capture for the
    # WAV path stays separate, in play() → events.jsonl.)
    _timeline_log(session, event, tool, span.failed)

    # Per-session scale override: lets the user pin a different scale (e.g.
    # A_lydian when the active preset is meadow) for one session without
    # forking the whole preset. Filters pitched bag, overrides phrase_roots
    # and scale_pitches. Resolution: session pin > config-wide > none.
    # Harmony: the live chord (progression or conductor) supersedes a scale
    # override (session pin > config); None leaves the preset's own scale.
    override_pcs, override_roots = room_state.harmony(session)

    # Per-event effect block: preset.json events.<name> may carry an
    # `effect: {delay: {ms, feedback, count}}` block, applied at trigger time.
    spec = hook_events.event_spec(preset.get("events", {}), mapping_event_name(slot)) or {}
    event_effect = spec.get("effect") if isinstance(spec, dict) else None

    voice = resolve_voice(preset, span)
    import conductor
    steer = conductor.current.steer(span) if conductor.current is not None else None
    steer = None if answer_to is not None else steer
    gain = event_gain(mapping_event_name(slot))
    part = _orchestrate(orch, role, span, steer) if role else orchestra.KIT
    if part is None:
        return None                     # this role rests on this event
    if part is not orchestra.KIT:
        preset_name, preset, voice, steer = part
        event_effect, answer_to = None, None
    if role:
        gain *= orchestra.level(role, orch.intensity()) * orchestra.phrase_gain(steer)
    played = trigger(preset_name, preset, voice,
            scale_override_pcs=override_pcs,
            scale_override_roots=override_roots,
            event_effect=event_effect,
            gain_scale=gain,
            extra_delay_s=extra_delay_s, answer_to=answer_to,
            transpose=session_transpose(session, source),
            steer=steer)
    if role == "lead" and played is not None and part is orchestra.KIT:
        orch.heard_lead(played - conductor.fold_offset(room_state.root_offset()))
    return played


_ROLE_CACHE = {}    # preset name -> (events key, roles)


def _voice_range(preset_name, preset, voice):
    vcfg = (preset.get("voices") or {}).get(voice) or {}
    mids = [m for m in (_parse_midi(p.name) for p in
                        list_samples(preset_name, vcfg.get("dir", voice))) if m is not None]
    return (min(mids), max(mids)) if mids else None


def preset_roles(preset_name, preset):
    """orchestra.voice_roles for one preset, memoized per process."""
    key = json.dumps(preset.get("events"), sort_keys=True)
    hit = _ROLE_CACHE.get(preset_name)
    if hit and hit[0] == key:
        return hit[1]
    events = preset.get("events", {})
    defaults = {}
    for slot in ("PreToolUse", "PostToolUse", "Stop"):
        spec = hook_events.event_spec(events, slot)
        defaults[slot] = spec.get("default") if isinstance(spec, dict) else spec
    ranges = {v: _voice_range(preset_name, preset, v) for v in (preset.get("voices") or {})}
    roles = orchestra.voice_roles(defaults, ranges)
    _ROLE_CACHE[preset_name] = (key, roles)
    return roles


def _room_ensemble():
    """[(preset name, preset, roles)] for the room's ensemble, rendered ones only."""
    names = (load_sessions().get("room") or {}).get("ensemble") or []
    out = []
    for name in names[:4]:
        p = load_preset(name)
        if p is not None and ensure_rendered(name):
            out.append((name, p, preset_roles(name, p)))
    return out


def _orchestrate(orch, role, span, steer):
    """What `role` plays for `span`: orchestra.KIT (the lead kit's own
    mapping, untouched), None (rest), or (preset name, preset, voice, steer)."""
    ens = _room_ensemble()
    choice = orchestra.plan(role, mapping_event_name(spans.slot(span)), orch.intensity(),
                            [(n, r) for n, _, r in ens])
    if choice is None or choice is orchestra.KIT:
        return choice
    name, voice, kind = choice
    preset = next(p for n, p, _ in ens if n == name)
    if not voice or voice not in (preset.get("voices") or {}):
        return orchestra.KIT
    if kind == "harmony":
        ref = orch.lead_ref(span.session)
        steer = ("harmony", ref) if ref is not None else None
    elif kind == "root":
        cadence = spans.slot(span) in orchestra.CADENCE_SLOTS
        steer = ("root", False) if cadence else ("root", orch.flip(span.session))
    elif kind == "cadence":
        steer = steer if steer and steer[0] == "cadence" else None
    else:
        steer = None
    return name, preset, voice, steer

def event_gain(event_name, cfg=None):
    """Global per-event loudness multiplier from config "event_gain", e.g.
    {"PreToolUse": 2.0}. Applies across presets; clamped to 0..4."""
    table = (cfg if cfg is not None else read_config()).get("event_gain") or {}
    import conductor
    try:
        if isinstance(table, dict) and event_name in table:
            return max(0.0, min(4.0, float(table[event_name])))
    except (TypeError, ValueError):
        pass
    return conductor.event_loudness(event_name)

def play_echo(span, gain_scale):
    """Quiet replay of a session's last event while it is still working (see
    working.py). Same preset and voice as the real event, scaled down, with no
    session-record, counter or timeline side effects: an echo is not activity."""
    if room_state.muted():
        return
    preset_name, source = resolve_preset(span.session, span.cwd, span)
    preset = load_preset(preset_name)
    if preset is None or not ensure_rendered(preset_name):
        return
    voice = resolve_voice(preset, span)
    orch = orchestra.current if source == "room" else None
    role = orch.role(span.session) if orch is not None else None
    if role and role != "lead":
        part = _orchestrate(orch, role, span, None)
        if part is None:
            return
        if part is not orchestra.KIT:
            preset_name, preset, voice, _ = part
        gain_scale *= orchestra.level(role, orch.intensity())
    pcs, roots = room_state.harmony(span.session)
    log(f"[{preset_name}/echo] event={spans.label(span)} session={span.session[:8]} gain={gain_scale:.2f}")
    trigger(preset_name, preset, voice,
            scale_override_pcs=pcs, scale_override_roots=roots,
            gain_scale=gain_scale * event_gain(mapping_event_name(spans.slot(span))),
            transpose=session_transpose(span.session, source))

PAGE_NOTE_S = 0.16      # spacing of the page figure's notes
PAGE_SPAN = 15          # semitones a pitched alert voice needs to carry a figure


def play_page(span, gain_scale, waiting=1):
    """Page the operator: a session is waiting on you. Plays the room's alert
    voice (the Notification mapping of the session's preset; the lead kit in
    a room) as a short rising figure over the live chord, plus a fourth note
    when more than one session waits. Not activity: no session records,
    counters or timeline."""
    if room_state.muted():
        return
    preset_name, source = resolve_preset(span.session, span.cwd, span)
    preset = load_preset(preset_name)
    if preset is None or not ensure_rendered(preset_name):
        return
    alert = spans.SpanEvent(name="Notification", attributes={
        spans.EVENT_ATTR: "Notification", "gen_ai.conversation.id": span.session})
    voice = resolve_voice(preset, alert)
    # The figure spans a ninth. An unpitched or narrow alert voice cannot
    # carry it, so the preset's melody voice asks instead.
    rng = _voice_range(preset_name, preset, voice) if voice else None
    if not rng or rng[1] - rng[0] < PAGE_SPAN:
        voice = preset_roles(preset_name, preset).get("melody") or voice
    if not voice:
        return
    pcs, roots = room_state.harmony(span.session)
    gain = gain_scale * event_gain("Notification")
    notes = 4 if waiting > 1 else 3
    log(f"[{preset_name}/page] session={span.session[:8]} waiting={waiting} gain={gain:.2f}")
    for i in range(notes):
        trigger(preset_name, preset, voice,
                scale_override_pcs=pcs, scale_override_roots=roots,
                gain_scale=gain * (0.9 if i == 0 else 1.0),
                extra_delay_s=i * PAGE_NOTE_S,
                transpose=session_transpose(span.session, source),
                steer=("page", i), rate_limit=False)


def main():
    import paths as _paths
    _paths.startup()
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except Exception as e:
        log(f"json parse error: {e} ({len(raw)} bytes; payload not logged: it can hold prompts and paths)")
        payload = None
    if payload is not None:
        try: handle(payload)
        except Exception as e: log(f"handle error: {e}")
    # Codex Stop hooks and Gemini hooks expect JSON when a command exits 0.
    # An empty object means "observed successfully; do not steer the agent"
    # and is also a valid no-op response for Claude Code.
    sys.stdout.write("{}\n")
    return 0

if __name__ == "__main__":
    sys.exit(main())
