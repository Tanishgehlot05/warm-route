/* Notification sounds, made with Web Audio (no audio files). Shared by the app and the /demo page.
   Each sound is under a second and at a moderate volume:
     alert     two-tone chime          a shelter operator gets a new request; a rescue is escalated
     offer     rising three notes      a helper who offered rides is asked to drive
     good      one soft note           the shelter accepted; a driver was found; the trip started
     reroute   short falling two notes a shelter declined and WarmRoute asks the next one
     done      gentle chord            arrived; handover confirmed
     beep      one short tone          a spoken alert could not be played
   speak(fetchClip) plays a short spoken alert (MP3 from the server, Amazon Polly) after the chime,
   unless sound is muted or the person switched spoken alerts off (kept in localStorage).
   Browsers keep audio off until the person has used the page, so unlock() must run inside a
   click or key press (or a message the /demo page sends from its own click). */
(function () {
  "use strict";
  const KIND = {
    operator_request: "alert", escalated: "alert", operator_application: "alert",
    transport_offer: "offer",
    shelter_accepted: "good", transport_assigned: "good", trip_started: "good",
    shelter_rejected: "reroute", rerouting: "reroute", offer_expired: "reroute", transport_released: "reroute",
    transport_none: "reroute", transport_closed: "reroute", cancelled: "reroute",
    arrived: "done", completed: "done",
  };
  // When several notifications land together (a decline sends "cannot take them" and "asking another
  // shelter" at once), one sound plays: the most important of them.
  const RANK = { alert: 5, offer: 4, done: 3, reroute: 2, good: 1 };
  const VOL = 0.22;

  const W = { ctx: null, muted: false, played: [], spoken: [], onBlocked: null, voiceOff: false };
  try { W.voiceOff = localStorage.getItem("wr-voice-off") === "1"; } catch (e) { /* storage off */ }
  W.setVoice = function (on) {
    W.voiceOff = !on;
    try { localStorage.setItem("wr-voice-off", on ? "0" : "1"); } catch (e) { /* storage off */ }
  };
  let pending = null, timer = null;

  function context() {
    if (!W.ctx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      W.ctx = new AC();
    }
    return W.ctx;
  }

  W.unlock = function () {
    try {
      const ctx = context();
      if (ctx && ctx.state !== "running") return ctx.resume().then(() => ctx.state, () => ctx.state);
      return Promise.resolve(ctx ? ctx.state : "unavailable");
    } catch (e) { return Promise.resolve("unavailable"); }
  };
  W.state = () => (W.ctx ? W.ctx.state : "none");

  function tone(ctx, freq, at, len, peak, type) {
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.type = type || "sine";
    o.frequency.value = freq;
    g.gain.setValueAtTime(0.0001, at);
    g.gain.exponentialRampToValueAtTime(peak, at + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, at + len);
    o.connect(g).connect(ctx.destination);
    o.start(at);
    o.stop(at + len + 0.02);
  }

  const SOUNDS = {
    alert(ctx, t) { tone(ctx, 880, t, 0.2, VOL); tone(ctx, 660, t + 0.22, 0.22, VOL); },
    offer(ctx, t) { [523.25, 659.25, 783.99].forEach((f, i) => tone(ctx, f, t + i * 0.13, 0.16, VOL)); },
    good(ctx, t) { tone(ctx, 698.46, t, 0.45, VOL * 0.8, "triangle"); },
    reroute(ctx, t) { tone(ctx, 587.33, t, 0.16, VOL); tone(ctx, 440, t + 0.17, 0.2, VOL); },
    beep(ctx, t) { tone(ctx, 988, t, 0.12, VOL * 0.7, "square"); },
    done(ctx, t) { [523.25, 659.25, 783.99].forEach((f, i) => tone(ctx, f, t + i * 0.03, 0.7, VOL * 0.55)); },
  };

  // Play one named sound now. Returns false when the browser has not allowed audio yet.
  W.play = function (name) {
    if (W.muted || !SOUNDS[name]) return false;
    let ctx;
    try { ctx = context(); } catch (e) { return false; }
    if (!ctx) return false;
    if (ctx.state !== "running") {
      ctx.resume().catch(() => {});
      if (ctx.state !== "running") { if (W.onBlocked) W.onBlocked(); return false; }
    }
    try { SOUNDS[name](ctx, ctx.currentTime + 0.01); } catch (e) { return false; }
    W.played.push({ name, at: Date.now() });
    if (W.played.length > 50) W.played.shift();
    return true;
  };

  W.soundFor = (kind) => KIND[kind] || null;

  // Spoken alert after the chime. fetchClip() resolves to MP3 bytes; on any failure a short beep plays.
  W.speak = function (fetchClip) {
    if (W.muted || W.voiceOff) return;
    const ctx = W.ctx;
    if (!ctx || ctx.state !== "running") return;
    const startAt = Date.now() + 800;   // let the chime finish first
    fetchClip()
      .then((buf) => new Promise((ok, bad) => ctx.decodeAudioData(buf, ok, bad)))
      .then((audio) => {
        const src = ctx.createBufferSource(), g = ctx.createGain();
        g.gain.value = 0.9;
        src.buffer = audio;
        src.connect(g).connect(ctx.destination);
        src.start(ctx.currentTime + Math.max(0, (startAt - Date.now()) / 1000));
        W.spoken.push({ ok: true, at: Date.now() });
      })
      .catch(() => {
        setTimeout(() => { if (!W.muted) SOUNDS.beep(ctx, ctx.currentTime + 0.01); }, Math.max(0, startAt - Date.now()));
        W.spoken.push({ ok: false, at: Date.now() });
      });
  };

  // A live notification arrived: play its sound, once for a burst of notifications.
  W.notify = function (kind) {
    const name = KIND[kind];
    if (!name) return;
    if (!pending || RANK[name] > RANK[pending]) pending = name;
    if (timer) return;
    timer = setTimeout(() => { const p = pending; pending = null; timer = null; W.play(p); }, 250);
  };

  window.WRSound = W;
})();
