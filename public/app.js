/* ==========================================================================
   اتاق صدا — Voice Room client
   Mesh WebRTC voice chat with WebSocket signaling. No dependencies.
   ========================================================================== */
(() => {
  'use strict';

  // ------------------------------------------------------------------ config
  const STORAGE_NAME = 'voiceRoom.name';
  const STORAGE_ROOM = 'voiceRoom.room';
  const STORAGE_DEVICE = 'voiceRoom.deviceId';
  const STORAGE_VOLUME = 'voiceRoom.volume';
  const RTC_CONFIG = { iceServers: [] };
  const ROOM_CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
  const CHAT_MAX_LEN = 500;
  const SPEAKING_ON = 0.042;
  const SPEAKING_OFF = 0.02;
  const REMOTE_SPEAKING_ON = 0.038;
  const REMOTE_SPEAKING_OFF = 0.015;

  const $ = (id) => document.getElementById(id);

  // ------------------------------------------------------------------- state
  const state = {
    phase: 'lobby', // lobby | joining | call | reconnecting
    ws: null,
    msgQueue: Promise.resolve(),
    myId: null,
    myName: '',
    roomId: '',
    pending: { name: '', room: '', password: '' },
    resume: '',
    hostId: null,
    maxPeers: 8,
    peers: new Map(),

    // local media
    localStream: null,
    localTrack: null,
    localAnalyser: null,
    localSource: null,
    localSink: null,
    micMuted: false,
    deafened: false,
    forcedMute: false,
    deviceId: null,
    deviceLabels: new Map(),
    volume: 1,

    // UI
    chat: [],
    chatUnread: 0,
    joining: false,
    leaving: false,
    reconnectTimer: null,
    reconnectAttempt: 0,
    self: null,
    selfSpeaking: false,
    localLevel: 0,
    audioCtx: null,
  };

  let els = {};
  const localBuf = new Uint8Array(512);
  const remoteBuf = new Uint8Array(512);

  // ------------------------------------------------------------------ helpers
  const faNum = (n) => Number(n).toLocaleString('fa-IR', { useGrouping: false });

  const isDesktop = () => window.matchMedia('(min-width: 901px)').matches;

  function formatTime(ts) {
    try {
      return new Date(ts).toLocaleTimeString('fa-IR', { hour: '2-digit', minute: '2-digit' });
    } catch {
      return '';
    }
  }

  function initialsOf(name) {
    const parts = String(name || '').trim().split(/\s+/).filter(Boolean);
    if (!parts.length) return '؟';
    const chars = (s) => Array.from(s);
    if (parts.length === 1) return chars(parts[0]).slice(0, 2).join('').toUpperCase();
    return (chars(parts[0])[0] + chars(parts[parts.length - 1])[0]).toUpperCase();
  }

  function colorOf(id) {
    let h = 0;
    for (const ch of String(id)) h = (h * 31 + ch.codePointAt(0)) >>> 0;
    return h % 8;
  }

  function randomRoomCode() {
    const pick = () => ROOM_CODE_ALPHABET[Math.floor(Math.random() * ROOM_CODE_ALPHABET.length)];
    let s = '';
    for (let i = 0; i < 6; i += 1) s += pick();
    return `${s.slice(0, 3)}-${s.slice(3)}`;
  }

  function wsUrl() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    return `${proto}//${location.host}/ws`;
  }

  function send(obj) {
    const ws = state.ws;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    try {
      ws.send(JSON.stringify(obj));
      return true;
    } catch {
      return false;
    }
  }

  function sendSignal(to, data) {
    return send({ type: 'signal', to, data });
  }

  // -------------------------------------------------------------------- toasts
  function toast(text, kind = '', duration = 3200) {
    const node = document.createElement('div');
    node.className = `toast${kind ? ` ${kind}` : ''}`;
    node.textContent = text;
    els.toasts.appendChild(node);
    while (els.toasts.children.length > 4) els.toasts.firstElementChild.remove();
    window.setTimeout(() => {
      node.classList.add('out');
      window.setTimeout(() => node.remove(), 280);
    }, duration);
  }

  // --------------------------------------------------------------------- audio
  function ensureAudioCtx() {
    if (!state.audioCtx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      try {
        state.audioCtx = new AC();
      } catch {
        return null;
      }
    }
    if (state.audioCtx.state === 'suspended') state.audioCtx.resume().catch(() => {});
    return state.audioCtx;
  }

  function sfx(notes) {
    const ctx = ensureAudioCtx();
    if (!ctx) return;
    try {
      const now = ctx.currentTime;
      for (const n of notes) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = n.type || 'sine';
        osc.frequency.setValueAtTime(n.freq, now + n.at);
        gain.gain.setValueAtTime(0.0001, now + n.at);
        gain.gain.linearRampToValueAtTime(n.gain || 0.06, now + n.at + 0.015);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + n.at + n.dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + n.at);
        osc.stop(now + n.at + n.dur + 0.04);
      }
    } catch {
      /* audio cues are optional */
    }
  }

  const sfxJoin = () => sfx([
    { freq: 523.25, at: 0, dur: 0.16, gain: 0.06 },
    { freq: 783.99, at: 0.09, dur: 0.24, gain: 0.06 },
  ]);
  const sfxLeave = () => sfx([
    { freq: 659.25, at: 0, dur: 0.16, gain: 0.05 },
    { freq: 440, at: 0.09, dur: 0.24, gain: 0.05 },
  ]);
  const sfxMute = (muted) => sfx([{ freq: muted ? 420 : 640, at: 0, dur: 0.09, gain: 0.045, type: 'triangle' }]);
  const sfxPop = () => sfx([{ freq: 880, at: 0, dur: 0.07, gain: 0.03 }]);

  function applyVolume() {
    for (const peer of state.peers.values()) {
      if (peer.audioEl) peer.audioEl.volume = state.volume;
    }
  }

  function applyDeafen() {
    for (const peer of state.peers.values()) {
      if (peer.audioEl) peer.audioEl.muted = state.deafened;
    }
  }

  function measure(analyser, buf) {
    if (!analyser) return 0;
    try {
      analyser.getByteTimeDomainData(buf);
    } catch {
      return 0;
    }
    let sum = 0;
    for (let i = 0; i < buf.length; i += 1) {
      const v = (buf[i] - 128) / 128;
      sum += v * v;
    }
    return Math.sqrt(sum / buf.length);
  }

  function tickLevels() {
    if (state.phase !== 'call') return;

    // local microphone
    const localOff = !state.localTrack || state.micMuted || state.forcedMute;
    const lvl = localOff ? 0 : measure(state.localAnalyser, localBuf);
    state.localLevel = state.localLevel * 0.55 + lvl * 0.45;
    const selfOn = state.localLevel > (state.selfSpeaking ? SPEAKING_OFF : SPEAKING_ON);
    if (selfOn !== state.selfSpeaking) {
      state.selfSpeaking = selfOn;
      if (state.self) state.self.root.classList.toggle('speaking', selfOn);
    }

    // remote peers
    for (const peer of state.peers.values()) {
      const active = peer.conn === 'connected' && !(peer.muted || peer.serverMuted);
      const value = active ? measure(peer.analyser, remoteBuf) : 0;
      peer.smooth = peer.smooth * 0.55 + value * 0.45;
      const on = peer.smooth > (peer.speaking ? REMOTE_SPEAKING_OFF : REMOTE_SPEAKING_ON);
      if (on !== peer.speaking) {
        peer.speaking = on;
        if (peer.ui) peer.ui.root.classList.toggle('speaking', on);
      }
    }
  }

  // ------------------------------------------------------------ microphone I/O
  function micErrorText(err) {
    const name = err && err.name;
    if (name === 'InsecureContextError') return 'دسترسی به میکروفن فقط روی HTTPS یا localhost ممکن است.';
    if (name === 'NotAllowedError' || name === 'SecurityError' || name === 'PermissionDeniedError') {
      return 'دسترسی به میکروفن داده نشد. از تنظیمات مرورگر (آیکون قفل کنار نشانی) اجازهٔ میکروفن را فعال کن.';
    }
    if (name === 'NotFoundError' || name === 'DevicesNotFoundError') return 'میکروفنی پیدا نشد. یک میکروفن وصل کن و دوباره تلاش کن.';
    if (name === 'NotReadableError' || name === 'TrackStartError') return 'میکروفن در اختیار برنامهٔ دیگری است یا قابل استفاده نیست.';
    if (name === 'OverconstrainedError' || name === 'ConstraintNotSatisfiedError') return 'میکروفن انتخاب‌شده در دسترس نیست.';
    return 'دسترسی به میکروفن ممکن نشد.';
  }

  async function acquireMic() {
    if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      const err = new Error('insecure context');
      err.name = 'InsecureContextError';
      throw err;
    }
    const base = { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 };
    const constraints = { audio: state.deviceId ? { ...base, deviceId: { exact: state.deviceId } } : base, video: false };
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia(constraints);
    } catch (err) {
      if (state.deviceId && (err.name === 'OverconstrainedError' || err.name === 'NotFoundError')) {
        state.deviceId = null;
        stream = await navigator.mediaDevices.getUserMedia({ audio: base, video: false });
      } else {
        throw err;
      }
    }
    setLocalStream(stream);
    return stream;
  }

  function teardownLocalAnalyser() {
    try {
      state.localSource?.disconnect();
      state.localAnalyser?.disconnect();
      state.localSink?.disconnect();
    } catch {
      /* ignore */
    }
    state.localSource = null;
    state.localAnalyser = null;
    state.localSink = null;
  }

  function setupLocalAnalyser() {
    teardownLocalAnalyser();
    if (!state.localStream) return;
    const ctx = ensureAudioCtx();
    if (!ctx) return;
    try {
      const src = ctx.createMediaStreamSource(state.localStream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 512;
      analyser.smoothingTimeConstant = 0.3;
      const sink = ctx.createGain();
      sink.gain.value = 0; // keep the graph pulling data without echoing our own voice
      src.connect(analyser);
      analyser.connect(sink);
      sink.connect(ctx.destination);
      state.localSource = src;
      state.localAnalyser = analyser;
      state.localSink = sink;
    } catch (err) {
      console.warn('local analyser failed', err);
    }
  }

  function setLocalStream(stream) {
    if (state.localStream && state.localStream !== stream) {
      for (const track of state.localStream.getTracks()) track.stop();
    }
    state.localStream = stream;
    state.localTrack = stream.getAudioTracks()[0] || null;
    setupLocalAnalyser();
    applyMicState();
    if (state.localTrack) {
      for (const peer of state.peers.values()) {
        if (!peer.transceiver) continue;
        try {
          if (peer.transceiver.direction === 'recvonly' || peer.transceiver.direction === 'inactive') {
            peer.transceiver.direction = 'sendrecv'; // triggers renegotiation
          }
          peer.transceiver.sender.replaceTrack(state.localTrack).catch(() => {});
        } catch (err) {
          console.warn('replacing track failed', err);
        }
      }
    }
    renderSelfCard();
  }

  function stopLocalMedia() {
    teardownLocalAnalyser();
    if (state.localStream) {
      for (const track of state.localStream.getTracks()) {
        try {
          track.stop();
        } catch {
          /* ignore */
        }
      }
    }
    state.localStream = null;
    state.localTrack = null;
    state.localLevel = 0;
    state.selfSpeaking = false;
  }

  function applyMicState() {
    const live = Boolean(state.localTrack) && !state.micMuted && !state.forcedMute;
    if (state.localTrack) state.localTrack.enabled = live;
    updateMicButton();
  }

  function updateMicButton() {
    const btn = $('btn-mic');
    if (!btn) return;
    const hasTrack = Boolean(state.localTrack);
    btn.classList.toggle('off', !hasTrack || state.micMuted || state.forcedMute);
    btn.classList.toggle('forced', state.forcedMute);
    btn.classList.toggle('nomic', !hasTrack);
    btn.setAttribute('aria-pressed', String(hasTrack && !state.micMuted && !state.forcedMute));
    if (state.forcedMute) btn.title = 'میزبان میکروفن شما را بسته است';
    else if (!hasTrack) btn.title = 'میکروفنی در دسترس نیست — برای تلاش دوباره کلیک کن';
    else if (state.micMuted) btn.title = 'وصل کردن میکروفن (M)';
    else btn.title = 'قطع میکروفن (M)';
    els.forcedNote.hidden = !state.forcedMute;
  }

  async function toggleMic() {
    if (state.phase !== 'call' && state.phase !== 'reconnecting') return;
    if (state.forcedMute) {
      toast('میزبان میکروفن شما را بسته است', 'warn');
      return;
    }
    if (!state.localTrack) {
      toast('در حال فعال‌سازی میکروفن…');
      try {
        await acquireMic();
        state.micMuted = false;
        applyMicState();
        renderSelfCard();
        send({ type: 'state', muted: false, deafened: state.deafened });
        refreshDevices();
        toast('میکروفن فعال شد', 'good');
      } catch (err) {
        toast(micErrorText(err), 'error', 4200);
      }
      return;
    }
    state.micMuted = !state.micMuted;
    applyMicState();
    renderSelfCard();
    send({ type: 'state', muted: state.micMuted, deafened: state.deafened });
    sfxMute(state.micMuted);
  }

  function toggleDeafen() {
    if (state.phase !== 'call' && state.phase !== 'reconnecting') return;
    state.deafened = !state.deafened;
    applyDeafen();
    updateDeafenButton();
    renderSelfCard();
    send({ type: 'state', muted: state.micMuted, deafened: state.deafened });
    sfxMute(state.deafened);
    if (state.deafened) toast('صدای اتاق قطع شد', '', 1800);
  }

  function updateDeafenButton() {
    const btn = $('btn-deafen');
    if (!btn) return;
    btn.classList.toggle('off', state.deafened);
    btn.setAttribute('aria-pressed', String(state.deafened));
    btn.title = state.deafened ? 'وصل کردن صدای اتاق (D)' : 'قطع صدای اتاق (D)';
  }

  function refreshDevices() {
    const md = navigator.mediaDevices;
    if (!md || !md.enumerateDevices) return;
    md.enumerateDevices().then((devices) => {
      const inputs = devices.filter((d) => d.kind === 'audioinput');
      const select = els.selectMic;
      if (!select) return;
      select.replaceChildren();
      if (!inputs.length) {
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = 'میکروفنی در دسترس نیست';
        select.appendChild(opt);
        select.disabled = true;
        return;
      }
      select.disabled = false;
      inputs.forEach((d, i) => {
        const opt = document.createElement('option');
        const label = d.label || `میکروفن ${faNum(i + 1)}`;
        opt.value = d.deviceId;
        opt.textContent = d.label || label;
        select.appendChild(opt);
      });
      const current = state.localTrack?.getSettings?.().deviceId || state.deviceId;
      if (current && inputs.some((d) => d.deviceId === current)) {
        select.value = current;
      } else if (inputs[0]) {
        select.value = inputs[0].deviceId;
      }
    }).catch(() => {});
  }

  async function switchMic(deviceId) {
    if (!deviceId || deviceId === state.deviceId) return;
    const previous = state.deviceId;
    const hadTrack = Boolean(state.localTrack);
    state.deviceId = deviceId;
    try {
      await acquireMic();
      try { localStorage.setItem(STORAGE_DEVICE, deviceId); } catch { /* ignore */ }
      refreshDevices();
      toast('میکروفن تغییر کرد', 'good', 1800);
    } catch (err) {
      state.deviceId = previous;
      toast(hadTrack ? 'تغییر میکروفن ممکن نشد؛ میکروفن قبلی فعال ماند.' : micErrorText(err), 'error', 4000);
      refreshDevices();
    }
  }

  // ------------------------------------------------------------------ peer UI
  function tag(label, cls) {
    const span = document.createElement('span');
    span.className = `tag ${cls}`;
    span.textContent = label;
    return span;
  }

  function renderTags(container, tags) {
    container.replaceChildren(...tags.map((t) => tag(t.text, t.cls)));
  }

  function buildCard({ id, name, isSelf }) {
    const root = document.createElement('article');
    root.className = 'p-card';
    root.dataset.peer = id;

    const actions = document.createElement('div');
    actions.className = 'p-host-actions';

    const avatar = document.createElement('div');
    avatar.className = `p-avatar av-${colorOf(id)}`;
    avatar.setAttribute('aria-hidden', 'true');
    const initials = document.createElement('span');
    initials.textContent = initialsOf(name);
    avatar.appendChild(initials);

    const nameRow = document.createElement('div');
    nameRow.className = 'p-name-row';
    const nameEl = document.createElement('span');
    nameEl.className = 'p-name';
    nameEl.textContent = name;
    nameEl.title = name;
    nameRow.appendChild(nameEl);
    if (isSelf) {
      const you = document.createElement('span');
      you.className = 'p-you';
      you.textContent = 'شما';
      nameRow.appendChild(you);
    }

    const tags = document.createElement('div');
    tags.className = 'p-tags';
    root.append(actions, avatar, nameRow, tags);
    return { root, avatar, initials, nameEl, tags, actions, isSelf };
  }

  function buildSelfCard() {
    if (state.self) state.self.root.remove();
    state.self = buildCard({ id: state.myId, name: state.myName, isSelf: true });
    els.participants.prepend(state.self.root);
    renderSelfCard();
  }

  function renderSelfCard() {
    if (!state.self) return;
    const tags = [];
    if (state.hostId === state.myId) tags.push({ text: 'میزبان', cls: 'host' });
    if (state.forcedMute) tags.push({ text: 'بی‌صدا توسط میزبان', cls: 'muted' });
    else if (!state.localTrack) tags.push({ text: 'شنونده', cls: 'conn' });
    else if (state.micMuted) tags.push({ text: 'بی‌صدا', cls: 'muted' });
    if (state.deafened) tags.push({ text: 'ناشنوا', cls: 'deafened' });
    renderTags(state.self.tags, tags);
  }

  const CONN_TEXT = {
    new: 'در حال اتصال…',
    connecting: 'در حال اتصال…',
    disconnected: 'اتصال ناپایدار',
    failed: 'تلاش برای اتصال…',
    closed: 'قطع',
  };

  function renderPeerCard(peer) {
    if (!peer.ui) return;
    if (peer.ui.nameEl.textContent !== peer.name) {
      peer.ui.nameEl.textContent = peer.name;
      peer.ui.nameEl.title = peer.name;
      peer.ui.initials.textContent = initialsOf(peer.name);
    }
    const tags = [];
    if (state.hostId === peer.id) tags.push({ text: 'میزبان', cls: 'host' });
    if (peer.serverMuted) tags.push({ text: 'بی‌صدا توسط میزبان', cls: 'muted' });
    else if (peer.muted) tags.push({ text: 'بی‌صدا', cls: 'muted' });
    if (peer.deafened) tags.push({ text: 'ناشنوا', cls: 'deafened' });
    if (peer.conn !== 'connected') {
      const text = CONN_TEXT[peer.conn] || 'در حال اتصال…';
      const warn = peer.conn === 'disconnected' || peer.conn === 'failed' || peer.conn === 'closed';
      tags.push({ text, cls: warn ? 'conn warn' : 'conn' });
    }
    renderTags(peer.ui.tags, tags);
    peer.ui.root.classList.toggle('offline', peer.conn === 'failed' || peer.conn === 'closed');

    // host moderation buttons
    const iAmHost = state.hostId === state.myId && peer.id !== state.myId;
    const actions = peer.ui.actions;
    if (!iAmHost) {
      if (actions.childElementCount) actions.replaceChildren();
      return;
    }
    if (!actions.childElementCount) {
      const muteBtn = document.createElement('button');
      muteBtn.type = 'button';
      muteBtn.className = 'icon-btn';
      muteBtn.dataset.act = 'mute';
      muteBtn.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 9v3.5a3 3 0 004.8 2.4M15 11V5.5a3 3 0 00-5.6-1.4"/><path d="M5 10.5v1.5a7 7 0 0011.3 5.5M19 10.5v1.5a7 7 0 01-.7 3.1"/><path d="M12 19v2.5"/><path d="M4 4l16 16"/></svg>';
      const kickBtn = document.createElement('button');
      kickBtn.type = 'button';
      kickBtn.className = 'icon-btn kick';
      kickBtn.dataset.act = 'kick';
      kickBtn.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 4h3.5A1.5 1.5 0 0120 5.5v13a1.5 1.5 0 01-1.5 1.5H15"/><path d="M10 8l-4 4 4 4"/><path d="M6 12h10"/></svg>';
      actions.append(muteBtn, kickBtn);
    }
    const muteBtn = actions.querySelector('[data-act="mute"]');
    const kickBtn = actions.querySelector('[data-act="kick"]');
    if (muteBtn) {
      muteBtn.classList.toggle('on', peer.serverMuted);
      muteBtn.title = peer.serverMuted ? 'رفع بی‌صدایی' : 'بی‌صدا کردن';
      muteBtn.setAttribute('aria-label', muteBtn.title);
    }
    if (kickBtn) {
      kickBtn.title = 'اخراج از اتاق';
      kickBtn.setAttribute('aria-label', 'اخراج از اتاق');
    }
  }

  function updateCounts() {
    const count = (state.self ? 1 : 0) + state.peers.size;
    els.peerCountLabel.textContent = faNum(count);
  }

  function updateHostUI() {
    renderSelfCard();
    for (const peer of state.peers.values()) renderPeerCard(peer);
  }

  // ------------------------------------------------------------------- chats
  function chatVisible() {
    if (!isDesktop()) return els.viewCall.classList.contains('chat-open');
    return !els.viewCall.classList.contains('chat-closed');
  }

  function updateChatBadge() {
    const badge = els.chatBadge;
    if (!badge) return;
    badge.hidden = state.chatUnread <= 0;
    badge.textContent = faNum(Math.min(state.chatUnread, 99));
  }

  function setChatOpen(open) {
    els.viewCall.classList.toggle('chat-open', open);
    els.viewCall.classList.toggle('chat-closed', !open);
    els.btnChat.setAttribute('aria-pressed', String(open));
    if (open) {
      state.chatUnread = 0;
      updateChatBadge();
      requestAnimationFrame(() => scrollChatToBottom(true));
    }
  }

  function scrollChatToBottom(force = false) {
    const box = els.chatMessages;
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 90;
    if (force || nearBottom) box.scrollTop = box.scrollHeight;
  }

  function chatEmptyNode() {
    const empty = document.createElement('p');
    empty.className = 'chat-empty';
    empty.textContent = 'هنوز پیامی نیست. اولین سلام را تو بگو! 👋';
    return empty;
  }

  function buildChatNode(m) {
    const own = m.from === state.myId;
    const wrap = document.createElement('div');
    wrap.className = `msg${own ? ' own' : ''}`;
    const meta = document.createElement('div');
    meta.className = 'msg-meta';
    const name = document.createElement('span');
    name.className = 'msg-name';
    name.textContent = own ? 'شما' : m.name;
    const time = document.createElement('span');
    time.textContent = formatTime(m.ts);
    meta.append(name, time);
    const text = document.createElement('div');
    text.className = 'msg-text';
    text.textContent = m.text;
    wrap.append(meta, text);
    return wrap;
  }

  function renderChatAll() {
    els.chatMessages.replaceChildren();
    if (!state.chat.length) {
      els.chatMessages.appendChild(chatEmptyNode());
      return;
    }
    for (const m of state.chat) els.chatMessages.appendChild(buildChatNode(m));
    scrollChatToBottom(true);
  }

  function appendChatNode(node, scroll = true) {
    const empty = els.chatMessages.querySelector('.chat-empty');
    if (empty) empty.remove();
    els.chatMessages.appendChild(node);
    if (scroll) scrollChatToBottom();
    if (state.chat.length > 200) state.chat.splice(0, state.chat.length - 200);
  }

  function appendSystemMessage(text) {
    const node = document.createElement('div');
    node.className = 'sys-msg';
    node.textContent = text;
    appendChatNode(node);
  }

  function submitChat(event) {
    event.preventDefault();
    const text = els.chatInput.value.trim().slice(0, CHAT_MAX_LEN);
    if (!text) return;
    if (state.phase !== 'call') {
      toast('اتصال به سرور برقرار نیست', 'error');
      return;
    }
    if (send({ type: 'chat', text })) {
      els.chatInput.value = '';
      scrollChatToBottom(true);
    } else {
      toast('ارسال پیام ممکن نشد', 'error');
    }
  }

  // ------------------------------------------------------------ WebRTC mesh
  function clearPeerTimers(peer) {
    if (peer.restartTimer) {
      window.clearTimeout(peer.restartTimer);
      peer.restartTimer = null;
    }
  }

  function teardownRemoteAudio(peer) {
    try {
      peer.sourceNode?.disconnect();
      peer.analyser?.disconnect();
      peer.analyserSink?.disconnect();
    } catch {
      /* ignore */
    }
    peer.sourceNode = null;
    peer.analyser = null;
    peer.analyserSink = null;
    if (peer.audioEl) {
      try {
        peer.audioEl.pause();
      } catch { /* ignore */ }
      peer.audioEl.srcObject = null;
      peer.audioEl.remove();
      peer.audioEl = null;
    }
    peer.stream = null;
    peer.smooth = 0;
    peer.speaking = false;
  }

  function closePeerConnection(peer) {
    clearPeerTimers(peer);
    const pc = peer.pc;
    peer.pc = null;
    peer.transceiver = null;
    if (pc) {
      pc.onnegotiationneeded = null;
      pc.onicecandidate = null;
      pc.ontrack = null;
      pc.onconnectionstatechange = null;
      pc.oniceconnectionstatechange = null;
      try {
        pc.close();
      } catch { /* ignore */ }
    }
  }

  function setupRemoteAnalyser(peer) {
    if (peer.analyser || !peer.stream) return;
    const ctx = ensureAudioCtx();
    if (!ctx) return;
    try {
      const src = ctx.createMediaStreamSource(peer.stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 512;
      analyser.smoothingTimeConstant = 0.3;
      const sink = ctx.createGain();
      sink.gain.value = 0; // silent tap used only to keep analysis running
      src.connect(analyser);
      analyser.connect(sink);
      sink.connect(ctx.destination);
      peer.sourceNode = src;
      peer.analyser = analyser;
      peer.analyserSink = sink;
    } catch (err) {
      console.warn('remote analyser failed', err);
    }
  }

  function resetRemoteAnalyser(peer) {
    try {
      peer.sourceNode?.disconnect();
      peer.analyser?.disconnect();
      peer.analyserSink?.disconnect();
    } catch { /* ignore */ }
    peer.sourceNode = null;
    peer.analyser = null;
    peer.analyserSink = null;
    setupRemoteAnalyser(peer);
  }

  function attachRemoteAudio(peer, track, streams) {
    const stream = streams && streams[0] ? streams[0] : new MediaStream([track]);
    peer.stream = stream;
    if (!peer.audioEl) {
      const el = document.createElement('audio');
      el.autoplay = true;
      el.playsInline = true;
      el.setAttribute('playsinline', '');
      el.dataset.peer = peer.id;
      els.audioSink.appendChild(el);
      peer.audioEl = el;
    }
    peer.audioEl.srcObject = stream;
    peer.audioEl.muted = state.deafened;
    peer.audioEl.volume = state.volume;
    const tryPlay = () => {
      const p = peer.audioEl?.play();
      if (p && typeof p.catch === 'function') p.catch(() => {});
    };
    tryPlay();
    if (!track.muted) setupRemoteAnalyser(peer);
    // Analysis is (re)bound once the remote track actually starts flowing.
    track.addEventListener('unmute', () => {
      tryPlay();
      resetRemoteAnalyser(peer);
    });
  }

  function scheduleIceRestart(peer, delay) {
    if (peer.restartTimer) return;
    peer.restartTimer = window.setTimeout(() => {
      peer.restartTimer = null;
      const pc = peer.pc;
      if (!pc || pc.connectionState === 'connected' || pc.connectionState === 'closed') return;
      if (!state.peers.has(peer.id)) return;
      peer.restarts = (peer.restarts || 0) + 1;
      if (peer.restarts > 4 || typeof pc.restartIce !== 'function') {
        recreatePeerConnection(peer);
        return;
      }
      try {
        pc.restartIce();
      } catch (err) {
        console.warn('restartIce failed', err);
        recreatePeerConnection(peer);
      }
    }, delay);
  }

  function sendDescription(peer, description) {
    if (!description) return;
    sendSignal(peer.id, { description: { type: description.type, sdp: description.sdp } });
  }

  async function startOffer(peer) {
    const pc = peer.pc;
    if (!pc || pc.signalingState !== 'stable') return;
    try {
      peer.makingOffer = true;
      const offer = await pc.createOffer();
      if (pc !== peer.pc) return;
      await pc.setLocalDescription(offer);
      if (pc !== peer.pc || !pc.localDescription) return;
      sendDescription(peer, pc.localDescription);
    } catch (err) {
      console.warn('offer failed', err);
      // First offer failed (rare): retry once shortly after.
      if (pc === peer.pc && !peer.everNegotiated && pc.signalingState === 'stable') {
        window.setTimeout(() => {
          if (peer.pc === pc && !peer.everNegotiated && pc.signalingState === 'stable') startOffer(peer);
        }, 900);
      }
    } finally {
      peer.makingOffer = false;
    }
  }

  function createPeerConnection(peer) {
    closePeerConnection(peer);
    teardownRemoteAudio(peer);

    const pc = new RTCPeerConnection({ iceServers: RTC_CONFIG.iceServers });
    peer.pc = pc;
    peer.transceiver = null;
    peer.conn = 'new';
    peer.everNegotiated = false;
    peer.answering = false;
    peer.makingOffer = false;
    peer.ignoreOffer = false;
    peer.isSettingRemoteAnswerPending = false;
    peer.pendingCandidates = [];

    // Drives renegotiation only (ICE restart, enabling a mic later). The very
    // first offer is made explicitly by the initiating side in startOffer().
    pc.onnegotiationneeded = async () => {
      if (pc !== peer.pc || peer.answering || peer.makingOffer || !peer.everNegotiated) return;
      try {
        peer.makingOffer = true;
        await pc.setLocalDescription();
        if (pc !== peer.pc || !pc.localDescription) return;
        sendDescription(peer, pc.localDescription);
      } catch (err) {
        console.warn('negotiation failed', err);
      } finally {
        peer.makingOffer = false;
      }
    };

    pc.onicecandidate = (event) => {
      if (pc !== peer.pc || !event.candidate) return;
      const c = event.candidate;
      sendSignal(peer.id, {
        candidate: {
          candidate: c.candidate,
          sdpMid: c.sdpMid,
          sdpMLineIndex: c.sdpMLineIndex,
          usernameFragment: c.usernameFragment || null,
        },
      });
    };

    pc.ontrack = (event) => {
      if (pc !== peer.pc) return;
      attachRemoteAudio(peer, event.track, event.streams);
    };

    pc.onconnectionstatechange = () => {
      if (pc !== peer.pc) return;
      peer.conn = pc.connectionState;
      if (peer.conn === 'connected') {
        clearPeerTimers(peer);
        peer.restarts = 0;
      } else if (peer.conn === 'failed') {
        scheduleIceRestart(peer, 600);
      } else if (peer.conn === 'disconnected') {
        scheduleIceRestart(peer, 3500);
      }
      renderPeerCard(peer);
    };

    renderPeerCard(peer);

    if (peer.initiator) {
      // The peer that joined later (or rebuilt its connection) starts the
      // negotiation with exactly one sendrecv audio m-line, mic or not.
      try {
        const transceiver = pc.addTransceiver('audio', { direction: 'sendrecv' });
        peer.transceiver = transceiver;
        if (state.localTrack) transceiver.sender.replaceTrack(state.localTrack).catch(() => {});
      } catch (err) {
        console.warn('addTransceiver failed', err);
      }
      startOffer(peer);
    }
  }

  function recreatePeerConnection(peer) {
    if (!state.peers.has(peer.id)) return;
    peer.restarts = 0;
    peer.initiator = true; // the rebuilt side restarts negotiation from scratch
    createPeerConnection(peer);
  }

  function addPeer(info, initiator = false) {
    const existing = state.peers.get(info.id);
    if (existing) {
      applyPeerInfo(existing, info);
      renderPeerCard(existing);
      return existing;
    }
    const peer = {
      id: info.id,
      name: info.name || 'کاربر',
      muted: Boolean(info.muted),
      deafened: Boolean(info.deafened),
      serverMuted: Boolean(info.serverMuted),
      polite: String(state.myId) < String(info.id),
      initiator: Boolean(initiator),
      everNegotiated: false,
      answering: false,
      pc: null,
      transceiver: null,
      conn: 'new',
      makingOffer: false,
      ignoreOffer: false,
      isSettingRemoteAnswerPending: false,
      pendingCandidates: [],
      restartTimer: null,
      restarts: 0,
      audioEl: null,
      stream: null,
      sourceNode: null,
      analyser: null,
      analyserSink: null,
      smooth: 0,
      speaking: false,
      ui: null,
    };
    state.peers.set(peer.id, peer);
    peer.ui = buildCard({ id: peer.id, name: peer.name, isSelf: false });
    els.participants.appendChild(peer.ui.root);
    renderPeerCard(peer);
    updateCounts();
    createPeerConnection(peer);
    return peer;
  }

  function applyPeerInfo(peer, info) {
    if (typeof info.name === 'string' && info.name) peer.name = info.name;
    if (typeof info.muted === 'boolean') peer.muted = info.muted;
    if (typeof info.deafened === 'boolean') peer.deafened = info.deafened;
    if (typeof info.serverMuted === 'boolean') peer.serverMuted = info.serverMuted;
  }

  function removePeer(id) {
    const peer = state.peers.get(id);
    if (!peer) return;
    closePeerConnection(peer);
    teardownRemoteAudio(peer);
    if (peer.ui) peer.ui.root.remove();
    state.peers.delete(id);
    updateCounts();
  }

  function teardownAllPeers() {
    for (const id of Array.from(state.peers.keys())) removePeer(id);
    if (state.self) {
      state.self.root.remove();
      state.self = null;
    }
  }

  async function handleSignal(peer, data) {
    if (!data || typeof data !== 'object') return;
    const pc = peer.pc;
    if (!pc || pc.signalingState === 'closed') return;
    const description = data.description;
    const candidate = data.candidate;

    if (description && typeof description === 'object') {
      if (description.type !== 'offer' && description.type !== 'answer') return;
      // Perfect-negotiation glare handling for offers that cross on the wire.
      const readyForOffer = !peer.makingOffer && (pc.signalingState === 'stable' || peer.isSettingRemoteAnswerPending);
      const offerCollision = description.type === 'offer' && !readyForOffer;
      peer.ignoreOffer = !peer.polite && offerCollision;
      if (peer.ignoreOffer) return;

      if (description.type === 'offer') {
        peer.answering = true;
        try {
          await pc.setRemoteDescription({ type: 'offer', sdp: description.sdp });
          await flushPendingCandidates(peer, pc);

          // Bind our microphone to the audio m-line that the offer created.
          const transceivers = pc.getTransceivers();
          const transceiver = transceivers.find((t) => t.receiver && t.receiver.track && t.receiver.track.kind === 'audio') || transceivers[0];
          if (transceiver) {
            peer.transceiver = transceiver;
            if (state.localTrack) {
              if (transceiver.direction !== 'sendrecv') transceiver.direction = 'sendrecv';
              await transceiver.sender.replaceTrack(state.localTrack).catch(() => {});
            }
          }

          await pc.setLocalDescription();
          if (pc === peer.pc && pc.localDescription) sendDescription(peer, pc.localDescription);
          peer.everNegotiated = true;
        } catch (err) {
          console.warn('handling offer failed', err);
        } finally {
          peer.answering = false;
        }
      } else {
        peer.isSettingRemoteAnswerPending = true;
        try {
          await pc.setRemoteDescription({ type: 'answer', sdp: description.sdp });
          peer.everNegotiated = true;
          await flushPendingCandidates(peer, pc);
        } catch (err) {
          console.warn('handling answer failed', err);
        } finally {
          peer.isSettingRemoteAnswerPending = false;
        }
      }
      return;
    }

    if (candidate && typeof candidate === 'object') {
      if (!pc.remoteDescription) {
        peer.pendingCandidates.push(candidate);
        if (peer.pendingCandidates.length > 64) peer.pendingCandidates.shift();
        return;
      }
      try {
        await pc.addIceCandidate(candidate);
      } catch (err) {
        if (!peer.ignoreOffer) console.warn('addIceCandidate failed', err);
      }
    }
  }

  async function flushPendingCandidates(peer, pc) {
    const queued = peer.pendingCandidates.splice(0);
    for (const c of queued) {
      try {
        await pc.addIceCandidate(c);
      } catch (err) {
        if (!peer.ignoreOffer) console.warn('addIceCandidate (queued) failed', err);
      }
    }
  }

  // ---------------------------------------------------------- server messages
  function setConnStatus(kind, text) {
    els.connStatus.dataset.state = kind;
    els.connStatusText.textContent = text;
  }

  function showBanner(text) {
    els.reconnectText.textContent = text;
    els.reconnectBanner.hidden = false;
  }

  function hideBanner() {
    els.reconnectBanner.hidden = true;
  }

  function onWelcome(msg) {
    if (!msg.you || !msg.room) return;
    const wasReconnect = state.phase === 'reconnecting';
    const firstJoin = state.phase === 'joining';

    state.myId = msg.you.id;
    state.myName = msg.you.name;
    state.resume = msg.you.resume || '';
    state.roomId = msg.room.id;
    state.hostId = msg.room.host;
    state.maxPeers = msg.maxPeers || state.maxPeers;
    if (Array.isArray(msg.iceServers)) RTC_CONFIG.iceServers = msg.iceServers;

    teardownAllPeers();
    state.chat = Array.isArray(msg.chat) ? msg.chat.slice() : [];
    state.chatUnread = 0;
    state.phase = 'call';
    state.joined = true;
    state.reconnectAttempt = 0;
    if (state.reconnectTimer) {
      window.clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }

    els.viewLobby.hidden = true;
    els.viewCall.hidden = false;
    els.roomCodeLabel.textContent = msg.room.id;
    document.title = `اتاق ${msg.room.id} | اتاق صدا`;
    hideBanner();
    setJoining(false);
    setConnStatus('connected', 'متصل');
    updateChatBadge();
    renderChatAll();
    updateDeafenButton();
    applyMicState();
    buildSelfCard();
    // Peers already in the room wait for our offer; peers announced later get ours.
    for (const info of msg.peers || []) addPeer(info, true);
    updateCounts();

    if (firstJoin) {
      setChatOpen(isDesktop());
      window.setTimeout(() => {
        if (state.phase === 'call') {
          els.participants.scrollTop = 0;
          els.chatInput.value = '';
        }
      }, 0);
      sfxJoin();
      if (msg.created && (msg.room.hasPassword)) {
        toast('اتاق ساخته شد و با رمز محافظت می‌شود', 'good', 3600);
      }
    } else if (wasReconnect) {
      toast('اتصال دوباره برقرار شد', 'good', 2200);
      if (!isDesktop() && !chatVisible()) setChatOpen(false);
    }
    ensureAudioCtx();
    refreshDevices();
  }

  async function onMessage(msg) {
    switch (msg.type) {
      case 'welcome':
        onWelcome(msg);
        break;

      case 'peer-joined': {
        if (!msg.peer || typeof msg.peer.id !== 'string') break;
        addPeer(msg.peer, false);
        const name = msg.peer.name || 'کاربر';
        toast(`${name} وارد اتاق شد`);
        appendSystemMessage(`${name} وارد اتاق شد`);
        sfxJoin();
        break;
      }

      case 'peer-left': {
        const peer = state.peers.get(msg.id);
        const name = peer?.name || msg.name || 'کاربر';
        const reason = msg.reason || 'left';
        const wasHost = state.hostId === msg.id;
        removePeer(msg.id);
        if (reason === 'replaced') {
          // same person reconnecting; they will announce themselves again shortly
          break;
        }
        if (wasHost && state.hostId === msg.id) state.hostId = null;
        const text = reason === 'kicked'
          ? `${name} توسط میزبان اخراج شد`
          : reason === 'timeout' ? `${name} از اتاق خارج شد (قطع اتصال)` : `${name} از اتاق خارج شد`;
        toast(text, reason === 'kicked' ? 'warn' : '');
        appendSystemMessage(text);
        sfxLeave();
        updateHostUI();
        break;
      }

      case 'signal': {
        if (typeof msg.from !== 'string') break;
        const peer = state.peers.get(msg.from);
        if (peer) await handleSignal(peer, msg.data);
        break;
      }

      case 'peer-update': {
        const info = msg.peer;
        if (!info || typeof info.id !== 'string') break;
        if (info.id === state.myId) {
          if (info.host) state.hostId = info.id;
          break;
        }
        const peer = state.peers.get(info.id);
        if (!peer) break;
        const becameHost = Boolean(info.host) && state.hostId !== info.id;
        applyPeerInfo(peer, info);
        if (Boolean(info.host)) state.hostId = info.id;
        renderPeerCard(peer);
        if (becameHost) updateHostUI();
        break;
      }

      case 'host-mute': {
        state.forcedMute = Boolean(msg.muted);
        applyMicState();
        renderSelfCard();
        sfxMute(state.forcedMute);
        toast(
          state.forcedMute ? 'توسط میزبان بی‌صدا شدید' : 'میزبان دوباره به شما اجازهٔ صحبت داد',
          state.forcedMute ? 'warn' : 'good',
        );
        break;
      }

      case 'host-changed': {
        if (typeof msg.host !== 'string') break;
        state.hostId = msg.host;
        updateHostUI();
        if (msg.host === state.myId) toast('شما اکنون میزبان اتاق هستید', 'good');
        break;
      }

      case 'kicked': {
        leaveToLobby('توسط میزبان از اتاق اخراج شدید.');
        break;
      }

      case 'chat': {
        if (typeof msg.text !== 'string') break;
        const entry = {
          id: msg.id || String(Math.random()),
          from: msg.from,
          name: msg.name || 'کاربر',
          text: msg.text,
          ts: msg.ts || Date.now(),
        };
        state.chat.push(entry);
        appendChatNode(buildChatNode(entry));
        if (!chatVisible()) {
          state.chatUnread += 1;
          updateChatBadge();
        }
        if (entry.from !== state.myId) sfxPop();
        break;
      }

      case 'pong':
        break;

      case 'error':
        handleServerError(msg);
        break;

      default:
        break;
    }
  }

  function handleServerError(msg) {
    const code = msg.code || 'error';
    const text = msg.message || 'خطایی رخ داد';
    if (state.phase === 'joining') {
      cleanupSocket(false);
      state.phase = 'lobby';
      setJoining(false);
      showLobbyError(text);
      if (code === 'bad_password') {
        els.inputPassword.value = '';
        els.inputPassword.focus();
      }
      return;
    }
    if (state.phase === 'reconnecting') {
      if (code === 'bad_password' || code === 'invalid_room') {
        leaveToLobby(text);
      } else {
        // transient (room_full, server_busy, ...): drop this socket and try again soon
        cleanupSocket(false);
        scheduleReconnect(2500);
      }
      return;
    }
    toast(text, 'error');
  }

  // ---------------------------------------------------------- connect/reconnect
  function cleanupSocket(sayBye = false) {
    const ws = state.ws;
    state.ws = null;
    state.msgQueue = Promise.resolve();
    if (!ws) return;
    ws.onopen = null;
    ws.onmessage = null;
    ws.onclose = null;
    ws.onerror = null;
    if (sayBye) {
      try {
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'leave' }));
      } catch { /* ignore */ }
    }
    try {
      ws.close(1000);
    } catch { /* ignore */ }
  }

  function connectSocket(isReconnect) {
    cleanupSocket(false);
    setConnStatus(isReconnect ? 'reconnecting' : 'connecting', isReconnect ? 'در حال اتصال دوباره…' : 'در حال اتصال…');

    let ws;
    try {
      ws = new WebSocket(wsUrl());
    } catch (err) {
      console.warn('WebSocket creation failed', err);
      onSocketClosed();
      return;
    }
    state.ws = ws;

    ws.onopen = () => {
      if (ws !== state.ws) return;
      const pending = state.pending;
      try {
        ws.send(JSON.stringify({
          type: 'join',
          room: pending.room,
          name: pending.name,
          password: pending.password || '',
          resume: isReconnect ? state.resume || '' : '',
        }));
      } catch (err) {
        console.warn('join send failed', err);
      }
    };

    ws.onmessage = (event) => {
      if (ws !== state.ws) return;
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }
      if (!msg || typeof msg !== 'object') return;
      state.msgQueue = state.msgQueue
        .then(() => onMessage(msg))
        .catch((err) => console.error('message handling failed', err));
    };

    ws.onclose = () => {
      if (ws !== state.ws) return;
      state.ws = null;
      state.msgQueue = Promise.resolve();
      onSocketClosed();
    };

    ws.onerror = () => {
      /* onclose will follow */
    };
  }

  function onSocketClosed() {
    if (state.leaving) return;
    if (state.phase === 'joining') {
      state.phase = 'lobby';
      setJoining(false);
      showLobbyError('اتصال به سرور برقرار نشد. مطمئن شو سرور روشن است و دوباره تلاش کن.');
      return;
    }
    if (state.phase === 'call') {
      state.phase = 'reconnecting';
      state.joined = false;
      state.reconnectAttempt = 0;
      teardownAllPeers();
      updateCounts();
      setConnStatus('reconnecting', 'اتصال قطع شد');
      showBanner('اتصال به سرور قطع شد — در حال تلاش برای اتصال دوباره…');
      scheduleReconnect(900);
      return;
    }
    if (state.phase === 'reconnecting') {
      scheduleReconnect();
    }
  }

  function scheduleReconnect(minDelay) {
    if (state.phase !== 'reconnecting') return;
    if (state.reconnectTimer) return;
    const base = typeof minDelay === 'number' ? minDelay : Math.min(1000 * 2 ** state.reconnectAttempt, 8000);
    const delay = base + Math.floor(Math.random() * 400);
    state.reconnectAttempt += 1;
    state.reconnectTimer = window.setTimeout(() => {
      state.reconnectTimer = null;
      if (state.phase !== 'reconnecting') return;
      connectSocket(true);
    }, delay);
  }

  // -------------------------------------------------------------- join / leave
  function showLobbyError(text) {
    els.lobbyError.textContent = text;
    els.lobbyError.hidden = false;
  }

  function hideLobbyError() {
    els.lobbyError.hidden = true;
    els.lobbyError.textContent = '';
  }

  function setJoining(loading) {
    state.joining = Boolean(loading);
    els.btnJoin.classList.toggle('loading', state.joining);
    els.btnJoin.disabled = state.joining;
    els.btnRandomRoom.disabled = state.joining;
  }

  function showMicFallback(err) {
    els.micFallbackText.textContent = micErrorText(err);
    els.micFallback.hidden = false;
  }

  function startJoinWithMic() {
    hideLobbyError();
    els.micFallback.hidden = true;
    setJoining(true);
    state.phase = 'joining';
    state.resume = '';
    state.micMuted = false;
    state.deafened = false;
    state.forcedMute = false;
    connectSocket(false);
  }

  async function handleJoinSubmit(event) {
    event.preventDefault();
    if (state.joining || state.phase !== 'lobby') return;
    hideLobbyError();
    els.micFallback.hidden = true;

    const name = els.inputName.value.trim().replace(/\s+/g, ' ').slice(0, 24);
    const room = els.inputRoom.value.trim().toLowerCase();
    const password = els.inputPassword.value || '';

    if (!name) {
      showLobbyError('لطفاً یک نام نمایشی بنویس.');
      els.inputName.focus();
      return;
    }
    if (!room) {
      showLobbyError('کد اتاق را وارد کن یا با دکمهٔ تاس یک کد تصادفی بساز.');
      els.inputRoom.focus();
      return;
    }
    if (!/^[\w\-\u200c]{2,32}$/u.test(room)) {
      showLobbyError('کد اتاق باید ۲ تا ۳۲ نویسه باشد و فقط شامل حروف، ارقام، خط تیره یا _ باشد.');
      els.inputRoom.focus();
      return;
    }

    state.pending = { name, room, password };
    try {
      localStorage.setItem(STORAGE_NAME, name);
      localStorage.setItem(STORAGE_ROOM, room);
    } catch { /* ignore */ }

    ensureAudioCtx();

    if (!state.localTrack) {
      setJoining(true);
      try {
        await acquireMic();
      } catch (err) {
        setJoining(false);
        showMicFallback(err);
        return;
      }
    }
    startJoinWithMic();
  }

  async function handleRetryMic() {
    if (state.joining) return;
    hideLobbyError();
    setJoining(true);
    try {
      await acquireMic();
    } catch (err) {
      setJoining(false);
      showMicFallback(err);
      return;
    }
    els.micFallback.hidden = true;
    // pending was saved on submit; fall back to current fields
    if (!state.pending.room) {
      state.pending = {
        name: els.inputName.value.trim(),
        room: els.inputRoom.value.trim().toLowerCase(),
        password: els.inputPassword.value || '',
      };
    }
    startJoinWithMic();
  }

  function joinAsListener() {
    if (state.joining) return;
    els.micFallback.hidden = true;
    if (!state.pending.room) {
      state.pending = {
        name: els.inputName.value.trim(),
        room: els.inputRoom.value.trim().toLowerCase(),
        password: els.inputPassword.value || '',
      };
    }
    startJoinWithMic();
  }

  function leaveToLobby(message) {
    state.leaving = true;
    if (state.reconnectTimer) {
      window.clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }
    cleanupSocket(true);
    state.phase = 'lobby';
    state.joined = false;
    state.resume = '';
    teardownAllPeers();
    stopLocalMedia();
    updateCounts();

    state.myId = null;
    state.myName = '';
    state.roomId = '';
    state.hostId = null;
    state.chat = [];
    state.chatUnread = 0;
    state.micMuted = false;
    state.deafened = false;
    state.forcedMute = false;
    state.reconnectAttempt = 0;
    state.joining = false;

    els.viewCall.hidden = true;
    els.viewLobby.hidden = false;
    els.devicePopover.hidden = true;
    els.btnDevices.setAttribute('aria-expanded', 'false');
    hideBanner();
    updateChatBadge();
    updateMicButton();
    updateDeafenButton();
    setJoining(false);
    hideLobbyError();
    if (message) showLobbyError(message);
    if (message) els.toasts.replaceChildren();
    document.title = 'اتاق صدا | مکالمهٔ صوتی گروهی';
    state.leaving = false;
    window.setTimeout(() => {
      if (state.phase === 'lobby') (els.inputName.value.trim() ? els.inputRoom : els.inputName).focus();
    }, 30);
  }

  // -------------------------------------------------------------------- events
  function bindEvents() {
    els.joinForm.addEventListener('submit', handleJoinSubmit);
    els.btnRandomRoom.addEventListener('click', () => {
      els.inputRoom.value = randomRoomCode();
      hideLobbyError();
      els.inputRoom.focus();
    });
    els.btnRetryMic.addEventListener('click', handleRetryMic);
    els.btnJoinListen.addEventListener('click', joinAsListener);
    els.inputName.addEventListener('input', hideLobbyError);
    els.inputRoom.addEventListener('input', hideLobbyError);
    els.inputPassword.addEventListener('input', hideLobbyError);

    els.btnMic.addEventListener('click', toggleMic);
    els.btnDeafen.addEventListener('click', toggleDeafen);
    els.btnLeave.addEventListener('click', () => leaveToLobby(''));
    els.btnLeaveTop.addEventListener('click', () => leaveToLobby(''));
    els.btnChat.addEventListener('click', () => setChatOpen(!chatVisible()));
    els.btnCloseChat.addEventListener('click', () => setChatOpen(false));

    els.stage.addEventListener('click', (event) => {
      if (!isDesktop() && chatVisible() && !event.target.closest('.p-host-actions')) setChatOpen(false);
    });

    els.btnCopyLink.addEventListener('click', async () => {
      if (!state.roomId) return;
      const url = `${location.origin}${location.pathname}?room=${encodeURIComponent(state.roomId)}`;
      let copied = false;
      try {
        if (navigator.clipboard && window.isSecureContext) {
          await navigator.clipboard.writeText(url);
          copied = true;
        }
      } catch { /* fall through */ }
      if (!copied) {
        try {
          const helper = document.createElement('textarea');
          helper.value = url;
          helper.setAttribute('readonly', '');
          helper.style.position = 'fixed';
          helper.style.opacity = '0';
          document.body.appendChild(helper);
          helper.select();
          copied = document.execCommand('copy');
          helper.remove();
        } catch { copied = false; }
      }
      toast(copied ? 'لینک دعوت کپی شد' : `لینک دعوت: ${url}`, copied ? 'good' : '', copied ? 2200 : 6000);
    });

    els.chatForm.addEventListener('submit', submitChat);

    els.participants.addEventListener('click', (event) => {
      const btn = event.target.closest('button[data-act]');
      if (!btn) return;
      const card = btn.closest('.p-card');
      const peer = card ? state.peers.get(card.dataset.peer) : null;
      if (!peer) return;
      const act = btn.dataset.act;
      if (act === 'mute') {
        send({ type: 'host-action', action: peer.serverMuted ? 'unmute' : 'mute', target: peer.id });
      } else if (act === 'kick') {
        send({ type: 'host-action', action: 'kick', target: peer.id });
      }
    });

    // device popover
    const setPopover = (open) => {
      els.devicePopover.hidden = !open;
      els.btnDevices.setAttribute('aria-expanded', String(open));
      if (open) refreshDevices();
    };
    els.btnDevices.addEventListener('click', (event) => {
      event.stopPropagation();
      setPopover(els.devicePopover.hidden);
    });
    els.btnCloseDevices.addEventListener('click', () => setPopover(false));
    document.addEventListener('click', (event) => {
      if (els.devicePopover.hidden) return;
      if (event.target.closest('#device-popover') || event.target.closest('#btn-devices')) return;
      setPopover(false);
    });
    els.selectMic.addEventListener('change', () => switchMic(els.selectMic.value));
    els.inputVolume.addEventListener('input', () => {
      const value = Number(els.inputVolume.value) || 0;
      state.volume = Math.max(0, Math.min(1, value / 100));
      els.volumeOutput.textContent = `${faNum(value)}٪`;
      applyVolume();
      try { localStorage.setItem(STORAGE_VOLUME, String(state.volume)); } catch { /* ignore */ }
    });

    // keyboard shortcuts (layout independent via event.code)
    document.addEventListener('keydown', (event) => {
      if (state.phase !== 'call') return;
      const target = event.target;
      const tag = target && target.tagName ? target.tagName.toLowerCase() : '';
      if (event.key === 'Escape') {
        if (!els.devicePopover.hidden) {
          setPopover(false);
        } else if (!isDesktop() && chatVisible()) {
          setChatOpen(false);
        } else if (tag === 'input' || tag === 'select' || tag === 'textarea') {
          target.blur();
        }
        return;
      }
      if (tag === 'input' || tag === 'textarea' || tag === 'select' || (target && target.isContentEditable)) return;
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (event.code === 'KeyM') {
        event.preventDefault();
        toggleMic();
      } else if (event.code === 'KeyD') {
        event.preventDefault();
        toggleDeafen();
      }
    });

    // try to unlock audio on the first user gesture
    document.addEventListener('pointerdown', () => ensureAudioCtx(), { once: true });

    // best-effort cleanup when the tab closes
    window.addEventListener('pagehide', () => {
      try {
        cleanupSocket(true);
      } catch { /* ignore */ }
    });
  }

  function cacheEls() {
    els = {
      viewLobby: $('view-lobby'),
      viewCall: $('view-call'),
      joinForm: $('join-form'),
      inputName: $('input-name'),
      inputRoom: $('input-room'),
      inputPassword: $('input-password'),
      btnRandomRoom: $('btn-random-room'),
      btnJoin: $('btn-join'),
      lobbyError: $('lobby-error'),
      micFallback: $('mic-fallback'),
      micFallbackText: $('mic-fallback-text'),
      btnRetryMic: $('btn-retry-mic'),
      btnJoinListen: $('btn-join-listen'),

      roomCodeLabel: $('room-code-label'),
      btnCopyLink: $('btn-copy-link'),
      connStatus: $('conn-status'),
      connStatusText: $('conn-status-text'),
      peerCountLabel: $('peer-count-label'),
      btnLeaveTop: $('btn-leave-top'),
      reconnectBanner: $('reconnect-banner'),
      reconnectText: $('reconnect-text'),
      participants: $('participants'),
      stage: document.querySelector('.stage'),
      chatPanel: $('chat-panel'),
      chatMessages: $('chat-messages'),
      chatForm: $('chat-form'),
      chatInput: $('chat-input'),
      btnCloseChat: $('btn-close-chat'),
      forcedNote: $('forced-mute-note'),

      btnMic: $('btn-mic'),
      btnDeafen: $('btn-deafen'),
      btnDevices: $('btn-devices'),
      btnChat: $('btn-chat'),
      chatBadge: $('chat-badge'),
      btnLeave: $('btn-leave'),
      devicePopover: $('device-popover'),
      btnCloseDevices: $('btn-close-devices'),
      selectMic: $('select-mic'),
      inputVolume: $('input-volume'),
      volumeOutput: $('volume-output'),
      toasts: $('toasts'),
      audioSink: $('audio-sink'),
    };
  }

  async function loadConfig() {
    try {
      const response = await fetch('/config', { cache: 'no-store' });
      if (!response.ok) return;
      const cfg = await response.json();
      if (Array.isArray(cfg.iceServers)) RTC_CONFIG.iceServers = cfg.iceServers;
      if (typeof cfg.maxRoomSize === 'number') state.maxPeers = cfg.maxRoomSize;
    } catch (err) {
      console.warn('config fetch failed', err);
    }
  }

  function restorePrefs() {
    try {
      els.inputName.value = localStorage.getItem(STORAGE_NAME) || '';
      els.inputRoom.value = localStorage.getItem(STORAGE_ROOM) || '';
      state.deviceId = localStorage.getItem(STORAGE_DEVICE) || null;
      const vol = Number(localStorage.getItem(STORAGE_VOLUME));
      if (Number.isFinite(vol) && vol >= 0 && vol <= 1) state.volume = vol;
    } catch { /* ignore */ }

    try {
      const params = new URLSearchParams(location.search);
      const room = (params.get('room') || '').trim().toLowerCase().slice(0, 32);
      if (room) els.inputRoom.value = room;
    } catch { /* ignore */ }

    const percent = Math.round(state.volume * 100);
    els.inputVolume.value = String(percent);
    els.volumeOutput.textContent = `${faNum(percent)}٪`;
    setChatOpen(isDesktop());
    updateMicButton();
    updateDeafenButton();
  }

  function init() {
    cacheEls();
    bindEvents();
    restorePrefs();
    loadConfig();
    window.setInterval(tickLevels, 90);

    // Debug / test handle (read-only use recommended).
    window.__voiceRoom = {
      state,
      rtcConfig: RTC_CONFIG,
      toast,
      snapshot: () => ({
        phase: state.phase,
        myId: state.myId,
        myName: state.myName,
        roomId: state.roomId,
        hostId: state.hostId,
        chatOpen: els.viewCall.classList.contains('chat-open'),
        peers: Array.from(state.peers.values()).map((p) => ({
          id: p.id,
          name: p.name,
          conn: p.conn,
          connState: p.pc ? p.pc.connectionState : null,
          iceState: p.pc ? p.pc.iceConnectionState : null,
          muted: p.muted,
          serverMuted: p.serverMuted,
          speaking: p.speaking,
          hasAudioEl: Boolean(p.audioEl),
        })),
      }),
    };

    const focusTarget = els.inputName.value.trim()
      ? (els.inputRoom.value.trim() ? els.btnJoin : els.inputRoom)
      : els.inputName;
    window.setTimeout(() => focusTarget.focus(), 60);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
