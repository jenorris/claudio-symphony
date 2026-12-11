# Live API

The receiver serves a small local API and the console (status, score and room views) on `http://127.0.0.1:8788/`. Change the port with `{"console": {"port": N}}` in `config.json`; turn it off with `{"console": {"enabled": false}}`.

## Authentication

- **Browser:** `GET /` sets an `HttpOnly`, `SameSite=Strict` cookie with a random token that changes each time the receiver starts.
- **Other clients:** send `Authorization: Bearer <token>`. The receiver writes the token to `<state dir>/console.token` with mode 600 (`~/Library/Application Support/Roomtone/state/console.token` on macOS).

Every `/api/` route needs one of the two. The server binds to `127.0.0.1` only, rejects non-loopback `Host` headers, and rejects `POST`s from foreign origins. `/api/v1/…` and `/api/…` are the same routes; new clients should use `/api/v1/`.

## Time

Every `at` is wall-clock epoch seconds at which the sound **reaches the speakers**. The mixer runs about 0.75 s ahead of the ear, so an `at` is usually slightly in the future when the event arrives. Draw at `at`, not on arrival. The stream's `hello.now` lets a client estimate its clock offset from the server's.

## Routes

| Method | Path | Body | Returns |
|---|---|---|---|
| GET | `/api/v1/status` | | The status snapshot (sound, receiver, key, progression, backing track, weather, sessions, waiting) plus `live: true` when the receiver serves it |
| GET | `/api/v1/song` | | The song snapshot (below), or `{"playing": false}` |
| GET | `/api/v1/stream` | | Server-sent events (below). 503 when a standalone server (not the receiver) is serving |
| POST | `/api/v1/sound` | `{"on": bool}` | Mute or unmute everything |
| POST | `/api/v1/volume` | `{"volume": 0..1}` | Master level |
| POST | `/api/v1/bed` | `{"enabled": bool, "style": name}` (either) | Backing track on/off and style |
| POST | `/api/v1/weather` | `{"enabled": bool}` | Weather textures on/off |
| POST | `/api/v1/room/next` | `{}` | Move the room to the next instrument family |

## The song snapshot

```json
{
  "playing": true,
  "style": "village", "part": "evening", "family": "air",
  "bpm": 88, "bars": 16, "form": "AABA", "beats_per_bar": 4,
  "bar_s": 2.7273,
  "t_bar1": 1797029593.165,
  "key": {"tonic_pc": 9, "tonic": "A", "mode": "major", "fifths": 3},
  "chords": [[{"name": "A", "root_pc": 9, "pcs": [1, 4, 9], "beat": 0}], ...],
  "melody": [[0, 76, 2], [2, 78, 2], ...],
  "swing": false
}
```

- `t_bar1` is when bar 1 of the current pass is heard. The song loops: bar `b` of pass `k` is heard at `t_bar1 + (k * bars + b) * bar_s`.
- `chords[b]` lists the chords in bar `b` (one, or two for eight-chord progressions); `beat` is where each starts (0 or 2). Names are spelled for the key (`F♯m`, `B♭`).
- `melody` is `[eighth, midi, length_in_eighths]`, with `eighth` counted from the start of bar 1 (8 per bar, 0–127). It is empty for the `ambient` and `pulse` styles, which have no melody. Grace notes and turns are not included.
- `key.fifths` is the key signature: positive for sharps, negative for flats (A major 3, A minor 0, F major −1).
- `swing: true` (lo-fi) means 8ths are played swung; notate them straight.

## Stream events

`GET /api/v1/stream` sends `event: <kind>` and `data: <json>` lines, with `id:` set to a sequence number (reconnects resume with `Last-Event-ID`). An idle stream sends a `: ping` comment every 15 s. Every event also carries `t`, the server time it was published.

| Event | Data | When |
|---|---|---|
| `hello` | `now`, `song` (snapshot), `waiting` (list) | First, on connect |
| `song` | a song snapshot | When the song changes: a new style or day part, a key change, a held chord, the track starting or stopping |
| `bar` | `bar` (0-based), `at`, `section` (`A`/`B`), `chord` (name of its first chord) | At each bar line (published within about 0.4 s of `at`) |
| `note` | `at`, `midi` (float, or `null` for unpitched samples), `voice`, `preset`, `gain` (0–1), `echo` (bool), `session` (slug), `role` (`lead`/`counter`/`bass`/`bells`, or absent), `event`, `tool` | Each note the mixer will play. `event` is the agent event (`PostToolUse`, `PreToolUse`, `Stop`, `SubagentStop`, `PostToolUseFailure`, `Notification`…), or `page` (someone is waiting on you), `echo` (a quiet replay while a session works) or `nudge` (everyone has gone quiet) |
| `wait` | `waiting`: `[{session, reason, since, pages}]` | When the list of sessions waiting on you changes |

Echo taps (`echo: true`) are quieter repeats of a note a few hundred milliseconds later; a view may draw them fainter or skip them.

## Driving it without agents

`python3 tools/fake_agents.py [--port 4319] [--sessions 2]` posts realistic OTLP spans (tool calls in bursts, sub-agent returns, turn ends, the odd failure) from made-up sessions, for demos and development.
