# Roomtone

Ambient music that follows your coding agents. Each tool call, sub-agent return and finished turn becomes a note in one shared, in-key room, and an optional backing track turns the working day into a slow, generative song. You learn to hear which session is busy, which has finished, and which is waiting on you, without looking.

The name comes from film sound: *room tone* is the quiet sound a place makes on its own, recorded so that every scene shot there belongs to the same room. Roomtone sits in the line of Erik Satie's *musique d'ameublement* (furniture music) and Brian Eno's ambient music: music that is part of the place, as ignorable as it is interesting.

> **Origins.** Roomtone began as a fork of [Claudio Symphony](https://github.com/rmtbb/claudio-symphony) by [rmtbb](https://github.com/rmtbb). The 36 presets and their sound design are rmtbb's. Roomtone adds Ryan Decker's ([@allaspectsdev](https://github.com/allaspectsdev)) hardening work from [rmtbb/claudio-symphony#2](https://github.com/rmtbb/claudio-symphony/pull/2), an OpenTelemetry input, the conductor and orchestra, the backing track, paging, and the console with its live score and room views. See [Credits](#credits).

Status: alpha, macOS only.

## How it sounds

- **Every note is in key.** Event notes and the backing track share one key (A, at concert pitch A4 = 440 Hz) and follow the same chord at the same moment. Over a chord the event notes draw from that chord's tones and a five-note scale that suits it, so a burst of twenty tool calls blurs into one soft figure rather than twenty separate pings.
- **Rare events are prominent; common ones are quiet.** A tool call is a soft pluck. A sub-agent return is a bell. A finished turn is a slow bloom that you notice because it happens every few minutes, not every few seconds.
- **Several sessions make one band.** Each active session takes a part: lead, counter-melody, bass or bells. A second terminal adds a voice to the same piece instead of starting a second piece.
- **The music carries state.** When a session stops to ask you something, a short, learnable rising figure plays, and repeats with longer gaps until you answer. When every session has gone quiet, a soft swell nudges you, alternating tonic and dominant. When the work keeps failing, the next section turns to A minor; when it recovers, it comes home.

## The backing track

Off by default (`roomtone bed on`). It plays a 16-bar song in AABA form (two four-bar A sections, a contrasting bridge, and A again), one chord per bar, with a composed melody that rests at the end of each eight-bar period and closes on the last A.

| Style | Character | Tempo |
|---|---|---|
| `ambient` | Sustained pads, slow motion, no beat | ♩ = 60–88 |
| `village` | Folk lilt: plucked melody with ornaments, oom-pah bass | ♩ = 80–100 |
| `cafe` | Bossa nova: nylon guitar and rim on the bossa clave, upright bass | ♩ = 104–126 |
| `lofi` | Rootless seventh chords on electric piano, swung 16ths, tape wobble | ♩ = 72–86 |
| `pulse` | A steady pulse that takes over after 20 busy minutes | ♩ = 92–108 |
| `auto` | Follows the day: village mornings, cafe at midday, ambient afternoons, lofi evenings | — |

Tempos run fastest at midday and slowest at night.

Progressions are drawn from a small, conventional set, all in A: the I–V–vi–IV "pop" progression, doo-wop (I–vi–IV–V), Pachelbel's Canon (I–V–vi–iii–IV–I–IV–V), a lo-fi ii–V–I–vi, and the Andalusian cadence (i–♭VII–♭VI–V) for dark sections. Each has its own bridge that enters on a new chord and turns back to the A section by a falling fifth. Seventh chords take their added notes from the key, so iii in A major is C♯m11 rather than a C♯m9 with a foreign D♯, and the Andalusian's V is E7♭9.

The day parts follow your local sunrise and sunset. With weather on, rain and snow add texture and temperature shades the timbre. With FluidSynth installed, the backing track can use a General MIDI SoundFont for real instruments; otherwise it uses its own additive synthesis.

## Quick start

```bash
uv tool install git+https://github.com/jenorris/claudio-symphony.git   # installs numpy
# or: pipx install git+https://github.com/jenorris/claudio-symphony.git
roomtone setup              # render the sample library once (a few minutes)
roomtone otel install       # run the receiver as a macOS login service
roomtone bed on             # optional: the backing track (needs SoX: brew install sox)
roomtone web                # the console: status, score and room views
```

Then point an OpenTelemetry collector at the receiver (see [OpenTelemetry input](#opentelemetry-input)) and start an agent session. `roomtone doctor` checks Python, numpy, the audio player, the rendered samples and the receiver.

**Requirements:** macOS, Python 3.9+ with numpy, about 250 MB for rendered samples. Optional: SoX (`play`) for the backing track, FluidSynth for SoundFont instruments.

## The console

The receiver serves a local console on `127.0.0.1:8788`; `roomtone web` opens it. It has three views:

- **Status** answers "what is playing, and why?": the chord, the key, the bar within the AABA form, the style, day part, tempo and weather, **who is waiting on you** (and for how long, and why), and the active sessions. Six controls: sound, volume, backing track, style, weather, and next room.
- **Score** engraves the song on a grand staff (chord symbols, key signature, the melody, the bass) with a playhead on the bar you are hearing. Each agent's notes land on the staff at their pitch, at the moment they sound, coloured by the part they play.
- **Room** is a calm visual to leave on a second screen. The current chord glows on the circle of fifths, each note blooms at its pitch when it is heard, a finished turn sends a slow ring outward, and a warm glow at the bottom edge means someone is waiting on you. Nothing moves unless something sounds.

The console loads nothing from the internet. Every API call needs a token that changes each time the receiver starts. Other clients can use the same API and its live event stream; see [docs/LIVE_API.md](docs/LIVE_API.md). To demo it without real agents, run `python3 tools/fake_agents.py`.

## Everyday commands

```bash
roomtone off | on                 # silence everything / restore
roomtone volume 0.4               # master level
roomtone bed style auto           # ambient | village | cafe | lofi | pulse | auto
roomtone bed status               # the chord, the day blend and each layer's level
roomtone chords                   # the chord cycle; `roomtone chords list` for the presets
roomtone chords canon             # cycle Pachelbel's Canon; `roomtone chords A E F#m D` for your own
roomtone scale use A_dorian       # play events in a mode instead (turns the chord cycle off)
roomtone preset use cathedral     # switch the room's instruments, live
roomtone audition                 # hear every preset, then pick one
roomtone sessions                 # active sessions and their parts
roomtone weather on               # weather textures (one Open-Meteo request every 30 min)
roomtone daylight                 # today's sunrise, sunset and day-part boundaries
roomtone help                     # everything else
```

## Presets

A preset is a set of rendered instruments plus a map from agent events to voices. 36 ship. A few:

| Preset | Instruments | Pitch set |
|---|---|---|
| `whittle` (default) | felt taps and knuckle knocks on wood, celesta, kalimba, soft sub-bass | A major pentatonic |
| `meadow` | felt mallets on wood, kalimba | A major pentatonic |
| `cathedral` | felt piano over a low drone, tuned bell | A Lydian |
| `rainfall` | single water drops, a rare distant pad | A Lydian |
| `koto` | plucked koto, temple bowl, mokugyo | A in-sen (A B♭ D E G) |
| `lounge` | vibraphone, upright bass | A major pentatonic |
| `peal` | handbells and a bourdon bell | A major |
| `sunchamber` | chamber strings, arco and pizzicato | A major |

The pentatonic presets avoid half steps and tritones, so their notes sit together gently in any combination. All presets are rooted on A, so you can switch mid-session without a change of key. To make your own, see [docs/CREATING_PRESETS.md](docs/CREATING_PRESETS.md).

## OpenTelemetry input

Roomtone listens for OTLP/HTTP JSON on `127.0.0.1:4319`. Agents instrumented with the [OpenTelemetry GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai) need no configuration:

| Span | Plays as |
|---|---|
| `gen_ai.operation.name=execute_tool` | a tool call (`PostToolUse`); the tool is `gen_ai.tool.name` |
| `invoke_agent`, root | the end of a turn (`Stop`) |
| `invoke_agent`, nested | a sub-agent return (`SubagentStop`) |
| any span with an error status | the tool's failure voice |
| a name listed in `otel.span_map` | the event you name |

The session is `gen_ai.conversation.id`, else `session.id`, else the resource's `service.name`.

Collector exporter:

```yaml
exporters:
  otlphttp/roomtone:
    endpoint: http://127.0.0.1:4319     # http://host.docker.internal:4319 from a Docker collector
    encoding: json
    compression: gzip
service:
  pipelines:
    traces:
      exporters: [otlphttp/roomtone]     # alongside your existing exporters
```

The receiver binds to loopback only, accepts JSON (gzip allowed), rejects browser origins and non-loopback `Host` headers, caps request bodies, and rate-limits per service so a noisy source thins out without losing its errors or turn ends. Drop rules, sampling, `span_map` and `log_map` are configured under `"otel"` in `config.json`; see [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md).

## How it works

```
agent with OpenTelemetry instrumentation
   │  spans (execute_tool, invoke_agent)
   ▼
OpenTelemetry collector ── otlphttp exporter, encoding: json
   ▼
roomtone otel   (one long-lived process on 127.0.0.1:4319)
   ├─ filters: drop rules → sampling → per-service rate limit
   ├─ span → event (tool call, sub-agent return, turn end, failure)
   ├─ orchestra: which session plays which part (lead, counter, bass, bells)
   ├─ conductor: the chord now, the section's mood and key, a motif per tool
   ├─ paging: a learnable figure while a session waits on you
   ├─ backing track: a 16-bar song whose layers swell and thin with the work
   └─ with the backing track on, one mixer and one limiter for notes and track together
   ▼
speakers
```

Pitch selection, in order: a conductor motif or cadence when one is due, else a note from the live chord, else a Markov walk on the scale. [docs/CONDUCTING.md](docs/CONDUCTING.md) explains each layer, with the rule tables and the measurements behind them.

## Privacy and network

- The receiver and its console bind to `127.0.0.1` only.
- Nothing about your sessions leaves the machine. Roomtone stores session IDs, their room seats and, for hook input, the working directory. It does not store prompts, tool input or tool output.
- Network calls are opt-in: weather (`roomtone weather on`) sends one request to Open-Meteo every 30 minutes with your location rounded to about 10 km, and `roomtone bed soundfont fetch` downloads the GeneralUser GS SoundFont from a pinned commit and checks its SHA-256.

## Documentation

| Document | What it covers |
|---|---|
| [LIVE_API.md](docs/LIVE_API.md) | The console's local API and live event stream |
| [CONDUCTING.md](docs/CONDUCTING.md) | How the room is conducted today: the orchestra, the conductor, the backing track, paging, the gain chain |
| [INTEGRATIONS.md](docs/INTEGRATIONS.md) | OTLP input in detail, and the hook-payload bridge |
| [CREATING_PRESETS.md](docs/CREATING_PRESETS.md) | Building a preset: renderers, voices, event maps |
| [SONIC_FRAMEWORK.md](docs/SONIC_FRAMEWORK.md) | The original upstream design brief, kept for history |
| [TRIGGER_SURFACE.md](docs/TRIGGER_SURFACE.md) | The original upstream Claude Code hook reference, kept for history |

## Development

```bash
git clone https://github.com/jenorris/claudio-symphony.git roomtone && cd roomtone
python3 -m unittest discover -s tests      # about 390 tests, under a minute
./bin/roomtone help
```

Pure Python and numpy. All DSP (additive synthesis, envelopes, FFT-convolved reverb) is in `synth.py` and each preset's `render.py`.

## Credits

- **rmtbb** created Claudio Symphony, which Roomtone grew from: the concept, the 36 presets and their sound design, and the original engine.
- **Ryan Decker** ([@allaspectsdev](https://github.com/allaspectsdev)) wrote the hardening in [rmtbb/claudio-symphony#2](https://github.com/rmtbb/claudio-symphony/pull/2): loopback-only web authentication, path-traversal guards, cross-process state locking, and preset import, export and undo.
- The GeneralUser GS SoundFont is by S. Christian Collins, downloaded on request and never bundled.
- Weather data, when enabled, comes from [Open-Meteo](https://open-meteo.com/).
- The ambient lineage the original brief cites: Brian Eno (*Music for Airports*), Harold Budd (*The Pearl*), Stars of the Lid, Nils Frahm (*Felt*), William Basinski.

## License

MIT. See [LICENSE](LICENSE) (© 2026 rmtbb).
