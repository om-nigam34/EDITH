const $ = (id) => document.getElementById(id);

const statusEl = $('status');
const transcriptEl = $('transcript');
const micBtn = $('micBtn');
const textInput = $('textInput');
const sendBtn = $('sendBtn');
const gestureBtn = $('gestureBtn');
const continuousBtn = $('continuousBtn');
const gestureLabelEl = $('gestureLabel');
const camFeed = $('camFeed');
const handCanvas = $('handCanvas');
const handCtx = handCanvas.getContext('2d');
const ttsAudio = $('ttsAudio');
const core = $('core');
const connEl = $('conn');
const connText = $('connText');
const toastsEl = $('toasts');
const routeTrace = $('routeTrace');
const panelsBtn = $('panelsBtn');

const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

const STATUS_LABELS = {
  idle: 'Online',
  listening: 'Listening',
  thinking: 'Thinking',
  acting: 'Working',
  speaking: 'Speaking',
  error: 'Error',
};

// How each route is named in the conversation, and which lane of the trace it lights.
const ROUTE_LABELS = { task: 'local', smalltalk: 'local', live: 'live data', ai: 'AI model', error: 'not sent to AI' };
const ROUTE_LANES = { task: 'local', smalltalk: 'local', live: 'live', ai: 'ai' };

let ws;
let continuousMode = false;
let conversationStarted = false;
let lastAutoListenAt = 0;

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function clock() {
  return new Date().toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
}

function toast(text, kind = '') {
  const t = el('div', `toast ${kind}`.trim(), text);
  t.addEventListener('click', () => t.remove());
  toastsEl.appendChild(t);
  while (toastsEl.children.length > 3) toastsEl.firstChild.remove();
  setTimeout(() => t.remove(), 7000);
}

function wsSend(payload) {
  if (!ws || ws.readyState !== WebSocket.OPEN) return false;
  ws.send(JSON.stringify(payload));
  return true;
}

// ---------------------------------------------------------------------------
// Connection
// ---------------------------------------------------------------------------

function setConn(kind) {
  connEl.classList.toggle('ok', kind === 'ok');
  connEl.classList.toggle('retry', kind === 'retry');
  connText.textContent = kind === 'ok' ? 'Connected' : kind === 'retry' ? 'Reconnecting' : 'Connecting';
}

function connect() {
  ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`);
  ws.binaryType = 'blob';

  ws.onopen = () => {
    setConn('ok');
    setState('idle');
    // Tells the server this is the HUD (not the wake-word client): it then
    // streams vitals + weather and delivers timer/reminder notices here.
    wsSend({ type: 'hud_ready' });
  };

  ws.onmessage = (event) => {
    if (event.data instanceof Blob) {
      playAudioBlob(event.data);
      return;
    }
    const msg = JSON.parse(event.data);
    switch (msg.type) {
      case 'state':
        setState(msg.state, msg.detail);
        if (msg.state === 'idle') maybeAutoRelisten();
        break;
      case 'heard':
        if (msg.text) {
          addMessage('you', msg.text);
          routePending();
        }
        break;
      case 'response':
        addMessage('edith', msg.text, msg.route);
        routeLit(msg.route);
        break;
      case 'notice':
        addMessage('notice', msg.text);
        toast(msg.text);
        break;
      case 'stats':
        renderStats(msg);
        break;
      case 'vitals':
        renderVitals(msg);
        break;
      case 'weather':
        $('weatherText').textContent = msg.text;
        break;
      case 'volume_ack':
        // Live feedback for the pinch gesture below - deliberately not
        // added to the transcript, since a continuous gesture firing
        // several times a second would spam it.
        gestureLabelEl.textContent = `Volume ${msg.level}%`;
        break;
      case 'error':
        setState('error', 'Error');
        addMessage('edith', msg.text, 'error');
        routeLit('error');
        break;
    }
  };

  ws.onclose = () => {
    setConn('retry');
    setState('error', 'Reconnecting');
    setTimeout(connect, 1500);
  };
}

// ---------------------------------------------------------------------------
// State + conversation
// ---------------------------------------------------------------------------

function setState(state, detail) {
  document.body.className = document.body.className.replace(/\bstate-\S+/g, '').trim();
  document.body.classList.add(`state-${state}`);

  let label = STATUS_LABELS[state] || state;
  if (state === 'acting' && detail) label = `Working: ${detail.replace(/_/g, ' ')}`;
  if (state === 'error' && detail) label = detail;
  statusEl.textContent = label;

  micBtn.setAttribute('aria-label', state === 'speaking' ? 'Stop speaking' : 'Talk');
  orbState = state;
  orbRGB = getComputedStyle(document.body).getPropertyValue('--orb-rgb').trim() || '127,227,255';

  if (state === 'thinking' || state === 'acting') showTyping(); else hideTyping();
}

let typingEl = null;
function showTyping() {
  if (typingEl) return;
  typingEl = el('div', 'msg edith typing');
  const bubble = el('div', 'bubble');
  bubble.append(el('span'), el('span'), el('span'));
  typingEl.appendChild(bubble);
  typingEl.setAttribute('aria-label', 'EDITH is working on it');
  clearEmpty();
  transcriptEl.appendChild(typingEl);
  scrollChat();
}
function hideTyping() {
  if (typingEl) { typingEl.remove(); typingEl = null; }
}

function clearEmpty() {
  const empty = $('emptyState');
  if (empty) empty.remove();
}

function scrollChat() {
  transcriptEl.scrollTo({ top: transcriptEl.scrollHeight, behavior: reduceMotion ? 'auto' : 'smooth' });
}

function addMessage(kind, text, route) {
  hideTyping();
  clearEmpty();

  const wrap = el('div', `msg ${kind}${route ? ` route-${route}` : ''}`);
  const meta = el('div', 'meta');
  if (kind === 'edith' || kind === 'notice') {
    const tag = el('span', 'route-tag');
    tag.append(el('i'), document.createTextNode(kind === 'notice' ? 'reminder' : (ROUTE_LABELS[route] || 'EDITH')));
    meta.appendChild(tag);
  }
  meta.appendChild(el('time', '', clock()));
  wrap.append(meta, el('div', 'bubble', text));
  transcriptEl.appendChild(wrap);

  while (transcriptEl.children.length > 200) transcriptEl.firstChild.remove();
  scrollChat();
}

// The trace under the orb: which path did the brain choose for the latest request?
let routeTimer = null;
function routePending() {
  clearTimeout(routeTimer);
  routeTrace.classList.remove('on-local', 'on-live', 'on-ai');
  routeTrace.classList.add('pending');
}
function routeLit(route) {
  routeTrace.classList.remove('pending', 'on-local', 'on-live', 'on-ai');
  const lane = ROUTE_LANES[route];
  if (lane) routeTrace.classList.add(`on-${lane}`);
  clearTimeout(routeTimer);
  routeTimer = setTimeout(() => routeTrace.classList.remove('on-local', 'on-live', 'on-ai'), 6000);
}

// ---------------------------------------------------------------------------
// Input
// ---------------------------------------------------------------------------

const cmdHistory = [];
let histIdx = -1;

function submitCommand(text) {
  text = text.trim();
  if (!text) return false;
  if (!ws || ws.readyState !== WebSocket.OPEN) {
    toast('Not connected to EDITH yet. Retrying.', 'warn');
    return false;
  }
  conversationStarted = true;
  addMessage('you', text);
  if (cmdHistory[cmdHistory.length - 1] !== text) cmdHistory.push(text);
  histIdx = -1;
  routePending();
  wsSend({ type: 'text', text });
  return true;
}

function sendText() {
  if (submitCommand(textInput.value)) textInput.value = '';
}

$('dock').addEventListener('submit', (e) => e.preventDefault());
sendBtn.addEventListener('click', sendText);

textInput.addEventListener('input', () => { histIdx = -1; });
textInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.isComposing) {
    e.preventDefault();
    sendText();
  } else if (e.key === 'ArrowUp' && cmdHistory.length) {
    e.preventDefault();
    histIdx = Math.min(histIdx + 1, cmdHistory.length - 1);
    textInput.value = cmdHistory[cmdHistory.length - 1 - histIdx];
  } else if (e.key === 'ArrowDown' && histIdx >= 0) {
    e.preventDefault();
    histIdx -= 1;
    textInput.value = histIdx < 0 ? '' : cmdHistory[cmdHistory.length - 1 - histIdx];
  } else if (e.key === 'Escape') {
    textInput.blur();
  }
});

micBtn.addEventListener('click', () => {
  if (document.body.classList.contains('state-speaking')) {
    stopPlayback();
    return;
  }
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  conversationStarted = true;
  routePending();
  wsSend({ type: 'listen' });
});

continuousBtn.addEventListener('click', () => {
  continuousMode = !continuousMode;
  continuousBtn.classList.toggle('active', continuousMode);
  continuousBtn.setAttribute('aria-pressed', String(continuousMode));
  continuousBtn.title = continuousMode
    ? 'Hands-free is on. Click to turn it off.'
    : 'Hands-free: listen again automatically after each reply';
});

function maybeAutoRelisten() {
  if (!continuousMode || !conversationStarted) return;
  const now = Date.now();
  if (now - lastAutoListenAt < 1000) return; // debounce rapid duplicate idle signals
  lastAutoListenAt = now;
  setTimeout(() => wsSend({ type: 'listen' }), 400);
}

document.querySelectorAll('.chip').forEach((chip) => {
  chip.addEventListener('click', () => {
    if (submitCommand(chip.dataset.cmd)) closePanels();
  });
});

$('weatherRefresh').addEventListener('click', () => {
  $('weatherText').textContent = 'Loading…';
  wsSend({ type: 'get_weather' });
});

// Narrow screens: the side panels live in a slide-over.
function closePanels() {
  document.body.classList.remove('panels-open');
  panelsBtn.setAttribute('aria-expanded', 'false');
  panelsBtn.setAttribute('aria-label', 'Show panels');
}
panelsBtn.addEventListener('click', () => {
  const open = document.body.classList.toggle('panels-open');
  panelsBtn.setAttribute('aria-expanded', String(open));
  panelsBtn.setAttribute('aria-label', open ? 'Hide panels' : 'Show panels');
});

document.addEventListener('keydown', (e) => {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const typing = /^(INPUT|TEXTAREA)$/.test(document.activeElement && document.activeElement.tagName);
  if (e.key === 'Escape') {
    closePanels();
    if (document.body.classList.contains('state-speaking')) stopPlayback();
    return;
  }
  if (typing) return;
  if (e.key === '/') {
    e.preventDefault();
    textInput.focus();
  } else if (e.key === 'm' || e.key === 'M') {
    e.preventDefault();
    micBtn.click();
  }
});

// ---------------------------------------------------------------------------
// Side panels
// ---------------------------------------------------------------------------

function tickClock() {
  const now = new Date();
  $('clockTime').textContent = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  $('clockDate').textContent = now.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' });
}
tickClock();
setInterval(tickClock, 1000);

function setMeter(id, value, text, warnAt, hotAt, lowIsBad = false) {
  const meter = $(id);
  if (value === null || value === undefined) { meter.hidden = true; return; }
  meter.hidden = false;
  meter.querySelector('.meter-val').textContent = text;
  meter.querySelector('i').style.width = `${Math.min(100, Math.max(0, value))}%`;
  const warn = lowIsBad ? value <= warnAt : value >= warnAt;
  const hot = lowIsBad ? value <= hotAt : value >= hotAt;
  meter.classList.toggle('hot', hot);
  meter.classList.toggle('warn', warn && !hot);
}

function renderVitals(v) {
  setMeter('mCpu', v.cpu, `${Math.round(v.cpu)}%`, 80, 92);
  setMeter('mRam', v.ram, `${Math.round(v.ram)}%`, 80, 92);
  setMeter('mDisk', v.disk, `${Math.round(v.disk)}%`, 85, 95);
  if (v.battery === null || v.battery === undefined) {
    $('mBattery').hidden = true;
  } else {
    // Low battery is the bad direction, and only matters when unplugged.
    const unplugged = !v.charging;
    setMeter('mBattery', v.battery, `${Math.round(v.battery)}%${v.charging ? ' charging' : ''}`,
      unplugged ? 30 : -1, unplugged ? 15 : -1, true);
  }
}

function renderStats(s) {
  const local = s.local || 0, live = s.live || 0, ai = s.ai || 0, total = s.total || 0;
  $('nLocal').textContent = local;
  $('nLive').textContent = live;
  $('nAi').textContent = ai;

  const bar = $('splitBar');
  [['.seg-local', local], ['.seg-live', live], ['.seg-ai', ai]].forEach(([sel, n]) => {
    const seg = bar.querySelector(sel);
    seg.style.flexGrow = n;
    seg.style.display = n ? '' : 'none';
  });

  let summary;
  if (s.enabled === false) summary = 'The brain is switched off, so every request goes to the AI model.';
  else if (total === 0) summary = 'No requests yet.';
  else summary = `${s.saved} of ${total} request${total === 1 ? '' : 's'} (${s.pct}%) handled without an AI call.`;
  $('splitSummary').textContent = summary;
  bar.setAttribute('aria-label', summary);
}

// ---------------------------------------------------------------------------
// Orb: a rotating point sphere on a 2D canvas (no WebGL, no dependency).
// Its colour follows the assistant's state, and it swells with the voice.
// ---------------------------------------------------------------------------

const orbCanvas = $('orbCanvas');
const orbCtx = orbCanvas.getContext('2d');
const ORB_SPEED = { idle: 0.0022, listening: 0.0035, thinking: 0.011, acting: 0.007, speaking: 0.004, error: 0.0008 };

const orbPoints = (() => {
  const n = 900;
  const golden = Math.PI * (3 - Math.sqrt(5));
  const pts = [];
  for (let i = 0; i < n; i += 1) {
    const y = 1 - (i / (n - 1)) * 2;
    const r = Math.sqrt(1 - y * y);
    pts.push({ x: Math.cos(golden * i) * r, y, z: Math.sin(golden * i) * r, s: Math.random() });
  }
  return pts;
})();

let orbState = 'idle';
let orbRGB = '127,227,255';
let orbRot = 0;
let orbLevel = 0;   // smoothed
let orbTarget = 0;  // from the TTS audio analyser
let lastOrbDraw = 0;

function sizeOrb() {
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const rect = orbCanvas.getBoundingClientRect();
  orbCanvas.width = Math.round(rect.width * dpr);
  orbCanvas.height = Math.round(rect.height * dpr);
}
window.addEventListener('resize', sizeOrb);
sizeOrb();

function drawOrb(t) {
  const w = orbCanvas.width, h = orbCanvas.height;
  if (!w || !h) return;
  // Idle needs no more than ~30 fps.
  if (orbState === 'idle' && t - lastOrbDraw < 33) return;
  lastOrbDraw = t;

  let target = orbTarget;
  if (orbState === 'listening') target = 0.22 + 0.14 * Math.sin(t / 260);
  else if (orbState === 'thinking') target = 0.1 + 0.06 * Math.sin(t / 180);
  orbLevel += (target - orbLevel) * 0.18;
  orbRot += (ORB_SPEED[orbState] || 0.002) * (reduceMotion ? 0.15 : 1);

  const cx = w / 2, cy = h / 2;
  const breathe = reduceMotion ? 0 : 0.02 * Math.sin(t / 1100);
  const radius = Math.min(w, h) * 0.33 * (1 + breathe + orbLevel * 0.22);
  const unit = w / 300;
  const cosR = Math.cos(orbRot), sinR = Math.sin(orbRot);
  const tilt = 0.38, cosT = Math.cos(tilt), sinT = Math.sin(tilt);
  const shimmer = (orbState === 'thinking' || orbState === 'acting') ? 0.06 : 0.025 + orbLevel * 0.05;

  orbCtx.clearRect(0, 0, w, h);

  const glow = orbCtx.createRadialGradient(cx, cy, 0, cx, cy, radius * 1.15);
  glow.addColorStop(0, `rgba(${orbRGB},${(0.1 + orbLevel * 0.25).toFixed(3)})`);
  glow.addColorStop(1, `rgba(${orbRGB},0)`);
  orbCtx.fillStyle = glow;
  orbCtx.beginPath();
  orbCtx.arc(cx, cy, radius * 1.15, 0, Math.PI * 2);
  orbCtx.fill();

  for (let i = 0; i < orbPoints.length; i += 1) {
    const p = orbPoints[i];
    const x1 = p.x * cosR + p.z * sinR;
    const z1 = -p.x * sinR + p.z * cosR;
    const y2 = p.y * cosT - z1 * sinT;
    const z2 = p.y * sinT + z1 * cosT;
    const d = 1 + (reduceMotion ? 0 : shimmer * Math.sin(p.s * 6.283 + t / 420));
    const depth = (z2 + 1) / 2;
    const size = unit * (0.7 + depth * 1.5);
    orbCtx.fillStyle = `rgba(${orbRGB},${(0.12 + depth * 0.88).toFixed(3)})`;
    orbCtx.fillRect(cx + x1 * radius * d - size / 2, cy + y2 * radius * d - size / 2, size, size);
  }
}

function orbFrame(t) {
  drawOrb(t);
  requestAnimationFrame(orbFrame);
}
requestAnimationFrame(orbFrame);

// ---------------------------------------------------------------------------
// Audio playback + real-time, audio-reactive orb (Web Audio API)
// ---------------------------------------------------------------------------

let audioCtx = null;
let analyser = null;
let audioRAF = null;

function ensureAudioGraph() {
  if (audioCtx) return;
  audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  const sourceNode = audioCtx.createMediaElementSource(ttsAudio);
  analyser = audioCtx.createAnalyser();
  analyser.fftSize = 64;
  sourceNode.connect(analyser);
  analyser.connect(audioCtx.destination);
}

async function playAudioBlob(blob) {
  ensureAudioGraph();
  if (audioCtx.state === 'suspended') {
    try { await audioCtx.resume(); } catch (err) { /* resumed on next user gesture */ }
  }
  ttsAudio.src = URL.createObjectURL(blob);
  try {
    await ttsAudio.play();
    startAudioLoop();
  } catch (err) {
    // Browser blocked autoplay - wait for the next click anywhere to retry once.
    statusEl.textContent = 'Tap to hear the reply';
    const retry = async () => {
      try { await ttsAudio.play(); startAudioLoop(); } catch (e) { /* give up quietly */ }
      document.removeEventListener('click', retry);
    };
    document.addEventListener('click', retry, { once: true });
  }
}

ttsAudio.addEventListener('ended', () => {
  stopAudioLoop();
  wsSend({ type: 'playback_done' });
  // Trigger directly instead of solely waiting on the server's echoed
  // state - don't make hands-free mode depend on a round trip succeeding.
  maybeAutoRelisten();
});

function startAudioLoop() {
  const data = new Uint8Array(analyser.frequencyBinCount);
  const bins = Math.min(16, data.length);
  const tick = () => {
    analyser.getByteFrequencyData(data);
    let sum = 0;
    for (let i = 0; i < bins; i += 1) sum += data[i];
    orbTarget = sum / (bins * 255);
    audioRAF = requestAnimationFrame(tick);
  };
  if (audioRAF) cancelAnimationFrame(audioRAF);
  tick();
}

function stopAudioLoop() {
  if (audioRAF) cancelAnimationFrame(audioRAF);
  audioRAF = null;
  orbTarget = 0;
}

function stopPlayback() {
  ttsAudio.pause();
  ttsAudio.currentTime = 0;
  stopAudioLoop();
  wsSend({ type: 'stop' });
  setState('idle');
}

// ---------------------------------------------------------------------------
// Hand gesture control (MediaPipe Hand Landmarker - runs entirely on-device
// in the browser; no camera frame is ever sent to the server or the LLM).
// ---------------------------------------------------------------------------

let handLandmarker = null;
let camStream = null;
let gestureRAF = null;
let consecutiveTrackErrors = 0;
const gestureState = { current: 'none', since: 0, lastFired: null, lastFiredAt: 0 };
const HOLD_MS = 550;
const COOLDOWN_MS = 1400;

// Pinch-to-adjust-volume - a continuous gesture, handled separately from
// the discrete hold-to-fire ones above. Thresholds are normalized against
// the hand's own on-screen size (thumb-to-index distance divided by
// wrist-to-middle-knuckle distance) so it works at different distances
// from the camera, but the exact numbers are a starting point - tune
// PINCH_CLOSED/PINCH_OPEN against your own webcam and hand if it feels
// off, since this wasn't tunable against a live camera from here.
const PINCH_CLOSED = 0.15;
const PINCH_OPEN = 1.1;
const PINCH_ENGAGE_MAX = 0.85; // above this ratio, treat the hand as "not pinching" (relaxed/open)
let lastVolumeSent = -1;
let lastVolumeSentAt = 0;

const HAND_CONNECTIONS = [
  [0, 1], [1, 2], [2, 3], [3, 4],
  [0, 5], [5, 6], [6, 7], [7, 8],
  [0, 9], [9, 10], [10, 11], [11, 12],
  [0, 13], [13, 14], [14, 15], [15, 16],
  [0, 17], [17, 18], [18, 19], [19, 20],
  [5, 9], [9, 13], [13, 17],
];

gestureBtn.addEventListener('click', () => {
  if (document.body.classList.contains('gesture-active')) {
    disableGestureControl();
  } else {
    enableGestureControl();
  }
});

async function enableGestureControl() {
  gestureBtn.disabled = true;
  gestureBtn.title = 'Loading hand tracking...';
  gestureLabelEl.textContent = 'Starting camera...';
  try {
    camStream = await navigator.mediaDevices.getUserMedia({ video: { width: 480, height: 360 }, audio: false });
    camFeed.srcObject = camStream;
    await camFeed.play();

    if (!handLandmarker) {
      gestureLabelEl.textContent = 'Loading hand model...';
      const visionModule = await import('https://esm.sh/@mediapipe/tasks-vision@0.10.3');
      const { FilesetResolver, HandLandmarker } = visionModule;
      const filesetResolver = await FilesetResolver.forVisionTasks(
        'https://esm.sh/@mediapipe/tasks-vision@0.10.3/wasm'
      );
      handLandmarker = await HandLandmarker.createFromOptions(filesetResolver, {
        baseOptions: {
          modelAssetPath:
            'https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task',
          delegate: 'GPU',
        },
        runningMode: 'VIDEO',
        numHands: 1,
      });
    }

    document.body.classList.add('gesture-active');
    gestureBtn.classList.add('active');
    gestureBtn.setAttribute('aria-pressed', 'true');
    gestureBtn.disabled = false;
    gestureBtn.title = 'Open palm = listen, fist = stop, thumbs up = confirm, pinch = adjust volume. Click to disable.';
    gestureLabelEl.textContent = 'Gestures ready';
    consecutiveTrackErrors = 0;
    trackHands();
  } catch (err) {
    console.error('Gesture control failed to start:', err);
    gestureBtn.title = 'Gesture control unavailable. Click to retry.';
    gestureBtn.disabled = false;
    // Visible in the UI, not just the browser console - a name/message so
    // it can actually be diagnosed instead of silently doing nothing.
    gestureLabelEl.textContent = `Gesture error: ${err.name || 'failed'}`;
    disableGestureControl();
  }
}

function disableGestureControl() {
  if (gestureRAF) cancelAnimationFrame(gestureRAF);
  gestureRAF = null;
  if (camStream) {
    camStream.getTracks().forEach((t) => t.stop());
    camStream = null;
  }
  handCtx.clearRect(0, 0, handCanvas.width, handCanvas.height);
  resetOrbTransform();
  document.body.classList.remove('gesture-active');
  gestureBtn.classList.remove('active');
  gestureBtn.setAttribute('aria-pressed', 'false');
  gestureBtn.title = 'Hand gestures: open palm to talk, fist to stop, thumbs up to confirm, pinch for volume';
  // keep an error message visible; clear anything else
  if (!/error|failed/i.test(gestureLabelEl.textContent)) gestureLabelEl.textContent = '';
}

function trackHands() {
  if (!handLandmarker || !camFeed.videoWidth) {
    gestureRAF = requestAnimationFrame(trackHands);
    return;
  }
  handCanvas.width = camFeed.videoWidth;
  handCanvas.height = camFeed.videoHeight;

  try {
    const results = handLandmarker.detectForVideo(camFeed, performance.now());
    handCtx.clearRect(0, 0, handCanvas.width, handCanvas.height);

    if (results.landmarks && results.landmarks.length > 0) {
      const landmarks = results.landmarks[0];
      drawSkeleton(landmarks);
      updateGestureState(classifyGesture(landmarks));
      updateOrbTransform(landmarks);
      handlePinchVolume(landmarks);
    } else {
      updateGestureState('none');
      resetOrbTransform();
    }
    consecutiveTrackErrors = 0;
  } catch (err) {
    consecutiveTrackErrors += 1;
    console.error('Hand tracking frame failed:', err);
    if (consecutiveTrackErrors > 20) {
      gestureLabelEl.textContent = `Tracking failed: ${err.name || 'error'}`;
      disableGestureControl();
      return; // stop the loop instead of erroring forever
    }
  }

  gestureRAF = requestAnimationFrame(trackHands);
}

function drawSkeleton(landmarks) {
  const w = handCanvas.width, h = handCanvas.height;
  handCtx.strokeStyle = 'rgba(127, 227, 255, 0.85)';
  handCtx.lineWidth = 2;
  HAND_CONNECTIONS.forEach(([a, b]) => {
    handCtx.beginPath();
    handCtx.moveTo((1 - landmarks[a].x) * w, landmarks[a].y * h);
    handCtx.lineTo((1 - landmarks[b].x) * w, landmarks[b].y * h);
    handCtx.stroke();
  });
  handCtx.fillStyle = '#7fe3ff';
  landmarks.forEach((lm) => {
    handCtx.beginPath();
    handCtx.arc((1 - lm.x) * w, lm.y * h, 3, 0, Math.PI * 2);
    handCtx.fill();
  });
}

// The orb (#core) drifts toward your hand's on-screen position - the same
// "the interface responds to your hand" feel as a reactive 3D orb, done
// with a CSS transform instead of a Three.js/WebGL rewrite.
function updateOrbTransform(landmarks) {
  const avgX = landmarks.reduce((s, l) => s + l.x, 0) / landmarks.length;
  const avgY = landmarks.reduce((s, l) => s + l.y, 0) / landmarks.length;
  // Mirrored the same way drawSkeleton mirrors the skeleton overlay, so the
  // orb drifts the same direction your hand visually appears to move.
  const mirroredX = 1 - avgX;
  const offsetX = (mirroredX - 0.5) * 70;
  const offsetY = (avgY - 0.5) * 70;
  core.style.transform = `translate(${offsetX.toFixed(1)}px, ${offsetY.toFixed(1)}px)`;
}

function resetOrbTransform() {
  core.style.transform = 'translate(0px, 0px)';
}

function pinchRatio(landmarks) {
  const pinchDist = Math.hypot(landmarks[4].x - landmarks[8].x, landmarks[4].y - landmarks[8].y);
  const palmScale = Math.hypot(landmarks[0].x - landmarks[9].x, landmarks[0].y - landmarks[9].y) || 1;
  return pinchDist / palmScale;
}

// A clenched fist also brings the thumb and index tip close together (they
// converge near the palm as all the fingers curl in) - pinchRatio alone
// can't tell that apart from a deliberate pinch. What does: a real pinch
// is held forward, away from the palm; a fist's convergence point sits
// right on top of the palm center. Tested against synthetic landmark data
// for both poses before relying on it - see the 0.5 threshold below.
function pinchDistanceFromPalm(landmarks) {
  const midX = (landmarks[4].x + landmarks[8].x) / 2;
  const midY = (landmarks[4].y + landmarks[8].y) / 2;
  const palmX = (landmarks[0].x + landmarks[5].x + landmarks[9].x + landmarks[13].x + landmarks[17].x) / 5;
  const palmY = (landmarks[0].y + landmarks[5].y + landmarks[9].y + landmarks[13].y + landmarks[17].y) / 5;
  const palmScale = Math.hypot(landmarks[0].x - landmarks[9].x, landmarks[0].y - landmarks[9].y) || 1;
  return Math.hypot(midX - palmX, midY - palmY) / palmScale;
}

function handlePinchVolume(landmarks) {
  const ratio = pinchRatio(landmarks);
  if (ratio > PINCH_ENGAGE_MAX) return; // hand is open/relaxed, not deliberately pinching
  if (pinchDistanceFromPalm(landmarks) < 0.5) return; // that's a closing fist, not a pinch held forward
  const clamped = Math.min(1, Math.max(0, (ratio - PINCH_CLOSED) / (PINCH_OPEN - PINCH_CLOSED)));
  const level = Math.round(clamped * 100);
  const now = performance.now();
  if (Math.abs(level - lastVolumeSent) < 3 || now - lastVolumeSentAt < 150) return;
  lastVolumeSent = level;
  lastVolumeSentAt = now;
  wsSend({ type: 'set_volume', level });
}

function isExtended(landmarks, tipIdx, pipIdx) {
  return landmarks[tipIdx].y < landmarks[pipIdx].y;
}

function classifyGesture(landmarks) {
  const indexUp = isExtended(landmarks, 8, 6);
  const middleUp = isExtended(landmarks, 12, 10);
  const ringUp = isExtended(landmarks, 16, 14);
  const pinkyUp = isExtended(landmarks, 20, 18);
  const fingersUp = [indexUp, middleUp, ringUp, pinkyUp].filter(Boolean).length;
  const thumbUp = landmarks[4].y < landmarks[3].y && landmarks[4].y < landmarks[2].y;

  // A pinch (thumb + index close, other fingers not all extended) is
  // handled continuously above for volume, not as a discrete hold-to-fire
  // gesture - checked first, and gated on fingersUp <= 2, so it never
  // collides with open_palm (fingersUp >= 3) or gets misread as "fist"
  // (which would wrongly fire stopPlayback mid-adjustment).
  if (fingersUp <= 2 && pinchRatio(landmarks) < 0.55 && pinchDistanceFromPalm(landmarks) > 0.5) return 'pinch';
  if (fingersUp >= 3) return 'open_palm';
  if (fingersUp === 0 && thumbUp) return 'thumbs_up';
  if (fingersUp === 0 && !thumbUp) return 'fist';
  return 'none';
}

function updateGestureState(gesture) {
  const now = performance.now();
  if (gesture !== gestureState.current) {
    gestureState.current = gesture;
    gestureState.since = now;
  }
  // 'pinch' gets its own live "Volume xx%" label from handlePinchVolume
  // instead of the generic gesture-name label.
  if (gesture !== 'pinch') {
    const name = gesture.replace('_', ' ');
    gestureLabelEl.textContent = gesture === 'none' ? '' : name.charAt(0).toUpperCase() + name.slice(1);
  }

  const held = now - gestureState.since;
  if (gesture === 'none' || gesture === 'pinch' || held < HOLD_MS) return;
  if (gestureState.lastFired === gesture && now - gestureState.lastFiredAt < COOLDOWN_MS) return;

  gestureState.lastFired = gesture;
  gestureState.lastFiredAt = now;
  fireGesture(gesture);
}

function fireGesture(gesture) {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  if (gesture === 'open_palm') {
    conversationStarted = true;
    routePending();
    wsSend({ type: 'listen' });
  } else if (gesture === 'fist') {
    stopPlayback();
  } else if (gesture === 'thumbs_up') {
    submitCommand('yes');
  }
}

connect();