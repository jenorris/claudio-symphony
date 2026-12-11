// Roomtone room view: a quiet, lit field that shows only what is sounding.
// Twelve pitch classes sit on a circle of fifths (tonic at the top). The
// current backing-track chord is a soft polygon; each note blooms at its pitch
// class when it is heard (`at`), never on arrival. Canvas 2D, no libraries.
// Text goes on the canvas; nothing here uses HTML strings.
"use strict";

(function () {
  // ---------- pure logic (also loaded by node for checks) ----------
  const TAU = Math.PI * 2;
  const STEP = TAU / 12;

  /** Position of a pitch class on the circle of fifths (C=0, G=1, D=2 …). */
  function fifthsIndex(pc) { return (((pc * 7) % 12) + 12) % 12; }

  /** Rotation that puts `tonicPc` at the top. */
  function keyRotation(tonicPc) { return -fifthsIndex(tonicPc) * STEP; }

  /** Canvas angle (0 = right, clockwise) of a pitch class for a rotation. */
  function pcAngle(pc, rot) { return -Math.PI / 2 + fifthsIndex(pc) * STEP + rot; }

  /** Register to radius, as a fraction of the field radius: low notes near
      the centre, high notes out past the circle. */
  function radiusFrac(midi) {
    const f = 0.2 + ((midi - 28) / (100 - 28)) * 0.95;
    return Math.max(0.14, Math.min(1.22, f));
  }

  /** The chord heard at server time `now`, or null. */
  function chordAt(song, now) {
    if (!song || !song.playing || !song.chords || !song.chords.length || !(song.bar_s > 0)) return null;
    const bars = song.bars || song.chords.length;
    const pos = (now - song.t_bar1) / song.bar_s;
    const whole = Math.floor(pos);
    const bar = ((whole % bars) + bars) % bars;
    const beat = (pos - whole) * (song.beats_per_bar || 4);
    const list = song.chords[bar] || [];
    let pick = null;
    for (const c of list) if ((c.beat || 0) <= beat + 1e-9) pick = c;
    return pick || list[0] || null;
  }

  function ago(s) {
    if (s == null || !isFinite(s)) return "";
    if (s < 60) return `${Math.max(0, Math.round(s))} s`;
    if (s < 3600) return `${Math.round(s / 60)} min`;
    return `${(s / 3600).toFixed(1)} h`;
  }

  const logic = { fifthsIndex, keyRotation, pcAngle, radiusFrac, chordAt, ago };
  if (typeof module !== "undefined" && module.exports) module.exports = logic;
  if (typeof window === "undefined") return;

  // ---------- palette ----------
  const BG = "#0d0a08";
  const ROLE = {
    lead: [242, 194, 123],     // #f2c27b candle gold
    counter: [226, 154, 140],  // #e29a8c dusk rose
    bass: [111, 156, 196],     // #6f9cc4 slate blue
    bells: [158, 207, 200],    // #9ecfc8 sea glass
    other: [236, 226, 208],    // #ece2d0 warm white (no role)
  };
  const COOL = [127, 166, 201];   // #7fa6c9 failure tint
  const CHORD = [217, 164, 106];  // #d9a46a chord light
  const AMBER = [232, 150, 63];   // #e8963f waiting glow
  const RING = [243, 220, 178];   // #f3dcb2 turn-end ring
  const INK = [168, 156, 136];    // #a89c88 text
  const SERIF = '"Iowan Old Style", "Palatino", Georgia, serif';
  const SANS = '-apple-system, BlinkMacSystemFont, "Helvetica Neue", Helvetica, Arial, sans-serif';
  const rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${Math.max(0, Math.min(1, a)).toFixed(3)})`;

  const MAX_PARTICLES = 200;
  const CHORD_FADE = 1.5;

  function sprite(c) {                       // a soft round glow, drawn scaled
    const n = 128, cv = document.createElement("canvas");
    cv.width = cv.height = n;
    const g = cv.getContext("2d");
    const gr = g.createRadialGradient(n / 2, n / 2, 0, n / 2, n / 2, n / 2);
    gr.addColorStop(0, rgba(c, 1));
    gr.addColorStop(0.12, rgba(c, 0.75));
    gr.addColorStop(0.35, rgba(c, 0.22));
    gr.addColorStop(1, rgba(c, 0));
    g.fillStyle = gr; g.fillRect(0, 0, n, n);
    return cv;
  }

  function mount(el) {
    if (!el || el.dataset.roomMounted) return;
    el.dataset.roomMounted = "1";
    const canvas = document.createElement("canvas");
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", "Room: the music that is sounding now");
    el.append(canvas);
    const ctx = canvas.getContext("2d");

    const sprites = {};
    for (const k of Object.keys(ROLE)) sprites[k] = sprite(ROLE[k]);
    const coolSprite = sprite(COOL);

    const mq = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
    let reduced = !!(mq && mq.matches);
    if (mq && mq.addEventListener) mq.addEventListener("change", () => { reduced = mq.matches; });

    // state
    let W = 0, H = 0, dpr = 1, cx = 0, cy = 0, R = 100;
    let vignette = null, waitGlow = null;
    let raf = 0;
    let song = null, nextSong = null;
    let rot = null;                          // animated key rotation
    let chordNow = null, chordPrev = null, chordSince = -1e9;
    const pending = [];                      // notes and bars not yet heard
    const parts = [];                        // live particles
    const rings = [];                        // turn-end rings, ripples, tints
    let lastSound = -1e9;                    // server time of the last heard note
    let lastBarAt = -1e9;
    let section = null, sectionAt = -1e9;
    let pageAt = -1e9;
    let lit = 0.4;                           // smoothed field brightness
    let lastFrame = 0;
    let mouseAt = performance.now();

    function adoptSong(s) {
      // A new snapshot takes effect when its bar 1 is heard; until then the
      // previous song is still the one sounding.
      if (!s) return;
      if (!song || !s.playing || !(s.t_bar1 > Live.now())) { song = s; nextSong = null; }
      else nextSong = s;
    }

    Live.on("song", adoptSong);
    Live.on("note", (n) => queue({ kind: "note", at: +n.at || Live.now(), n }));
    Live.on("bar", (b) => queue({ kind: "bar", at: +b.at || Live.now(), b }));
    if (Live.song) adoptSong(Live.song);

    function queue(item) {
      pending.push(item);
      if (pending.length > 600) pending.splice(0, pending.length - 600);
    }

    function hear(now) {
      // Move everything whose `at` has come into the scene, in time order.
      if (!pending.length) return;
      pending.sort((a, b) => a.at - b.at);
      let i = 0;
      for (; i < pending.length && pending[i].at <= now; i++) {
        const it = pending[i];
        if (now - it.at > 10) continue;      // stale (view was hidden): skip
        if (it.kind === "bar") {
          lastBarAt = it.at;
          if (it.b.section && it.b.section !== section) { section = it.b.section; sectionAt = it.at; }
        } else bloom(it.n, it.at);
      }
      if (i) pending.splice(0, i);
    }

    function bloom(n, at) {
      const gain = Math.max(0, Math.min(1, +n.gain || 0));
      const g = Math.min(1, Math.sqrt(gain / 0.5));       // perceptual-ish, gains run ~0–0.5
      const echo = !!n.echo;
      lastSound = Math.max(lastSound, at);
      if (n.event === "page") pageAt = at;
      if (!echo && n.event === "Stop") rings.push({ type: "stop", at, life: 4.2 });
      if (!echo && n.event === "SubagentStop") rings.push({ type: "sub", at, life: 2.8 });
      if (n.midi == null) {
        rings.push({ type: "ripple", at, life: 1.8, g: echo ? g * 0.4 : g });
        return;
      }
      const midi = +n.midi;
      const p = {
        at, midi, pc: ((Math.round(midi) % 12) + 12) % 12,
        g, echo, role: ROLE[n.role] ? n.role : "other",
        life: echo ? 3 : 4 + 4 * g,
        fail: !echo && n.event === "PostToolUseFailure",
      };
      parts.push(p);
      if (parts.length > MAX_PARTICLES) parts.splice(0, parts.length - MAX_PARTICLES);
    }

    // ---------- layout ----------
    function fit() {
      const top = el.getBoundingClientRect().top + window.scrollY;
      const h = Math.max(320, Math.round(window.innerHeight - top));
      el.style.height = `${h}px`;
      dpr = Math.min(window.devicePixelRatio || 1, 2.5);
      W = el.clientWidth; H = h;
      canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
      canvas.style.width = `${W}px`; canvas.style.height = `${H}px`;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      cx = W / 2; cy = H * 0.47;
      R = Math.max(60, Math.min(W, H) * 0.34);
      vignette = ctx.createRadialGradient(cx, cy, 0, cx, cy, Math.max(W, H) * 0.75);
      vignette.addColorStop(0, "rgba(44,32,22,1)");     // dusk light at the centre
      vignette.addColorStop(1, "rgba(44,32,22,0)");
      waitGlow = ctx.createRadialGradient(cx, H + H * 0.05, 0, cx, H + H * 0.05, Math.max(W * 0.45, 200));
      waitGlow.addColorStop(0, rgba(AMBER, 0.55));
      waitGlow.addColorStop(0.5, rgba(AMBER, 0.14));
      waitGlow.addColorStop(1, rgba(AMBER, 0));
    }

    const at = (pc, frac) => {
      const a = pcAngle(pc, rot);
      return [cx + Math.cos(a) * R * frac, cy + Math.sin(a) * R * frac];
    };

    // ---------- drawing ----------
    function drawChord(c, alpha) {
      if (!c || !c.pcs || !c.pcs.length || alpha <= 0.004) return;
      const pcs = [...new Set(c.pcs.map((x) => ((x % 12) + 12) % 12))]
        .sort((a, b) => fifthsIndex(a) - fifthsIndex(b));       // cyclic order round the circle
      ctx.beginPath();
      pcs.forEach((pc, i) => { const [x, y] = at(pc, 1); if (i) ctx.lineTo(x, y); else ctx.moveTo(x, y); });
      ctx.closePath();
      ctx.lineJoin = "round";
      ctx.fillStyle = rgba(CHORD, 0.05 * alpha); ctx.fill();
      ctx.strokeStyle = rgba(CHORD, 0.05 * alpha); ctx.lineWidth = 14; ctx.stroke();
      ctx.strokeStyle = rgba(CHORD, 0.10 * alpha); ctx.lineWidth = 5; ctx.stroke();
      ctx.strokeStyle = rgba(CHORD, 0.42 * alpha); ctx.lineWidth = 1.1; ctx.stroke();
      for (const pc of pcs) {
        const [x, y] = at(pc, 1);
        ctx.globalAlpha = 0.5 * alpha;
        ctx.drawImage(sprites.lead, x - 14, y - 14, 28, 28);
        ctx.globalAlpha = 1;
      }
    }

    function drawChordName(c, alpha) {
      if (!c || !c.name || alpha <= 0.004) return;
      ctx.fillStyle = rgba(INK, 0.62 * alpha);
      ctx.font = `${Math.round(Math.max(18, R * 0.12))}px ${SERIF}`;
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.fillText(c.name, cx, cy);
    }

    function frame() {
      raf = requestAnimationFrame(frame);
      const now = Live.now();
      const t = performance.now();
      const dt = lastFrame ? Math.min(0.1, (t - lastFrame) / 1000) : 0.016;
      lastFrame = t;

      if (nextSong && now >= nextSong.t_bar1) { song = nextSong; nextSong = null; }
      hear(now);

      const playing = !!(song && song.playing);
      const key = song && song.key;
      if (key && typeof key.tonic_pc === "number") {
        const target = keyRotation(key.tonic_pc);
        if (rot === null || reduced) rot = target;
        else {
          let d = ((target - rot) % TAU + TAU + Math.PI) % TAU - Math.PI;   // shortest way round
          rot += d * Math.min(1, dt * 1.5);
        }
      } else if (rot === null) rot = 0;

      // chord cross-fade
      const c = chordAt(song, now);
      const id = c ? `${c.name}|${c.pcs}` : "";
      const curId = chordNow ? `${chordNow.name}|${chordNow.pcs}` : "";
      if (id !== curId) { chordPrev = chordNow; chordNow = c; chordSince = now; }
      const k = Math.max(0, Math.min(1, (now - chordSince) / CHORD_FADE));

      // brightness: full after a note, dimming slowly toward dark when quiet
      const quietFor = now - lastSound;
      const target = quietFor < 20 ? 1 : Math.max(0.12, 1 - (quietFor - 20) / 150);
      lit += (target - lit) * Math.min(1, dt * (target > lit ? 2.5 : 0.4));
      const breath = now >= lastBarAt ? Math.exp(-(now - lastBarAt) / 0.9) : 0;

      // ---- background ----
      ctx.globalCompositeOperation = "source-over";
      ctx.globalAlpha = 1;
      ctx.fillStyle = BG; ctx.fillRect(0, 0, W, H);
      ctx.globalAlpha = 0.25 + 0.55 * lit + 0.12 * breath;
      ctx.fillStyle = vignette; ctx.fillRect(0, 0, W, H);
      ctx.globalAlpha = 1;

      // ---- the field ----
      const fieldA = 0.10 + 0.12 * lit + 0.05 * breath;
      ctx.strokeStyle = rgba(INK, playing || parts.length ? fieldA : 0.09);
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.arc(cx, cy, R, 0, TAU); ctx.stroke();

      const diatonic = new Set();
      if (key && typeof key.tonic_pc === "number") {
        const steps = key.mode === "minor" ? [0, 2, 3, 5, 7, 8, 10] : [0, 2, 4, 5, 7, 9, 11];
        steps.forEach((s) => diatonic.add((key.tonic_pc + s) % 12));
      }
      for (let pc = 0; pc < 12; pc++) {
        const [x, y] = at(pc, 1);
        const inKey = !diatonic.size || diatonic.has(pc);
        ctx.fillStyle = rgba(INK, (inKey ? 0.32 : 0.14) * (0.45 + 0.55 * lit) + 0.06 * breath);
        ctx.beginPath(); ctx.arc(x, y, inKey ? 1.8 : 1.3, 0, TAU); ctx.fill();
      }
      if (key && key.tonic) {
        const [x, y] = at(key.tonic_pc, 1 + 26 / R);
        ctx.fillStyle = rgba(INK, 0.30 + 0.25 * lit);
        ctx.font = `${Math.round(Math.max(12, R * 0.055))}px ${SERIF}`;
        ctx.textAlign = "center"; ctx.textBaseline = "middle";
        ctx.fillText(key.tonic, x, y);
      }

      // ---- chord ----
      const chordLit = playing ? 0.35 + 0.65 * lit : 0;
      ctx.globalCompositeOperation = "lighter";
      drawChord(chordPrev, (1 - k) * chordLit);
      drawChord(chordNow, k * chordLit);
      ctx.globalCompositeOperation = "source-over";
      drawChordName(chordPrev, (1 - k) * chordLit);
      drawChordName(chordNow, k * chordLit);

      // ---- rings, ripples ----
      for (let i = rings.length - 1; i >= 0; i--) {
        const r = rings[i];
        const age = now - r.at;
        if (age > r.life) { rings.splice(i, 1); continue; }
        const q = age / r.life;
        const fade = Math.min(1, q / 0.12) * Math.pow(1 - q, 1.5);   // soft in, long out
        if (r.type === "ripple") {
          if (reduced) {
            ctx.globalAlpha = 0.25 * r.g * (1 - q);
            ctx.drawImage(sprites.other, cx - 16, cy - 16, 32, 32);
            ctx.globalAlpha = 1;
          } else {
            ctx.strokeStyle = rgba(ROLE.other, 0.22 * (0.3 + r.g) * (1 - q));
            ctx.lineWidth = 1;
            ctx.beginPath(); ctx.arc(cx, cy, 6 + q * R * 0.14, 0, TAU); ctx.stroke();
          }
          continue;
        }
        const big = r.type === "stop";
        const reach = big ? R * 1.3 : R * 0.6;
        const rad = reduced ? (big ? R : R * 0.5) : reach * (1 - Math.pow(1 - q, 2.2));
        const a = (big ? 1 : 0.6) * (reduced ? Math.sin(Math.PI * q) * 0.6 : fade);
        ctx.strokeStyle = rgba(RING, 0.05 * a); ctx.lineWidth = big ? 22 : 12;
        ctx.beginPath(); ctx.arc(cx, cy, rad, 0, TAU); ctx.stroke();
        ctx.strokeStyle = rgba(RING, 0.10 * a); ctx.lineWidth = big ? 7 : 4; ctx.stroke();
        ctx.strokeStyle = rgba(RING, 0.30 * a); ctx.lineWidth = 1; ctx.stroke();
      }

      // ---- notes ----
      ctx.globalCompositeOperation = "lighter";
      for (let i = parts.length - 1; i >= 0; i--) {
        const p = parts[i];
        const age = now - p.at;
        if (age > p.life) { parts.splice(i, 1); continue; }
        const env = Math.min(1, age / 0.08) * Math.pow(1 - age / p.life, 1.6);
        const [x, y] = at(p.pc, radiusFrac(p.midi));
        const size = (10 + 46 * p.g) * (p.echo ? 0.8 : 1) * (reduced ? 1 : 1 + 0.25 * Math.min(1, age / 2));
        ctx.globalAlpha = Math.min(1, (0.25 + 0.75 * p.g) * env * (p.echo ? 0.35 : 1));
        ctx.drawImage(sprites[p.role], x - size / 2, y - size / 2, size, size);
        if (p.fail && age < 2.5) {
          const s2 = size * 2.2;
          ctx.globalAlpha = 0.35 * (1 - age / 2.5);
          ctx.drawImage(coolSprite, x - s2 / 2, y - s2 / 2, s2, s2);
        }
      }
      ctx.globalAlpha = 1;
      ctx.globalCompositeOperation = "source-over";

      // ---- waiting on you ----
      const waiting = Live.waiting || [];
      const page = now >= pageAt ? Math.exp(-(now - pageAt) / 2.2) : 0;
      if (waiting.length || page > 0.01) {
        const slow = reduced ? 0.5 : 0.5 + 0.5 * Math.sin((now / 7) * TAU);
        ctx.globalAlpha = Math.min(1, (waiting.length ? 0.35 + 0.25 * slow : 0) + 0.45 * page);
        ctx.fillStyle = waitGlow; ctx.fillRect(0, H * 0.4, W, H * 0.6);
        ctx.globalAlpha = 1;
      }
      if (waiting.length) {
        const line = waiting.map((w) => `${w.session || "a session"} is waiting · ${ago(now - (+w.since || now))}`)
          .join("     ");
        ctx.fillStyle = rgba(AMBER, 0.75);
        ctx.font = `13px ${SANS}`;
        ctx.textAlign = "center"; ctx.textBaseline = "alphabetic";
        ctx.fillText(line, cx, H - 18, W - 40);
      }

      // ---- corners ----
      if (section && now >= sectionAt) {
        const age = now - sectionAt;
        const a = age < 0.8 ? age / 0.8 : Math.max(0, 1 - (age - 2.5) / 3);
        if (a > 0.004) {
          ctx.fillStyle = rgba(INK, 0.34 * a);
          ctx.font = `16px ${SERIF}`;
          ctx.textAlign = "left"; ctx.textBaseline = "top";
          ctx.fillText(section, 20, 18);
        }
      }

      const idle = (t - mouseAt) / 1000;
      const legendA = idle < 10 ? 1 : Math.max(0, 1 - (idle - 10) / 1.5);
      if (legendA > 0.004) {
        ctx.font = `11px ${SANS}`;
        ctx.textAlign = "right"; ctx.textBaseline = "middle";
        let y = 22;
        for (const [name, label] of [["lead", "lead"], ["counter", "counter"], ["bass", "bass"],
                                     ["bells", "bells"], ["other", "other"]]) {
          ctx.fillStyle = rgba(INK, 0.45 * legendA);
          ctx.fillText(label, W - 34, y);
          ctx.fillStyle = rgba(ROLE[name], 0.8 * legendA);
          ctx.beginPath(); ctx.arc(W - 22, y, 3, 0, TAU); ctx.fill();
          y += 17;
        }
      }

      // ---- nothing sounding ----
      if (!playing && !parts.length && !rings.length) {
        ctx.fillStyle = rgba(INK, 0.4);
        ctx.font = `14px ${SERIF}`;
        ctx.textAlign = "center"; ctx.textBaseline = "middle";
        ctx.fillText("Quiet", cx, cy);
      }
      if (!Live.connected) {
        ctx.fillStyle = rgba(INK, 0.4);
        ctx.font = `11px ${SANS}`;
        ctx.textAlign = "left"; ctx.textBaseline = "alphabetic";
        ctx.fillText("not connected", 20, H - 18);
      }
    }

    // ---------- lifecycle ----------
    const visible = () => document.body.dataset.view === "room" && !el.hidden;
    function sync() {
      if (visible()) {
        fit();
        if (!raf) { lastFrame = 0; raf = requestAnimationFrame(frame); }
      } else if (raf) { cancelAnimationFrame(raf); raf = 0; }
    }
    window.addEventListener("viewchange", () => requestAnimationFrame(sync));
    window.addEventListener("resize", () => { if (raf) fit(); });
    el.addEventListener("mousemove", () => { mouseAt = performance.now(); });
    sync();
  }

  window.RoomView = { mount, logic };
  const boot = () => { if (window.Live) mount(document.getElementById("view-room")); };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
