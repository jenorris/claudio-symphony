// Claudio lite console: sessions, default preset, new-session mode, volume, mute.
// Everything else lives in the full console at /full.
'use strict';

const $ = (sel) => document.querySelector(sel);
const S = { presets: [], active: '', muted: false, mode: 'default', room: {}, sessions: [], sig: '', sparks: {}, clock: 0 };
// Sparkline: last 30 s, scrolling continuously. Drawn 1.2 s behind the server
// clock so events polled once a second slide in at the edge instead of popping.
const SPARK = { window: 30, lag: 1.2, points: 96, sigma: 0.6, scale: 1.2, fetchPad: 3 };

const api = {
  get: (p) => fetch(p, { credentials: 'same-origin' }).then((r) => r.json()),
  post: (p, body) => fetch(p, {
    method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  }).then((r) => r.json()),
};

function el(tag, attrs = {}, text) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (text !== undefined) e.textContent = text;
  return e;
}

function ageLabel(s) {
  if (s < 60) return Math.round(s) + 's';
  if (s < 3600) return Math.round(s / 60) + 'm';
  return Math.round(s / 3600) + 'h';
}

function presetSelect(selected, firstLabel) {
  const sel = el('select');
  if (firstLabel) sel.appendChild(el('option', { value: '' }, firstLabel));
  for (const p of S.presets) {
    const o = el('option', { value: p.name }, p.name);
    if (p.name === selected) o.selected = true;
    sel.appendChild(o);
  }
  return sel;
}

function paintTop() {
  const d = $('#defPreset');
  if (document.activeElement !== d) d.replaceWith(Object.assign(presetSelect(S.active), { id: 'defPreset' }));
  $('#defPreset').onchange = async (e) => {
    const r = await api.post('/api/preset/use', { name: e.target.value });
    if (r && r.ok) S.active = r.active;
  };
  document.querySelectorAll('.seg button').forEach((b) => b.classList.toggle('on', b.dataset.mode === S.mode));
  document.body.classList.toggle('is-muted', S.muted);
  $('#mute').textContent = S.muted ? 'Unmute' : 'Mute';
  $('#mute').classList.toggle('on', S.muted);
  $('#roomRow').hidden = S.mode !== 'room';
  $('#roomName').textContent = S.room.family
    ? [S.room.family, S.room.part].filter(Boolean).join(' · ')
    : 'opens with the next session';
}

const semis = (t) => (t > 0 ? `+${t}` : t < 0 ? `−${-t}` : '');
function seatLabel(s) {
  if (s.source !== 'room' || !s.seat) return '';
  return [s.seat.family, s.seat.role, semis(s.seat.transpose)].filter(Boolean).join(' · ');
}

function paintSessions(force) {
  // Stable order: by when each session first appeared, so rows never jump.
  const list = S.sessions.filter((s) => !s.ended || s.age < 300)
    .sort((a, b) => (a.first_seen - b.first_seen) || (a.id < b.id ? -1 : 1));
  $('#sessCount').textContent = list.length ? `· ${list.length}` : '';
  const sig = JSON.stringify(list.map((s) => [s.id, s.preset, s.pinned, s.source, s.ended, s.seat]))
    + S.presets.length;
  const wrap = $('#sessions');
  // Rebuilding while a select is open would close it; just refresh the dots.
  if (!force && (sig === S.sig || wrap.contains(document.activeElement))) return paintDots(list);
  S.sig = sig;
  wrap.replaceChildren();
  if (!list.length) {
    wrap.appendChild(el('div', { class: 'empty' }, 'No agent sessions in the last few minutes.'));
    return;
  }
  for (const s of list) {
    const row = el('div', { class: 'row', 'data-id': s.id });
    row.appendChild(el('span', { class: 'dot' }));
    const label = el('div', { class: 'label', title: s.cwd || s.id }, s.base);
    const via = s.pinned ? 'pinned' : (seatLabel(s) ? `room · ${seatLabel(s)}` : `via ${s.source}`);
    label.appendChild(el('small', {}, via + (s.ended ? ' · ended' : '')));
    row.appendChild(label);
    const auto = [s.preset || '—', s.source === 'room' && s.seat ? semis(s.seat.transpose) : ''].filter(Boolean).join(' ');
    const sel = presetSelect(s.pinned || '', `auto (${auto})`);
    sel.onchange = async (e) => {
      await api.post('/api/session/pin', { id: s.id, preset: e.target.value || '__none__' });
      sel.blur(); refresh(true);
    };
    row.appendChild(sel);
    row.appendChild(el('canvas', { class: 'spark' }));
    row.appendChild(el('span', { class: 'age' }, ageLabel(s.age)));
    wrap.appendChild(row);
  }
  paintDots(list);
}

function drawSpark(c, times, tEnd, gold) {
  const dpr = window.devicePixelRatio || 1;
  const W = Math.round(c.clientWidth * dpr), H = Math.round(c.clientHeight * dpr);
  if (c.width !== W || c.height !== H) { c.width = W; c.height = H; }
  const ctx = c.getContext('2d');
  ctx.clearRect(0, 0, W, H);
  const t0 = tEnd - SPARK.window, pad = 2 * dpr, norm = 1 / (SPARK.sigma * Math.sqrt(2 * Math.PI));
  const near = times.filter((t) => t > t0 - 3 * SPARK.sigma && t < tEnd + 3 * SPARK.sigma);
  ctx.beginPath();
  for (let i = 0; i <= SPARK.points; i++) {
    const x = t0 + (i / SPARK.points) * SPARK.window;
    let rate = 0;                                   // smoothed events per second
    for (const t of near) { const d = (x - t) / SPARK.sigma; rate += norm * Math.exp(-0.5 * d * d); }
    const level = 1 - Math.exp(-rate / SPARK.scale); // soft ceiling: no autoscale jumps
    const px = (i / SPARK.points) * W, py = H - pad - level * (H - 2 * pad);
    if (i === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
  }
  ctx.strokeStyle = gold; ctx.lineWidth = 1.5 * dpr; ctx.lineJoin = 'round';
  ctx.globalAlpha = near.length ? 1 : 0.3;
  ctx.stroke();
  ctx.lineTo(W, H); ctx.lineTo(0, H); ctx.closePath();
  ctx.globalAlpha = 0.12; ctx.fillStyle = gold; ctx.fill();
  ctx.globalAlpha = 1;
}

function animateSparks() {
  const gold = getComputedStyle(document.body).getPropertyValue('--gold').trim() || '#e8b25c';
  const tEnd = Date.now() / 1000 + S.clock - SPARK.lag;
  document.querySelectorAll('#sessions .row[data-id]').forEach((row) => {
    const c = row.querySelector('canvas.spark');
    if (c) drawSpark(c, (S.sparks[row.dataset.id] || {}).times || [], tEnd, gold);
  });
  requestAnimationFrame(animateSparks);
}

async function pollSparks() {
  try {
    const r = await api.get(`/api/timelines?window=${SPARK.window + SPARK.fetchPad}`);
    const any = Object.values(r)[0];
    if (any && any.now) S.clock = any.now - Date.now() / 1000;   // server minus browser clock
    S.sparks = r;
    document.querySelectorAll('#sessions .row[data-id]').forEach((row) => {
      const c = row.querySelector('canvas.spark'), t = r[row.dataset.id];
      if (c) c.title = `${t ? t.times.filter((x) => x > t.now - SPARK.window).length : 0} events in the last ${SPARK.window} s`;
    });
  } catch { /* next tick retries */ }
}

function paintDots(list) {
  for (const s of list) {
    const row = document.querySelector(`.row[data-id="${CSS.escape(s.id)}"]`);
    if (!row) continue;
    row.querySelector('.dot').classList.toggle('live', !s.ended && s.age < 5);
    row.querySelector('.age').textContent = ageLabel(s.age);
  }
}

async function loadState() {
  const s = await api.get('/api/state');
  S.presets = s.presets || []; S.active = s.active; S.muted = !!s.muted;
  S.mode = s.new_session_preset || 'default'; S.sessions = s.sessions || []; S.room = s.room || {};
  const v = $('#vol'); if (document.activeElement !== v) v.value = s.master_gain;
  paintTop();
}

async function poll() {
  try {
    const a = await api.get('/api/activity');
    S.sessions = a.sessions || [];
    const live = a.heartbeat && a.now - a.heartbeat < 5;
    $('#hb').classList.toggle('live', !!live && !S.muted);
    $('#hbText').textContent = S.muted ? 'muted' : (live ? 'playing' : 'idle');
    paintSessions(false);
  } catch { /* server restarting; next tick retries */ }
}

async function refresh(force) {
  await loadState();
  paintSessions(force);
}

function wire() {
  $('#mute').onclick = async () => {
    const r = await api.post('/api/mute', { muted: !S.muted });
    if (r && r.ok) { S.muted = r.muted; paintTop(); }
  };
  $('#vol').onchange = (e) => api.post('/api/master', { gain: +e.target.value });
  $('#nextRoom').onclick = async () => {
    const r = await api.post('/api/room/next', {});
    if (r && r.room) { S.room = r.room; paintTop(); refresh(true); }
  };
  document.querySelectorAll('.seg button').forEach((b) => {
    b.onclick = async () => {
      const r = await api.post('/api/new_session_preset', { mode: b.dataset.mode });
      if (r && r.ok) { S.mode = r.mode; paintTop(); }
    };
  });
}

wire();
refresh(true).then(poll).then(pollSparks);
setInterval(poll, 2000);
setInterval(pollSparks, 1000);
requestAnimationFrame(animateSparks);
setInterval(() => refresh(false), 8000);
