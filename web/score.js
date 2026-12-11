// Roomtone score view: the backing track's 16-bar song as a grand staff, with
// a playhead and the agents' event notes drawn live on top (docs/LIVE_API.md).
// Plain SVG built with createElementNS; text goes in with textContent only.
"use strict";

(function () {
  // ======================================================================
  // Music theory and layout rules (pure; run under node for tests)
  // ======================================================================
  const E = 8;                                   // eighths per 4/4 bar
  const NAT_PC = [0, 2, 4, 5, 7, 9, 11];         // C D E F G A B
  const SHARP_ORDER = [3, 0, 4, 1, 5, 2, 6];     // F C G D A E B (letter index, C = 0)
  const FLAT_ORDER = [6, 2, 5, 1, 4, 0, 3];      // B E A D G C F
  const mod = (a, n) => ((a % n) + n) % n;

  // Diatonic staff steps: octave * 7 + letter (C4 = 28). Lines are bottom, +2 … top.
  const STAVES = {
    treble: { bottom: 30, mid: 34, top: 38 },    // E4 … F5
    bass: { bottom: 18, mid: 22, top: 26 },      // G2 … A3
  };
  // Key-signature positions (staff steps), standard placement.
  const KEYSIG = {
    treble: { sharp: [38, 35, 39, 36, 33, 37, 34], flat: [34, 37, 33, 36, 32, 35, 31] },
    bass: { sharp: [24, 21, 25, 22, 19, 23, 20], flat: [20, 23, 19, 22, 18, 21, 17] },
  };

  function keyAlter(fifths, letter) {
    if (fifths > 0) return SHARP_ORDER.slice(0, fifths).includes(letter) ? 1 : 0;
    if (fifths < 0) return FLAT_ORDER.slice(0, -fifths).includes(letter) ? -1 : 0;
    return 0;
  }

  // Spell a MIDI pitch in the key. Diatonic notes take the key's spelling;
  // chromatic ones the usual degree spellings: in major ♭2 ♭3 ♯4 ♭6 ♭7, in
  // minor ♭2 ♮3 ♯4 ♮6 ♮7 (raised 6th and leading tone). That is a 12-wide
  // window on the line of fifths around the key signature.
  function spell(midi, fifths, minor) {
    const m = Math.round(midi);
    const pc = mod(m, 12);
    let q = fifths - (minor ? 2 : 5);              // line of fifths: C = 0, G = 1, F = -1
    while (mod(7 * q, 12) !== pc) q++;
    const letter = SHARP_ORDER[mod(q + 1, 7)];
    const alter = Math.floor((q + 1) / 7);
    const octave = (m - alter - NAT_PC[letter]) / 12 - 1;
    return { midi: m, letter, alter, octave, d: octave * 7 + letter };
  }

  // Spell with a given letter and alteration (the chord symbol's root), when
  // it names this pitch; otherwise fall back to the key's spelling.
  function spellAs(midi, hint, fifths, minor) {
    const m = Math.round(midi);
    if (hint && mod(NAT_PC[hint.letter] + hint.alter - m, 12) === 0) {
      const octave = (m - hint.alter - NAT_PC[hint.letter]) / 12 - 1;
      return { midi: m, letter: hint.letter, alter: hint.alter, octave, d: octave * 7 + hint.letter };
    }
    return spell(m, fifths, minor);
  }

  function rootSpelling(name) {
    const r = /^([A-G])([\u266F#\u266Db]?)/.exec(name || "");
    if (!r) return null;
    return { letter: "CDEFGAB".indexOf(r[1]), alter: r[2] === "\u266F" || r[2] === "#" ? 1 : r[2] ? -1 : 0 };
  }

  // Notatable pieces for a note at eighth `p` (0..7) lasting `r` eighths
  // within the bar. 4/4 rules: show beat 3 unless the note starts on beat 1;
  // syncopations (eighth-quarter-eighth, quarter-half-quarter, eighth-dotted
  // quarter) stay whole when they end on a beat.
  function allowedNote(p, v, r) {
    switch (v) {
      case 8: case 6: return p === 0;
      case 4: return p === 0 || p === 4 || (p === 2 && r === 4);
      case 3: return p === 0 || p === 4 || ((p === 1 || p === 5) && r === 3);
      case 2: return p % 2 === 0 || ((p === 1 || p === 5) && r === 2);
      default: return true;
    }
  }
  function splitNote(p, r) {
    const out = [];
    while (r > 0) {
      const v = [8, 6, 4, 3, 2, 1].find((x) => x <= r && allowedNote(p, x, r));
      out.push(v); p += v; r -= v;
    }
    return out;
  }
  // Rests: no dotted rests; a rest never hides a beat it does not start on.
  function splitRest(p, r) {
    const out = [];
    while (r > 0) {
      const v = [4, 2, 1].find((x) => x <= r && p % x === 0);
      out.push(v); p += v; r -= v;
    }
    return out;
  }

  // [[start eighth, midi, length], …] -> bars of events
  // {pos, len, midi|null, tiePrev, tieNext, rest, measureRest}. Overlaps are
  // clipped (one voice); notes are cut at barlines and tied.
  function buildBars(notes, nBars) {
    const total = nBars * E;
    const list = (notes || [])
      .map((n) => ({ s: Math.round(n[0]), m: n[1], l: Math.round(n[2]), hint: n[3] || null }))
      .filter((n) => n.s >= 0 && n.s < total && n.l > 0 && Number.isFinite(n.m))
      .sort((a, b) => a.s - b.s);
    const bars = Array.from({ length: nBars }, () => []);
    list.forEach((n, i) => {
      const next = i + 1 < list.length ? list[i + 1].s : total;
      const end = Math.min(n.s + n.l, next, total);
      if (end <= n.s) return;
      const pieces = [];
      for (let b = Math.floor(n.s / E); b * E < end; b++) {
        let p = Math.max(n.s, b * E) - b * E;
        const r = Math.min(end, (b + 1) * E) - b * E - p;
        for (const v of splitNote(p, r)) { pieces.push({ bar: b, pos: p, len: v }); p += v; }
      }
      pieces.forEach((pc, k) => {
        bars[pc.bar].push({ pos: pc.pos, len: pc.len, midi: n.m, hint: n.hint, rest: false,
                            tiePrev: k > 0, tieNext: k < pieces.length - 1 });
      });
    });
    bars.forEach((evs, b) => {
      if (!evs.length) { bars[b] = [{ pos: 0, len: E, midi: null, rest: true, measureRest: true }]; return; }
      const filled = [];
      let p = 0;
      const gap = (to) => {
        for (const v of splitRest(p, to - p)) { filled.push({ pos: p, len: v, midi: null, rest: true }); p += v; }
      };
      for (const ev of evs) { if (ev.pos > p) gap(ev.pos); filled.push(ev); p = ev.pos + ev.len; }
      if (p < E) gap(E);
      bars[b] = filled;
    });
    return bars;
  }

  // Spell notes and mark accidentals: shown only where a note departs from
  // the key signature or from an earlier accidental at the same staff
  // position in the bar. A tie carries its accidental without restating it,
  // but not into the next bar's other notes.
  function markAccidentals(bars, fifths, minor) {
    for (const evs of bars) {
      const state = {};
      for (const ev of evs) {
        if (ev.rest) continue;
        ev.sp = spellAs(ev.midi, ev.hint, fifths, minor);
        if (ev.tiePrev) continue;
        const d = ev.sp.d;
        const cur = d in state ? state[d] : keyAlter(fifths, ev.sp.letter);
        if (ev.sp.alter !== cur) { ev.acc = ev.sp.alter; state[d] = ev.sp.alter; }
      }
    }
    return bars;
  }

  // Beam eighths: four in a half bar (beats 1–2 or 3–4) share one beam;
  // otherwise beam within each beat. Rests and longer notes break beams.
  function beamGroups(evs) {
    const runs = [];
    let run = [];
    for (const ev of evs) {
      const eighth = !ev.rest && ev.len === 1;
      const last = run[run.length - 1];
      if (eighth && last && ev.pos === last.pos + 1 && Math.floor(ev.pos / 4) === Math.floor(last.pos / 4)) run.push(ev);
      else { if (run.length) runs.push(run); run = eighth ? [ev] : []; }
    }
    if (run.length) runs.push(run);
    const groups = [];
    for (const r of runs) {
      if (r.length === 4) { groups.push(r); continue; }
      let g = [];
      for (const ev of r) {
        if (g.length && Math.floor(ev.pos / 2) !== Math.floor(g[0].pos / 2)) { if (g.length > 1) groups.push(g); g = []; }
        g.push(ev);
      }
      if (g.length > 1) groups.push(g);
    }
    return groups;
  }

  // Stem direction for one note or a beamed group: the note farthest from
  // the middle line decides; on the middle line (or a tie) stems go down.
  function stemDir(ds, mid) {
    let far = 0;
    for (const d of ds) if (Math.abs(d - mid) > Math.abs(far)) far = d - mid;
    return far < 0 ? "up" : "down";
  }

  // Root position for the bass line: E2 (40) … D3 (50). D♯/E♭ cannot fit
  // that 11-semitone window, so it takes 51 (E♭3/D♯3, on the staff).
  function bassMidi(rootPc) {
    const m = 40 + mod(rootPc - 4, 12);
    return m <= 50 ? m : 51;
  }

  function bassNotes(chords, nBars) {
    const out = [];
    for (let b = 0; b < nBars; b++) {
      const bar = (chords && chords[b]) || [];
      bar.forEach((c, i) => {
        const start = Math.max(0, Math.min(E - 1, (c.beat | 0) * 2));
        const end = i + 1 < bar.length ? Math.max(0, Math.min(E, (bar[i + 1].beat | 0) * 2)) : E;
        if (end > start && Number.isFinite(c.root_pc)) out.push([b * E + start, bassMidi(c.root_pc), end - start, rootSpelling(c.name)]);
      });
    }
    return out;
  }

  const Theory = { E, STAVES, KEYSIG, keyAlter, spell, spellAs, rootSpelling, splitNote, splitRest, buildBars,
                   markAccidentals, beamGroups, stemDir, bassMidi, bassNotes };

  if (typeof module === "object" && module.exports) module.exports = Theory;
  if (typeof document === "undefined") return;

  // ======================================================================
  // Engraving (SVG)
  // ======================================================================
  const NS = "http://www.w3.org/2000/svg";
  const GLYPH_FONT = '"Apple Symbols", "Bravura", serif';
  const NUM_FONT = '"Times New Roman", Times, serif';
  const TEXT_FONT = '"Iowan Old Style", Palatino, Georgia, serif';
  const G = {
    treble: "\u{1D11E}", bass: "\u{1D122}", sharp: "♯", flat: "♭", natural: "♮",
    dsharp: "\u{1D12A}", dflat: "\u{1D12B}", quarter: "♩", eighth: "♪", beamed: "♫",
  };
  const ACC = { "-2": G.dflat, "-1": G.flat, "0": G.natural, "1": G.sharp, "2": G.dsharp };
  // Ink boxes in em, y up: [left, right, bottom, top]. Read from Apple
  // Symbols' glyf table; used when canvas text metrics are unavailable.
  const FALLBACK = {
    [G.treble]: [0.028, 0.306, -0.077, 0.656], [G.bass]: [0.031, 0.561, 0.012, 0.656],
    [G.sharp]: [0.075, 0.385, -0.098, 0.623], [G.flat]: [0.074, 0.303, -0.063, 0.639],
    [G.natural]: [0.097, 0.283, -0.097, 0.621], [G.dsharp]: [0.068, 0.331, 0.163, 0.447],
    [G.dflat]: [0.082, 0.514, -0.063, 0.639], [G.quarter]: [0.053, 0.245, -0.001, 0.467],
    [G.eighth]: [0.055, 0.396, 0.001, 0.47], [G.beamed]: [0.06, 0.465, 0, 0.53],
  };
  const DIGIT_BOX = [0.025, 0.459, 0, 0.676];
  const ROLES = ["lead", "counter", "bass", "bells"];
  const STYLE_NAMES = { ambient: "Ambient", lofi: "Lo-fi", village: "Village", cafe: "Café", pulse: "Pulse" };
  const FADE_S = 6, MAX_EVENTS = 150;

  const r2 = (v) => Math.round(v * 100) / 100;
  let measureCtx = null;
  const boxCache = new Map();
  function inkBox(ch, font, weight) {
    const key = `${weight || ""}|${font}|${ch}`;
    if (boxCache.has(key)) return boxCache.get(key);
    let box = FALLBACK[ch] || (/\d/.test(ch) ? DIGIT_BOX : [0, 0.5, 0, 0.7]);
    try {
      if (!measureCtx) measureCtx = document.createElement("canvas").getContext("2d");
      if (measureCtx) {
        measureCtx.font = `${weight || "normal"} 200px ${font}`;
        const m = measureCtx.measureText(ch);
        if (m.actualBoundingBoxAscent !== undefined && m.actualBoundingBoxAscent + m.actualBoundingBoxDescent > 10) {
          box = [-m.actualBoundingBoxLeft / 200, m.actualBoundingBoxRight / 200,
                 -m.actualBoundingBoxDescent / 200, m.actualBoundingBoxAscent / 200];
        }
      }
    } catch (e) { /* keep the fallback */ }
    boxCache.set(key, box);
    return box;
  }

  function el(name, attrs, parent) {
    const e = document.createElementNS(NS, name);
    for (const k in attrs) e.setAttribute(k, typeof attrs[k] === "number" ? r2(attrs[k]) : attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  function html(tag, cls, text, parent) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    if (parent) parent.appendChild(e);
    return e;
  }

  // Place a glyph by its ink box. h: {left|right|cx}; v: {top|bottom|cy}.
  function glyph(parent, ch, fs, h, v, opts) {
    const o = opts || {};
    const font = o.font || GLYPH_FONT;
    const [x0, x1, y0, y1] = inkBox(ch, font, o.weight);
    let x = 0, y = 0;
    if (h.left !== undefined) x = h.left - x0 * fs;
    else if (h.right !== undefined) x = h.right - x1 * fs;
    else x = h.cx - ((x0 + x1) / 2) * fs;
    if (v.bottom !== undefined) y = v.bottom + y0 * fs;
    else if (v.top !== undefined) y = v.top + y1 * fs;
    else y = v.cy + ((y0 + y1) / 2) * fs;
    const t = el("text", { x, y, "font-size": fs, "font-family": font }, parent);
    if (o.weight) t.setAttribute("font-weight", o.weight);
    if (o.cls) t.setAttribute("class", o.cls);
    t.textContent = ch;
    return { el: t, left: x + x0 * fs, right: x + x1 * fs, top: y - y1 * fs, bottom: y - y0 * fs };
  }

  // A (rotated) ellipse as a path; optional hole (evenodd) for open heads.
  function ellipseD(cx, cy, rx, ry, deg) {
    const a = (deg * Math.PI) / 180;
    const dx = rx * Math.cos(a), dy = rx * Math.sin(a);
    return `M${r2(cx + dx)} ${r2(cy + dy)}A${r2(rx)} ${r2(ry)} ${deg} 1 1 ${r2(cx - dx)} ${r2(cy - dy)}` +
           `A${r2(rx)} ${r2(ry)} ${deg} 1 1 ${r2(cx + dx)} ${r2(cy + dy)}Z`;
  }

  // ---------------- state ----------------
  const state = {
    host: null, card: null, svg: null, under: null, over: null, empty: null, note: null,
    caption: null, legend: null, song: null, layout: null, width: 0, raf: 0,
    events: [], chordNow: null,
  };

  function svgWidth() {
    const r = state.svg.getBoundingClientRect ? state.svg.getBoundingClientRect().width : state.svg.clientWidth;
    return Math.round(r || 0);
  }

  function visible() { return document.body && document.body.dataset.view === "score"; }

  function mount() {
    if (state.host) return true;
    const host = document.getElementById("view-score");
    if (!host) return false;
    state.host = host;
    const card = html("section", "score-card", null, host);
    card.setAttribute("aria-label", "Score");
    state.card = card;
    state.empty = html("p", "score-empty", null, card);
    state.note = html("p", "score-note", "No melody in this style. The event notes below are the tune.", card);
    state.svg = el("svg", { class: "score-svg", role: "img", "aria-label": "Score of the backing track" }, card);
    state.caption = html("p", "score-caption", null, card);
    state.legend = html("ul", "score-legend", null, card);
    for (const r of ROLES) {
      const li = html("li", null, null, state.legend);
      html("span", `score-swatch role-${r}`, null, li);
      li.append(document.createTextNode(r));
    }
    const ring = html("li", null, null, state.legend);
    html("span", "score-swatch score-ring", null, ring);
    ring.append(document.createTextNode("page (waiting on you)"));
    const echo = html("li", null, null, state.legend);
    html("span", "score-swatch score-echo role-lead", null, echo);
    echo.append(document.createTextNode("echo"));
    return true;
  }

  function showEmpty(on) {
    state.empty.hidden = !on;
    state.svg.style.display = on ? "none" : "";
    state.caption.hidden = on;
    state.legend.hidden = on;
    if (on) {
      state.note.hidden = true;
      state.empty.replaceChildren(
        document.createTextNode("The backing track is off. Turn it on from Status, or "),
        Object.assign(document.createElement("code"), { textContent: "roomtone bed on" }),
        document.createTextNode("."));
    }
  }

  function captionText(song) {
    const parts = [];
    parts.push(STYLE_NAMES[song.style] || (song.style ? song.style[0].toUpperCase() + song.style.slice(1) : "—"));
    if (song.part) parts.push(song.part);
    if (song.bpm) parts.push(`♩ = ${song.bpm}`);
    if (song.key) parts.push(`${song.key.tonic} ${song.key.mode}`);
    return parts.join(" · ");
  }

  // ---------------- static score ----------------
  function render(song) {
    if (!mount()) return;
    state.song = song || null;
    state.layout = null;
    state.chordNow = null;
    state.svg.replaceChildren();
    if (!song || !song.playing || !Array.isArray(song.chords) || !song.chords.length) {
      showEmpty(true);
      stop();
      return;
    }
    showEmpty(false);
    const melody = Array.isArray(song.melody) ? song.melody : [];
    state.note.hidden = melody.length > 0;
    state.caption.textContent = captionText(song);

    const W = Math.max(720, svgWidth() || 1200);
    state.width = W;
    state.layout = engrave(state.svg, song, W);
    kick();
  }

  function engrave(svg, song, W) {
    const S = Math.max(8, Math.min(10, W / 150));
    const fifths = Math.max(-7, Math.min(7, (song.key && song.key.fifths) | 0));
    const minor = !!(song.key && song.key.mode === "minor");
    const nBars = Math.max(1, song.bars || song.chords.length);
    const perSys = 4;
    const nSys = Math.ceil(nBars / perSys);
    const form = typeof song.form === "string" ? song.form : "";
    const beats = song.beats_per_bar || 4;
    const melody = Array.isArray(song.melody) ? song.melody : [];

    const treble = markAccidentals(buildBars(melody, nBars), fifths, minor);
    const bass = markAccidentals(buildBars(bassNotes(song.chords, nBars), nBars), fifths, minor);

    // horizontal frame
    const sysX = 6.2 * S;                        // staff lines start (left barline)
    const rightX = W - 1.2 * S;
    const accFs = 2.7 * S / 0.721;               // sharp ink ≈ 2.7 spaces
    const trebleFs = 7.4 * S / 0.733;            // G clef ink ≈ 7.4 spaces
    const bassFs = 3.45 * S / 0.644;             // F clef ink ≈ 3.45 spaces
    const clefX = sysX + 0.9 * S;
    const clefW = Math.max(inkW(G.treble, trebleFs), inkW(G.bass, bassFs));
    const ksX = clefX + clefW + 1.0 * S;
    const ksStep = (fifths >= 0 ? inkW(G.sharp, accFs) : inkW(G.flat, accFs)) + 0.25 * S;
    const ksEnd = ksX + Math.abs(fifths) * ksStep;
    const tsFs = 2.0 * S / DIGIT_BOX[3];
    const tsW = 2.4 * S;

    // vertical frame per system
    const tempoPad = 3.2 * S;                     // first system: tempo / swing marking
    const systems = [];
    let y = 0.6 * S;
    for (let s = 0; s < nSys; s++) {
      const bars = [];
      for (let b = s * perSys; b < Math.min(nBars, (s + 1) * perSys); b++) bars.push(b);
      let maxD = STAVES.treble.top;
      for (const b of bars) for (const ev of treble[b]) if (!ev.rest) maxD = Math.max(maxD, ev.sp.d);
      const noteTop = (STAVES.treble.top - maxD) * S / 2 - 0.6 * S;   // relative to top line
      const chordDy = Math.min(-3.6 * S, noteTop - 1.4 * S);           // chord baseline
      const top = y + (s === 0 ? tempoPad : 0) - chordDy + 2.1 * S;
      const sys = { index: s, bars, trebleTop: top, chordY: top + chordDy, highlightTop: top + chordDy - 2.2 * S };
      sys.bassTop = top + 4 * S + 7 * S;
      sys.bottom = sys.bassTop + 4 * S + 3.2 * S;
      const contentX = (s === 0 ? ksEnd + 1.0 * S + tsW : ksEnd) + 1.4 * S;
      sys.contentX = contentX;
      const bw = (rightX - contentX) / perSys;
      sys.barGeo = bars.map((b, i) => {
        const x = contentX + i * bw;
        const padL = 1.9 * S, padR = b === nBars - 1 ? 2.6 * S : 0.9 * S;
        return { bar: b, x, w: bw, padL, slot: (bw - padL - padR) / E };
      });
      systems.push(sys);
      y = sys.bottom + 1.2 * S;
    }
    const H = y;
    svg.setAttribute("viewBox", `0 0 ${W} ${r2(H)}`);

    const layout = { S, W, H, systems, nBars, fifths, minor, chordEls: [], song, rightX };
    const barGeo = [];
    for (const sys of systems) for (const g of sys.barGeo) { g.sys = sys; barGeo[g.bar] = g; }
    layout.barGeo = barGeo;
    const headX = (b, pos) => barGeo[b].x + barGeo[b].padL + 0.7 * S + pos * barGeo[b].slot;
    layout.headX = headX;

    const under = el("g", { class: "score-under" }, svg);
    const ink = el("g", { class: "score-ink" }, svg);
    const over = el("g", { class: "score-over" }, svg);
    state.under = under;
    state.over = over;

    const staffY = (sys, staff, d) => {
      const bottomY = (staff === "treble" ? sys.trebleTop : sys.bassTop) + 4 * S;
      return bottomY - (d - STAVES[staff].bottom) * S / 2;
    };
    layout.staffY = staffY;

    // tempo and swing marking, above system 1
    {
      const sys = systems[0];
      const base = sys.chordY - 2.4 * S;
      let x = sysX;
      const q = glyph(ink, G.quarter, 3.2 * S, { left: x }, { bottom: base + 0.12 * S });
      const t = el("text", { x: q.right + 0.45 * S, y: base, "font-size": 1.75 * S, "font-family": TEXT_FONT,
                             "font-weight": "bold", class: "score-tempo" }, ink);
      t.textContent = `= ${song.bpm || "?"}`;
      x = q.right + 0.45 * S + 1.75 * S * (1.1 + String(song.bpm || "?").length * 0.55);
      if (song.swing) swingMark(ink, x + 1.6 * S, base, S);
    }

    for (const sys of systems) {
      const sTop = sys.trebleTop, bTop = sys.bassTop;
      const lastX = sys.barGeo[sys.barGeo.length - 1].x + sys.barGeo[sys.barGeo.length - 1].w;
      // staves
      for (const top of [sTop, bTop]) {
        for (let i = 0; i < 5; i++) el("line", { x1: sysX, x2: lastX, y1: top + i * S, y2: top + i * S, class: "sl", "stroke-width": 0.11 * S }, ink);
      }
      // system barline, brace, rehearsal letter
      el("line", { x1: sysX, x2: sysX, y1: sTop, y2: bTop + 4 * S, class: "bl", "stroke-width": 0.16 * S }, ink);
      brace(ink, sysX - 0.35 * S, sTop, bTop + 4 * S, S);
      const letter = form[sys.index] || "";
      if (letter) {
        const bx = sysX - 5.6 * S, bs = 2.5 * S, by = sTop + 0.75 * S;
        el("rect", { x: bx, y: by, width: bs, height: bs, rx: 0.15 * S, class: "rm-box", "stroke-width": 0.13 * S }, ink);
        const t = el("text", { x: bx + bs / 2, y: by + bs / 2 + 0.6 * S, "font-size": 1.7 * S, "text-anchor": "middle",
                               "font-family": TEXT_FONT, class: "rm" }, ink);
        t.textContent = letter;
      }
      // clefs
      glyph(ink, G.treble, trebleFs, { left: clefX }, { bottom: sTop + 4 * S + 1.75 * S });
      glyph(ink, G.bass, bassFs, { left: clefX }, { top: bTop - 0.02 * S });
      // key signature
      for (const staff of ["treble", "bass"]) {
        const ds = fifths >= 0 ? KEYSIG[staff].sharp.slice(0, fifths) : KEYSIG[staff].flat.slice(0, -fifths);
        ds.forEach((d, i) => accidental(ink, fifths >= 0 ? 1 : -1, ksX + i * ksStep, staffY(sys, staff, d), accFs, S, "left"));
      }
      // time signature
      if (sys.index === 0) {
        const cx = ksEnd + 1.0 * S + tsW / 2 - 0.3 * S;
        for (const top of [sTop, bTop]) {
          glyph(ink, String(beats), tsFs, { cx }, { top: top + 0.02 * S }, { font: NUM_FONT, weight: "bold" });
          glyph(ink, "4", tsFs, { cx }, { bottom: top + 4 * S - 0.02 * S }, { font: NUM_FONT, weight: "bold" });
        }
      }
      // barlines
      sys.barGeo.forEach((g) => {
        const x = g.x + g.w;
        if (g.bar === nBars - 1) endRepeat(ink, x, sTop, bTop, S);
        else el("line", { x1: x, x2: x, y1: sTop, y2: bTop + 4 * S, class: "bl", "stroke-width": 0.16 * S }, ink);
      });
      // chord symbols
      for (const g of sys.barGeo) {
        (song.chords[g.bar] || []).forEach((c) => {
          const pos = Math.max(0, Math.min(E - 1, (c.beat | 0) * 2));
          const t = el("text", { x: headX(g.bar, pos) - 0.65 * S, y: sys.chordY, "font-size": 1.9 * S,
                                 "font-family": TEXT_FONT, class: "chord-sym" }, ink);
          chordText(t, c.name || "");
          layout.chordEls.push({ bar: g.bar, pos, el: t });
        });
      }
      // notes and rests
      for (const [staff, bars] of [["treble", treble], ["bass", bass]]) {
        for (const g of sys.barGeo) drawBar(ink, layout, sys, staff, bars[g.bar], g, accFs);
      }
    }
    // ties (may cross systems)
    for (const [staff, bars] of [["treble", treble], ["bass", bass]]) drawTies(ink, layout, staff, bars);
    return layout;
  }

  // Chord symbol: accidentals from the music font, a little raised.
  function chordText(t, name) {
    let raised = false;
    for (const part of name.split(/([\u266F\u266D\u266E])/)) {
      if (!part) continue;
      const acc = /[\u266F\u266D\u266E]/.test(part);
      const sp = document.createElementNS(NS, "tspan");
      if (acc) { sp.setAttribute("font-family", GLYPH_FONT); sp.setAttribute("font-size", "0.92em"); sp.setAttribute("font-style", "normal"); }
      if (acc !== raised) { sp.setAttribute("dy", acc ? "-0.32em" : "0.3em"); raised = acc; }
      sp.textContent = part;
      t.appendChild(sp);
    }
  }

  function inkW(ch, fs, font) { const b = inkBox(ch, font || GLYPH_FONT); return (b[1] - b[0]) * fs; }

  function accidental(parent, alter, xEdge, y, fs, S, edge, cls) {
    const ch = ACC[String(alter)];
    const h = edge === "left" ? { left: xEdge } : { right: xEdge };
    // Flats: the bowl sits on the note's line or space; ♯ ♮ 𝄪 centre on it.
    const v = alter < 0 ? { bottom: y + 0.62 * S } : { cy: y };
    return glyph(parent, ch, fs, h, v, cls ? { cls } : undefined);
  }

  // ---- one bar of one staff ----
  function drawBar(parent, L, sys, staff, evs, g, accFs) {
    const S = L.S;
    const st = STAVES[staff];
    const top = staff === "treble" ? sys.trebleTop : sys.bassTop;
    const midY = top + 2 * S;
    const yOf = (d) => L.staffY(sys, staff, d);
    const beamed = new Set();
    const groups = beamGroups(evs);
    groups.forEach((grp) => grp.forEach((ev) => beamed.add(ev)));
    for (const ev of evs) {
      if (ev.rest) {
        drawRest(parent, ev, ev.measureRest ? g.x + g.w / 2 : L.headX(g.bar, ev.pos), midY, S);
        continue;
      }
      const d = ev.sp.d;
      const cx = L.headX(g.bar, ev.pos);
      const cy = yOf(d);
      ev.x = cx; ev.y = cy; ev.sys = sys; ev.staff = staff;
      const head = ev.len >= 8 ? "whole" : ev.len >= 4 ? "half" : "black";
      const hw = noteHead(parent, cx, cy, head, S);
      ledgers(parent, cx, d, st, yOf, hw, S, "ll");
      const ledgered = d <= st.bottom - 2 || d >= st.top + 2;
      if (ev.acc !== undefined) accidental(parent, ev.acc, cx - hw - (ledgered ? 0.5 : 0.28) * S, cy, accFs, S, "right");
      ev.dotted = ev.len === 3 || ev.len === 6;
      if (ev.dotted) {
        const onLine = mod(d - st.bottom, 2) === 0;
        el("circle", { cx: cx + hw + 0.5 * S, cy: onLine ? cy - 0.5 * S : cy, r: 0.21 * S, class: "ink" }, parent);
      }
      ev.dir = head === "whole" ? (d < st.mid ? "up" : "down") : null;
      if (head !== "whole" && !beamed.has(ev)) {
        const dir = stemDir([d], st.mid);
        ev.dir = dir;
        const len = 3.5 * S;
        const sx = dir === "up" ? cx + hw - 0.06 * S : cx - hw + 0.06 * S;
        const sy0 = dir === "up" ? cy - 0.18 * S : cy + 0.18 * S;
        let sy1 = dir === "up" ? Math.min(cy - len, midY) : Math.max(cy + len, midY);
        if (ev.len === 1) sy1 += dir === "up" ? -0.25 * S : 0.25 * S;
        el("line", { x1: sx, x2: sx, y1: sy0, y2: sy1, class: "stem", "stroke-width": 0.12 * S }, parent);
        if (ev.len === 1) flag(parent, sx - 0.06 * S, sy1, dir, S);
      }
    }
    for (const grp of groups) drawBeam(parent, grp, st, midY, S);
  }

  function noteHead(parent, cx, cy, kind, S, cls) {
    if (kind === "whole") {
      const d = ellipseD(cx, cy, 0.78 * S, 0.48 * S, 0) + ellipseD(cx, cy, 0.4 * S, 0.26 * S, 40);
      el("path", { d, "fill-rule": "evenodd", class: cls || "ink" }, parent);
      return 0.78 * S;
    }
    if (kind === "half") {
      const d = ellipseD(cx, cy, 0.66 * S, 0.45 * S, -20) + ellipseD(cx, cy, 0.54 * S, 0.2 * S, -32);
      el("path", { d, "fill-rule": "evenodd", class: cls || "ink" }, parent);
      return 0.64 * S;
    }
    el("path", { d: ellipseD(cx, cy, 0.66 * S, 0.45 * S, -20), class: cls || "ink" }, parent);
    return 0.64 * S;
  }

  function ledgers(parent, cx, d, st, yOf, hw, S, cls) {
    const x1 = cx - hw - 0.32 * S, x2 = cx + hw + 0.32 * S;
    for (let l = st.bottom - 2; l >= d; l -= 2) el("line", { x1, x2, y1: yOf(l), y2: yOf(l), class: cls, "stroke-width": 0.16 * S }, parent);
    for (let l = st.top + 2; l <= d; l += 2) el("line", { x1, x2, y1: yOf(l), y2: yOf(l), class: cls, "stroke-width": 0.16 * S }, parent);
  }

  function flag(parent, sx, sy, dir, S) {
    const k = dir === "up" ? 1 : -1;
    const p = (x, y) => `${r2(sx + x * S)} ${r2(sy + k * y * S)}`;
    const d = `M${p(0, 0)}L${p(0.12, 0)}C${p(0.2, 0.95)} ${p(1.35, 1.25)} ${p(1.0, 2.9)}` +
              `C${p(0.98, 2.98)} ${p(0.9, 2.98)} ${p(0.92, 2.86)}C${p(1.08, 1.85)} ${p(0.45, 1.5)} ${p(0.06, 1.35)}Z`;
    el("path", { d, class: "ink" }, parent);
  }

  function drawBeam(parent, grp, st, midY, S) {
    const ds = grp.map((ev) => ev.sp.d);
    const dir = stemDir(ds, st.mid);
    const up = dir === "up";
    const hw = 0.64 * S;
    const xs = grp.map((ev) => (up ? ev.x + hw - 0.06 * S : ev.x - hw + 0.06 * S));
    const ys = grp.map((ev) => ev.y);
    const n = grp.length;
    // slant follows first → last, at most one space; flat if an inner note
    // is more extreme than both ends (concave contour).
    let dy = ys[n - 1] - ys[0];
    const inner = ys.slice(1, -1);
    const ext = up ? Math.min(...ys.slice(0, 1), ys[n - 1]) : Math.max(ys[0], ys[n - 1]);
    if (inner.some((v) => (up ? v < ext : v > ext))) dy = 0;
    const slantY = Math.sign(dy) * Math.min(Math.abs(dy) / 2, 1.0 * S);
    const slope = xs[n - 1] > xs[0] ? slantY / (xs[n - 1] - xs[0]) : 0;
    const L = 3.25 * S;
    let base = up ? Infinity : -Infinity;
    grp.forEach((ev, i) => {
      const b = up ? ys[i] - L - slope * (xs[i] - xs[0]) : ys[i] + L - slope * (xs[i] - xs[0]);
      base = up ? Math.min(base, b) : Math.max(base, b);
      // reach the middle line from far ledger notes
      const m = midY - slope * (xs[i] - xs[0]);
      base = up ? Math.min(base, m) : Math.max(base, m);
    });
    const beamY = (x) => base + slope * (x - xs[0]);
    grp.forEach((ev, i) => {
      ev.dir = dir;
      el("line", { x1: xs[i], x2: xs[i], y1: up ? ev.y - 0.18 * S : ev.y + 0.18 * S, y2: beamY(xs[i]),
                   class: "stem", "stroke-width": 0.12 * S }, parent);
    });
    const t = 0.5 * S * (up ? 1 : -1);
    const xa = xs[0] - 0.06 * S, xb = xs[n - 1] + 0.06 * S;
    const d = `M${r2(xa)} ${r2(beamY(xa))}L${r2(xb)} ${r2(beamY(xb))}L${r2(xb)} ${r2(beamY(xb) + t)}L${r2(xa)} ${r2(beamY(xa) + t)}Z`;
    el("path", { d, class: "ink" }, parent);
  }

  // Rests: whole and half as blocks; quarter and eighth as drawn shapes
  // (Apple Symbols has no rest glyphs).
  function drawRest(parent, ev, cx, midY, S) {
    if (ev.len === 8) {               // hangs from the 4th line
      el("rect", { x: cx - 0.65 * S, y: midY - 1 * S, width: 1.3 * S, height: 0.55 * S, class: "ink" }, parent);
    } else if (ev.len === 4) {        // sits on the middle line
      el("rect", { x: cx - 0.65 * S, y: midY - 0.55 * S, width: 1.3 * S, height: 0.55 * S, class: "ink" }, parent);
    } else if (ev.len === 2) {        // zigzag, 3 spaces tall, centred on the middle line
      const p = (x, y) => `${r2(cx + (x - 0.62) * S)} ${r2(midY + (y - 1.5) * S)}`;
      const g = el("g", { class: "rest4" }, parent);
      el("path", { d: `M${p(0.3, 0.04)}L${p(0.9, 0.8)}`, "stroke-width": 0.17 * S, class: "rs" }, g);
      el("path", { d: `M${p(0.78, 0.6)}C${p(0.95, 0.75)} ${p(1.06, 0.88)} ${p(1.1, 0.98)}L${p(0.56, 1.8)}C${p(0.4, 1.6)} ${p(0.28, 1.5)} ${p(0.2, 1.42)}Z`, class: "ink" }, g);
      el("path", { d: `M${p(0.42, 1.62)}L${p(0.98, 2.3)}`, "stroke-width": 0.15 * S, class: "rs" }, g);
      el("path", { d: `M${p(0.98, 2.3)}C${p(0.62, 2.06)} ${p(0.2, 2.2)} ${p(0.34, 2.6)}C${p(0.4, 2.78)} ${p(0.52, 2.9)} ${p(0.66, 2.98)}`,
                   "stroke-width": 0.26 * S, class: "rs" }, g);
    } else {
      const p = (x, y) => `${r2(cx + (x - 0.5) * S)} ${r2(midY + y * S)}`;
      el("circle", { cx: cx + (0.3 - 0.5) * S, cy: midY - 0.52 * S, r: 0.27 * S, class: "ink" }, parent);
      const d = `M${p(0.22, -0.3)}C${p(0.5, -0.2)} ${p(0.8, -0.38)} ${p(0.98, -0.72)}L${p(1.1, -0.68)}` +
                `L${p(0.52, 1.05)}L${p(0.38, 1.05)}L${p(0.84, -0.36)}C${p(0.66, -0.16)} ${p(0.42, -0.1)} ${p(0.2, -0.22)}Z`;
      el("path", { d, class: "ink" }, parent);
    }
  }

  function drawTies(parent, L, staff, bars) {
    const S = L.S;
    const st = STAVES[staff];
    const notes = [];
    bars.forEach((evs) => evs.forEach((ev) => { if (!ev.rest) notes.push(ev); }));
    for (let i = 0; i < notes.length - 1; i++) {
      const a = notes[i], b = notes[i + 1];
      if (!a.tieNext || !b.tiePrev || a.x === undefined || b.x === undefined) continue;
      const dirs = [a.dir || (a.sp.d < st.mid ? "up" : "down"), b.dir || (b.sp.d < st.mid ? "up" : "down")];
      const below = dirs[0] === "up" && dirs[1] === "up";
      const side = below ? 1 : -1;
      const x1 = a.x + (a.dotted ? 1.3 : 0.55) * S;
      const x2 = b.x - 0.55 * S;
      if (a.sys === b.sys) tie(parent, x1, x2, a.y + side * 0.55 * S, side, S);
      else {
        tie(parent, x1, L.rightX - 0.3 * S, a.y + side * 0.55 * S, side, S);
        tie(parent, b.sys.contentX - 0.6 * S, x2, b.y + side * 0.55 * S, side, S);
      }
    }
  }

  function tie(parent, x1, x2, y, side, S) {
    const w = x2 - x1;
    if (w <= 0.3 * S) return;
    const h = Math.max(0.45 * S, Math.min(1.0 * S, w * 0.14)) * side;
    const th = 0.16 * S * side;
    const d = `M${r2(x1)} ${r2(y)}C${r2(x1 + w * 0.25)} ${r2(y + h)} ${r2(x2 - w * 0.25)} ${r2(y + h)} ${r2(x2)} ${r2(y)}` +
              `C${r2(x2 - w * 0.25)} ${r2(y + h - th)} ${r2(x1 + w * 0.25)} ${r2(y + h - th)} ${r2(x1)} ${r2(y)}Z`;
    el("path", { d, class: "ink" }, parent);
  }

  function endRepeat(parent, x, sTop, bTop, S) {
    el("rect", { x: x - 0.5 * S, y: sTop, width: 0.5 * S, height: bTop + 4 * S - sTop, class: "ink" }, parent);
    const thin = x - 0.5 * S - 0.45 * S;
    el("line", { x1: thin, x2: thin, y1: sTop, y2: bTop + 4 * S, class: "bl", "stroke-width": 0.16 * S }, parent);
    for (const top of [sTop, bTop]) {
      for (const dy of [1.5, 2.5]) el("circle", { cx: thin - 0.6 * S, cy: top + dy * S, r: 0.22 * S, class: "ink" }, parent);
    }
  }

  // Piano brace: two mirrored arms, thick in the shaft, thin at the ends
  // and meeting in a point at the middle.
  function brace(parent, xr, y0, y1, S) {
    const h = (y1 - y0) / 2, w = 1.5 * S;
    const arm = (sgn, e) => {                   // sgn +1 upper arm (from y0), -1 lower (from y1)
      const P = (u, v) => `${r2(xr - u * w)} ${r2(e + sgn * v * h)}`;
      return `M${P(0, 0)}C${P(0.5, 0.04)} ${P(0.86, 0.28)} ${P(0.8, 0.55)}` +
             `C${P(0.76, 0.8)} ${P(0.84, 0.96)} ${P(1, 1)}` +
             `C${P(0.56, 0.9)} ${P(0.38, 0.76)} ${P(0.42, 0.52)}` +
             `C${P(0.46, 0.22)} ${P(0.28, 0.06)} ${P(-0.05, 0)}Z`;
    };
    el("path", { d: arm(1, y0) + arm(-1, y1), class: "ink" }, parent);
  }

  function swingMark(parent, x, base, S) {
    const t = el("text", { x, y: base, "font-size": 1.75 * S, "font-family": TEXT_FONT, "font-weight": "bold", class: "score-tempo" }, parent);
    t.textContent = "Swing";
    x += 6.4 * S;
    const fs = 3.0 * S;
    const a = glyph(parent, G.beamed, fs, { left: x }, { bottom: base + 0.12 * S });
    const eq = el("text", { x: a.right + 0.6 * S, y: base, "font-size": 1.75 * S, "font-family": TEXT_FONT, class: "score-tempo" }, parent);
    eq.textContent = "=";
    const q = glyph(parent, G.quarter, fs, { left: a.right + 2.7 * S }, { bottom: base + 0.12 * S });
    const e = glyph(parent, G.eighth, fs, { left: q.right + 0.35 * S }, { bottom: base + 0.12 * S });
    const by = Math.min(q.top, e.top) - 0.5 * S;
    el("path", { d: `M${r2(q.left)} ${r2(by + 0.4 * S)}L${r2(q.left)} ${r2(by)}L${r2(e.right)} ${r2(by)}L${r2(e.right)} ${r2(by + 0.4 * S)}`,
                 class: "tuplet", "stroke-width": 0.1 * S, fill: "none" }, parent);
    const three = el("text", { x: (q.left + e.right) / 2, y: by - 0.2 * S, "font-size": 1.1 * S, "text-anchor": "middle",
                               "font-family": TEXT_FONT, "font-style": "italic", class: "score-tempo tuplet-n" }, parent);
    three.textContent = "3";
  }

  // ======================================================================
  // Live layer: playhead, current system and chord, event notes
  // ======================================================================
  function songPos(L, t) {
    const song = L.song;
    const total = song.bar_s * L.nBars;
    if (!(song.bar_s > 0) || !Number.isFinite(song.t_bar1)) return null;
    const f = mod(t - song.t_bar1, total) / song.bar_s;
    const bar = Math.min(L.nBars - 1, Math.floor(f));
    return { bar, frac: f - bar };
  }

  // x of a moment: notehead centres at their onsets; the last eighth
  // stretches over the barline so the line never jumps inside a system.
  function posX(L, bar, frac) {
    const pos = frac * E;
    if (pos <= E - 1) return L.headX(bar, pos);
    const g = L.barGeo[bar];
    const x7 = L.headX(bar, E - 1);
    const nextG = L.barGeo[bar + 1];
    const x8 = nextG && nextG.sys === g.sys ? L.headX(bar + 1, 0) : g.x + g.w;
    return x7 + (pos - (E - 1)) * (x8 - x7);
  }

  function drawLive() {
    const L = state.layout;
    if (!L || !state.over) return;
    const now = window.Live ? window.Live.now() : Date.now() / 1000;
    const S = L.S;
    const at = songPos(L, now);
    state.under.replaceChildren();
    state.over.replaceChildren();
    if (!at) return;
    const g = L.barGeo[at.bar];
    const sys = g.sys;
    el("rect", { x: 0.4 * S, y: sys.highlightTop, width: L.W - 0.8 * S, height: sys.bottom - sys.highlightTop - 1.6 * S,
                 rx: 0.8 * S, class: "sys-now" }, state.under);
    const x = posX(L, at.bar, at.frac);
    el("line", { x1: x, x2: x, y1: sys.trebleTop - 1.5 * S, y2: sys.bassTop + 5.5 * S, class: "playhead", "stroke-width": 0.18 * S }, state.over);

    // current chord symbol
    const pos8 = at.frac * E;
    let cur = null;
    for (const c of L.chordEls) if (c.bar === at.bar && c.pos <= pos8 && (!cur || c.pos > cur.pos)) cur = c;
    if (cur !== state.chordNow) {
      if (state.chordNow) state.chordNow.el.classList.remove("now");
      if (cur) cur.el.classList.add("now");
      state.chordNow = cur;
    }

    // event notes
    for (const n of state.events) {
      const age = now - n.at;
      if (age < 0 || age > FADE_S) continue;
      const p = songPos(L, n.at);
      if (!p) continue;
      const nx = posX(L, p.bar, p.frac);
      const nsys = L.barGeo[p.bar].sys;
      const staff = n.midi >= 60 ? "treble" : "bass";
      const sp = spell(n.midi, L.fifths, L.minor);
      const yOf = (d) => L.staffY(nsys, staff, d);
      const ny = yOf(sp.d);
      const fade = 1 - age / FADE_S;
      const grp = el("g", { class: `ev role-${ROLES.includes(n.role) ? n.role : "other"}`,
                            opacity: r2((n.echo ? 0.45 : 1) * fade) }, state.over);
      const k = n.echo ? 0.62 : 0.85;
      const hw = 0.64 * S * k;
      ledgers(grp, nx, sp.d, STAVES[staff], yOf, hw, S, "ev-ll");
      el("path", { d: ellipseD(nx, ny, 0.66 * S * k, 0.45 * S * k, -20), class: "ev-head" }, grp);
      if (sp.alter !== keyAlter(L.fifths, sp.letter)) {
        accidental(grp, sp.alter, nx - hw - 0.2 * S, ny, (2.7 * S / 0.721) * k * 0.9, S * k, "right", "ev-acc");
      }
      if (n.page) el("circle", { cx: nx, cy: ny, r: 1.15 * S, class: "ev-ring", "stroke-width": 0.16 * S, fill: "none" }, grp);
    }
  }

  function frame() {
    state.raf = 0;
    if (!visible() || !state.layout) return;
    drawLive();
    state.raf = requestAnimationFrame(frame);
  }
  function kick() { if (!state.raf && visible() && state.layout) state.raf = requestAnimationFrame(frame); }
  function stop() { if (state.raf) cancelAnimationFrame(state.raf); state.raf = 0; }

  function onNote(n) {
    if (!n || n.midi == null || !Number.isFinite(Number(n.midi)) || !Number.isFinite(n.at)) return;
    state.events.push({ at: n.at, midi: Number(n.midi), role: n.role, page: n.event === "page", echo: !!n.echo });
    if (state.events.length > MAX_EVENTS) state.events.splice(0, state.events.length - MAX_EVENTS);
  }

  function rerenderIfResized() {
    if (!visible() || !state.svg || !state.song) return;
    const w = svgWidth();
    if (w && Math.abs(w - state.width) > 4) render(state.song);
  }

  function init() {
    if (!mount()) return;
    const Live = window.Live;
    if (Live) {
      Live.on("song", (s) => render(s));
      Live.on("note", onNote);
      if (Live.song) render(Live.song); else showEmpty(true);
    } else showEmpty(true);
    window.addEventListener("viewchange", (e) => {
      if (e.detail === "score") {
        // The view was hidden (width 0) when the song arrived: lay it out now.
        const w = svgWidth();
        if (state.song && (!state.layout || (w && Math.abs(w - state.width) > 4))) render(state.song);
        kick();
      } else stop();
    });
    let t = 0;
    window.addEventListener("resize", () => { clearTimeout(t); t = setTimeout(rerenderIfResized, 150); });
  }

  window.ScoreView = { render, Theory };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
