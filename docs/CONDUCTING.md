# Conducting: how the room plays

Roomtone turns agent activity into music without anyone driving it. This guide covers the parts that make the decisions: the **room** (which instruments), the **orchestra** (who plays which part), the **conductor** (harmony, motifs, form) and the **day part** (how the hour colours all three). It also covers **the bed** (the backing track under it all), **paging** (how the room asks for you) and the **gain chain** that sets how loud a note is.

Every decision lives in a small, pure, tested table in code. This page shows those tables, explains why they are tuned as they are, and gives the evidence behind the tuning.

| Module | Owns | Tests |
|---|---|---|
| [`rooms.py`](../rooms.py) | the family, today's ensemble, when the family changes | `tests/test_rooms.py` |
| [`orchestra.py`](../orchestra.py) | roles, the shared melody, swells | `tests/test_orchestra.py` |
| [`conductor.py`](../conductor.py) | motifs, cadences, tension, sections, tempo | `tests/test_conductor.py` |
| [`daypart.py`](../daypart.py) | time-of-day families, material, register, chord length | `tests/test_orchestra.py` |
| [`room_state.py`](../room_state.py) | one resolver for mute, volume, key, harmony | `tests/test_room_matrix.py` |
| [`bed.py`](../bed.py) | the backing bed: generated chord layers, the attention track, the streaming mixer | `tests/test_bed.py` |
| [`working.py`](../working.py) | echoes for ongoing work, when to nudge, paging when a session waits on you | `tests/test_working.py`, `tests/test_paging.py` |
| [`nudge.py`](../nudge.py) | the idle nudge: when every session has gone quiet, a swell of the preset's drone sample, alternating tonic and dominant if the quiet goes on | `tests/test_working.py` |
| [`event.py`](../event.py) | the play path: preset → voice → pitch → gain → player | across all suites |

## The path of one note

```mermaid
flowchart TD
    A["1 · OTLP span<br/>tool start, turn end, …"] --> B["2 · Receiver<br/>drop, sample, rate-limit"]
    B --> C["3 · Preset<br/>pin › rule › room"]
    C --> D{"4 · Orchestra<br/>session's role"}
    D -->|lead or alert| E["5a · Lead kit<br/>its own event map"]
    D -->|counter · bass · bells| F["5b · Role voice<br/>from the ensemble"]
    D -->|resting| X(["silence"])
    E --> G["6 · Pitch<br/>motif · cadence · harmony · walk"]
    F --> G
    G --> H["7 · Gain chain<br/>voice × master × event × role"]
    H --> I["8 · Mixer<br/>one player, one limiter"]
    K["Conductor tick<br/>every 2 s"] -.->|key, chords, grid| G
    T["Day part"] -.->|family| C
    T -.->|material, register| K
```

1. **Span.** An OTLP span or log record arrives as a `SpanEvent` with a slot: `PreToolUse`, `PostToolUse`, `Stop`, `UserPromptSubmit`, `Notification` and so on.
2. **Receiver.** Drop rules, sampling and a per-service token bucket keep bursts in check (`otlp_adapter.py`).
3. **Preset.** A session pin wins, then a matching rule, then the new-session mode. In `room` mode the session sits on the room's anchor preset.
4. **Orchestra.** Room sessions get a role by when they joined (see [The orchestra](#the-orchestra)).
5. **Voice.** The lead plays the anchor preset's own event map. The other roles play one voice taken from another preset in the ensemble, or rest.
6. **Pitch.** The conductor steers with a tool motif or a turn cadence. A role steers with harmony or a chord root. Otherwise the Markov walk picks a pitch. Every pitch stays on the live chord or scale.
7. **Gain.** Several multipliers combine into one linear level (see [The gain chain](#the-gain-chain)).
8. **Mixer.** In the receiver, a note is a voice in the bed's mixer (`notemix.py`): the sample at its gain, a semitone shift as a varispeed rate (like `afplay -r`), echo taps as later voices. Bed and notes share one player and one limiter (see [Notes on the mixer](#notes-on-the-mixer)). A hook process or a CLI audition still starts a player per note (`audio.py`).

## The room

A room is one **family** of similar presets. The day part chooses the family (see [The day](#the-day)). The family's installed presets, rotated so that today's **anchor** leads, form the **ensemble**:

| Family | Presets, in order |
|---|---|
| wood | whittle, sunbar, meadow, glow, thumbgrove |
| bells | chapelbright, peal, hum, glassbright, sunbronze, isleshine, daybreak |
| strings | courtly, courtyard, porchstrum, sunraga, shimmerwire, sunchamber |
| keys | lounge, tinewarm, velveteen, felt, junoglow |
| air | highland, clayround, choirloft, breeze |
| sparse | wisp, rainfall, droplet, firefly, paper, brook, toybox, koto |

- **Anchor.** The day of the year picks the anchor (`day % len(family)`), so the same family leads with a different instrument on different days.
- **When the family changes.** A new day part takes over only after `QUIET_SWITCH_S` (120 s) with no room events, so a change never lands mid-phrase. Back-to-back sessions keep the room as it is.
- **Next room.** The console's **Next room** button (`roomtone web`) opens the next family in `order` and holds it until the day part turns.
- **Overrides.** `rooms.json` in the config directory can replace `order`, `families` or `dayparts`, for example `{"dayparts": {"night": ["keys"]}}`.

> [!NOTE]
> Pinned sessions and rule-matched sessions keep their own preset. They are outside the band, but their events still count toward the room's intensity.

## The orchestra

Earlier versions of room mode gave every session a whole preset. This table records why that sounded random:

| Cause | Effect | Fix |
|---|---|---|
| Each session brought a whole kit of 10–16 voices | Three sessions meant three unrelated timbre sets | One ensemble, and a session adds one part |
| Each preset and voice kept its own melody state | Each session walked its own line, with no coordination | One lead line, and the other parts answer it |
| Seats were shifted +7 / −5 semitones | Seven-note presets clashed (E major's D♯ against A major's D), and the rate shift changed the timbre | No seat shifts. A role picks its register by voice |
| Voices have only 5–11 samples | A part steered to a sampled pitch could not reach chord tones between the samples | Harmony and root targets aim at any scale pitch and shift the nearest sample |

### Roles

A session counts as playing while it has had an event in the last `ACTIVE_S` (120 s). Players rank by when they joined. When the lead goes quiet, the next player moves up.

| Rank | Role | Voice | Plays | Rests |
|---|---|---|---|---|
| 1 | **lead** | anchor preset, full event map | everything, as a single session always has | never |
| 2 | **counter** | 2nd preset's melody voice | a third or sixth from the lead's latest note, voice-led from its own last note | tool starts while intensity < 0.4 |
| 3 | **bass** | first bass voice in the ensemble | chord root, then fifth, alternating; turn ends land on the root | tool starts |
| 4 | **bells** | 3rd preset's bell voice | chord tones; turn cadences | tool starts, and tool ends while intensity < 0.25 |
| 5+ | counter, bells, … | as above | as above | as above |

> [!IMPORTANT]
> Alerts and lifecycle events always play the lead kit, whatever the role: `PermissionRequest`, `Notification`, `PostToolUseFailure`, `SessionStart`, `SessionEnd`, `SubagentStop`, `PreCompact`. "The agent needs you" must sound the same whichever session asks.

**How voices map to roles.** `orchestra.voice_roles` reads each preset's own event map and its sample ranges:

| Role voice | Source |
|---|---|
| pulse | the `PreToolUse` default voice |
| melody | the `PostToolUse` default voice, if it is pitched; else the lowest pitched voice starting at MIDI 55 or above |
| bell | the `Stop` default voice |
| bass | the lowest pitched voice whose top sample is MIDI 64 or below |

The presets' registers already fit these roles. Examples from the rendered sample cache:

| Voice | MIDI range | Role |
|---|---|---|
| `sunbar/bass`, `lounge/bass`, `courtly/harp_bass` | 33–52 | bass |
| `sunbar/lead`, `whittle/dewspring` | 57–81 | melody |
| `courtly/harp_lead`, `lounge/lead` | 57–76 | melody |
| `lounge/chime`, `whittle/jewel_celeste` | 69–88 | bell |
| `whittle/felt_hush`, `courtly/muted_pizz` | unpitched | pulse |

### Harmony rules

| Part | Rule | Fallback |
|---|---|---|
| counter | a pool note a minor or major third, or a minor or major sixth, below the lead, within the octave below if possible | a fourth or fifth below when the scale has no third or sixth there (B in A pentatonic) |
| counter | answers each lead note **once**, if it is under 10 s old (`LEAD_FRESH_S`) | the free Markov walk in between, so it never repeats one pitch |
| bass | the chord root, then the chord's fifth, alternating per session | the lead voice in the root role when no preset has a bass voice |
| bells | the Markov walk on chord tones; cadences on turn ends | the lead kit when the voice is missing |

### Swells

**Intensity** is the room's event rate over the last 30 s: 40 events/min or more counts as 1. It is smoothed with a 4 s attack and a 25 s release, so the band swells quickly and settles slowly. Each role's level runs from its floor at intensity 0 to its ceiling at intensity 1:

| Role | Level at intensity 0 | Level at intensity 1 |
|---|---|---|
| lead | 0.85 | 1.0 |
| counter | 0.5 | 0.85 |
| bass | 0.55 | 0.85 |
| bells | 0.35 | 0.75 |

Within a tool motif, the level rises over the three notes: ×0.92, ×1.0, ×1.08.

### Evidence: a three-session simulation

These came from 3 interleaved sessions run through the real play path, with real samples, with playback captured instead of played (evening, keys family). The "before" runs fell on different chords than the "after" runs.

| Lead note | Counter answer | Interval |
|---|---|---|
| 69 (A) | 66 (F♯) | minor third below |
| 73 (C♯) | 69 (A) | major third below |
| 66 (F♯) | 57 (A) | major sixth below |
| 57 (A) | 66 (F♯) | major sixth above (the voice has nothing below) |

| Check | Before the fix | After the fix |
|---|---|---|
| Counter with the lead quiet | one pitch (73) eight times in a row | answers once, then walks: 66, 57, 73, 69, 61 … |
| Bass root and fifth | root only (E 40, 52 under E); the fifth, B, had no sample | root and fifth alternate (F♯ 42, C♯ 37 under F♯m), root on the turn end |
| Counter on tool starts, start of a burst (low intensity) | n/a | rests |
| Counter on tool starts, once intensity passes 0.4 | n/a | joins |

## The conductor

The conductor runs inside the receiver. It reads every event (the fast layer) and ticks every 2 s (the slow layer). It writes only its own overlay (`state/conductor-room.json`). A key you set in `config.json` is **held**, and the conductor never changes it. Every decision is a row in a rule table, so the rules can be read and tested without the sample engine.

### Fast layer: per event

| Table | Rule | Move |
|---|---|---|
| EVENT | a prompt opens on the chord root | cadence `open` |
| EVENT | a turn ends on the fifth while things are going wrong | cadence `half` |
| EVENT | a turn ends on the tonic | cadence `home` |
| EVENT | each tool walks its own motif | motif (tool, step, session degree, day-part register) |
| HARMONY | trouble holds the dominant (E) until the work resolves | chord override V |
| HARMONY | when it resolves, the room lands on the tonic for one chord | chord override I, then the progression restarts there |

**Motifs.** Each common tool owns a three-note shape over the scale. Under a bare chord it walks a five-note scale so the shape survives: the A major pentatonic when the chord belongs to A major, else the A minor pentatonic (so Am, F, C and G never meet a C♯ or an F♯). Repeat calls sequence the shape a step higher, then return. Each **session** starts the shape on its own scale degree (0–4, from a hash of its id), so two sessions on one instrument still sound distinct while the tool stays recognisable. The **day part** leans the whole motif up or down by a sixth of the pool.

| Tool | Shape (pool steps) |
|---|---|
| Bash, Shell | 0 1 2 |
| Read | 2 1 0 |
| Edit | 0 2 1 |
| Write, MultiEdit | 0 −1 1 |
| Grep | 0 2 4 |
| Glob | 0 1 −1 |
| Agent, Task | 0 −2 −1 |
| WebFetch, WebSearch | 0 1 3 |
| any other tool | one of the above, by hash |

**Tension.** A failure adds 0.3, a success removes 0.05, and tension halves every 90 s on its own. At 0.5 or above the room holds the dominant. A clean turn end clears whatever tension is left below that.

### Slow layer: per section

A **section** lasts tens of minutes. One starts when any of these happens:

| Trigger | Condition |
|---|---|
| work returns after a quiet spell | ≥ 180 s quiet, and the section is ≥ 600 s old |
| the day part turns | at a calm turn end |
| a long stretch ends | at a calm turn end, after ≥ 1200 s of active time |

Each section picks a mood, a key and material:

| Mood | When | Key (root offset from A) | Material |
|---|---|---|---|
| dark | tension ≥ 0.4 | A (0), turned to A minor: the parallel minor on the same tonic | the Andalusian progression (Am G F E); Aeolian, Dorian or minor pentatonic |
| bright | tension < 0.1 and no failures | orbit I, V, I, IV (0, −5, 0, +5) | the day part's |
| neutral | otherwise | orbit I, V, I, IV | the day part's |

Every third section is **modal**: the chords drop out for a scale. With two or more sessions playing, only pentatonic scales are allowed, so the stacked lines stay consonant.

### Tempo and grid

| Rule | Move |
|---|---|
| chords follow the tempo only when there is a groove (≥ 0.45) | 4 bars at the live BPM × the day part's chord factor, at the octave nearest the current length |
| without a groove for 30 s, chords settle | 12 s × the day part's chord factor (4–24 s) |
| a steady groove tightens the grid | eighths, after the grid has held for ≥ 60 s |
| a ragged groove (≤ 0.30) loosens the grid | quarters, after the grid has held for ≥ 60 s |

A new chord length starts only at a chord boundary, so no chord is cut short.

## The day

The day follows an arousal arc: brighter modes, a higher register and faster harmonic rhythm in the morning; minor-leaning modes, a lower register and slower chords at night. The music-psychology literature on emotion and musical structure (for example the Gabrielsson & Lindström review) supports the broad strokes: major mode, higher pitch and faster tempo tend to be heard as brighter and more active, minor mode, lower pitch and slower tempo as calmer or sadder. The choice of individual modes (Lydian in the morning, Dorian in the evening) is a design choice, not a finding from that research.

| Part | Starts (sun) | Families | Progressions | Scales | Register | Chord length |
|---|---|---|---|---|---|---|
| morning | sunrise | bells, air | canon, pop | Lydian, major, pentatonic | +1 | ×1.0 |
| midday | 1 h before solar noon | wood, strings | pop, doo-wop | pentatonic, major | 0 | ×0.85 |
| afternoon | 2 h after solar noon | strings, keys | doo-wop, lofi | Dorian, pentatonic, yo | 0 | ×1.0 |
| evening | 1 h before sunset (golden hour) | keys, air | lofi, doo-wop | Dorian, yo, pentatonic | −1 | ×1.35 |
| night | 3 h after sunset, between 21:00 and 23:30 | sparse, keys | lofi | minor pentatonic, yo, Dorian | −1 | ×1.6 |

### Following the sun

The parts follow the sun, so the music turns with the light and with the seasons. Sunrise, solar noon and sunset are computed on the machine (the NOAA solar equations) for your location, and nothing is looked up online. The location is `daylight.lat` and `daylight.lon` in `config.json` if set, else the reference city of the system time zone, read from `/usr/share/zoneinfo/zone.tab` (for `America/New_York`, New York City).

How the schedule shifts through the year (New York, local time):

| Date | Sunrise | Sunset | Morning | Midday | Afternoon | Evening | Night |
|---|---|---|---|---|---|---|---|
| 10 Dec | 07:08 | 16:28 | 07:08 | 10:48 | 13:48 | 15:28 | 21:00 |
| 20 Mar | 07:01 | 19:06 | 07:01 | 12:04 | 15:04 | 18:06 | 22:06 |
| 21 Jun | 05:24 | 20:30 | 05:24 | 11:57 | 14:57 | 19:30 | 23:30 |

The computed times match published sunrise and sunset tables for New York within 3 minutes (tested). If the sun gives no usable day (polar day or night), if no location is known, or with `daylight.mode` set to `clock`, the parts fall back to fixed hours: morning 06, midday 11, afternoon 14, evening 18, night 22.

| Command | Effect |
|---|---|
| `roomtone daylight` | today's sunrise, noon and sunset, when each part starts, and the bed style it plays |
| `roomtone daylight 51.5 -0.13` | use your own location (latitude, longitude) |
| `roomtone daylight zone` | forget it and use the time zone's city again |
| `roomtone daylight clock` / `sun` | fixed hours, or back to the sun |

The receiver re-reads these settings within a minute. The room's family, the conductor's material, register and chord length, and the bed's styles and tempos all follow the same parts.

> [!TIP]
> Failures still darken the music at any hour: a dark mood replaces the day part's material with the dark lists until the work recovers.

## The bed

The bed is an always-playing backing track: agent events are accents, and the bed is the room they happen in. It is generated, not sampled, and it follows the same harmony as the notes: the conductor's progression, its dominant hold and the room key. It is **off by default**: `roomtone bed on` starts it, `roomtone bed off` stops it, and the receiver picks either up within a second.

```mermaid
flowchart LR
    S["Attention signals<br/>intensity · quiet · waiting · tension"] --> L["Layer levels<br/>bed.levels"]
    D["Day blend<br/>daypart.blend"] --> K["Decks<br/>one family per part"]
    C["Live chord<br/>progression · key"] --> R["Stem renders<br/>per family × layer × chord"]
    R --> K
    L --> M["Mixer<br/>46 ms blocks"]
    K --> M
    W["Weather (optional)<br/>rain · snow · temperature"] --> M
    M --> P["One SoX player"]
```

### The song

The bed plays a **16-bar song in AABA form**, and the loop is the whole song, so the harmony moves inside it the way a game's area theme does. A is the day's progression, one chord per bar (two per bar for the eight-chord canon); B is a bridge that moves off the chord A ended on and closes on the chord a fifth above A's first chord, so the return to A falls by a fifth:

| Progression | A (bars 1–4, 5–8, 13–16) | B (bars 9–12) |
|---|---|---|
| pop | A · E · F♯m · D | F♯m · C♯m · D · E |
| doo-wop | A · F♯m · D · E | D · E · C♯m · E |
| lofi | Bm · E · A · F♯m | D · E · C♯m · F♯m |
| canon | A E · F♯m C♯m · D A · D E | D · C♯m · Bm · E |
| andalusian | Am · G · F · E | C · G · Dm · E |

| Style | Progressions (the day of the year picks one) |
|---|---|
| lofi | lofi |
| cafe | lofi, doo-wop |
| village | pop, doo-wop, canon |
| ambient, pulse | the day part's (`daypart.PROFILES`) |

A progression you hold yourself (`roomtone chords …`) becomes A, with its bridge. In a dark section every style plays the conductor's minor progression (the Andalusian) instead of its own. Everything sounds in the room key, so a key change re-renders the song a few steps up or down. While the conductor holds the dominant (or lands on the tonic), the bed crossfades to four bars of that chord and back; in a minor progression the tonic it lands on is Am, not A major.

**The notes follow the bed's bar lines.** While the bed plays, `room_state.chord` takes the chord from the bed's own clock (`Bed.label_at`), allowing for the 0.74 s the mixer runs ahead of the speakers. Every voice note, harmony and page lands in the bar it sounds in. When the bed is off or muted, the conductor's timed progression takes over as before.

**The melody is a song too** (`song_melody`, in village, cafe and lofi). The four sections are A, A′, B and A″, phrased as two 8-bar periods so the tune breathes twice, not four times. Each A section states a one-bar motif, repeats it a step lower over the next chord (a sequence), and moves more freely for a bar:

| Section | Last bar |
|---|---|
| A | keeps moving in short notes into a pickup to A′, with no rest |
| A′ | the first rest: a long note on the chord's 5th or 3rd (never its root or the tonic), a pause that is not an ending |
| B | sparser and higher; its last note leans back toward A (the chord's 3rd or 5th) |
| A″ | A′ again, but the long note lands on the tonic when the closing chord contains it (else on the chord's root) |

When a section's last bar changes chord at mid-bar, the long note stops at the change and a last note takes a tone of the new chord, so no note is held across a harmony it does not belong to. The song's harmony itself resolves on the loop's downbeat, when A comes round again. On the lofi progression, whose third bar is the tonic and fourth the vi, the rests move to that third bar and the fourth becomes a pickup. Strong beats land on chord tones. Ornaments are left out of A, so the tune is heard plain first, and grow on each return: grace notes (a scale neighbour, or in lofi a semitone slide from below) and, on long notes, turns (in village also mordents). Some notes in A's opening bars come an 8th early and tie over, the same in every A section. The melody is seeded by the date, the part, the style and the family, so **a day part plays the same tune all day**: you hear it each time the part comes round, and learn it.

| Style | Melody rhythm | Pitches |
|---|---|---|
| village | bouncy 8th-note cells | the key's major pentatonic, MIDI 67–86 |
| cafe | syncopated, off the beat | each bar's jazz voicing (`lofi_chord`): 3rd, 5th, 7th and a tension from the song's scale, MIDI 69–88 |
| lofi | sparse, two or three notes a bar | each bar's chord tones, plus the 9th when the song's scale has it, MIDI 64–81 |

### Layers

Each family renders four seamless layers for the song. Their unit is 4 bars (16 beats) at the day part's bed tempo; a song is four of them:

| Layer | What it plays | Register (MIDI) |
|---|---|---|
| pad | the chord, sustained, with a slow swell; always on | root 48–59, upper voices 55–66 |
| bass | the root on each bar, the fifth answering on every other bar | 36–54 |
| motion | an up-and-down arpeggio of each bar's chord tones in the family's instrument | 57–79 |
| sparkle | five high chord tones per four bars, with a three-tap echo | 76–93 |

| Family | Motion instrument | Note every | Pad brightness | Reverb |
|---|---|---|---|---|
| wood | marimba | 8th | 0.35 | 0.30 |
| bells | bell | quarter | 0.50 | 0.40 |
| strings | harp | 8th | 0.55 | 0.35 |
| keys | electric piano (with tremolo) | quarter | 0.40 | 0.30 |
| air | flute | half | 0.30 | 0.45 |
| sparse | sine | half | 0.25 | 0.50 |

**Why the loops are seamless.** Held chords are segments that fade in over 0.3 s and ring 1.2 s past their bar, so each change is a soft voice-leading blur. LFOs are tuned to a whole number of cycles per loop. Note tails wrap into the loop head, and the reverb is a circular convolution, so its tail wraps too. All layers of a deck share one sample clock, and each stem wraps at its own length (four or sixteen bars), so the drums and the song stay locked. A new song (a key change, a hold) crossfades (pad 2.5 s, bass 0.4 s, motion 0.25 s, sparkle 1.5 s) without losing the beat.

### Styles

`bed.style` picks the sound: `ambient` (the layers above), `lofi`, `village`, `pulse`, `cafe`, or `auto`. Auto follows the day, and switches to pulse for deep focus (see [Focus mode](#focus-mode)):

| Part | Auto style |
|---|---|
| morning | village |
| midday | cafe |
| afternoon | ambient |
| evening, night | lofi |

The day blend crossfades one style into the next at sunrise, two hours after solar noon, and at golden hour, an hour before sunset: lofi arrives with the evening light, earlier in winter and later in summer. Switching style by hand crossfades too: the old deck fades out over about 8 s while the new one fades in.

Lofi keeps the same harmony and attention track, with different layers:

| Layer | What it plays |
|---|---|
| pad | Rhodes comping: the chord on beat 1 of each bar and a pushed hit on the "and" of 3 (or of 2 on bars 2 and 4), in rootless jazz voicings |
| bass | an upright: the root on 1, the fifth on the "and" of 3 every other bar, an octave pickup into each phrase |
| motion | the song's melody, sparse (two or three notes a bar), in the family's instrument |
| beat | boom-bap drums: kick on 1 and the "and" of 3, snare on 2 and 4, 8th-note hats with ghost 16ths, a fill in the last bar |
| dust | vinyl crackle and tape hiss, the same under every chord |

| Lofi trait | Setting (`bed.LOFI`) |
|---|---|
| Jazz chords | rootless voicings of 3rd, 5th, 7th and one tension, every added note taken from the song's own scale (`lofi_chord`, `song_scale`). The 7th: minor on minor chords; on major chords major when the scale has it, else dominant (so V is dominant without being told). The tension: the 9th when the scale has it, else the 11th on a minor chord, else the ♭9 on a dominant. In A major that gives Amaj9, Bm9, C♯m11, Dmaj9, E9, F♯m9; in the Andalusian, Am9, G9, Fmaj9, E7♭9 |
| Swing | off 16ths land at 58% instead of 50%, plus ±6 ms of random drift |
| Tempo | morning 84, midday 86, afternoon 82, evening 78, night 72 bpm |
| Muffled top | circular low-pass at 3.4 kHz on the music and 5.2 kHz on the drums |
| Tape | gentle saturation baked into the stems (each layer is brought to 0.6 peak first, so it only rounds the peaks); a live wobble of about ±6 cents at 0.45 Hz with a slower flutter, applied in the mixer to pad, bass and motion |
| Level | a per-style trim exists for matching; lofi and ambient measure within 0.6 dB, so both are 1.0 |

Village is cozy and bouncy, in the spirit of small-town game music, but every note is generated:

| Layer | What it plays |
|---|---|
| bass | "oom": pizzicato root on beat 1 and fifth on beat 3 of every bar |
| pad | "pah": a pizzicato chord on beats 2 and 4 |
| motion | the song's melody: hummable, bouncy, on the key's major pentatonic (MIDI 67–86), chord tones on the strong beats |
| sparkle | two glockenspiel notes in bars 2 and 4 |
| beat | a soft shaker on 8ths (off-beats accented, the "ch-CHK" bounce) and a woodblock on 2 and 4 |

| Village setting (`bed.VILLAGE`) | Value |
|---|---|
| Tempo | morning 96, midday 100, afternoon 94, evening 88, night 80 bpm |
| Swing | off-8ths at 53% of the beat (a lilt, not a shuffle), ±4 ms drift |
| Melody instrument by family | bells → glockenspiel, air → flute (ocarina-like), wood → marimba, strings → harp, keys and sparse → toy piano |
| Level | plucked and gappy, so its trim is 1.35 (+2.6 dB) to sit level with ambient |

Pulse is minimalist music for deep focus, in the tradition of phase music: no tune to follow, a steady shimmer that rewards and then fades from attention. A one-bar marimba cell plays against its **twin**, the same cell on a second instrument, which the mixer slowly drifts out of phase, one 16th note at a time, so the interlocking pattern keeps changing without anything new being added.

| Layer | What it plays |
|---|---|
| motion | the cell: 10 notes in 16 sixteenths, always on the downbeat, on marimba, panned left |
| phase | the twin: the same rhythm on the family's instrument (vibraphone for bells and keys, harp for strings, flute for air, an octave-up marimba for wood, sine for sparse), panned right, drifting live. It plays the key's major pentatonic rather than the chord: it runs up to 15 16ths ahead, across the bar line, and the pentatonic sits over most chords of the key |
| pad | the chord pulsing in 8th notes, breathing louder and softer over 2 bars |
| bass | one long swelling root note per 2 bars |

| Pulse setting (`bed.PULSE`) | Value |
|---|---|
| Tempo | morning 104, midday 108, afternoon 104, evening 96, night 92 bpm |
| The cell | its rhythm is fixed per family, so the phasing keeps its shape when the chord changes; its five pitches are each bar's chord tones plus the 9th and 6th, MIDI 64–79 |
| Phasing | the twin holds each offset for 3 loops (about 28 s), then crossfades to the next 16th over 1 loop; after 16 steps (about 10 minutes) it is back in unison. The offsets are whole 16ths, read at integer positions, so the pitch never bends |
| Level | trim 1.1: with a bass swell per chord it measured 2.6 dB under ambient (it was 1.7 dB over with one bass note per two bars, trim 0.8) |

Cafe is bossa nova, the sound of a coffee shop at lunch: straight 8ths (bossa is not swung), jazz colour in every chord, and a groove carried by the guitar rather than the drums. It has no pad: it is a trio, and the guitar holds the chords.

| Layer | What it plays |
|---|---|
| motion | a nylon-string guitar comping the bossa clave over two bars (8ths 1, 4 and 7 of the first bar, 3 and 6 of the second: the son clave with its last stroke an 8th late), each chord a quick low-to-high roll of the rootless jazz voicing (`lofi_chord`), damped after a third of a second; panned left |
| bass | an upright on root and fifth, with the bossa pickups: root on 1, fifth on the "and" of 2 and on 3, the next bar's root on the "and" of 4 |
| sparkle | the song's melody: long, syncopated notes through each bar's colour tones. Vibraphone for wood, bells and sparse, flute for air and strings, Rhodes for keys |
| beat | brushes on every beat (sharper on 2 and 4) and a cross-stick rim click on the clave |

| Cafe setting (`bed.CAFE`) | Value |
|---|---|
| Tempo | morning 120, midday 126, afternoon 122, evening 112, night 104 bpm |
| Tone | a gentle 6 kHz low-pass and a small room. Its reverb tail is level-matched to the dry signal (`_room`), so the guitar keeps its attack |
| Drums | a soft floor (`BEAT_FLOOR` 0.3, under lofi's 0.45) that swells with the work and stops while a session waits on you |
| Level | trim 1.0: it measured level with ambient |

### Focus mode

In `auto`, a long busy stretch turns the bed into pulse wherever the day is, and a calm spell turns it back (`bed.FOCUS`, `focus_step`):

| Rule | Value |
|---|---|
| Busy | room intensity at or above 0.4 |
| Pulse comes in | after 20 minutes busy; lulls under 0.25 shorter than 3 minutes do not reset the count |
| Pulse goes out | after 5 minutes under 0.25 |
| The change | the same deck crossfade as a style switch (about 8 s) |

`roomtone bed status` shows how long the room has been busy and whether focus is on. Choosing a style by hand turns focus mode off.

### The attention track

`bed.levels` turns four signals into a target level for each layer. Levels then move with a 3 s attack and a 6 s release.

| Signal | Source | Effect |
|---|---|---|
| intensity | orchestra (room event rate, smoothed) | the pad rises from 0.6 to 1.0; bass enters from 0.05, motion from 0.25, sparkle from 0.5 (smoothstep) |
| quiet | seconds since the room's last event | after 3 min, everything ebbs over 10 min to 0.3 of its level; it never goes silent |
| waiting | sessions waiting on you (the pager) | motion × 0.35, bass × 0.7, pad × 0.8, so the page is heard |
| tension | conductor (failures) | the sparkle rests; the conductor already holds the dominant chord |

In lofi the drums keep a **steady groove** (`BEAT_FLOOR`, 0.45 of full level, easing to 0.32 in a long quiet), swell to full level as the work picks up (intensity 0.1 to 0.4), and **stop while a session waits on you**, so silence in the groove means "your move". In village the shaker and woodblock have no floor: they enter with the work and stop the same way. The vinyl dust never stops.

### The day

Around each day-part boundary (sunrise, golden hour and the rest; see [Following the sun](#following-the-sun)) the bed plays two decks at once and crossfades them over 30 minutes (linear weights, applied as equal power, so the level holds through the blend), centred on the boundary (`daypart.blend`). Ten minutes before sunrise night is at 0.83 and morning at 0.17; at sunrise it is 50/50; 15 minutes after, morning plays alone. Each deck plays its part's family (the day of the year picks among the candidates, as for the room) at its part's tempo:

| Part | Bed tempo | Loop length |
|---|---|---|
| morning | 82 bpm | 11.7 s |
| midday | 88 bpm | 10.9 s |
| afternoon | 78 bpm | 12.3 s |
| evening | 70 bpm | 13.7 s |
| night | 60 bpm | 16.0 s |

### Weather

With weather on (`roomtone weather on`; off by default) the bed takes on the conditions outside. Every 30 minutes the receiver asks [Open-Meteo](https://open-meteo.com) (free, no key, no account) for the current conditions at the daylight location, rounded to 0.1° (about 10 km), and nothing else. Roomtone makes only two kinds of network request: this one, while weather is on, and the one-off SoundFont download when you run `roomtone bed soundfont fetch` (see below). The console (`roomtone web`) is served from your machine and loads no external fonts or scripts.

`weather.mood` turns the answer into four numbers, and the bed eases toward them with a 150 s time constant, so a shower arrives over about ten minutes rather than at the half hour:

| Mood | From | What the bed does |
|---|---|---|
| wet 0–1 | drizzle 0.35–0.65, rain and showers 0.5–1.0 (WMO codes) | a `rain` texture: a band of hiss with a slow swell, fine patter and a few heavier drops; the drums soften (× 1 − 0.45 wet) |
| snow 0–1 | snow 0.4–1.0, snow grains 0.3 | a `snow` texture: sparse high chimes on the key's 2nd and 5th (they do not follow the chords, so they avoid the root, a ♭6 over C♯m) in a long reverb, over a faint hush; the drums and motion soften |
| storm 0–1 | thunderstorm codes | the rain at full |
| temp −1…1 | −10 °C and below reads fully cold, 26 °C and above fully warm, 8 °C neutral | **temperature as timbre**: a live tilt around 700 Hz. Cold lifts the highs 3 dB and thins the lows 2 dB, so winter air sounds crisp and glassy; warm does the reverse, round and dark. A 1.2 dB trim keeps the level even |

Rain and snow sit over every style and both decks of a day blend (one of each, not one per deck), and they ebb with a long quiet like the vinyl dust (never below 0.6). Temperature changes slowly, so it works as a season more than an event: a December evening in New Hampshire plays brighter than a July one.

Offline, with no location, or with an answer more than three hours old, the mood is neutral and the bed plays as it would without weather. `roomtone weather` shows the conditions, the mood, and what the bed is hearing now; `roomtone weather check` fetches at once.

### Real instruments (SoundFont)

The bed decides every note itself; `soundfont.py` only changes how a note sounds. With FluidSynth and the bank installed, each layer's notes go through a General MIDI SoundFont (GeneralUser GS by S. Christian Collins, free for any use) instead of the built-in additive instruments. FluidSynth renders dry; the bed's own room, tone, pan and levels apply as before, and so do the song clock, the attention track and the key.

```bash
brew install fluidsynth
roomtone bed soundfont fetch      # GeneralUser GS, 32 MB, to the Roomtone data folder
```

It is on whenever it is installed (`roomtone bed soundfont off` returns to the built-in synth). If FluidSynth fails on a render, that layer plays on the built-in instruments, and `roomtone bed soundfont` shows why.

| Bed instrument | General MIDI | Bed instrument | General MIDI |
|---|---|---|---|
| ep (Rhodes) | Electric Piano 1 | nylon | Nylon Guitar |
| vibes | Vibraphone | upright, bass | Acoustic Bass |
| marimba | Marimba | pizz | Pizzicato Strings |
| harp | Harp | glock | Glockenspiel |
| flute | Flute | toy piano, bell | Celesta |
| pad (ambient) | String Ensemble 1 | pulse bass | Contrabass |
| sine (sparse) | Flute | | |

The drums come from the bank's kits too, one kit per style, playing the same patterns: cafe the Brush kit (taps, swirls, a cross-stick on the clave), lofi the Jazz kit (kick, snare, hats with ghost notes, under the lofi low-pass and saturation, so it sounds like a dusty sampled kit), village Standard 1's shaker and wood block. The vinyl dust and the weather stay built in.

**Tuning.** The app plays at concert pitch, A4 = 440 Hz (`synth.A4`), the pitch General MIDI banks are built for. Every pitched channel still gets a master fine-tune (RPN 1) of `soundfont.TUNE_CENTS`, computed from `synth.A4`; at 440 Hz it is 0 cents.

**Seamless loops from a sampler.** The notes are written three times round; the middle pass is the loop, so tails ring in from the first pass and pickups lean in from the third. FluidSynth places events on 64-sample blocks, so each pass lands a few dozen frames differently (inaudible, but it broke a hard seam in the spike): the loop head is crossfaded over 50 ms from the take that really follows the loop end.

**Level.** Sampled instruments carry less energy per peak than the additive ones, so `SOUNDFONT_TRIM` lifts village (1.17), cafe (1.55) and ambient (1.32) back to the additive level; lofi and pulse already matched. `SOUNDFONT_LAYER_TRIM` keeps the drums where the built-in ones were balanced: the Jazz kit stem is 2.4 dB denser than the built-in lofi drums (× 0.76), the bank's shaker 3.2 dB thinner (× 1.44).

### Level and gating

The bed's level is `bed.gain` (default 0.5) × the master volume. Mute fades it out in about half a second and then closes the player. One SoX `play` process reads 16-bit stereo PCM from the mixer. If it dies, the mixer restarts it after 2 s; if it cannot start, the mixer retries every 30 s. Stems render on a separate thread (render times are in the evidence table below), and the last 16 are cached as float16 stereo (`CACHE_STEMS`; a 16-bar song stem is about 5–9 MB).

| Setting (`config.json` → `bed`) | Default | Effect |
|---|---|---|
| `enabled` | `false` | play the bed (`roomtone bed on` / `off`) |
| `gain` | 0.5 | bed level under the master volume (`roomtone bed gain 0.6`) |
| `style` | `ambient` | `ambient`, `lofi`, `village`, `pulse`, `cafe` or `auto` (`roomtone bed style auto`) |
| `weather.enabled` | `false` | rain, snow and temperature (`roomtone weather on`; see [Weather](#weather)) |

`roomtone bed status` shows the style, the chord, each deck's style, family, tempo and blend weight, and each layer's level.

> [!NOTE]
> The bed needs numpy and SoX (`brew install sox`); without them the receiver runs without it.

### Evidence: render, seams and level

| Check | Result |
|---|---|
| Render time, all four layers of one family | 0.21–0.31 s |
| Loop seam (jump at the wrap vs the largest step inside the loop) | 0.00–0.67 of the inner step for every family and layer: the wrap is never the largest step, so it cannot click |
| 3-minute offline preview, evening (keys), level by phase | calm −31.8 dBFS RMS; working −23.2; busy −21.2; waiting on you −24.0; long quiet −30.9 |
| Late-morning preview at 10:55 | bells 0.64 and wood 0.36, mid-blend toward midday |
| Lofi saturator input, first build | peaks of 13–40× full scale (the reverb's gain), so the chords, bass and melody hard-clipped into fuzz that sounded like a guitar feeding back: distortion −0.5 to −1.6 dB relative to the clean signal |
| Lofi saturator input, fixed (0.6 peak) | distortion −28 to −29 dB on every layer; a test caps it at −20 dB |
| Lofi level, night, gain 0.6 (trim 1.0) | calm −34.2, working −26.6, busy −24.2, waiting −27.8, long quiet −33.2 dBFS RMS; ambient busy is −23.6 |
| Auto at 17:58, mid-blend (ambient strings into lofi keys) | busy −23.8 with equal-power weights (linear weights dipped 2–3 dB) |
| Lofi drums through the attention track | 0.39 working, 0.50 busy, 0.08 a few seconds into the wait, 0.00 by the long quiet |
| Village before the trim, 08:30, gain 0.6 | busy −26.3 against ambient's −23.7 |
| Village with the trim (1.35) | calm −35.7, working −26.8, busy −23.8, waiting −26.9, long quiet −35.5 |
| Auto at 13:58, mid-blend (village wood into ambient strings) | busy −23.3 |
| Village render time, all five layers of one family | 0.12–0.19 s |
| Pulse cell periodicity | the cell and its twin repeat exactly every bar (largest difference 0.000 and 0.011); a loop is 4 bars plus a 37-frame remainder (0.8 ms) |
| Pulse before the trim, gain 0.6 | busy −22.0 against ambient's −23.7 |
| Pulse with the trim (0.8) | calm −34.3, working −26.8, busy −23.9, waiting −28.1, long quiet −34.3 |
| Pulse render time, all four layers of one family | 0.55–0.58 s |
| Song render time per layer (16 bars) | village 0.1–0.24 s, cafe 0.1–0.37 s, pulse 0.6–0.8 s, ambient 0.8–1.3 s, lofi 1.5–1.7 s; loops of 30–49 s |
| SoundFont render time per layer, 16-bar song | 0.9–2.6 s (fluidsynth, three passes, dry) |
| SoundFont loop seams | at or below the neighbouring step on every layer of every style |
| SoundFont busy level, gain 0.6 | before trims: village −25.6, cafe −28.0, ambient −26.6, lofi −24.4, pulse −24.3; after: −24.2 to −24.4 |
| SoundFont drums | seamless; busy with the kits and layer trims: village −24.0, lofi −24.5 dBFS |
| Busy level with songs, gain 0.6 | ambient −24.2, cafe −24.2, village −24.6; lofi −25.2 and pulse −26.8 before their new trims (1.12 and 1.1), −24.2 and −24.1 after |
| Cafe render time, all five layers of one family | 0.02–0.06 s each |
| Cafe, midday, gain 0.6 | calm −32.5, working −25.6, busy −23.4, waiting −26.7, long quiet −32.4 dBFS RMS; ambient busy at midday is −23.5 |
| Cafe guitar before `_room` | no distinct attacks: the unnormalised reverb tail swamped the plucks (a test of attacks on the clave failed) |
| Weather render time | rain 0.15 s (20 s loop), snow 0.26 s (36 s loop) |
| Weather loop seams | the wrap step is below the 99th-percentile inner step for both textures |
| Lofi at night, gain 0.6, busy: dry / rain (wet 0.75) / snow (0.7) | −23.9 / −24.0 / −23.8 dBFS RMS: the texture replaces what the softer drums give up |
| Rain and snow alone at busy, same settings | −35.5 and −36.1 dBFS, about 12 dB under the music |
| Temperature tilt before the trim, busy | cold −24.7, warm −22.4 against dry −23.9 (the bed's energy sits below the pivot) |
| Temperature tilt with the 1.2 dB trim | cold −23.5, warm −23.5 |
| Tilt cost | 0.1 ms per 46 ms block |

## Paging

A session that is waiting on you pages the room, so you keep up the work tempo without watching every window. Paging runs in the receiver's work tracker (`working.py`) and plays through the normal play path, so mute, master volume and the live key apply.

Who is waiting, oldest first, with the reason (the event, or the tool that asked) and how many pages it has had, is published to `state/paging.json` whenever it changes, for status surfaces. Like `bed.json`, `otel.json` and `weather.json`, the file carries `"version": 1`.

| A session waits on you when | It stops waiting when |
|---|---|
| `PermissionRequest` | any other event from that session: a tool starts or ends, you send a prompt, the turn ends, the session ends |
| `Notification` (the agent needs input) | a `Working` pulse (the agent is mid-request again) |
| the agent starts `AskUserQuestion` or `ExitPlanMode` | 30 min pass (`page_give_up_s`) |

`SubagentStop`, `PreCompact`, `PostCompact` and `SessionStart` are bookkeeping and leave a wait in place.

**The page.** A short rising figure on the live chord's root that ends unresolved, like a question. It plays on the preset's `Notification` voice (the lead kit in a room). If that voice is unpitched or spans fewer than 15 semitones, the preset's melody voice plays it instead. Each voice always plays the same shape, whatever the chord, so you learn it:

| Voice range | Figure (semitones from the chord root) | More than one session waiting |
|---|---|---|
| fits a ninth over any root (25+ semitones) | 0, 7, 14: root, fifth, ninth | adds the octave (12) |
| narrower | 0, 5, 7: root, fourth, fifth | adds the octave (12) |

The notes are 0.16 s apart and skip the per-voice rate limit, so all of them sound.

**When it plays.**

| Setting (`config.json` → `otel.working`) | Default | Effect |
|---|---|---|
| `page_first_s` | 20 s | first page after this long waiting; 0 turns paging off |
| `page_growth` | 1.5 | each later gap is this much longer (20 s, 30 s, 45 s, 67 s …) |
| `page_max_gap_s` | 120 s | gaps stop growing here |
| `page_gain` | 0.8 | first page level, relative to a normal alert |
| `page_rise` | 1.08 | each later page is this much louder … |
| `page_max_gain` | 1.1 | … up to this |
| `page_spacing_s` | 6 s | never two pages closer than this, room-wide |
| `page_give_up_s` | 1800 s | stop paging a wait this old |

One page covers every waiting session, and the oldest wait sets the schedule. Paging works in every work mode, including `off` (which only turns off echoes and the idle nudge).

### Evidence: the figure on real samples

Captured from the real play path with the real sample cache (chord E, so the root is E):

| Preset | Voice that pages | Notes (MIDI) | With two sessions waiting |
|---|---|---|---|
| whittle | `sunlift` (its alert voice) | 76, 81, 83 | 76, 81, 83, 88 |
| lounge | `lead` (alert voice `sparkle` is too narrow) | 64, 69, 71 | 64, 69, 71, 76 |
| courtly | `harp_lead` (alert voice `harp_ping` is unpitched) | 64, 69, 71 | 64, 69, 71, 76 |
| chapelbright | `chime_lead` (alert voice `treble_flick` is unpitched) | 64, 69, 71 | 64, 69, 71, 76 |
| wisp | `sine` | 76, 81, 83 | 76, 81, 83, 88 |

Before the voice and shape rules, high chime voices collapsed the figure into repeated top notes (`sparkle` 83, 90, 90), unpitched voices played three identical pings, and the shape changed from chord to chord.

## The gain chain

A note's linear level is the product of:

```
voice gain × master × event level × role level × phrase × 10^(pressure/20) × NOTE_MAKEUP
```

then given headroom at the player (`room_state.note_gain`), and clamped to 1.0:

- **Loudness trim.** Samples share a peak (about 0.8) but not a loudness. The loudest 400 ms of the median sample sits at −12 dB RMS, but long, sustained samples reach −6.7 dB. A note whose sample is louder than −12 dB is turned down by the difference (never up), so loud, long tones sit with the rest.
- **Peak ceiling.** No note peaks above 0.6 (−4.4 dBFS), leaving room for the bed and a second note on the same output.

Each sample is measured once and the result is cached by path and modification time (`sample-stats.json` in the cache directory). Over the 1,773 rendered samples the median note is unchanged; the loudest long tones come down 5.3 dB.

| Factor | Source | Typical |
|---|---|---|
| voice gain | `preset.json` voice `gain` | 0.4–0.55 |
| master | `config.json` `master_gain`, else the preset's, else 0.5 | 0.73 |
| event level | `LOUDNESS_RULES` × `DENSITY_RULES` (or your `event_gain`) | see below |
| role level | orchestra, by intensity | 0.35–1.0 |
| phrase | motif position | 0.92–1.08 |
| pressure | −0.5 dB per note the rate limit swallowed, down to −3 dB | 0 to −3 dB |
| `NOTE_MAKEUP` | `room_state.py` | 2.0 (+6 dB) |
| loudness trim, peak ceiling | `NOTE_LOUD_REF_DB`, `NOTE_PEAK_CEILING` (`room_state.py`) | 0 dB for most notes; down to −5.3 dB for the loudest long tones; peak ≤ −4.4 dBFS |

| Event | Level | Busy room (> 30 notes/min) |
|---|---|---|
| `PreToolUse` | 0.7 | × 0.85 |
| `PostToolUse` | 0.8 | × 0.85 |
| `PostToolUseFailure`, `SubagentStop` | 0.8 | — |
| `Notification`, `PermissionRequest` | 1.15 | — |
| everything else (turns, prompts) | 1.0 | — |

### Notes on the mixer

Before, every note was its own `afplay` process: dozens overlapped at a busy moment, a shell sleep timed the quantised ones, and the operating system summed them with nothing to stop a pile-up clipping (review risk R16). Now the receiver's notes are voices in the bed's mixer:

| | Per-note players (before) | In-process mixer (now) |
|---|---|---|
| Processes | one per note and echo tap | the bed's one SoX player |
| Timing | a `sh -c sleep` trampoline | the sample clock: a note starts on its frame |
| Pile-ups | summed by the OS, could clip | one look-ahead limiter: the sum never peaks above 0.8, gain changes are ramps over 64 frames, release 0.4 s; `tanh` is the last safety |
| Latency | immediate | about 0.74 s (the player buffer that keeps the bed from crackling); OTLP exporters batch spans for seconds anyway |
| Chords | the chord heard now | the chord at the frame the note lands on (`Bed.label_at`, write head) |

Notes play with the bed off too: a note wakes the mixer at once, and the player stays open 20 s after the last one. Up to 64 voices play at once (the oldest is dropped beyond that), and decoded samples are cached up to 96 MB. A sample the mixer cannot read (not 44.1 kHz 16/24-bit PCM) plays on its own player as before. `config.json` `{"audio": {"mixer": false}}` (read when the receiver starts) or a missing SoX keeps the per-note players.

| Check | Result |
|---|---|
| Limiter cost | 0.09 ms per 46 ms block |
| 24 pitched voices | 0.76 ms per block |
| A pile-up of eight loud notes | held at the ceiling after the first block; within a block the gain ramps (no step larger than 1/64) |
| Live, first 45 s after restart | 14 notes through the mixer, no `afplay` children |

### Evidence: why it was too quiet

Rendered samples, measured from the sample cache (median per preset):

| Preset | Samples measured | Peak | RMS |
|---|---|---|---|
| whittle | 90 | −1.9 dBFS | −18.6 dBFS |
| sunbar | 66 | −1.9 dBFS | −19.2 dBFS |
| meadow | 38 | −1.7 dBFS | −19.9 dBFS |
| glow | 25 | −2.9 dBFS | −19.3 dBFS |
| thumbgrove | 62 | −1.9 dBFS | −19.3 dBFS |

The samples were never the problem: the multipliers stacked. This table shows a 0.5 voice at master 0.73, before role levels:

| Note | Before | After |
|---|---|---|
| tool start | 0.5 × 0.73 × 0.55 = 0.20 (−14 dB) | × 0.7 × 2.0 = 0.51 (−5.8 dB) |
| tool start, busy room | × 0.7 = 0.14 (−17 dB) | × 0.85 = 0.43 (−7.3 dB) |
| tool start, busy, full pressure | −3 dB more (−20 dB) | −3 dB more (−10.3 dB) |
| turn end | 0.5 × 0.73 × 1.0 = 0.37 (−8.7 dB) | × 2.0 = 0.73 (−2.7 dB) |
| permission request | × 1.15 = 0.42 (−7.5 dB) | × 2.0 = 0.84 (−1.5 dB) |

Net: about +6 dB on turns and alerts, and +8 to +10 dB on tool events.

## Tuning knobs

| Where | Knob | Effect |
|---|---|---|
| `config.json` | `master_gain` | overall level (0–1) |
| `config.json` | `event_gain` | per-event level, overrides the loudness table (0–4) |
| `config.json` | `conductor` | `enabled`, section timings, tension constants (see `conductor.DEFAULTS`) |
| `config.json` | `root_offset`, `scale_override`, `progression` | hold the key or harmony yourself; the conductor leaves a held key alone. A chord outranks a scale, so `roomtone scale use` turns the chord cycle off |
| `rooms.json` | `order`, `families`, `dayparts` | which presets form each family and which families each part uses |
| `orchestra.py` | `LEVELS`, `COUNTER_PRE_AT`, `BELLS_AT` | how loud added parts are, and when they join |
| `orchestra.py` | `ATTACK_S`, `RELEASE_S`, `RATE_FULL` | how fast the band swells and settles |
| `config.json` | `bed.enabled`, `bed.gain`, `bed.soundfont` | the backing bed (see [The bed](#the-bed)), and whether it uses real instruments |
| `soundfont.py`, `bed.py` | `PROGRAMS`, `DRUMS`; `SOUNDFONT_TRIM` | which General MIDI instrument plays each bed instrument, and its level |
| `bed.py` | `levels`, `LAYER_MIX`, `FAMILY`, `EBB_*` | how the bed answers the attention track, and each family's colour |
| `weather.py`, `bed.py` | `CODES`, `TEMP_MID_C`, `TEMP_SPAN_C`; `TILT`, `WX_TAU_S` | how conditions become a mood, and how far and fast the bed follows it |
| `config.json` | `otel.working.page_*` | when and how insistently a waiting session pages (see [Paging](#paging)) |
| `daypart.py` | `PARTS`, `PROFILES` | the hours, and each part's colour |
| `room_state.py` | `NOTE_MAKEUP`, `NOTE_LOUD_REF_DB`, `NOTE_PEAK_CEILING` | the global level lift for voice notes, and their headroom |
| `bed.py`, `notemix.py`, `config.json` | `LIMIT_*`; `MAX_VOICES`, `CACHE_BYTES`; `audio.mixer` | the shared limiter, the note mixer's limits, and per-note players instead |

> [!NOTE]
> The receiver loads code at start. After you edit a module, restart it: `launchctl kickstart -k gui/$(id -u)/com.roomtone.receiver` (macOS login service) or `roomtone otel start`.
