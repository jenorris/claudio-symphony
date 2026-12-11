# Plan: a more sophisticated bed melody

Status: rev 2. Steps 1-4 implemented (uncommitted); step 4 awaiting a listen. Step 1 skipped the optional bar-7 suspension. Scope: the bed's song melody (`bed.song_melody`) as played by the cafe, lofi and village styles. Ambient and pulse have no song melody and are out of scope.

## Goal

The melody should sound composed, not generated: longer spans before it rests or resolves, and development as it repeats, while staying learnable (one tune per day part per day, `melody_seed`).

## Where it stands today

- `song_melody(song, key_pc, seed, kind)` (`bed.py:507`) returns `[(8th index 0..127, MIDI, length in 8ths)]` for a 16-bar AABA song (`SONG_FORM`, `song_labels`, `bed.py:392-450`). Every onset sits on the 8th grid.
- Form: A1 = motif, motif a step lower (sequence), a freer bar, then a cadence (`bed.py:556-567`). A2 = A1's first three bars plus a "closed" cadence. B = a sparser, higher contrast. A3 = an exact copy of A2.
- Every phrase ends on a long note (5-6 eighths, `bed.py:565-566`), so the tune rests every 4 bars. This, more than the cadence pitch, is why it sounds square.
- Cadences per progression (verified over 20 seeds):
  - No A section ends on the tonic chord: pop ends on D (IV), doo_wop on E (V), canon on D-E, lofi on F#m (vi).
  - lofi progression (lofi style, and cafe on lofi days): over F#m, "open" (the minor 3rd) and "closed" (key_pc, in the chord) both pick A, so A1 and A2 are pitch-identical in 20/20 seeds. The A section's real harmonic home is bar 3 (A); bar 4 is a turnaround.
  - pop: A1 and A2 differ in 20/20 seeds.
- Pools (`_melody_pool`, `bed.py:498-503`): village = key major pentatonic; cafe = the chord's lofi colour tones; lofi = chord tones + 9th. For cafe and lofi one pool step is about a third, not a neighbour tone.
- Call sites and clocks:
  - village `bed.py:970`: `at8` is swung (off-8ths late by `sw = 0.53`, `bed.py:946-949`), lead per family, duration floor 0.35 s.
  - cafe `bed.py:1072`: `at8` straight, `CAFE["lead"]` (flute/vibes/ep), duration floor 0.5 s.
  - lofi `bed.py:905`: `at(bar, step8 * 2)`; `_swung` only moves odd 16ths (`bed.py:774-779`), so the melody itself is not swung. Duration floor 0.8 s.
  - Each `at`/`at8` call draws fresh humanize jitter.
- Placement: `_place` (`bed.py:599-607`) and the SoundFont collector (`pos % len(buf)`, `soundfont.py:135,190`) both wrap, so a note before frame 0 lands at the loop end.
- `_pluck` (`bed.py:610-621`) has no release: a very short note ends near full level and clicks.
- SoundFont: a re-struck pitch on the same channel is cut by the earlier note's note-off if that lands later (`soundfont.py:143-147`).
- Coupling: only the three callers above use `song_melody`; the stem cache is in-memory and keyed by `(family, layer, song, bpm, ...)` with the seed in the render RNG (`bed.py:1497`). `bed.py:1722` reads only `SONG_FORM`.

## Constraints

- Determinism: same seed, same melody and ornaments, all day.
- Seamless loops: the 16-bar stem must still loop with no click at the seam.
- Strong-beat onsets (8th index % 4 == 0) stay chord tones of the chord sounding there. A note tied over a strong beat (no new onset) is allowed to be a non-chord tone (a suspension).
- Pitch stays inside each style's `lo..hi`. Main notes stay in each style's pool; ornaments may use the key's diatonic scale.
- Cost: stem length, render time and the stem cache (`CACHE_STEMS = 16`, 5-9 MB per 16-bar stem) do not grow.
- No new config surface unless the result needs a knob.

## Step 1 - 8-bar periods and cadence rules (ship alone, then listen)

1. **Keep A1's bar 4 moving.** Replace A1's long cadence note with a moving bar (the bar's cell, no note longer than 2 eighths) that ends on a pickup into A2's downbeat. The first long rest is then bar 8: an 8-bar antecedent (A1) + consequent (A2) inside the same 16 bars.
2. **Cadence targets are chord-relative, per style.** For the last bar of an A section, pick from the bar's chord, in order: the chord's 3rd, its 5th, its root. Village filters to the pentatonic; cafe and lofi filter to their pool. The fallback is the nearest pool tone to the target.
3. **A2: the first real rest.** A2's bar 8 ends on a long note on the chord's 3rd or 5th (not the root), so it rests without sounding final. Optional suspension: tie the last note of bar 7 across into bar 8 when it is the 9th or 4th of bar 8's chord, resolving down a step on beat 2 or 3 of bar 8. The tie has no new onset on the downbeat, so the strong-beat rule holds.
4. **B leans back.** B's last bar (cell `(0, 4)`, `bed.py:575`) ends on the chord's 3rd or 5th, approached by step from above, never on the root. No leading tone (not a chord tone in the pop bridge's F#m, and not in the village pentatonic).
5. **A3 closes.** A3 equals A2 except its last bar, which ends on the most stable tone of bar 16's chord (root when key_pc is not in the chord, else key_pc), held long. This is the only resolution in the song.
6. **lofi progression:** because bar 4/8/16 is a vi turnaround, the "home" moment is bar 3/7/15 (A). For the lofi progression, put A2's and A3's long notes on bar 7 / bar 15 (on A's root or 3rd) and let bar 8 / bar 16 be a short pickup into the loop. Same for cafe on lofi days.
7. Deferred: a V -> I turnaround in bar 16 (changes the song every layer reads, `labels`, `melody_seed` and the conductor's chords), and a 32-bar form.

Tests (`tests/test_bed.py`):
- Rewrite `VillageTests.test_the_melody_is_a_song_in_aaba`: no note in A1's bar 4 longer than 2 eighths; A2 ends on a long note that is the 3rd or 5th of bar 8's chord; A3 equals A2 except its last bar; A3's last note is the bar-16 resting tone. `bars(0,3) == bars(4,7)` and `rhythm(0) == rhythm(1)` still hold.
- Add a lofi-progression test: the long notes land in bars 7 and 15.
- Add cafe sparkle and village motion to `test_seams_hold_for_whole_songs` (today it covers lofi motion only, `:138-144`).

## Step 2 - Grace notes (overlay only)

1. A pure function `ornaments(mel, song, key_pc, seed, kind)` returns grace notes as `(main 8th index, offset in ms (negative = before), MIDI, duration in ms, velocity scale)`. Offsets are in milliseconds, not fractions of an eighth (an eighth is 238-375 ms across tempi).
2. Neighbour tones come from the key's diatonic scale (`key_pc` major), one step above or below the main note; lofi uses a chromatic lower neighbour (a slide-in). Never above `hi` or below `lo`.
3. Timing: each call site computes the main note's frame once, places the main note there, and places the grace at that frame plus the ms offset. This keeps the same swing and jitter as the main note.
4. Sound: graces get their own duration (about 60-90 ms) and a damp (`damp_s`) so `_pluck` does not click; no duration floor for graces. On flute (attack ramp 60 ms) use about 110 ms graces, or skip graces.
5. Density by section: A1 none; A2 one or two; B at most one; A3 about one per bar. Per style: cafe and village medium, lofi low.
6. Seed: derived from the melody seed (`seed ^ crc32(b"ornament")`).

Tests: deterministic for a seed; every grace is one diatonic step (or one semitone for lofi) from its main note and inside `lo..hi`; each grace ends before its main note starts; A1 has none and A3 has at least as many as A2; the seam tests pass with graces on.

## Step 3 - Turns and mordents

These re-strike the main pitch, so they cannot be overlays. `ornaments()` also returns a replacement for the main note: the main note is shortened or split so no two notes of the same pitch overlap (on the additive path, summing at arbitrary phase; on the SoundFont, a late note-off cutting the re-strike). Turn: only on notes of 4 or more eighths, in the note's second half. Mordent: village only, at the attack. Tests: no two notes of the same pitch overlap in time.

## Step 4 - Syncopation (anticipations)

1. Applies identically to A1, A2 and A3 (so the A sections still match), not to B.
2. Candidates: a note on a strong beat preceded by an empty 8th. Move it one 8th early and extend it by one 8th. Skip it if the previous onset is adjacent (cells like `(0, 3, 4, 6)`), and never move index 0 (it would wrap to 127 and collide with A3's cadence).
3. An anticipated note must be a tone of the chord it moves into.
4. Never anticipate any cadence note from step 1.
5. Rates as starting values: village 0.25, cafe 0.15, lofi 0.2. Cafe already sits off the beat and has few strong-beat onsets (125 of 820 notes vs village's 320 of 1114), so it has the least to gain.
6. Tests to rewrite: `rhythm(0) == rhythm(1)` (`:438`) compares the motif ignoring anticipations, or the rule leaves bars 1-2 alone; `bars(0,3) == bars(4,7)` (`:433`) still holds because the rule applies identically; the cafe colour check (`:469`) checks an anticipated note against the next chord.

## Listening and checks (every step)

- Render a few seeds per style (cafe, lofi, village) and per progression (pop, doo_wop, lofi) to WAV before and after, into `~/Workbench/Outbox/claudio-melody/<step>/`, for A/B listening.
- Full test run: `python3 -m unittest discover -s tests -t .` (367 tests pass today).
- Restart the receiver to hear it live: `launchctl kickstart -k gui/$(id -u)/com.claudio-symphony.otel`.

## Order

1. Step 1 alone, then listen. Bundling it with ornaments would hide whether the cadence change worked.
2. Step 2 (grace notes only).
3. Step 3 (turns, mordents).
4. Step 4 (syncopation), mainly for village and lofi.

Main risks: graces masked by the cafe 6 kHz low-pass or the lofi tone stage; ornaments clashing with long-tail instruments (vibes, glock); lofi-progression cadence placement in bar 7/15 sounding early.

## Review log

- rev 1 -> rev 2 (Fable review, verified): problem restated per progression (lofi A1 = A2 in 20/20 seeds; no A section ends on I); cadence targets made chord-relative and inside pools; 8-bar periods via a moving A1 bar 4 added as the main step-1 change; turns and mordents split from overlays; ms offsets from the main note's frame (village is swung, lofi melody is not); grace duration and damp; syncopation collision, wrap and test rules; step order split; seam tests extended.
