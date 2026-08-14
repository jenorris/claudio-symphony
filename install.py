#!/usr/bin/env python3
"""
Claudio Symphony — installer.

Run from a fresh clone:

    python3 install.py

This will:
  1. Verify dependencies (Python 3, numpy, and an audio player for your OS).
  2. Render samples for every preset under presets/.
  3. Write a starter config.json (preset=whittle, pop chord cycle on,
     drone 0.0) unless one already exists.
  4. Print the next steps (multi-agent hooks / start / tune).

Re-run any time to regenerate samples (existing samples are overwritten).
"""
import sys, subprocess, os, json
from pathlib import Path

HERE = Path(__file__).resolve().parent
PRESETS = HERE / "presets"
CONFIG = HERE / "config.json"

# Shipped defaults mirror the curator's working setup: whittle as the default
# preset (volume follows the preset), drone fully off, quant primed but
# disabled, and the pop chord cycle (A E F#m D) on. The dict itself lives in
# event.py (imported below, after the sys.path insert) so hooks, CLI, web,
# and installer can't drift. Users can `claudio reset` to restore this state.

def step(msg):
    print(f"\n→ {msg}")

def fatal(msg):
    print(f"\n✗ {msg}", file=sys.stderr)
    sys.exit(1)

step("Checking Python version")
if sys.version_info < (3, 9):
    fatal(f"Python 3.9+ required (you have {sys.version.split()[0]})")
print(f"  Python {sys.version.split()[0]} ✓")

step("Checking numpy")
try:
    import numpy as np
    print(f"  numpy {np.__version__} ✓")
except ImportError:
    fatal("numpy not installed. Try: pip install numpy")

step("Checking audio backend")
sys.path.insert(0, str(HERE))
import audio
ok, fatal_if_missing, msg = audio.install_check()
print("  " + msg)
if not ok:
    print("  ✗ No capable audio player found.")
    if audio.IS_LINUX:
        print("    Best:  sudo apt install ffmpeg     (Debian/Ubuntu)")
        print("           sudo dnf install ffmpeg     (Fedora; needs RPM Fusion)")
        print("           sudo pacman -S ffmpeg       (Arch)")
        print("    (pw-play / paplay are often already present and give volume;")
        print("     ffmpeg adds full pitch-shift quality via ffplay.)")
    elif audio.IS_WIN:
        print("    Best:  winget install -e --id Gyan.FFmpeg")
        print("    (Otherwise PowerShell MediaPlayer / winsound are used.)")
    elif audio.IS_MAC:
        print("    macOS ships afplay at /usr/bin/afplay — this should not happen.")
    if fatal_if_missing:
        sys.exit(1)
    print("    Samples will still render; audio plays once a backend is installed.")

step("Rendering presets")
preset_dirs = sorted(p for p in PRESETS.iterdir()
                     if (p / "render.py").exists())
if not preset_dirs:
    fatal(f"No presets found under {PRESETS}/")
for p in preset_dirs:
    print(f"  · {p.name} ...")
    r = subprocess.run([sys.executable, str(p / "render.py")],
                       cwd=str(p), capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stdout); print(r.stderr, file=sys.stderr)
        fatal(f"render failed for preset '{p.name}'")
    n_wavs = sum(1 for _ in (p / "samples").rglob("*.wav"))
    print(f"    {n_wavs} samples")

step("Writing starter config (only if config.json doesn't exist)")
if CONFIG.exists():
    print(f"  config.json already present — leaving it alone")
else:
    import event as event_mod
    CONFIG.write_text(json.dumps(event_mod.DEFAULT_CONFIG, indent=2) + "\n")
    print(f"  wrote {CONFIG.name} with preset={event_mod.DEFAULT_CONFIG['preset']}, "
          f"drone_gain={event_mod.DEFAULT_CONFIG['drone_gain']}, "
          f"chords=pop (A E F#m D)")

claudio = HERE / "bin" / ("claudio.cmd" if sys.platform.startswith("win") else "claudio")
print()
print("─" * 60)
print(" Done. Next steps:")
print("─" * 60)
print()
print("  Add hooks for detected agents (Claude Code, Codex, Gemini CLI):")
print(f"    {claudio} install")
print("  Or target one explicitly:")
print(f"    {claudio} install codex")
print()
print(f"  Start the drone (cathedral preset has a continuous bed):")
print(f"    {claudio} start")
print()
print(f"  Open the web console (tune everything, browse presets):")
print(f"    {claudio} web")
print()
print(f"  Or the terminal tuner:")
print(f"    {claudio} tune")
print()
print(f"  See all options:")
print(f"    {claudio}")
print()
