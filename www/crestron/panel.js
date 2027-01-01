/* Shows a Home Assistant dashboard on a Crestron TSW-770 and connects its buttons and sensors.
 *
 * Crestron apps have no localStorage, which leaves Home Assistant stuck on its logo. This page keeps
 * that data in IndexedDB and puts it in place inside the iframe before Home Assistant starts.
 */
(async function () {
  'use strict';
  const params = new URLSearchParams(location.search);
  const CONFIG = { prefix: 'crestron_panel', browserId: 'Crestron panel', assist: true, ...window.PANEL_CONFIG };
  const LIGHT_INTERVAL = 5000;
  const BUTTONS = ['power', 'home', 'lights', 'up', 'down', 'microphone'];
  const ENTITY = {
    button: (name) => `input_button.${CONFIG.prefix}_${name}`,
    proximity: `input_boolean.${CONFIG.prefix}_proximity`,
    light: `input_number.${CONFIG.prefix}_light_level`,
  };
  const status = (text) => { document.getElementById('status').textContent = text; };

  // ---- Storage ----
  const openDb = () => new Promise((ok, fail) => {
    const r = indexedDB.open('tsw-panel', 1);
    r.onupgradeneeded = () => r.result.createObjectStore('storage');
    r.onsuccess = () => ok(r.result);
    r.onerror = () => fail(r.error);
  });
  const nativeStorage = () => { try { return window.localStorage; } catch (e) { return null; } };
  const needsStorage = !nativeStorage() || params.has('teststorage');
  const items = new Map();
  let db = null;
  if (needsStorage) {
    try {
      db = await openDb();
      await new Promise((ok, fail) => {
        const r = db.transaction('storage').objectStore('storage').openCursor();
        r.onsuccess = () => { const c = r.result; if (!c) return ok(); items.set(c.key, c.value); c.continue(); };
        r.onerror = () => fail(r.error);
      });
    } catch (e) { console.warn('Login will not be remembered:', e); }
  }
  const persist = (fn) => { if (db) try { fn(db.transaction('storage', 'readwrite').objectStore('storage')); } catch (e) { console.warn(e); } };
  const api = {
    getItem: (k) => items.has(String(k)) ? items.get(String(k)) : null,
    setItem: (k, v) => { k = String(k); v = String(v); items.set(k, v); persist((s) => s.put(v, k)); },
    removeItem: (k) => { k = String(k); items.delete(k); persist((s) => s.delete(k)); },
    clear: () => { items.clear(); persist((s) => s.clear()); },
    key: (i) => [...items.keys()][i] ?? null,
  };
  // Fixed Browser Mod ID, so automations can find this panel. Unused without Browser Mod.
  if (needsStorage && !items.has('browser_mod-browser-id')) api.setItem('browser_mod-browser-id', CONFIG.browserId);
  // Home Assistant and cards also use localStorage.name and Object.keys(localStorage).
  const storage = new Proxy({}, {
    get: (_, k) => k === 'length' ? items.size : Object.hasOwn(api, k) ? api[k] : typeof k === 'string' ? items.get(k) : undefined,
    set: (_, k, v) => { api.setItem(k, v); return true; },
    deleteProperty: (_, k) => { api.removeItem(k); return true; },
    has: (_, k) => k === 'length' || Object.hasOwn(api, k) || items.has(k),
    ownKeys: () => [...items.keys()],
    getOwnPropertyDescriptor: (_, k) => items.has(k) ? { value: items.get(k), writable: true, enumerable: true, configurable: true } : undefined,
  });

  // ---- Dashboard ----
  const frame = document.createElement('iframe');
  frame.allow = 'autoplay; microphone; camera; fullscreen';
  const hooked = new WeakSet();
  let target = params.get('path') || '/';
  // Only pages of this Home Assistant.
  if (new URL(target, location.origin).origin !== location.origin) target = '/';

  function show(url) {
    target = url;
    frame.src = new URL('./frame.html', location.href).href + '?t=' + Date.now();
  }
  // Logging in and reloading load Home Assistant again; intercept that so the storage is in place first.
  function hook(win) {
    const nav = win.navigation;
    if (!nav || hooked.has(nav)) return;
    hooked.add(nav);
    nav.addEventListener('navigate', (e) => {
      const to = new URL(e.destination.url);
      if (!e.cancelable || e.hashChange || e.destination.sameDocument || e.formData || e.downloadRequest != null) return;
      if (to.origin !== location.origin || /^\/(auth|local|api|hacsfiles|static)\//.test(to.pathname)) return;
      e.preventDefault();
      setTimeout(() => show(to.pathname + to.search + to.hash));
    });
  }
  window.tswPanel = {
    status,
    load(win, run) {
      if (needsStorage) Object.defineProperty(win, 'localStorage', { value: storage, configurable: true });
      hook(win);
      return run(target);
    },
  };
  frame.addEventListener('load', () => { try { hook(frame.contentWindow); } catch (e) { /* other site */ } });
  document.body.append(frame);
  show(target);

  // ---- Signals ----
  const hass = () => { try { return frame.contentDocument.querySelector('home-assistant')?.hass; } catch (e) { return null; } };
  function call(entity, service, data) {
    const h = hass();
    // Not logged in, or the helper does not exist (yet): skip.
    if (!h || !h.connected || !h.states[entity]) return false;
    h.callService(entity.split('.')[0], service, { entity_id: entity, ...data }).catch((e) => console.warn(entity, e));
    return true;
  }
  const lastPress = {};
  function pressed(i, source) {
    // One press can arrive under several signal names; count only the first.
    const p = lastPress[i];
    if (p && p.source !== source && Date.now() - p.at < 300) return;
    lastPress[i] = { source, at: Date.now() };
    if (CONFIG.assist && BUTTONS[i] === 'microphone') {
      // During a conversation this is the stop button; it must not start a new call.
      if (inCall) { stopAssist(); return; }
      // Get ready first: Home Assistant calls back right after this press.
      armAssist();
    }
    call(ENTITY.button(BUTTONS[i]), 'press');
  }

  // ---- Assist ----
  // After a press on Microphone, Home Assistant calls the panel. Calls are only answered automatically
  // shortly after that press, so the microphone cannot simply be opened remotely.
  const ANSWER_WINDOW = 10000;
  let armedUntil = 0, inCall = false;
  const pulse = (name) => {
    window.CrComLib?.publishEvent('boolean', name, true);
    setTimeout(() => window.CrComLib?.publishEvent('boolean', name, false), 200);
  };
  // The panel cannot answer silently, so audio is off between the press and the answer.
  const AUDIO = [
    { off: 'Csig.All_Audio_Off', on: 'Csig.All_Audio_On', fb: 'Csig.All_Audio_Off_fb' },
    { off: 'Csig.System_Media_Mute', on: 'Csig.System_Media_Unmute', fb: 'Csig.System_Media_Mute_fb' },
  ];
  const QUIET_KEY = 'tsw-assist-muted';
  const isOff = {};
  let quieted = [];
  function quiet() {
    // What was already off stays off afterwards.
    if (quieted.length) return;
    quieted = AUDIO.filter((a) => !isOff[a.fb]);
    try { sessionStorage.setItem(QUIET_KEY, JSON.stringify(quieted)); } catch (e) { /* no storage */ }
    quieted.forEach((a) => pulse(a.off));
  }
  function unquiet() {
    const list = quieted;
    quieted = [];
    list.forEach((a) => pulse(a.on));
    try { sessionStorage.removeItem(QUIET_KEY); } catch (e) { /* no storage */ }
  }
  const bar = document.createElement('button');
  bar.style.cssText = 'position:absolute;left:0;right:0;bottom:0;z-index:9;height:72px;border:0;background:#1f6fa8;color:#fff;font:22px system-ui,sans-serif;display:none';
  bar.onclick = () => stopAssist();
  document.body.append(bar);
  function showBar(text) { bar.textContent = text; bar.style.display = text ? 'block' : 'none'; }
  function stopAssist() { armedUntil = 0; pulse('Csig.Hangup'); unquiet(); showBar(''); updatePlayer(); }
  function armAssist() {
    armedUntil = Date.now() + ANSWER_WINDOW;
    quiet();
    showBar('Connecting to Assist…');
    updatePlayer();
    setTimeout(() => { if (!inCall && Date.now() >= armedUntil) { unquiet(); showBar(''); updatePlayer(); } }, ANSWER_WINDOW + 100);
  }
  function incoming(v) {
    if (!v || inCall || Date.now() > armedUntil) return;
    armedUntil = 0;
    pulse('Csig.Answer');
  }
  function callActive(v) {
    if (v === inCall) return;
    inCall = v;
    unquiet();
    showBar(v ? 'Assist is listening – tap here or press Microphone to stop' : '');
    updatePlayer();
  }

  // ---- Brightness ----
  // When it is dark and nobody is near, the screen dims in small steps. Proximity, a touch, an Assist
  // conversation or light in the room restores the normal brightness.
  const DIM = { level: 10, dark: 3, wait: 30 }; // used while the helpers cannot be read
  const NORMAL_KEY = 'tsw-brightness-normal';
  const DOWN = { step: 1, every: 200 }, UP = { step: 8, every: 40 };
  const dimmer = { now: null, normal: null, near: false, light: null, dimmed: false, since: Date.now(), timer: null, own: new Map() };
  const setting = (name) => {
    const v = parseFloat(hass()?.states[`input_number.${CONFIG.prefix}_${name}`]?.state);
    return Number.isFinite(v) ? v : null;
  };
  const dimSettings = () => ({
    level: setting('dim_level') ?? DIM.level,
    dark: setting('dark_threshold') ?? DIM.dark,
    wait: setting('dim_delay') ?? DIM.wait,
  });
  // The normal brightness is stored only while the screen is dimmed, in case the page reloads then.
  const kept = needsStorage ? api : nativeStorage();
  function fadeTo(goal, { step, every }) {
    clearTimeout(dimmer.timer);
    const next = () => {
      const left = goal - dimmer.now;
      if (Math.abs(left) < 0.5) return;
      dimmer.now += Math.sign(left) * Math.min(step, Math.abs(left));
      const raw = Math.round(dimmer.now * 655.35);
      dimmer.own.set(raw, Date.now());
      window.CrComLib?.publishEvent('number', 'Csig.Lcd_Brt', raw);
      dimmer.timer = setTimeout(next, every);
    };
    next();
  }
  function wakeScreen() {
    dimmer.since = Date.now();
    if (!dimmer.dimmed) return;
    dimmer.dimmed = false;
    kept.removeItem(NORMAL_KEY);
    fadeTo(dimmer.normal, UP);
  }
  function checkDim() {
    if (dimmer.now === null || dimmer.light === null) return;
    const { level, dark, wait } = dimSettings();
    if (dimmer.near || inCall || pictureOn()) { wakeScreen(); return; }
    if (dimmer.dimmed) {
      // Only return well above the threshold, so the screen does not flicker around it.
      if (dimmer.light > dark * 1.5 + 2) wakeScreen();
      else if (level !== dimmer.goal && level < dimmer.normal) { dimmer.goal = level; fadeTo(level, DOWN); }
      return;
    }
    if (dimmer.light > dark) { dimmer.since = Date.now(); return; }
    if (Date.now() - dimmer.since < wait * 1000 || level >= dimmer.normal) return;
    dimmer.dimmed = true;
    dimmer.goal = level;
    kept.setItem(NORMAL_KEY, dimmer.normal);
    fadeTo(level, DOWN);
  }
  function brightness(raw) {
    const v = raw / 655.35;
    if (dimmer.now === null) {
      // Reloaded while dimmed: the stored value is the normal one.
      const saved = parseFloat(kept.getItem(NORMAL_KEY));
      dimmer.now = v;
      dimmer.normal = saved || Math.round(v);
      dimmer.dimmed = saved > 0;
      return;
    }
    // Set from outside (setup menu or Home Assistant): that is the new normal brightness.
    // Values this script just sent come back as an echo and do not count.
    dimmer.own.forEach((at, r) => { if (Date.now() - at > 3000) dimmer.own.delete(r); });
    if (dimmer.own.has(raw) || Math.abs(v - dimmer.now) < 1) return;
    clearTimeout(dimmer.timer);
    dimmer.now = v; dimmer.normal = Math.round(v); dimmer.dimmed = false; dimmer.since = Date.now();
    kept.removeItem(NORMAL_KEY);
  }
  setInterval(checkDim, 1000);

  // ---- Dark mode ----
  // Follows the light in the room, not proximity: walking up in the dark keeps the dark theme.
  // Home Assistant stores a theme choice in the user profile, which would switch all other devices too.
  // So the theme is applied to this page only, without 'settheme'.
  const THEME_DELAY = 20000;
  const mode = { dark: null, next: null, since: 0 };
  function checkMode() {
    if (dimmer.light === null) return;
    const { dark } = dimSettings();
    const want = dimmer.light <= dark ? true : dimmer.light > dark * 1.5 + 2 ? false : mode.dark;
    if (want === null) return;
    if (want === mode.dark) mode.next = null;
    else {
      if (mode.next !== want) { mode.next = want; mode.since = Date.now(); }
      if (Date.now() - mode.since >= THEME_DELAY) mode.dark = want;
    }
    applyMode();
  }
  // Also after a reload or a profile change, because that brings the profile's theme back.
  function applyMode() {
    const h = hass();
    if (mode.dark === null || !h?.themes || h.selectedTheme?.dark === mode.dark) return;
    const el = frame.contentDocument.querySelector('home-assistant');
    if (!el._updateHass || !el._applyTheme) return;
    el._updateHass({ selectedTheme: { ...h.selectedTheme, dark: mode.dark } });
    el._applyTheme(mode.dark);
  }
  setInterval(checkMode, 1000);

  // ---- Media player ----
  // Home Assistant sends commands over the dashboard's connection. The sound comes from this page, so music
  // keeps playing when the dashboard reloads. Music gets quieter during an announcement, and everything is
  // paused during an Assist conversation.
  const VOLUME_KEY = 'tsw-music-volume', DUCK = 0.15, ANNOUNCE_VOLUME = 50, STALL = 15, RETRIES = 5;
  const music = document.createElement('video'), voice = new Audio(), picture = document.createElement('img');
  music.playsInline = true;
  // Video and images cover the dashboard; a tap closes them.
  const screen = document.createElement('div');
  screen.style.cssText = 'position:absolute;inset:0;z-index:8;background:#000;display:none';
  const close = document.createElement('div');
  close.textContent = '✕';
  close.style.cssText = 'position:absolute;top:12px;right:12px;width:56px;height:56px;border-radius:28px;background:#0009;color:#fff;font:28px/56px system-ui,sans-serif;text-align:center';
  [music, picture].forEach((el) => { el.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;object-fit:contain;display:none'; });
  screen.append(music, picture, close);
  screen.onclick = () => command({ cmd: 'stop' });
  document.body.append(screen);
  const player = { token: null, conn: null, retryAt: 0, media: null, paused: false, waiting: false, tries: 0, live: false,
    queue: [], now: null, seen: -1, still: 0, volume: 0.5, muted: false, sent: '', beat: 0 };
  const savedVolume = parseFloat(kept.getItem(VOLUME_KEY));
  if (savedVolume >= 0 && savedVolume <= 1) player.volume = savedVolume;
  const isImage = () => player.media?.kind === 'image';
  function showPicture() {
    const kind = player.media?.kind;
    screen.style.display = kind === 'video' || kind === 'image' ? 'block' : 'none';
    music.style.display = kind === 'video' ? 'block' : 'none';
    picture.style.display = kind === 'image' ? 'block' : 'none';
  }
  // Cameras use WebRTC if possible, because it has the least delay. If that fails, the normal video stream
  // is tried and then separate images.
  const rtc = { pc: null, unsub: null };
  function clearMusic() {
    rtc.pc?.close();
    rtc.unsub?.then((stop) => stop()).catch(() => { /* connection already gone */ });
    rtc.pc = rtc.unsub = null;
    music.pause(); music.srcObject = null; music.removeAttribute('src');
  }
  async function startRtc(media) {
    const conn = player.conn, entity_id = media.camera;
    const config = await conn.sendMessagePromise({ type: 'camera/webrtc/get_client_config', entity_id });
    if (player.media !== media || media.stage !== 'rtc') return;
    const pc = rtc.pc = new RTCPeerConnection(config.configuration);
    const mine = () => rtc.pc === pc;
    const stream = new MediaStream(), early = [];
    let session = null, answered = Promise.resolve();
    if (config.dataChannel) pc.createDataChannel(config.dataChannel);
    ['audio', 'video'].forEach((kind) => pc.addTransceiver(kind, { direction: 'recvonly' }));
    pc.ontrack = (e) => { if (mine()) { stream.addTrack(e.track); music.srcObject = stream; updatePlayer(); } };
    pc.onconnectionstatechange = () => { if (mine() && pc.connectionState === 'failed') nextSource(media); };
    const send = (candidate) => conn.sendMessagePromise({ type: 'camera/webrtc/candidate', entity_id, session_id: session, candidate }).catch(() => { /* not essential */ });
    pc.onicecandidate = (e) => {
      if (!e.candidate?.candidate) return;
      if (session) send(e.candidate.toJSON()); else early.push(e.candidate.toJSON());
    };
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    if (!mine()) return;
    rtc.unsub = conn.subscribeMessage((m) => {
      if (!mine()) return;
      if (m.type === 'session') { session = m.session_id; early.splice(0).forEach(send); }
      if (m.type === 'answer') answered = pc.setRemoteDescription({ type: 'answer', sdp: m.answer }).catch(() => { if (mine()) nextSource(media); });
      if (m.type === 'candidate') answered.then(() => pc.addIceCandidate(m.candidate)).catch(() => { /* not essential */ });
      if (m.type === 'error') nextSource(media);
    }, { type: 'camera/webrtc/offer', entity_id, offer: offer.sdp });
    await rtc.unsub;
  }
  function nextSource(media) {
    if (player.media !== media) return;
    media.still = 0;
    if (media.stage === 'rtc') media.stage = 'url';
    else if (media.fallback) Object.assign(media, { url: media.fallback, kind: 'image', fallback: null });
    else { stopMusic('cannot load the picture'); return; }
    load(media);
    updatePlayer();
  }
  function load(media) {
    clearMusic();
    if (isImage()) picture.src = media.url;
    else {
      picture.removeAttribute('src');
      if (media.stage === 'rtc') startRtc(media).catch(() => { if (media.stage === 'rtc') nextSource(media); });
      else music.src = media.url;
    }
    showPicture();
  }
  const clamp = (v) => Math.min(1, Math.max(0, v));

  function run(el, want) {
    if (!want) { if (!el.paused) el.pause(); return; }
    if (!el.paused || el.ended || (el === music && !music.srcObject && !music.hasAttribute('src'))) return;
    // Other failures also arrive as an 'error' event and are handled there.
    el.play().catch((e) => { if (e.name === 'NotAllowedError') (el === voice ? voiceDone : stopMusic)(e.message); });
  }
  function pictureOn() { return screen.style.display === 'block'; }
  function updatePlayer() {
    const hold = inCall || Date.now() < armedUntil;
    if (!player.now && !hold && player.queue.length) {
      player.now = player.queue.shift();
      player.seen = -1; player.still = 0;
      voice.src = player.now.url;
    }
    if (player.now) voice.volume = clamp((player.now.volume ?? setting('announcement_volume') ?? ANNOUNCE_VOLUME) / 100);
    voice.muted = music.muted = player.muted;
    music.volume = player.volume * (player.now ? DUCK : 1);
    run(voice, !!player.now && !hold);
    run(music, !!player.media && !isImage() && !player.paused && !player.waiting && !hold);
    report();
  }
  function voiceDone(error) {
    player.now = null;
    if (error) report(error);
    updatePlayer();
  }
  function stopMusic(error) {
    player.media = null; player.waiting = false;
    clearMusic(); picture.removeAttribute('src'); showPicture();
    if (error) report(error);
    updatePlayer();
  }
  voice.onended = () => voiceDone();
  voice.onerror = () => { if (player.now) voiceDone(voice.error?.message || 'cannot load the announcement'); };
  music.onended = () => stopMusic();
  music.onerror = () => {
    const media = player.media;
    if (!media || !music.hasAttribute('src')) return;
    if (media.camera) { nextSource(media); return; }
    // Only a station that was already playing is retried.
    if (!player.live || player.tries >= RETRIES) { stopMusic(music.error?.message || 'cannot play this'); return; }
    player.tries += 1; player.waiting = true;
    setTimeout(() => { if (player.media !== media) return; player.waiting = false; load(media); updatePlayer(); }, 3000);
    report();
  };
  picture.onload = () => report(null, true);
  picture.onerror = () => { if (isImage() && picture.hasAttribute('src')) stopMusic('cannot load the picture'); };
  ['playing', 'seeked', 'durationchange', 'waiting'].forEach((name) => music.addEventListener(name, () => {
    if (music.duration === Infinity) player.live = true;
    report(null, true);
  }));

  function command(m) {
    switch (m.cmd) {
      case 'play':
        Object.assign(player, { media: { url: m.url, kind: m.kind, fallback: m.fallback, still: 0 }, paused: false, waiting: false, tries: 0, live: false });
        player.media.camera = m.fallback?.match(/camera_proxy_stream\/(camera\.\w+)/)?.[1];
        player.media.stage = player.media.camera && window.RTCPeerConnection ? 'rtc' : 'url';
        load(player.media);
        break;
      case 'announce': player.queue.push({ url: m.url, volume: m.volume }); break;
      case 'pause': player.paused = true; break;
      case 'resume': player.paused = false; break;
      case 'stop': player.queue = []; player.now = null; voice.pause(); stopMusic(); return;
      case 'seek': if (player.media && Number.isFinite(music.duration)) music.currentTime = m.position; break;
      case 'volume': player.volume = clamp(m.volume); kept.setItem(VOLUME_KEY, player.volume); break;
      case 'mute': player.muted = m.muted; break;
      case 'hello': player.sent = ''; break;
    }
    updatePlayer();
  }
  function report(error, force) {
    const { conn, token } = player;
    if (!conn) return;
    const state = !player.media ? 'idle' : player.paused ? 'paused' : player.waiting || (isImage() ? !picture.naturalWidth : music.readyState < 3) ? 'buffering' : 'playing';
    const now = { state, announcing: !!player.now, volume: player.volume, muted: player.muted };
    const key = JSON.stringify(now);
    if (!error && !force && key === player.sent && Date.now() - player.beat < 30000) return;
    player.sent = key; player.beat = Date.now();
    if (player.media && !isImage()) {
      now.position = music.currentTime;
      if (Number.isFinite(music.duration)) now.duration = music.duration;
    }
    if (error) now.error = String(error);
    // If this fails, Home Assistant no longer knows the panel, for example after a restart.
    Promise.resolve().then(() => conn.sendMessagePromise({ type: 'crestron_assist/player/state', ...now })).catch(() => {
      if (player.token === token) { player.conn = null; player.retryAt = Date.now() + 5000; }
    });
  }
  function connectPlayer() {
    // Only the panel itself, not someone who opens this page in a normal browser.
    if (!window.JSInterface && !params.has('testplayer')) return;
    const h = hass(), conn = h?.connected ? h.connection : null;
    if (!conn || conn === player.conn || Date.now() < player.retryAt) return;
    const token = player.token = {};
    player.conn = conn; player.sent = '';
    conn.subscribeMessage((m) => { if (player.token === token) command(m); }, { type: 'crestron_assist/player/subscribe' }).catch(() => {
      if (player.token === token) { player.conn = null; player.retryAt = Date.now() + 30000; }
    });
  }
  setInterval(() => {
    connectPlayer();
    // An announcement that hangs must not block the rest.
    if (player.now && !voice.paused) {
      player.still = voice.currentTime === player.seen ? player.still + 1 : 0;
      player.seen = voice.currentTime;
      if (player.still >= STALL) { voice.pause(); voiceDone('the announcement got stuck'); return; }
    }
    // A camera without a picture does not always report an error.
    const { media } = player;
    if (media?.camera && !isImage() && music.readyState < 2 && !inCall && ++media.still >= 8) { nextSource(media); return; }
    updatePlayer();
  }, 1000);

  const touched = () => wakeScreen();
  window.addEventListener('pointerdown', touched, true);
  frame.addEventListener('load', () => { try { frame.contentWindow.addEventListener('pointerdown', touched, true); } catch (e) { /* other site */ } });

  const want = {}, sent = {};
  function sync() {
    if ('near' in want && want.near !== sent.near && call(ENTITY.proximity, want.near ? 'turn_on' : 'turn_off')) sent.near = want.near;
    if ('light' in want && want.light !== sent.light && call(ENTITY.light, 'set_value', { value: want.light })) sent.light = want.light;
  }
  setInterval(sync, LIGHT_INTERVAL);

  const handlers = {
    'Csig.Proximity_Sensor_Active_fb': ['boolean', (v) => { want.near = v; sync(); dimmer.near = v; if (v) wakeScreen(); else dimmer.since = Date.now(); }],
    'Csig.Incoming_fb': ['boolean', incoming],
    'Csig.Ringing_fb': ['boolean', incoming],
    'Csig.CallActive_fb': ['boolean', callActive],
    ...Object.fromEntries(AUDIO.map((a) => [a.fb, ['boolean', (v) => { isOff[a.fb] = v; }]])),
    'Csig.Lcd_Brt_fb': ['number', brightness],
    'Csig.Light_Sensor_Value_fb': ['number', (v) => { want.light = v; dimmer.light = v; }],
  };
  BUTTONS.forEach((_, i) => {
    [`Csig.Button_${i + 1}.Press`, `Csig.Button_${i + 1}_Press_fb`, `Csig.Hard_Button_${i + 1}.Press`, `Csig.Hard_Button_${i + 1}_Press_fb`]
      .forEach((name) => { handlers[name] = ['boolean', (v) => { if (v) pressed(i, name); }]; });
  });
  ['Boolean', 'Integer'].forEach((t) => {
    const key = `bridgeReceive${t}FromNative`, original = window[key];
    window[key] = function (name, value) {
      try { handlers[name]?.[1](value); } finally { original?.apply(this, arguments); }
    };
  });
  // CrComLib 2.21.0 does not register subscriptions with the panel here, so do it directly.
  const js = window.JSInterface;
  if (js) {
    for (const [name, [type]] of Object.entries(handlers)) {
      const fn = `bridgeSubscribe${type === 'number' ? 'Integer' : 'Boolean'}SignalFromNative`;
      if (typeof js[fn] === 'function') js[fn](name);
    }
    window.CrComLib?.publishEvent('object', 'Csig.State_Synchronization', {});
    // Reloaded while audio was off: restore it now.
    try { quieted = JSON.parse(sessionStorage.getItem(QUIET_KEY)) || []; } catch (e) { /* no storage */ }
    if (quieted.length) unquiet();
  }
})();
