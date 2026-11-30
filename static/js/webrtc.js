/*
  Live audio/video for the lesson room. Two ways of carrying the media; the
  SERVER decides which (ROOM_CONFIG.livekitUrl is set only when a LiveKit media
  server is configured), and everybody in a room always uses the same one.

  SFU (LiveKit)   Every browser sends ONE stream to the media server, which
                  forwards the right quality to each viewer. This is what lets a
                  class of 30 keep cameras on: nobody's laptop or phone has to
                  upload its video 29 times. Used whenever LiveKit is configured.

  Mesh (fallback) Browsers connect directly to each other (peer-to-peer). Fine
                  for small groups. Made sturdier: TURN credentials come from the
                  server, a connection that drops is restarted instead of being
                  thrown away, and when a lesson gets busy new students join with
                  video off (see "mesh_full" in sockets.py).

  Either way, signalling, the lobby, chat, hands, slides, whiteboard and
  recording control stay on Socket.IO, and the rest of the room (tiles,
  participant list, recorder, attendance) talks to the globals set here:
  window._remoteStreams, window.peerMeta, window.getLocalStream() and so on.
  A person's media identity is their Socket.IO sid in both modes.
*/

// Set by the server — see meeting_room.html and rtc.py.
const ICE_SERVERS = {
  iceServers: (window.ROOM_CONFIG && window.ROOM_CONFIG.iceServers) || [],
  iceCandidatePoolSize: 2, // gather paths before the call starts: connects faster
  bundlePolicy: "max-bundle", // all sound and picture over one path: fewer things to go wrong
};

const socket = io();
window._socket = socket;

let localStream = null;
const peerConnections = {}; // sid -> RTCPeerConnection (mesh only)
const peerMeta = {}; // sid -> { name, isHost, sharing, dataMode }
window._remoteStreams = {}; // sid -> { stream, name, isHost } — read by recorder.js
window.peerConnections = peerConnections;
window.peerMeta = peerMeta;
window.__dataMode = "normal"; // "normal" | "low" | "audio" — see lowdata.js

const { roomCode, isHost, userName, hostName, isObserver, livekitUrl } = window.ROOM_CONFIG;
const SFU = !!livekitUrl;
window.MEDIA_MODE = SFU ? "sfu" : "mesh";
socket.on("connect", () => {
  const ice = ICE_SERVERS.iceServers || [];
  const hasTurn = JSON.stringify(ice).indexOf("turn:") >= 0 || JSON.stringify(ice).indexOf("turns:") >= 0;
  rtcReport("page-loaded", "mode=" + window.MEDIA_MODE + " turn=" + hasTurn + " transport=" +
    (socket.io && socket.io.engine ? socket.io.engine.transport.name : "?") + " ua=" + navigator.userAgent.slice(0, 90));
});

// Connections from an observing admin (mesh only). Kept apart from
// peerConnections / peerMeta so they never appear in the participant list or
// filmstrip: the observer receives our media but is not shown to anyone.
const observerConnections = {}; // sid -> RTCPeerConnection
window.observerConnections = observerConnections;

let viewMode = "speaker"; // "speaker" | "gallery"

function notifyParticipantsChanged() {
  window.dispatchEvent(new CustomEvent("participants-changed"));
}

function banner(text, opts) {
  window.dispatchEvent(new CustomEvent("net-banner", { detail: Object.assign({ text }, opts || {}) }));
}

// Tells the server (-> the host's log page) how media is doing in this browser.
function rtcReport(event, detail) {
  try { socket.emit("rtc_report", { event, detail }); } catch (e) { /* never matter */ }
  console.info("[rtc]", event, detail || "");
  if (window.__debugLog) window.__debugLog(event + " " + (detail || ""));
}
window.rtcReport = rtcReport;

/* ---------------- On-screen diagnostics: add ?debug=1 to the room address ---------------- */
(function () {
  if (!/[?&]debug=1/.test(location.search)) return;
  const box = document.createElement("pre");
  box.style.cssText = "position:fixed;left:8px;top:8px;z-index:100000;max-width:92vw;max-height:60vh;overflow:auto;" +
    "margin:0;padding:10px;background:rgba(0,0,0,.85);color:#9f9;font:12px/1.35 monospace;border-radius:8px;white-space:pre-wrap";
  box.id = "rtc-debug";
  document.addEventListener("DOMContentLoaded", () => document.body.appendChild(box));
  const lines = [];
  window.__debugLog = (t) => { lines.push(new Date().toLocaleTimeString() + " " + t); if (lines.length > 14) lines.shift(); };
  setInterval(async () => {
    let out = "SOUND CHECK (" + window.MEDIA_MODE + ")\n";
    const pcs = window.peerConnections || {};
    const sinks = document.querySelectorAll("audio[data-sink]");
    const mine = window._localStreamRef;
    out += "my mic: " + (mine && mine.getAudioTracks().length ? (mine.getAudioTracks()[0].enabled ? "ON" : "MUTED") + "/" + mine.getAudioTracks()[0].readyState : "NONE (blocked or missing)") + "\n";
    out += "sound button showing: " + !!document.getElementById("sound-btn") + "\n";
    for (const [sid, pc] of Object.entries(pcs)) {
      let inB = 0, outB = 0, energy = 0;
      try { (await pc.getStats()).forEach((r) => {
        if (r.type === "inbound-rtp" && r.kind === "audio") { inB += r.bytesReceived || 0; energy += r.totalAudioEnergy || 0; }
        if (r.type === "outbound-rtp" && r.kind === "audio") outB += r.bytesSent || 0;
      }); } catch (e) { /* ignore */ }
      const who = (window.peerMeta[sid] && window.peerMeta[sid].name) || sid;
      const a = document.querySelector('audio[data-sink="' + sid + '"]');
      out += "\n" + who + ": " + pc.connectionState + " / ice " + pc.iceConnectionState +
        "\n  I HEAR them: bytes=" + inB + " loudness=" + energy.toFixed(3) + " player=" + (a ? (a.paused ? "PAUSED" : "playing") + (a.muted ? " MUTED" : "") : "none") +
        "\n  THEY HEAR me: bytes sent=" + outB + "\n";
    }
    if (!Object.keys(pcs).length) out += "\n(no connection to anyone yet)\n";
    out += "\n" + lines.join("\n");
    box.textContent = out;
  }, 2000);
})();

/* ---------------- Camera and microphone ---------------- */

function cameraConstraints() {
  // Back to the usability version: the browser's own default camera settings
  // for everybody (no forced 640x360 for students, no HD request for teachers).
  return true;
}
window._cameraConstraints = cameraConstraints;

// Voice is what a lesson is made of: ask for echo cancelling, noise reduction and even
// volume explicitly, so a student in a noisy room or on a phone speaker is still clear.
const AUDIO_CONSTRAINTS = { echoCancellation: true, noiseSuppression: true, autoGainControl: true };

async function getLocalMedia() {
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    banner("This browser cannot use the camera or microphone here. Open the link in Chrome or Safari (and make sure the address starts with https).", { kind: "error", sticky: true });
    rtcReport("no-getUserMedia", "secureContext=" + window.isSecureContext + " ua=" + navigator.userAgent);
    return new MediaStream();
  }
  try {
    const st = await navigator.mediaDevices.getUserMedia({ video: cameraConstraints(), audio: AUDIO_CONSTRAINTS });
    rtcReport("media-ok", "audio=" + st.getAudioTracks().length + " video=" + st.getVideoTracks().length);
    return st;
  } catch (err) {
    console.warn("Camera+mic unavailable:", err);
    rtcReport("camera+mic-failed", (err && err.name) + ": " + (err && err.message));
  }
  // A broken or refused camera must not also cost the person their voice.
  try {
    const st = await navigator.mediaDevices.getUserMedia({ audio: AUDIO_CONSTRAINTS });
    rtcReport("media-audio-only", "camera failed, mic ok");
    return st;
  } catch (err) {
    console.warn("Mic unavailable, joining without audio/video:", err);
    rtcReport("mic-failed", (err && err.name) + ": " + (err && err.message));
    banner("Your microphone is blocked, so nobody can hear you. Allow the microphone for this site in your browser settings, then reload.", { kind: "error", sticky: true });
  }
  return new MediaStream();
}

let requestedToJoin = false;   // we have asked the server to let us in at least once
let hasBeenAdmitted = false;
let socketWasUp = false;

// The connection to the server dropped and came back (a weak network, a phone that slept,
// the server restarting). The server gave us a NEW identity, so the old calls are dead:
// clear them and join again. Before this, such a student just sat there, unseen and unheard,
// until they left and came back by hand.
socket.on("connect", () => {
  if (socketWasUp && requestedToJoin && !window.__sessionOver && !window.__replaced) rejoinAfterReconnect();
  socketWasUp = true;
});

function rejoinAfterReconnect() {
  banner("Connection restored. Rejoining the lesson\u2026", { kind: "info" });
  Object.keys(peerConnections).concat(Object.keys(peerMeta)).forEach((sid) => teardownPeer(sid));
  Object.keys(observerConnections).forEach((sid) => closeObserverConnection(sid));
  if (SFU && lkRoom) {
    const old = lkRoom;
    lkRoom = null;
    lkAskedForToken = false;
    try { old.removeAllListeners(); old.disconnect(); } catch (e) { /* ignore */ }
  }
  socket.emit("request_to_join", isObserver ? { room_code: roomCode, observe: true } : { room_code: roomCode });
}

// The same person opened the lesson somewhere else: that newer window takes over.
socket.on("replaced", () => {
  window.__replaced = true;
  banner("This lesson was opened in another window or device, so this one has been disconnected.", { kind: "warn", sticky: true });
});

async function initMedia() {
  if (isObserver) {
    // Receive-only: no camera or mic is requested, nothing is sent.
    localStream = new MediaStream();
    window._localStreamRef = localStream;
    requestedToJoin = true;
    socket.emit("request_to_join", { room_code: roomCode, observe: true });
    return;
  }
  localStream = await getLocalMedia();

  window._localStreamRef = localStream;
  window._originalVideoTrack = localStream.getVideoTracks()[0] || null;
  // What we send when NOT screen sharing — the plain camera track.
  window._cameraOrBackgroundTrack = window._originalVideoTrack;

  // Show my own video immediately: spotlight if I'm the host, filmstrip otherwise.
  if (isHost) {
    renderSpotlightStream(localStream, `${userName}`, true);
  } else {
    upsertFilmstripTile("local", localStream, `${userName} (you)`, false);
  }

  requestedToJoin = true;
  socket.emit("request_to_join", { room_code: roomCode });
}

socket.on("join_approved", () => {
  // Rejoining after a drop must not replay the "welcome" steps (enter prompt, recorder...).
  if (!hasBeenAdmitted) {
    hasBeenAdmitted = true;
    window.dispatchEvent(new CustomEvent("admitted"));
  }
  socket.emit("join", { room_code: roomCode });
});

socket.on("waiting_for_host", () => {
  hasBeenAdmitted = false;   // the admission will be announced again when it comes
  window.dispatchEvent(new CustomEvent("waiting-for-host"));
});

socket.on("join_denied", () => {
  window.dispatchEvent(new CustomEvent("join-denied"));
});

socket.on("join_request", (data) => {
  window.dispatchEvent(new CustomEvent("join-request", { detail: data }));
});

socket.on("join_request_cleared", (data) => {
  window.dispatchEvent(new CustomEvent("join-request-cleared", { detail: data }));
});

/* ======================================================================
   People list (both modes)
   ====================================================================== */

socket.on("existing_peers", async ({ peers, recording, me }) => {
  window.__mySid = me || socket.id;
  startPeerSync();
  window.dispatchEvent(new CustomEvent("recording-status", { detail: { recording: !!recording } }));
  for (const peer of peers) {
    const meta = { name: peer.name, isHost: peer.is_host, sharing: !!peer.sharing, dataMode: peer.data_mode || "normal" };
    if (SFU) {
      peerMeta[peer.sid] = meta;
    } else {
      try { await callPeer(peer.sid, meta); } catch (err) { console.warn("Could not call", peer.name, err); }
    }
  }
  if (SFU) {
    notifyParticipantsChanged();
    requestSfuToken();
  }
  // Joined (or reloaded) while someone is already presenting: show it straight away.
  for (const peer of peers) {
    if (peer.sharing) {
      window.dispatchEvent(new CustomEvent("screen-share-changed", { detail: { sid: peer.sid, sharing: true } }));
    }
    if (peer.data_mode && peer.data_mode !== "normal") window.setTileDataMode(peer.sid, peer.data_mode);
  }
});

socket.on("peer_joined", async ({ sid, name, is_host }) => {
  // In the mesh the newcomer will call us (see existing_peers on their side),
  // so we just wait. In SFU mode their tracks simply appear.
  peerMeta[sid] = Object.assign(peerMeta[sid] || {}, { name, isHost: is_host });
  if (!peerMeta[sid]._seenAt) peerMeta[sid]._seenAt = Date.now();
  notifyParticipantsChanged();
  // Newcomers never call an observer (they aren't told it exists), so the
  // observer calls them instead.
  if (!SFU && isObserver) await callPeer(sid, { name, isHost: is_host });
});

socket.on("peer_left", ({ sid }) => teardownPeer(sid));
// We tried to reach someone who has already gone (they reloaded: new identity).
socket.on("peer_gone", ({ sid }) => teardownPeer(sid));

/* ---------------- Keeping everybody connected ----------------
   Signalling messages can be lost (a teacher reloading, a phone waking up, a flaky
   network) and a lost message used to mean two people stayed unable to hear each other
   until somebody reloaded. Now every few seconds each browser asks the server who is in
   the room and repairs whatever is missing: a person with no working connection is
   called again, and a connection to someone who has gone is closed. */
let peerSyncTimer = null;
function startPeerSync() {
  if (peerSyncTimer || SFU) return;
  peerSyncTimer = setInterval(() => { if (socket.connected && !window.__sessionOver) socket.emit("sync_peers", {}); }, 5000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden && socket.connected) socket.emit("sync_peers", {}); });
  window.addEventListener("online", () => { if (socket.connected) socket.emit("sync_peers", {}); });
}

socket.on("peer_list", async ({ peers }) => {
  if (SFU) return;
  const here = new Set(peers.map((p) => p.sid));
  // Connections to people who are no longer in the room.
  Object.keys(peerConnections).forEach((sid) => { if (!here.has(sid)) teardownPeer(sid); });
  const now = Date.now();
  for (const peer of peers) {
    const meta = { name: peer.name, isHost: peer.is_host, sharing: !!peer.sharing, dataMode: peer.data_mode || "normal" };
    const known = peerMeta[peer.sid];
    if (!known) { peerMeta[peer.sid] = Object.assign({ _seenAt: now }, meta); notifyParticipantsChanged(); }
    else if (!known._seenAt) known._seenAt = now;
    const pc = peerConnections[peer.sid];
    const dead = !pc || pc.connectionState === "closed" || pc.connectionState === "failed";
    if (!dead || now - peerMeta[peer.sid]._seenAt < 7000) continue;
    // Both sides notice the gap; only one of them calls (an observer always does, being
    // invisible to the others).
    const iCall = isObserver || String(window.__mySid || socket.id) < String(peer.sid);
    if (!iCall) continue;
    rtcReport("sync-repair", "calling " + peer.name + " again");
    try { await callPeer(peer.sid, meta); } catch (err) { console.warn("sync call failed", err); }
  }
});

// A page that is being closed or reloaded says goodbye at once, so the others drop it
// immediately instead of waiting for a timeout, and the new page starts clean.
window.addEventListener("pagehide", (e) => {
  if (e.persisted) return;
  window.__leaving = true;
  try { socket.disconnect(); } catch (err) { /* ignore */ }
});
// A page restored from the back/forward cache comes back with a closed connection.
window.addEventListener("pageshow", (e) => {
  if (e.persisted && !window.__sessionOver) { window.__leaving = false; socket.connect(); }
});

socket.on("data_mode", ({ sid, mode }) => {
  if (peerMeta[sid]) peerMeta[sid].dataMode = mode;
  window.setTileDataMode(sid, mode);
  if (!SFU) meshApplyPolicyFor(sid);
  notifyParticipantsChanged();
});

// The lesson is busy and the peer-to-peer mesh can't carry another camera:
// this person joins with video off. (Never sent when a media server is used.)
socket.on("mesh_full", () => {
  // Stop sending MY picture, but keep receiving the teacher's.
  window.__noVideoOut = true;
  meshApplyPolicyAll();
  window.dispatchEvent(new CustomEvent("mesh-full"));
});

function teardownPeer(sid) {
  const pc = peerConnections[sid];
  if (pc) {
    clearTimeout(pc._failTimer);
    pc.close();
    delete peerConnections[sid];
  }
  const meta = peerMeta[sid];
  delete peerMeta[sid];
  delete window._remoteStreams[sid];
  removeAudioSink(sid);

  if (meta && meta.isHost) {
    // A teacher who reloaded appears under a new identity before the old one is cleared away:
    // only blank the big picture when no other teacher connection is left.
    const otherHost = Object.keys(peerMeta).some((k) => peerMeta[k] && peerMeta[k].isHost);
    if (!otherHost) clearSpotlight();
  } else {
    removeFilmstripTile(sid);
  }
  notifyParticipantsChanged();
  if (viewMode === "gallery") renderGalleryView();
}

/* ======================================================================
   MESH (peer-to-peer)
   ====================================================================== */

const LEVEL = { normal: 0, low: 1, audio: 2 };
function worseMode(a, b) {
  return LEVEL[a] >= LEVEL[b] ? a : b;
}

// What this connection should be sending, given MY data mode and THEIRS.
// (If they are on a weak link, we send them less, which is what protects it.)
async function meshApplyPolicy(pc, sid, isObserverConn) {
  const remote = (!isObserverConn && peerMeta[sid] && peerMeta[sid].dataMode) || "normal";
  const mode = worseMode(window.__dataMode || "normal", remote);
  const s = pc.getSenders().find((x) => x._isVideo);
  if (!s) return;
  const wanted = window._outTrack || (localStream && localStream.getVideoTracks()[0]) || null;
  try {
    // Audio-only (chosen, or a student joining a busy lesson): send no picture.
    // The teacher's picture is still RECEIVED by a student in the busy case.
    if (mode === "audio" || (!isHost && window.__noVideoOut)) {
      if (s.track) await s.replaceTrack(null);
      return;
    }
    if (!s.track && wanted) await s.replaceTrack(wanted);
    if (s.getParameters) {
      const params = s.getParameters();
      if (!params.encodings || !params.encodings.length) params.encodings = [{}];
      // In the peer-to-peer mesh the teacher uploads the picture once PER
      // student, all through one phone-or-laptop connection. Left uncapped the
      // browser starves the picture first and keeps the sound, so students
      // "hear but can't see". The more students, the smaller each copy.
      const n = Object.keys(peerConnections).length;
      const hostCap = 0; // usability version: no cap on the teacher's video
      if (mode === "low") {
        params.encodings[0].maxBitrate = 150000;
        params.encodings[0].scaleResolutionDownBy = 2;
      } else if (hostCap) {
        params.encodings[0].maxBitrate = hostCap;
        if (n > 4) params.encodings[0].scaleResolutionDownBy = 1.5;
        else delete params.encodings[0].scaleResolutionDownBy;
      } else {
        delete params.encodings[0].maxBitrate;
        delete params.encodings[0].scaleResolutionDownBy;
      }
      await s.setParameters(params);
    }
  } catch (err) {
    console.warn("Could not adjust video for a connection:", err);
  }
}

function meshApplyPolicyFor(sid) {
  const pc = peerConnections[sid];
  if (pc) meshApplyPolicy(pc, sid, false);
}

function meshApplyPolicyAll() {
  Object.entries(peerConnections).forEach(([sid, pc]) => meshApplyPolicy(pc, sid, false));
  Object.entries(observerConnections).forEach(([sid, pc]) => meshApplyPolicy(pc, sid, true));
}

function flushCandidates(pc) {
  const pending = pc._pending || [];
  pc._pending = [];
  pending.forEach((c) => pc.addIceCandidate(new RTCIceCandidate(c)).catch((e) => console.warn("ICE candidate", e)));
}

function sendSignal(target, signal) {
  socket.emit("signal", { target, signal });
}

function createPeerConnection(targetSid, meta, isCaller) {
  const stale = peerConnections[targetSid];
  if (stale) { clearTimeout(stale._failTimer); try { stale.close(); } catch (e) { /* ignore */ } }
  const pc = new RTCPeerConnection(ICE_SERVERS);
  pc._isCaller = !!isCaller;
  pc._pending = [];
  pc._restarts = 0;
  pc._makingOffer = false;
  pc._ignoreOffer = false;
  // When two people call each other at the same moment, one of them (the "polite" one)
  // yields. Decided the same way on both sides, from the two identities.
  pc._polite = String(window.__mySid || socket.id) > String(targetSid);
  peerConnections[targetSid] = pc;
  peerMeta[targetSid] = Object.assign(peerMeta[targetSid] || {}, meta);
  meta = peerMeta[targetSid];

  localStream.getTracks().forEach((track) => {
    const s = pc.addTrack(track, localStream);
    if (track.kind === "video") s._isVideo = true;
  });
  // Someone whose microphone or camera is blocked or missing must still HEAR and SEE
  // the others. Without these, a connection with nothing to send has no media in it at
  // all, so that person gets no sound or picture from anybody.
  ["audio", "video"].forEach((kind) => {
    if (!localStream.getTracks().some((t) => t.kind === kind)) {
      try { pc.addTransceiver(kind, { direction: "recvonly" }); } catch (e) { /* ignore */ }
    }
  });

  pc.onicecandidate = (event) => {
    if (event.candidate) sendSignal(targetSid, { type: "candidate", candidate: event.candidate });
  };

  pc.ontrack = (event) => {
    const known = window._remoteStreams[targetSid];
    const stream = event.streams[0] || (known && known.stream) || new MediaStream();
    if (!stream.getTracks().includes(event.track)) stream.addTrack(event.track);
    watchVideoTrack(event.track, stream);
    window._remoteStreams[targetSid] = { stream, name: meta.name, isHost: meta.isHost };
    ensureAudioSink(targetSid, stream);
    if (meta.isHost) {
      renderSpotlightStream(stream, meta.name, false);
    } else {
      upsertFilmstripTile(targetSid, stream, meta.name, true);
    }
    if (viewMode === "gallery") renderGalleryView();
    if (meta.sharing) window.setTileScreenSharing(targetSid, true);
    if (meta.dataMode && meta.dataMode !== "normal") window.setTileDataMode(targetSid, meta.dataMode);
    window.dispatchEvent(new CustomEvent("remote-stream", { detail: { sid: targetSid } }));
  };

  pc.onconnectionstatechange = () => meshConnectionChanged(targetSid, pc);
  // A call that just sits "connecting" never reports a failure by itself. Check on it.
  pc._failTimer = setTimeout(() => meshRecover(targetSid, pc), 20000);

  if (isHost) meshApplyPolicyAll(); else meshApplyPolicy(pc, targetSid, false);
  notifyParticipantsChanged();
  return pc;
}

// A connection that goes quiet is usually a hiccup (Wi-Fi to mobile data, a
// train tunnel). "disconnected" often heals by itself; "failed" gets an ICE
// restart on the same connection, and only if that keeps failing is a brand
// new connection built. Previously any of these just deleted the person.
async function describePath(pc) {
  try {
    const stats = await pc.getStats();
    let pair = null;
    stats.forEach((r) => { if (r.type === "candidate-pair" && (r.selected || (r.nominated && r.state === "succeeded"))) pair = r; });
    if (!pair) return "no-selected-pair";
    const local = stats.get(pair.localCandidateId);
    return "via=" + (local ? local.candidateType + "/" + (local.protocol || "") : "?");
  } catch (e) { return "stats-error"; }
}

function meshConnectionChanged(sid, pc) {
  if (peerConnections[sid] !== pc) return;
  clearTimeout(pc._failTimer);
  const state = pc.connectionState;
  const who = (peerMeta[sid] && peerMeta[sid].name) || sid;
  if (state === "connected") {
    describePath(pc).then((d) => rtcReport("peer-connected", who + " " + d + " (relay = went through TURN)"));
    setTimeout(async () => {
      try {
        const st = await pc.getStats();
        let inB = 0, outB = 0;
        st.forEach((r) => {
          if (r.type === "inbound-rtp" && r.kind === "audio") inB += r.bytesReceived || 0;
          if (r.type === "outbound-rtp" && r.kind === "audio") outB += r.bytesSent || 0;
        });
        const a = audioSinks[sid];
        rtcReport("audio-check", who + " heard-bytes=" + inB + " sent-bytes=" + outB +
          " player=" + (a ? (a.paused ? "PAUSED" : "playing") + (a.muted ? "/muted" : "") : "none") +
          " (heard-bytes 0 = nothing arrives from them; sent-bytes 0 = my mic sends nothing)");
      } catch (e) { /* ignore */ }
    }, 6000);
  } else if (state === "failed" || state === "disconnected") {
    rtcReport("peer-" + state, who + " ice=" + pc.iceConnectionState + " (failed with no TURN usually means a mobile/school network blocked direct connection)");
  }
  if (state === "failed" && !window.__turnWarned && window.ROOM_CONFIG.turnMissing) {
    window.__turnWarned = true;
    banner("Some people cannot connect to each other: their network blocks direct video calls. The school needs a TURN relay (see the setup notes).", { kind: "warn", sticky: true });
  }
  if (state === "connected") {
    pc._restarts = 0;
    return;
  }
  if (state === "closed") return;
  if (state === "disconnected") {
    pc._failTimer = setTimeout(() => meshRecover(sid, pc), 4000);
  } else if (state === "failed") {
    meshRecover(sid, pc);
  } else if (state === "connecting" || state === "new") {
    pc._failTimer = setTimeout(() => meshRecover(sid, pc), 15000);
  }
}

async function meshRecover(sid, pc) {
  if (peerConnections[sid] !== pc || pc.connectionState === "connected" || pc.connectionState === "closed") return;
  pc._restarts += 1;
  if (pc._restarts > 3) return meshRebuild(sid);
  if (pc._isCaller) {
    try {
      pc._makingOffer = true;
      const offer = await pc.createOffer({ iceRestart: true });
      await pc.setLocalDescription(offer);
      sendSignal(sid, { type: "offer", sdp: offer });
    } catch (err) {
      console.warn("ICE restart failed:", err);
    } finally {
      pc._makingOffer = false;
    }
  } else {
    sendSignal(sid, { type: "restart-request" }); // the other side makes the offer
  }
  pc._failTimer = setTimeout(() => meshRecover(sid, pc), 12000);
}

// Last resort: throw the connection away and make a new one (the tile stays).
async function meshRebuild(sid) {
  const old = peerConnections[sid];
  const meta = peerMeta[sid];
  if (!meta) return;
  meta._rebuilds = (meta._rebuilds || 0) + 1;
  if (old) {
    clearTimeout(old._failTimer);
    old.close();
    delete peerConnections[sid];
  }
  if (meta._rebuilds > 3) {
    banner("A connection to " + (meta.name || "someone") + " could not be restored.", { kind: "warn" });
    return;
  }
  if (old && old._isCaller) await callPeer(sid, meta);
  else sendSignal(sid, { type: "rebuild-request" });
}

async function callPeer(targetSid, meta) {
  const pc = createPeerConnection(targetSid, meta, true);
  try {
    pc._makingOffer = true;
    // An observer sends nothing, so it must explicitly ask to receive.
    const offer = await pc.createOffer(isObserver ? { offerToReceiveAudio: true, offerToReceiveVideo: true } : undefined);
    await pc.setLocalDescription(offer);
    sendSignal(targetSid, { type: "offer", sdp: offer });
  } finally {
    pc._makingOffer = false;
  }
}

function closeObserverConnection(sid) {
  const pc = observerConnections[sid];
  if (pc) {
    pc.close();
    delete observerConnections[sid];
  }
}
socket.on("observer_left", ({ sid }) => closeObserverConnection(sid));

// An observing admin is connecting to us. Answer with our media, but keep it
// completely out of the UI: no tile, no participant, no notification.
async function handleObserverSignal(sender, signal) {
  let pc = observerConnections[sender];
  if (signal.type === "offer") {
    if (!pc) {
      pc = new RTCPeerConnection(ICE_SERVERS);
      pc._pending = [];
      observerConnections[sender] = pc;
      localStream.getTracks().forEach((track) => {
        const s = pc.addTrack(track, localStream);
        if (track.kind === "video") s._isVideo = true;
      });
      pc.onicecandidate = (event) => {
        if (event.candidate) sendSignal(sender, { type: "candidate", candidate: event.candidate });
      };
      pc.onconnectionstatechange = () => {
        if (["failed", "closed"].includes(pc.connectionState)) closeObserverConnection(sender);
      };
      meshApplyPolicy(pc, sender, true);
    }
    await pc.setRemoteDescription(new RTCSessionDescription(signal.sdp));
    flushCandidates(pc);
    const answer = await pc.createAnswer();
    await pc.setLocalDescription(answer);
    sendSignal(sender, { type: "answer", sdp: answer });
  } else if (signal.type === "candidate" && pc) {
    if (pc.remoteDescription) {
      try {
        await pc.addIceCandidate(new RTCIceCandidate(signal.candidate));
      } catch (err) {
        console.warn("Failed to add ICE candidate", err);
      }
    } else {
      pc._pending.push(signal.candidate);
    }
  }
}

socket.on("signal", async ({ sender, signal, observer }) => {
  if (SFU) return; // no peer-to-peer signalling when a media server carries the call
  try {
    if (observer && !isObserver) return await handleObserverSignal(sender, signal);
    let pc = peerConnections[sender];

    if (signal.type === "offer") {
      const meta = peerMeta[sender] || { name: "Participant", isHost: false };
      pc = pc || createPeerConnection(sender, meta, false);
      // Both of us offered at once ("glare"): the polite side backs down and answers,
      // the other ignores the incoming offer and waits for its own to be answered.
      const collision = pc._makingOffer || pc.signalingState !== "stable";
      pc._ignoreOffer = !pc._polite && collision;
      if (pc._ignoreOffer) return;
      await pc.setRemoteDescription(new RTCSessionDescription(signal.sdp));
      flushCandidates(pc);
      const answer = await pc.createAnswer();
      await pc.setLocalDescription(answer);
      sendSignal(sender, { type: "answer", sdp: answer });
    } else if (signal.type === "answer") {
      if (pc && pc.signalingState === "have-local-offer") {
        await pc.setRemoteDescription(new RTCSessionDescription(signal.sdp));
        flushCandidates(pc);
      }
    } else if (signal.type === "candidate") {
      if (!pc) return;
      // A candidate can arrive while the offer is still being applied.
      if (pc.remoteDescription) {
        try {
          await pc.addIceCandidate(new RTCIceCandidate(signal.candidate));
        } catch (err) {
          if (!pc._ignoreOffer) console.warn("Failed to add ICE candidate", err);
        }
      } else {
        pc._pending.push(signal.candidate);
      }
    } else if (signal.type === "restart-request") {
      if (pc && pc._isCaller) meshRecover(sender, pc);
    } else if (signal.type === "rebuild-request") {
      const meta = peerMeta[sender];
      if (meta) {
        if (pc) {
          clearTimeout(pc._failTimer);
          pc.close();
          delete peerConnections[sender];
        }
        await callPeer(sender, meta);
      }
    }
  } catch (err) {
    // A failed step must not leave a half-built connection that never recovers:
    // drop it, and the next sync (a few seconds) builds a fresh one.
    rtcReport("signal-error", (signal && signal.type) + ": " + ((err && err.message) || err));
    const bad = peerConnections[sender];
    if (bad && (bad.signalingState === "closed" || !bad.remoteDescription)) {
      clearTimeout(bad._failTimer);
      try { bad.close(); } catch (e) { /* ignore */ }
      delete peerConnections[sender];
    }
  }
});

/* ======================================================================
   SFU (LiveKit)
   ====================================================================== */

let lkRoom = null;
let lkRetries = 0;
let lkAskedForToken = false;
const lkSpeakerOrder = []; // most recent speaker first (identities)
let lkApplyTimer = null;

function requestSfuToken() {
  if (lkAskedForToken && lkRoom) return;
  lkAskedForToken = true;
  socket.emit("livekit_token", {});
}

socket.on("livekit_token", ({ url, token }) => {
  connectSfu(url, token).catch((err) => {
    console.error("Could not join the media server:", err);
    rtcReport("livekit-connect-failed", (err && err.message) || err);
    scheduleSfuRetry();
  });
});

function scheduleSfuRetry() {
  if (window.__sessionOver) return;
  lkRetries += 1;
  if (lkRetries > 6) {
    banner("Can't reach the video server. Check your internet connection, then reload this page.", { kind: "error", sticky: true });
    return;
  }
  banner("Connection lost. Reconnecting…", { kind: "warn" });
  setTimeout(() => socket.emit("livekit_token", {}), Math.min(15000, 1000 * 2 ** lkRetries));
}

function sfuMeta(participant) {
  const sid = participant.identity;
  let host = false;
  try { host = !!JSON.parse(participant.metadata || "{}").host; } catch (e) { /* ignore */ }
  if (!peerMeta[sid]) {
    peerMeta[sid] = { name: participant.name || "Participant", isHost: host };
    notifyParticipantsChanged();
  } else if (host && !peerMeta[sid].isHost) {
    // The teacher's details can arrive a moment after the teacher does.
    peerMeta[sid].isHost = true;
    notifyParticipantsChanged();
  }
  return peerMeta[sid];
}

async function publishLocal() {
  const LK = window.LivekitClient;
  const lp = lkRoom.localParticipant;
  for (const track of localStream.getTracks()) {
    if (track.readyState !== "live") continue;
    const isVideo = track.kind === "video";
    await lp.publishTrack(track, {
      source: isVideo ? LK.Track.Source.Camera : LK.Track.Source.Microphone,
      name: isVideo ? "camera" : "mic",
      simulcast: isVideo,
      dtx: !isVideo,
      red: !isVideo,
    });
  }
  sfuApplyLocalPolicy();
}

async function connectSfu(url, token) {
  const LK = window.LivekitClient;
  if (!LK) {
    banner("The video library could not be loaded. Check your internet connection and reload.", { kind: "error", sticky: true });
    return;
  }
  if (lkRoom) {
    const old = lkRoom;
    lkRoom = null;
    try { old.removeAllListeners(); old.disconnect(); } catch (e) { /* ignore */ }
  }
  const room = new LK.Room({
    adaptiveStream: false, // we choose each person's quality ourselves (sfuApplySubscriptions)
    dynacast: true, // nobody pays to upload a quality nobody is watching
    publishDefaults: {
      simulcast: true,
      videoSimulcastLayers: [LK.VideoPresets.h180, LK.VideoPresets.h360],
    },
  });
  lkRoom = room;

  room.on(LK.RoomEvent.TrackSubscribed, sfuTrackSubscribed);
  room.on(LK.RoomEvent.TrackUnsubscribed, sfuTrackUnsubscribed);
  room.on(LK.RoomEvent.TrackPublished, () => sfuQueueApply());
  room.on(LK.RoomEvent.ParticipantConnected, (p) => { sfuMeta(p); sfuQueueApply(); });
  room.on(LK.RoomEvent.ParticipantMetadataChanged, (md, p) => { if (p) { sfuMeta(p); sfuQueueApply(); } });
  room.on(LK.RoomEvent.ParticipantDisconnected, (p) => teardownPeer(p.identity));
  room.on(LK.RoomEvent.ActiveSpeakersChanged, (speakers) => {
    speakers.forEach((s) => {
      const i = lkSpeakerOrder.indexOf(s.identity);
      if (i >= 0) lkSpeakerOrder.splice(i, 1);
      lkSpeakerOrder.unshift(s.identity);
    });
    lkSpeakerOrder.length = Math.min(lkSpeakerOrder.length, 12);
    sfuQueueApply();
  });
  room.on(LK.RoomEvent.ConnectionQualityChanged, (quality, participant) => {
    if (participant && participant.isLocal) {
      window.dispatchEvent(new CustomEvent("link-quality", { detail: { quality } }));
    }
  });
  room.on(LK.RoomEvent.Reconnecting, () => banner("Connection weak. Reconnecting…", { kind: "warn" }));
  room.on(LK.RoomEvent.Reconnected, () => { lkRetries = 0; banner("", { clear: true }); sfuQueueApply(); });
  room.on(LK.RoomEvent.Disconnected, () => {
    if (lkRoom !== room || window.__sessionOver) return;
    scheduleSfuRetry();
  });

  await room.connect(url, token, { autoSubscribe: false });
  lkRetries = 0;
  banner("", { clear: true });
  if (!isObserver) await publishLocal();
  room.remoteParticipants.forEach((p) => sfuMeta(p));
  sfuApplySubscriptions();
}

function sfuTrackSubscribed(track, pub, participant) {
  const sid = participant.identity;
  const meta = sfuMeta(participant);
  let entry = window._remoteStreams[sid];
  if (!entry) {
    entry = { stream: new MediaStream(), name: meta.name, isHost: meta.isHost };
    window._remoteStreams[sid] = entry;
  }
  entry.stream.addTrack(track.mediaStreamTrack);
  watchVideoTrack(track.mediaStreamTrack, entry.stream);
  ensureAudioSink(sid, entry.stream);

  if (meta.isHost) {
    const v = document.querySelector("#spotlight-tile video");
    if (!v || v.srcObject !== entry.stream) renderSpotlightStream(entry.stream, meta.name, false);
  } else if (!document.getElementById(`tile-${sid}`)) {
    upsertFilmstripTile(sid, entry.stream, meta.name, true);
  }
  if (viewMode === "gallery") renderGalleryView();
  // The sound usually arrives before the picture. A video track added to a
  // stream that is already on screen is not always painted by phones, so
  // re-attach the stream now that the picture is part of it.
  if (track.kind === "video") refreshStreamVideos(entry.stream);
  if (meta.sharing) window.setTileScreenSharing(sid, true);
  if (meta.dataMode && meta.dataMode !== "normal") window.setTileDataMode(sid, meta.dataMode);
  window.dispatchEvent(new CustomEvent("remote-stream", { detail: { sid } }));
}

function sfuTrackUnsubscribed(track, pub, participant) {
  const entry = window._remoteStreams[participant.identity];
  if (entry && track.mediaStreamTrack) entry.stream.removeTrack(track.mediaStreamTrack);
}

function sfuQueueApply() {
  clearTimeout(lkApplyTimer);
  lkApplyTimer = setTimeout(sfuApplySubscriptions, 300);
}

// Decide whose video this browser receives, and at what quality. Audio is
// always received (it is cheap). A student's phone doesn't need 29 other
// cameras: it gets the teacher, anyone presenting, and the few people talking.
function sfuApplySubscriptions() {
  if (!lkRoom) return;
  const LK = window.LivekitClient;
  const mode = window.__dataMode || "normal";
  const maxOthers = mode === "low" ? 2 : (isHost || isObserver ? 24 : 8);

  const people = Array.from(lkRoom.remoteParticipants.values());
  const rank = (p) => {
    const m = peerMeta[p.identity] || {};
    if (m.isHost) return 0;
    if (m.sharing || p.identity === window.__spotlightSid) return 1;
    const i = lkSpeakerOrder.indexOf(p.identity);
    return i >= 0 ? 2 + i / 100 : 3;
  };
  people.sort((a, b) => rank(a) - rank(b));

  let others = 0;
  people.forEach((p) => {
    const m = peerMeta[p.identity] || {};
    const important = !!(m.isHost || m.sharing || p.identity === window.__spotlightSid);
    p.trackPublications.forEach((pub) => {
      if (pub.kind === "audio") {
        if (!pub.isSubscribed) pub.setSubscribed(true);
        return;
      }
      let want;
      if (mode === "audio") want = false;
      else if (important) want = true;
      else { want = others < maxOthers; if (want) others += 1; }
      if (pub.isSubscribed !== want) pub.setSubscribed(want);
      if (want) {
        const q = important ? (mode === "low" ? LK.VideoQuality.MEDIUM : LK.VideoQuality.HIGH) : LK.VideoQuality.LOW;
        try { pub.setVideoQuality(q); } catch (e) { /* not subscribed yet: applied on the next pass */ }
      }
    });
  });
}

// What I send: smaller in low-data mode, nothing at all in audio-only.
async function sfuApplyLocalPolicy() {
  if (!lkRoom || isObserver) return;
  const LK = window.LivekitClient;
  const lp = lkRoom.localParticipant;
  const mode = window.__dataMode || "normal";
  const pub = lp.getTrackPublication(LK.Track.Source.Camera);
  const cam = window._originalVideoTrack;
  try {
    if (mode === "audio") {
      if (pub && pub.track) await lp.unpublishTrack(pub.track, false); // keeps the camera itself running
    } else {
      if (!pub && (window._outTrack || cam) && (window._outTrack || cam).readyState === "live") {
        await lp.publishTrack(window._outTrack || cam, { source: LK.Track.Source.Camera, name: "camera", simulcast: true });
      }
      const p2 = lp.getTrackPublication(LK.Track.Source.Camera);
      if (p2 && p2.track && p2.track.setPublishingQuality) {
        p2.track.setPublishingQuality(mode === "low" ? LK.VideoQuality.LOW : LK.VideoQuality.HIGH);
      }
    }
  } catch (err) {
    console.warn("Could not adjust the video I send:", err);
  }
}

/* ======================================================================
   Data mode (both modes) — called by lowdata.js
   ====================================================================== */

async function constrainCamera(mode) {
  const cam = window._originalVideoTrack;
  if (!cam || cam.readyState !== "live" || window._outTrack && window._outTrack !== cam) return; // sharing: leave it
  try {
    if (mode === "normal") {
      const c = cameraConstraints();
      await cam.applyConstraints(c === true ? { width: { ideal: 640 }, height: { ideal: 480 }, frameRate: { ideal: 30 } } : c);
    } else {
      await cam.applyConstraints({ width: { ideal: 320 }, height: { ideal: 180 }, frameRate: { ideal: 15 } });
    }
  } catch (err) {
    console.warn("Camera could not be resized:", err);
  }
}

window.setDataMode = function (mode) {
  if (!LEVEL.hasOwnProperty(mode)) mode = "normal";
  window.__dataMode = mode;
  if (!isObserver) socket.emit("data_mode", { mode });
  constrainCamera(mode);
  if (SFU) {
    sfuApplySubscriptions();
    sfuApplyLocalPolicy();
  } else {
    meshApplyPolicyAll();
  }
  window.dispatchEvent(new CustomEvent("data-mode-changed", { detail: { mode } }));
};

/* ---------------- Screen share support ---------------- */

// Swaps the outgoing video track on every open connection (used by screen
// sharing — anything that needs to replace what we're sending without a full
// renegotiation).
window.replaceOutgoingVideoTrack = function (newTrack) {
  window._outTrack = newTrack;
  if (SFU) {
    if (!lkRoom || isObserver || !newTrack) return;
    const LK = window.LivekitClient;
    const lp = lkRoom.localParticipant;
    const pub = lp.getTrackPublication(LK.Track.Source.Camera);
    if (pub && pub.track) {
      pub.track.replaceTrack(newTrack).catch((e) => console.warn("replaceTrack failed", e));
    } else if ((window.__dataMode || "normal") !== "audio") {
      lp.publishTrack(newTrack, { source: LK.Track.Source.Camera, name: "camera", simulcast: true }).catch((e) => console.warn(e));
    }
    return;
  }
  Object.values(peerConnections).concat(Object.values(observerConnections)).forEach((pc) => {
    const sender = pc.getSenders().find((s) => s._isVideo || (s.track && s.track.kind === "video"));
    if (sender && sender.track) sender.replaceTrack(newTrack);
  });
  meshApplyPolicyAll();
};

// Swaps the video track inside localStream itself, so every <video> element
// bound via srcObject=localStream (spotlight/filmstrip self-preview) updates
// automatically without re-binding.
window.setLocalVideoTrack = function (newTrack) {
  const oldTrack = localStream.getVideoTracks()[0];
  if (oldTrack) localStream.removeTrack(oldTrack);
  if (newTrack) localStream.addTrack(newTrack);
  if (newTrack === window._originalVideoTrack) window._outTrack = null;
};

window.getLocalStream = function () {
  return localStream;
};

// People presenting are always worth full quality, so re-decide who is watched.
window.addEventListener("screen-share-changed", () => { if (SFU) sfuQueueApply(); });
// ...and so is a student the teacher has put in the spotlight (see classview.js).
window.addEventListener("spotlight-changed", () => { if (SFU) sfuQueueApply(); });

/* ---------------- DOM rendering ---------------- */

/* ---------------- Sound ----------------
   Same as the usability version: a remote person's sound comes out of their own
   <video> tile (unmuted); only your own preview is muted so you don't hear
   yourself. The separate hidden <audio> players used in fix v7 are gone. These
   stubs stay so the rest of this file (and breakout.js) keeps working. */
const audioSinks = {};
let soundBlocked = false;

function sinkHolder() {
  let h = document.getElementById("audio-sinks");
  if (!h) {
    h = document.createElement("div");
    h.id = "audio-sinks";
    h.style.cssText = "position:fixed;left:0;bottom:0;width:1px;height:1px;opacity:0;pointer-events:none;overflow:hidden";
    document.body.appendChild(h);
  }
  return h;
}

function soundButton(show) {
  let b = document.getElementById("sound-btn");
  if (show && !b) {
    b = document.createElement("button");
    b.id = "sound-btn";
    b.type = "button";
    b.textContent = "Tap here to turn on the sound";
    b.style.cssText = "position:fixed;left:50%;top:14px;transform:translateX(-50%);z-index:100001;padding:12px 20px;" +
      "border:0;border-radius:999px;background:#d97706;color:#fff;font:600 15px system-ui,sans-serif;box-shadow:0 4px 18px rgba(0,0,0,.35)";
    b.addEventListener("click", unlockSound);
    document.body.appendChild(b);
  } else if (!show && b) {
    b.remove();
  }
}

function playSink(a) {
  const p = a.play();
  if (p && p.then) {
    p.then(() => { if (soundBlocked && Object.values(audioSinks).every((x) => !x.paused)) { soundBlocked = false; soundButton(false); } })
     .catch((err) => {
       if (err && err.name === "NotAllowedError") {
         if (!soundBlocked) { soundBlocked = true; rtcReport("autoplay-blocked", "sound waits for a tap"); }
         soundButton(true);
       }
     });
  }
}

// Every remote person gets their OWN audio player. The sound no longer depends on a
// picture tile that is being rebuilt, moved to the gallery, or hidden.
function ensureAudioSink(sid, stream) {
  if (!stream || sid === "local") return;
  let a = audioSinks[sid];
  if (!a) {
    a = document.createElement("audio");
    a.autoplay = true;
    a.setAttribute("playsinline", "");
    a.dataset.sink = sid;
    sinkHolder().appendChild(a);
    audioSinks[sid] = a;
  }
  if (a.srcObject !== stream) a.srcObject = stream;
  playSink(a);
}

function removeAudioSink(sid) {
  const a = audioSinks[sid];
  if (!a) return;
  try { a.pause(); a.srcObject = null; } catch (e) { /* ignore */ }
  a.remove();
  delete audioSinks[sid];
}

function unlockSound() {
  Object.values(audioSinks).forEach(playSink);
  document.querySelectorAll("video").forEach((v) => { if (v._wantsSound) { v._wantsSound = false; v.muted = true; } });
}
["click", "touchend", "keydown"].forEach((ev) => document.addEventListener(ev, () => { if (soundBlocked) unlockSound(); }, { passive: true }));

// Watchdog: a phone that took a call, a tab that was in the background, a stream that
// was swapped: whatever stopped the sound, it is started again within a few seconds.
setInterval(() => {
  Object.entries(audioSinks).forEach(([sid, a]) => {
    const entry = window._remoteStreams[sid];
    if (entry && a.srcObject !== entry.stream) a.srcObject = entry.stream;
    if (a.paused && a.srcObject) playSink(a);
  });
}, 2500);
document.addEventListener("visibilitychange", () => { if (!document.hidden) Object.values(audioSinks).forEach(playSink); });

// Phone browsers (iPhone Safari especially) are fussy about a <video> that is
// fed by a live MediaStream: a picture that arrives AFTER the sound, or a
// <video> that was never told to play, can stay black while the audio plays.
// These helpers make sure the picture is (re)attached and playing.
function startPlayback(video) {
  video.setAttribute("playsinline", "");
  video.setAttribute("webkit-playsinline", "");
  const p = video.play();
  if (p && p.catch) {
    p.catch((err) => {
      // Only a real "autoplay not allowed" refusal means sound must wait for a tap.
      // Any other failure (typically AbortError: the stream was re-attached while a
      // play() was still starting) must NOT mute the video, or the lesson goes silent.
      if (!err || err.name !== "NotAllowedError") {
        if (err && err.name !== "AbortError") rtcReport("play-failed", err.name + ": " + err.message);
        return;
      }
      // Sound-on autoplay was refused: show the picture muted rather than nothing,
      // and give the sound back at the first touch.
      if (!video.muted) {
        video.muted = true;
        video._wantsSound = true;
        banner("Sound is off until you tap the screen. Tap anywhere to hear the lesson.", { kind: "warn", sticky: true });
        rtcReport("autoplay-blocked", "sound waiting for a tap");
        video.play().catch(() => {});
      }
    });
  }
}

function giveSoundBack() {
  if (document.querySelector("video") && Array.from(document.querySelectorAll("video")).some((v) => v._wantsSound)) {
    banner("", { clear: true });
  }
  document.querySelectorAll("video").forEach((v) => {
    if (v._wantsSound) {
      v.muted = false;
      v._wantsSound = false;
      v.play().catch(() => {});
    }
  });
}
document.addEventListener("touchend", giveSoundBack, { passive: true });
document.addEventListener("click", giveSoundBack);

// Re-attach a stream to every <video> showing it (used when a video track is
// added to a stream that is already on screen, e.g. the sound came first).
function refreshStreamVideos(stream) {
  document.querySelectorAll("video").forEach((v) => {
    if (v.srcObject !== stream) return;
    v.srcObject = null;
    v.srcObject = stream;
    startPlayback(v);
  });
}

// A new video track starts "muted" (no frames yet). Phones sometimes do not
// paint it once frames start, so re-attach at that moment.
function watchVideoTrack(track, stream) {
  if (!track || track.kind !== "video" || track._watched) return;
  track._watched = true;
  track.addEventListener("unmute", () => refreshStreamVideos(stream));
}

function renderSpotlightStream(stream, name, isSelf) {
  const tile = document.getElementById("spotlight-tile");
  const existingVideo = tile.querySelector("video");
  const avatar = document.getElementById("spotlight-avatar");
  if (avatar) avatar.style.display = "none";

  const label = document.getElementById("spotlight-label");
  label.innerHTML = `<span class="host-badge">Host</span> ${name}${isSelf ? " (you)" : ""}`;

  // Same stream already showing: keep the element (re-creating it for every
  // track is what makes phones lose the picture).
  if (existingVideo && existingVideo.srcObject === stream) return;
  if (existingVideo) existingVideo.remove();

  const video = document.createElement("video");
  video.autoplay = true;
  video.playsInline = true;
  video.muted = true; // the picture only: sound comes from this person's own audio player
  video.srcObject = stream;
  tile.insertBefore(video, tile.firstChild);
  startPlayback(video);
}

function clearSpotlight() {
  const tile = document.getElementById("spotlight-tile");
  const video = tile.querySelector("video");
  if (video) video.remove();
  const avatar = document.getElementById("spotlight-avatar");
  if (avatar) avatar.style.display = "flex";
  document.getElementById("spotlight-label").innerHTML =
    `<span class="host-badge">Host</span> ${hostName}`;
}

function upsertFilmstripTile(key, stream, name, isRemote) {
  const empty = document.getElementById("filmstrip-empty");
  if (empty) empty.remove();

  let tile = document.getElementById(`tile-${key}`);
  if (!tile) {
    tile = document.createElement("div");
    tile.className = "mini-tile";
    tile.id = `tile-${key}`;
    document.getElementById("filmstrip").appendChild(tile);
  }
  const already = tile.querySelector("video");
  if (already && already.srcObject === stream) {
    tile.dataset.name = name;
    return; // same person, same stream: rebuilding the picture is what made it flicker and drop the sound
  }
  tile.innerHTML = "";
  tile.classList.remove("is-screen");
  tile.dataset.name = name;

  const video = document.createElement("video");
  video.autoplay = true;
  video.playsInline = true;
  video.muted = true; // the picture only: sound comes from this person's own audio player
  video.srcObject = stream;
  tile.appendChild(video);
  startPlayback(video);

  const label = document.createElement("div");
  label.className = "tile-label";
  label.textContent = name;
  tile.appendChild(label);

  if (viewMode === "gallery") renderGalleryView();
}

function removeFilmstripTile(key) {
  const tile = document.getElementById(`tile-${key}`);
  if (tile) tile.remove();

  const strip = document.getElementById("filmstrip");
  if (!strip.querySelector(".mini-tile")) {
    const empty = document.createElement("div");
    empty.className = "filmstrip-empty";
    empty.id = "filmstrip-empty";
    empty.textContent = "Waiting for others to join…";
    strip.appendChild(empty);
  }
}

// Sets/clears a small raised-hand badge on a participant's tile label.
window.setTileHandRaised = function (sid, raised) {
  const key = sid === "local" ? "local" : sid;
  const isSpotlightSelf = isHost && sid === "local";
  const isSpotlightHost = peerMeta[sid] && peerMeta[sid].isHost;

  let labelEl;
  if (isSpotlightSelf || isSpotlightHost) {
    labelEl = document.getElementById("spotlight-label");
  } else {
    const tile = document.getElementById(`tile-${key}`);
    labelEl = tile ? tile.querySelector(".tile-label") : null;
  }
  if (!labelEl) return;

  const existingBadge = labelEl.querySelector(".hand-badge");
  if (raised && !existingBadge) {
    const badge = document.createElement("span");
    badge.className = "hand-badge";
    badge.innerHTML = window.iconHTML("hand");
    badge.title = "Hand raised";
    labelEl.appendChild(badge);
  } else if (!raised && existingBadge) {
    existingBadge.remove();
  }
};

// Marks a tile as being on a weak connection: "low data" or "audio only".
window.setTileDataMode = function (sid, mode) {
  const meta = peerMeta[sid];
  const isSpot = sid !== "local" && meta && meta.isHost;
  const tileEl = document.getElementById(`tile-${sid}`);
  const labelEl = isSpot
    ? document.getElementById("spotlight-label")
    : (tileEl ? tileEl.querySelector(".tile-label") : null);
  if (!labelEl) return;
  let badge = labelEl.querySelector(".data-badge");
  if (mode && mode !== "normal") {
    if (!badge) {
      badge = document.createElement("span");
      badge.className = "data-badge";
      labelEl.appendChild(badge);
    }
    badge.innerHTML = window.iconHTML(mode === "audio" ? "headphones" : "lowData") + (mode === "audio" ? " audio only" : " low data");
    badge.title = mode === "audio" ? "On a weak connection: audio only" : "On a weak connection: smaller video";
  } else if (badge) {
    badge.remove();
  }
  const tile = document.getElementById(`tile-${sid}`);
  if (tile) tile.classList.toggle("no-video", mode === "audio");
};

// Sets/clears a "Presenting" badge on a participant's tile. A tile that is
// presenting shows the WHOLE shared screen (object-fit: contain) instead of
// cropping it like a webcam picture.
window.setTileScreenSharing = function (sid, sharing) {
  let tile;
  if (sid === "local") {
    tile = isHost ? document.getElementById("spotlight-tile") : document.getElementById("tile-local");
  } else {
    if (peerMeta[sid]) peerMeta[sid].sharing = !!sharing;
    tile = peerMeta[sid] && peerMeta[sid].isHost
      ? document.getElementById("spotlight-tile")
      : document.getElementById(`tile-${sid}`);
  }
  if (!tile) return;
  tile.classList.toggle("is-screen", !!sharing);
  let badge = tile.querySelector(".presenting-badge");
  if (sharing && !badge) {
    badge = document.createElement("div");
    badge.className = "presenting-badge";
    badge.innerHTML = window.iconHTML("screenShare") + " Presenting";
    tile.appendChild(badge);
  } else if (!sharing && badge) {
    badge.remove();
  }
};

/* ---------------- View mode: speaker vs gallery ---------------- */

window.setViewMode = function (mode) {
  viewMode = mode;
  const stageArea = document.getElementById("stage-area");
  const gallery = document.getElementById("gallery-grid");
  if (mode === "gallery") {
    stageArea.style.display = "none";
    gallery.style.display = "grid";
    renderGalleryView();
  } else {
    gallery.style.display = "none";
    stageArea.style.display = "flex";
    // Move tiles back to their normal homes (moving, not cloning, keeps
    // the <video> elements' live playback state intact).
    document.querySelector(".stage-area").insertBefore(
      document.getElementById("spotlight-tile"),
      document.getElementById("filmstrip-wrap")
    );
    const filmstrip = document.getElementById("filmstrip");
    Array.from(gallery.querySelectorAll(".mini-tile")).forEach((t) => filmstrip.appendChild(t));
    if (!filmstrip.querySelector(".mini-tile")) {
      const empty = document.createElement("div");
      empty.className = "filmstrip-empty";
      empty.id = "filmstrip-empty";
      empty.textContent = "Waiting for others to join…";
      filmstrip.appendChild(empty);
    }
  }
  window.dispatchEvent(new CustomEvent("view-mode-changed", { detail: { mode } }));
};

function renderGalleryView() {
  const gallery = document.getElementById("gallery-grid");
  const spotlight = document.getElementById("spotlight-tile");
  gallery.appendChild(spotlight); // move (not clone) — preserves video playback
  document.querySelectorAll("#filmstrip .mini-tile").forEach((t) => gallery.appendChild(t));
}

window.getViewMode = function () {
  return viewMode;
};

initMedia();
