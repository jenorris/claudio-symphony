# Claudio Symphony

Ambient music that follows your coding agents. Each tool call, sub-agent return and finished turn becomes a note in one shared, in-key room, and an optional backing track turns the working day into a slow, generative song. You learn to hear which session is busy, which has finished, and which is waiting on you, without looking.

> **This is a fork.** Claudio Symphony was created by [rmtbb](https://github.com/rmtbb), and the original lives at [rmtbb/claudio-symphony](https://github.com/rmtbb/claudio-symphony). The 36 presets and their sound design are rmtbb's. This fork adds Ryan Decker's ([@allaspectsdev](https://github.com/allaspectsdev)) hardening work from [rmtbb/claudio-symphony#2](https://github.com/rmtbb/claudio-symphony/pull/2), an OpenTelemetry input, the conductor and orchestra, the backing track, paging, and the status page. See [Credits](#credits).

Status: alpha, macOS only.

## How it sounds

- **Every note is in key.** Event notes and the backing track share one key (A, at concert pitch A4 = 440 Hz) and follow the same chord at the same moment. Over a chord the event notes draw from that chord's tones and a five-note scale that suits it, so a burst of twenty tool calls blurs into one soft figure rather than twenty separate pings.
- **Rare events are prominent; common ones are quiet.** A tool call is a soft pluck. A sub-agent return is a bell. A finished turn is a slow bloom that you notice because it happens every few minutes, not every few seconds.
- **Several sessions make one band.** Each active session takes a part: lead, counter-melody, bass or bells. A second terminal adds a voice to the same piece instead of starting a second piece.
- **The music carries state.** When a session stops to ask you something, a short, learnable rising figure plays, and repeats with longer gaps until you answer. When every session has gone quiet, a soft swell nudges you, alternating tonic and dominant. When the work keeps failing, the next section turns to A minor; when it recovers, it comes home.

## The backing track

Off by default (`claudio bed on`). It plays a 16-bar song in AABA form (two four-bar A sections, a contrasting bridge, and A again), one chord per bar, with a composed melody that rests at the end of each eight-bar period and closes on the last A.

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
claudio setup              # render the sample library once (a few minutes)
claudio otel install       # run the receiver as a macOS login service
claudio bed on             # optional: the backing track (needs SoX: brew install sox)
claudio web                # the status page
```

Then point an OpenTelemetry collector at the receiver (see [OpenTelemetry input](#opentelemetry-input)) and start an agent session. `claudio doctor` checks Python, numpy, the audio player, the rendered samples and the receiver.

**Requirements:** macOS, Python 3.9+ with numpy, about 250 MB for rendered samples. Optional: SoX (`play`) for the backing track, FluidSynth for SoundFont instruments.

## The status page

`claudio web` opens a local page on `127.0.0.1:8788` that answers "what is playing, and why?":

- the current chord, the key, and the bar within the AABA form, with the form's chords spelled in the sounding key
- the backing track's style, day part and tempo, and the weather when it is on
- **who is waiting on you**, for how long, and why (a permission prompt, a question, a plan to approve)
- the active sessions and the part each plays

Six controls: sound on/off, volume, backing track on/off, style, weather on/off, and next room. Everything else is in the CLI. The page loads nothing from the internet, and every API call needs a per-start random cookie.

## Everyday commands

```bash
claudio off | on                 # silence everything / restore
claudio volume 0.4               # master level
claudio bed style auto           # ambient | village | cafe | lofi | pulse | auto
claudio bed status               # the chord, the day blend and each layer's level
claudio chords                   # the chord cycle; `claudio chords list` for the presets
claudio chords canon             # cycle Pachelbel's Canon; `claudio chords A E F#m D` for your own
claudio scale use A_dorian       # play events in a mode instead (turns the chord cycle off)
claudio preset use cathedral     # switch the room's instruments, live
claudio audition                 # hear every preset, then pick one
claudio sessions                 # active sessions and their parts
claudio weather on               # weather textures (one Open-Meteo request every 30 min)
claudio daylight                 # today's sunrise, sunset and day-part boundaries
claudio help                     # everything else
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

Claudio listens for OTLP/HTTP JSON on `127.0.0.1:4319`. Agents instrumented with the [OpenTelemetry GenAI semantic conventions](https://github.com/open-telemetry/semantic-conventions-genai) need no configuration:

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
  otlphttp/claudio:
    endpoint: http://127.0.0.1:4319     # http://host.docker.internal:4319 from a Docker collector
    encoding: json
    compression: gzip
service:
  pipelines:
    traces:
      exporters: [otlphttp/claudio]     # alongside your existing exporters
```

The receiver binds to loopback only, accepts JSON (gzip allowed), rejects browser origins and non-loopback `Host` headers, caps request bodies, and rate-limits per service so a noisy source thins out without losing its errors or turn ends. Drop rules, sampling, `span_map` and `log_map` are configured under `"otel"` in `config.json`; see [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md).

## How it works

```
agent with OpenTelemetry instrumentation
   │  spans (execute_tool, invoke_agent)
   ▼
OpenTelemetry collector ── otlphttp exporter, encoding: json
   ▼
claudio otel   (one long-lived process on 127.0.0.1:4319)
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

- The receiver and the status page bind to `127.0.0.1` only.
- Nothing about your sessions leaves the machine. Claudio stores session IDs, their room seats and, for hook input, the working directory. It does not store prompts, tool input or tool output.
- Network calls are opt-in: weather (`claudio weather on`) sends one request to Open-Meteo every 30 minutes with your location rounded to about 10 km, and `claudio bed soundfont fetch` downloads the GeneralUser GS SoundFont from a pinned commit and checks its SHA-256.

## Documentation

| Document | What it covers |
|---|---|
| [CONDUCTING.md](docs/CONDUCTING.md) | How the room is conducted today: the orchestra, the conductor, the backing track, paging, the gain chain |
| [INTEGRATIONS.md](docs/INTEGRATIONS.md) | OTLP input in detail, and the hook-payload bridge |
| [CREATING_PRESETS.md](docs/CREATING_PRESETS.md) | Building a preset: renderers, voices, event maps |
| [SONIC_FRAMEWORK.md](docs/SONIC_FRAMEWORK.md) | The original upstream design brief, kept for history |
| [TRIGGER_SURFACE.md](docs/TRIGGER_SURFACE.md) | The original upstream Claude Code hook reference, kept for history |

## Development

```bash
git clone https://github.com/jenorris/claudio-symphony.git && cd claudio-symphony
python3 -m unittest discover -s tests      # about 370 tests, under a minute
./bin/claudio help
```

Pure Python and numpy. All DSP (additive synthesis, envelopes, FFT-convolved reverb) is in `synth.py` and each preset's `render.py`.

## Credits

- **rmtbb** created Claudio Symphony: the concept, the 36 presets and their sound design, and the original engine.
- **Ryan Decker** ([@allaspectsdev](https://github.com/allaspectsdev)) wrote the hardening in [rmtbb/claudio-symphony#2](https://github.com/rmtbb/claudio-symphony/pull/2): loopback-only web authentication, path-traversal guards, cross-process state locking, and preset import, export and undo.
- The GeneralUser GS SoundFont is by S. Christian Collins, downloaded on request and never bundled.
- Weather data, when enabled, comes from [Open-Meteo](https://open-meteo.com/).
- The ambient lineage the original brief cites: Brian Eno (*Music for Airports*), Harold Budd (*The Pearl*), Stars of the Lid, Nils Frahm (*Felt*), William Basinski.

## License

MIT. See [LICENSE](LICENSE) (© 2026 rmtbb).
