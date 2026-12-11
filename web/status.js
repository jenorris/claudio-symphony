// Roomtone status page. Reads /api/status every second; writes through a few
// small POST routes. All text goes in with textContent (no HTML from state).
"use strict";

const $ = (id) => document.getElementById(id);
const STYLE_NAMES = { auto: "Auto (follows the day)", ambient: "Ambient", lofi: "Lo-fi",
                      village: "Village", cafe: "Café", pulse: "Pulse" };
let editing = 0;                          // ms timestamp; skip control refresh while the user drags

function ago(s) {
  if (s == null) return "";
  if (s < 60) return `${Math.round(s)} s`;
  if (s < 3600) return `${Math.round(s / 60)} min`;
  return `${(s / 3600).toFixed(1)} h`;
}

function li(cls, who, what) {
  const el = document.createElement("li");
  if (cls) el.className = cls;
  const a = document.createElement("span"); a.className = "who"; a.textContent = who;
  const b = document.createElement("span"); b.className = "what"; b.textContent = what;
  el.append(a, b);
  return el;
}

function fill(list, items, emptyText) {
  list.replaceChildren();
  if (!items.length) {
    const e = document.createElement("li"); e.className = "empty"; e.textContent = emptyText;
    list.append(e);
    return;
  }
  list.append(...items);
}

const REASONS = { PermissionRequest: "needs permission", Notification: "sent a notification",
                  AskUserQuestion: "asked a question", ExitPlanMode: "has a plan to approve" };

function render(s) {
  const r = s.receiver;
  $("dot").classList.toggle("on", r.running);
  $("receiver").textContent = r.running
    ? `listening on port ${r.port}` + (r.last_span_s != null ? ` · last span ${ago(r.last_span_s)} ago` : "")
    : "receiver not running — start it with `roomtone otel start`";

  const b = s.bed;
  $("chord").textContent = b.playing && b.chord ? b.chord : "—";
  $("key").textContent = s.key.tonic + (s.key.scale ? ` ${s.key.scale}` : "");
  $("bar").textContent = b.playing && b.bar ? `${b.bar} of ${b.bars}` : "—";

  const form = $("form");
  form.replaceChildren();
  const letters = ["A", "A", "B", "A"];
  b.form.forEach((chords, i) => {
    const el = document.createElement("li");
    const barsPer = b.bars ? b.bars / b.form.length : 4;
    if (b.playing && b.bar && Math.ceil(b.bar / barsPer) === i + 1) el.className = "here";
    const t = document.createElement("b"); t.textContent = letters[i] || "";
    el.append(t, document.createTextNode(chords));
    form.append(el);
  });

  const parts = [];
  if (!b.enabled) parts.push("Backing track off");
  else if (!b.playing) parts.push("Backing track on, not playing (is the receiver running?)");
  else {
    parts.push(`${STYLE_NAMES[b.deck_style] || b.deck_style || "—"} for the ${b.part || "day"}`);
    if (b.bpm) parts.push(`♩ = ${b.bpm}`);
    parts.push(b.instruments);
    if (b.focus) parts.push("focus mode");
  }
  if (s.weather.enabled && s.weather.now) parts.push(`${s.weather.now}, ${Math.round(s.weather.temp_c)} °C`);
  $("bed-line").textContent = parts.join(" · ");
  $("prog-line").textContent = s.progression.length ? `Event notes follow: ${s.progression.join(" – ")}` : "";

  const waiting = s.sessions.filter((x) => x.waiting).map((x) =>
    li("wait", x.project ? `${x.project} · ${x.name}` : x.name,
       `${REASONS[x.waiting.reason] || x.waiting.reason || "waiting"} · ${ago(x.waiting.for_s)}`));
  fill($("waiting"), waiting, "Nobody. Every session is working or done.");

  const sess = s.sessions.filter((x) => !x.waiting).map((x) =>
    li("", x.project ? `${x.project} · ${x.name}` : x.name,
       [x.preset, x.role, x.quiet_s < 5 ? "active now" : `quiet ${ago(x.quiet_s)}`].filter(Boolean).join(" · ")));
  fill($("sessions"), sess, "No active sessions.");

  if (Date.now() - editing > 1500) {
    $("sound").checked = s.sound.on;
    $("volume").value = s.sound.volume;
    $("bed").checked = b.enabled;
    $("weather").checked = s.weather.enabled;
    const sel = $("style");
    if (sel.options.length !== b.styles.length) {
      sel.replaceChildren(...b.styles.map((n) => new Option(STYLE_NAMES[n] || n, n)));
    }
    sel.value = b.style;
  }
  document.title = s.waiting ? `(${s.waiting}) Roomtone` : "Roomtone";
}

async function refresh() {
  try {
    const res = await fetch("/api/status", { cache: "no-store" });
    if (!res.ok) throw new Error(res.status === 403 ? "Session expired — reload the page." : `HTTP ${res.status}`);
    render(await res.json());
    if ($("error").dataset.kind === "poll") { $("error").textContent = ""; $("error").dataset.kind = ""; }
  } catch (e) {
    $("error").textContent = `Can't reach Roomtone: ${e.message}`;
    $("error").dataset.kind = "poll";
  }
}

async function post(path, body) {
  editing = Date.now();
  try {
    const res = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" },
                                    body: JSON.stringify(body) });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(out.error || `HTTP ${res.status}`);
    $("error").textContent = "";
    return out;
  } catch (e) {
    $("error").textContent = e.message;
    $("error").dataset.kind = "post";
  } finally {
    refresh();
  }
}

$("sound").addEventListener("change", (e) => post("/api/sound", { on: e.target.checked }));
$("volume").addEventListener("input", () => { editing = Date.now(); });
$("volume").addEventListener("change", (e) => post("/api/volume", { volume: Number(e.target.value) }));
$("bed").addEventListener("change", (e) => post("/api/bed", { enabled: e.target.checked }));
$("style").addEventListener("change", (e) => post("/api/bed", { style: e.target.value }));
$("weather").addEventListener("change", (e) => post("/api/weather", { enabled: e.target.checked }));
$("next-room").addEventListener("click", () => post("/api/room/next", {}));

refresh();
setInterval(refresh, 1000);

// ---- views: #status, #score, #room ----
function showView() {
  const name = (location.hash || "#status").slice(1);
  const known = ["status", "score", "room"].includes(name) ? name : "status";
  for (const v of ["status", "score", "room"]) $(`view-${v}`).hidden = v !== known;
  document.querySelectorAll("nav a").forEach((a) => a.classList.toggle("on", a.dataset.view === known));
  document.body.classList.toggle("wide", known !== "status");
  document.body.dataset.view = known;
  window.dispatchEvent(new CustomEvent("viewchange", { detail: known }));
}
window.addEventListener("hashchange", showView);
showView();
