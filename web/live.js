// Shared live-stream client for the console views (see docs/LIVE_API.md).
// window.Live: on(kind, fn), song, waiting, now() (server clock, seconds),
// connected. One EventSource for the whole page.
"use strict";

(function () {
  const listeners = {};
  const Live = {
    song: null,
    waiting: [],
    connected: false,
    offset: 0,                       // server time minus local time, seconds
    on(kind, fn) { (listeners[kind] = listeners[kind] || []).push(fn); },
    now() { return Date.now() / 1000 + this.offset; },
  };
  function emit(kind, data) { (listeners[kind] || []).forEach((fn) => { try { fn(data); } catch (e) { console.error(e); } }); }

  function connect() {
    const es = new EventSource("/api/v1/stream");
    es.addEventListener("hello", (e) => {
      const d = JSON.parse(e.data);
      Live.offset = d.now - Date.now() / 1000;
      Live.song = d.song; Live.waiting = d.waiting || [];
      Live.connected = true;
      emit("status", { connected: true }); emit("song", d.song); emit("wait", { waiting: Live.waiting });
    });
    for (const kind of ["song", "bar", "note", "wait"]) {
      es.addEventListener(kind, (e) => {
        const d = JSON.parse(e.data);
        if (kind === "song") Live.song = d;
        if (kind === "wait") Live.waiting = d.waiting || [];
        emit(kind, d);
      });
    }
    es.onerror = () => {
      if (Live.connected) { Live.connected = false; emit("status", { connected: false }); }
      if (es.readyState === EventSource.CLOSED) setTimeout(connect, 3000);   // 503: standalone server
    };
  }
  window.Live = Live;
  connect();
})();
