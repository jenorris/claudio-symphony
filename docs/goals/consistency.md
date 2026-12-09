# Goal: one source of truth for what Claudio plays

Status: groundwork done (2026-12-09) · see Result · long-term goal below

## Long-term goal

Replace the installed CLI-and-browser setup with a native-feeling macOS app.
Mute is always one click away in the menu bar. The app has few settings, on
purpose, so there is little to fiddle with. The conductor makes the musical
choices: it is pleasant to listen to, follows explicit rules, and is abstract
enough to drive other players, not only Claudio's sample engine.

This is a hard fork. Upstream (rmtbb/claudio-symphony) gets no PRs from it.
We keep the **preset library** (`presets/`, samples, render scripts) and the
**musical procedures** (`music.py`, `conductor.py`, `tempo.py`, `rooms.py`,
`synth.py`, the voice and rate-limit rules in `event.py`). Everything else is
disposable, including the CLI, the web console, the TUI and the README.

### Settings the app keeps

Volume and mute, room, chords. Nothing else is user-facing: no per-voice or
sample tuning, and no visualizations. Everything else is a preset or a
conductor decision.

### Target stack (proposed; confirm with a spike)

A rewrite for brevity, with a portable engine and a thin native shell:

- **Engine in Rust**, as a library crate. It runs the OTLP/HTTP receiver, the
  conductor and an in-process mixer built on `kira`, which provides playback
  rate, gain tweens, mixer tracks and beat clocks for quantization. This
  replaces `audio.py`'s one-player-process-per-note model, the cause of most
  of the pid, orphan and stop bugs.
- **`claudiod`**: a headless daemon binary around the engine for Linux or
  servers. It uses `cpal` (CoreAudio, ALSA, PulseAudio), so there is no Mac
  lock-in.
- **Menu bar app in Tauri v2**: tray icon plus a small popover (volume, mute,
  room, chords) that embeds the engine. The same app runs on Linux and Windows
  trays.
- **Preset rendering stays in Python/numpy as an offline asset pipeline**
  (`presets/*/render.py` → WAVs + preset JSON). The engine only reads the
  rendered assets.

Trade-offs: Rust is wordier per line than Python. The brevity comes from
cutting features and dropping process juggling, not from the language. Rust
gives structure through its types and a Cargo workspace (engine / daemon /
app), not a Laravel-style framework. The alternative is Go, which is simpler
and very opinionated, but its audio libraries are thin for pitch-shifted,
mixed playback. A Swift app is the most native, but it is Mac-only.

## Why this comes first

The fork turned one-shot hook processes into a long-lived receiver with three
stateful actors (WorkTracker, Conductor, TempoTracker). Playback rules never
got an owner, so each code path re-derives them, and they disagree. Two mute
bugs were fixed this way, one path at a time (`48f326c`, `74dbbe5`). The
holistic review (2026-12-09) found more of the same kind.

The engine will be rewritten, so this goal fixes only what the rewrite keeps:
how each setting should sound, and the conductor's musical logic. Work that
cleans up code the rewrite deletes (the CLI/web control split, drone
ownership, rule storage, config writes) is out. The output of this goal is a
behaviour spec in the form of tests, plus a conductor ready to port.

## Outcome

- Every sound goes through one play function that applies every global
  setting (mute, master gain, root offset, scale, chord, quantize). The one
  exception is previews, which play through mute on purpose.
- A test matrix pins down what each setting does on each play path. Those
  tests become the acceptance spec for the Rust engine.
- The conductor's choices are explicit rules (input signal → musical move),
  written to its own overlay. They do not overwrite the user's config and
  can be tested without the sample engine.

## Scope

| # | Work | Fixes (review finding) | Evidence |
|---|------|------------------------|----------|
| 1 | One play gate in `event.py`: resolve room state once; `audio.play` is the last-resort mute gate; previews pass an explicit `preview=True` and play through mute. Add the setting × path test matrix | Mute ignored by jukebox/replay; echoes skip chord/scale; nudge ignores master gain; five master-gain copies (#1) | `midiplay.py` has no `muted` check; `master_gain` resolved in `event.py`, `webui.py:161`, `midiplay.py:358`, `cli.py`, `tune.py:158` |
| 2 | Conductor writes `conductor.json` as an overlay that the play gate merges; its decisions become a rule table (signal → move), with no direct calls to the sample engine | Conductor silently overwrites `root_offset`, scale, chord steps (#5) | `conductor.py:257-300` |

## Not in this goal

- The Rust engine and the menu-bar app (next goal)
- Cutting the settings list down (done in the rewrite)
- A shared control module, drone ownership, the web rule bug and config-write
  races (review #2, #3, #4, #6). The rewrite replaces this code. Fix one only
  if it causes real trouble before then
- Pid identity and locks (#7, #15), echo/jukebox rate-limit state (#9),
  session TTL vs pins (#10), receiver reload and robustness (#11, #12),
  docs and fork leftovers (#16)
- Upstream PRs

## Done when

- The matrix test plays every path (live event, echo, drone, nudge, jukebox,
  replay, preview) against every global setting and asserts the result:
  muted means silent, except previews.
- `rg` finds each global setting resolved in one place only.
- A user-set key survives a conductor section change.
- The conductor's rule table can be read and tested on its own, without the
  sample engine.
- All existing tests still pass; no audible change with default settings.

## Order

1 → 2. The conductor overlay merges through the play gate, so the gate comes
first. Each step is one commit with its tests.

## Result

- Step 1 (`957c0ff`): `room_state.py` resolves every setting; `audio.play` is
  the mute gate; previews play through mute. `tests/test_room_matrix.py` is
  the setting × path spec.
- Step 2: the conductor's decisions are rule tables in `conductor.py`
  (`EVENT_RULES`, `HARMONY_RULES`, `MOOD_RULES`, `SECTION_RULES`,
  `TEMPO_RULES`), run by `decide()` on plain signal dicts. It writes only
  `conductor-room.json`. Layers: defaults < conductor < `config.json`; a
  conducted key in `config.json` is held. Remove it to hand it back.
  The dominant hold now reaches other processes (the drone) through the
  overlay. On first start the receiver moves old conductor-written keys out
  of `config.json` into the overlay.
- Audible changes: echoes and replays follow the live chord; the drone and
  nudge follow the master slider; a held progression is never swapped for
  the dominant.

## Open questions (for the next goal)

- Spike: does `kira` handle Claudio's densest preset (overlapping reverb tails,
  live retune of the drone) without glitches, and does a Tauri tray popover
  feel native enough on macOS?
- What does "other players" mean for the conductor: other sample engines,
  MIDI out, or other apps?
