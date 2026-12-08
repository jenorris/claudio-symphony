// Claudio lite console: sessions, default preset, new-session mode, volume, mute.
// Everything else lives in the full console at /full.
'use strict';

const $ = (sel) => document.querySelector(sel);
const S = { presets: [], active: '', muted: false, mode: 'default', sessions: [], sig: '', sparks: {} };
const SPARK_WINDOW_S = 600;   // last 10 minutes, shared time axis for every session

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
}

function paintSessions(force) {
  const list = S.sessions.filter((s) => !s.ended || s.age < 300);
  $('#sessCount').textContent = list.length ? `· ${list.length}` : '';
  const sig = JSON.stringify(list.map((s) => [s.id, s.preset, s.pinned, s.source, s.ended, Math.floor(s.age / 10)]))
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
    label.appendChild(el('small', {}, s.pinned ? 'pinned' : `via ${s.source}${s.ended ? ' · ended' : ''}`));
    row.appendChild(label);
    const sel = presetSelect(s.pinned || '', `auto (${s.preset || '—'})`);
    sel.onchange = async (e) => {
      await api.post('/api/session/pin', { id: s.id, preset: e.target.value || '__none__' });
      sel.blur(); refresh(true);
    };
    row.appendChild(sel);
    row.appendChild(el('canvas', { class: 'spark', width: 240, height: 44 }));
    row.appendChild(el('span', { class: 'age' }, ageLabel(s.age)));
    wrap.appendChild(row);
  }
  paintDots(list);
  paintSparks();
}

function paintSparks() {
  const gold = getComputedStyle(document.body).getPropertyValue('--gold').trim() || '#e8b25c';
  document.querySelectorAll('#sessions .row[data-id]').forEach((row) => {
    const c = row.querySelector('canvas.spark'); if (!c) return;
    const t = S.sparks[row.dataset.id];
    const ctx = c.getContext('2d');
    ctx.clearRect(0, 0, c.width, c.height);
    c.title = t ? `${t.count} events in the last ${SPARK_WINDOW_S / 60} min` : 'no events in the last 10 min';
    ctx.fillStyle = gold;
    ctx.globalAlpha = 0.18;
    ctx.fillRect(0, c.height - 2, c.width, 2);          // baseline
    if (!t || !t.count) return;
    const n = t.density.length, w = c.width / n, peak = t.peak || 1;
    t.density.forEach((v, i) => {
      if (!v) return;
      const h = Math.max(4, Math.round(v / peak * (c.height - 4)));
      ctx.globalAlpha = 0.35 + 0.65 * v / peak;
      ctx.fillRect(i * w + 1, c.height - h, Math.max(1, w - 2), h);
    });
  });
}

async function pollSparks() {
  try {
    S.sparks = await api.get(`/api/timelines?window=${SPARK_WINDOW_S}`);
    paintSparks();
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
  S.mode = s.new_session_preset || 'default'; S.sessions = s.sessions || [];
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
setInterval(pollSparks, 5000);
setInterval(() => refresh(false), 8000);
