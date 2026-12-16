// dubler — content script: UI (RU button + status chip) and the WebAudio dub player synced to the YouTube <video>.
// No network here: everything goes through the service worker (background.js) via chrome.runtime messages.
(() => {
  'use strict';
  if (window.__dublerLoaded) return;
  window.__dublerLoaded = true;

  const S = globalThis.DublerScheduler;
  const C = globalThis.DublerCommon;
  const TICK_MS = 100;
  const POLL_MS_ACTIVE = 1000;
  const POLL_MS_DONE = 10000;
  const POLL_MS_ERROR = 3000;

  let settings = C.sanitizeSettings();
  let settingsLoaded = false;
  chrome.storage.local.get(C.SETTINGS_KEY).then((r) => applySettings(r[C.SETTINGS_KEY])).catch(() => {});
  chrome.storage.onChanged.addListener((ch, area) => {
    if (area === 'local' && ch[C.SETTINGS_KEY]) applySettings(ch[C.SETTINGS_KEY].newValue);
  });
  function applySettings(raw) {
    const prev = settings;
    settings = C.sanitizeSettings(raw);
    if (gainNode) gainNode.gain.value = settings.dubVolume;
    if (duck.ducked && prev.duck !== settings.duck) applyDuck(true);
    // auto-dub switched on (also: settings arrive after the first tick on a direct page load)
    if (settings.autoDub && (!prev.autoDub || !settingsLoaded) && st.videoId && !st.enabled) enable(false);
    settingsLoaded = true;
  }

  // ---------------------------------------------------------------- state
  let video = null;
  let ctx = null;
  let gainNode = null;
  let tickTimer = null;
  const duck = { base: null, ducked: false, expected: null };

  const st = freshState(null);
  function freshState(videoId) {
    return {
      videoId,
      generation: 0,
      enabled: false,
      ingest: null,
      jobId: null,
      job: null, // manifest without segments
      rev: null,
      segs: new Map(), // id → seg
      sorted: [],
      decoded: new Map(), // id → AudioBuffer
      decoding: new Set(),
      failed: new Map(), // id → time of last decode failure
      scheduled: new Map(), // id → {start, when, offset, rate, dur, src, ended, logged}
      pausedByUs: false,
      weResuming: false,
      userOverride: false,
      inAd: false,
      polling: false,
      lastPoll: 0,
      lastStart: 0,
      lastError: null,
      lastFocus: 0,
      lastScheduled: null,
      startedLog: [],
      reschedules: 0,
    };
  }
  function resetState(videoId) {
    const gen = st.generation + 1;
    Object.assign(st, freshState(videoId));
    st.generation = gen;
  }

  // ---------------------------------------------------------------- messaging
  async function send(msg) {
    if (!chrome.runtime || !chrome.runtime.id) {
      teardown();
      throw new Error('extension reloaded');
    }
    const r = await chrome.runtime.sendMessage(msg);
    return r || { error: 'no response' };
  }

  // ---------------------------------------------------------------- audio
  function ensureCtx() {
    if (!ctx) {
      ctx = new AudioContext({ latencyHint: 'playback' });
      gainNode = ctx.createGain();
      gainNode.gain.value = settings.dubVolume;
      gainNode.connect(ctx.destination);
    }
    return ctx;
  }
  function resumeCtx() {
    if (ctx && ctx.state !== 'running') ctx.resume().catch(() => {});
  }
  // AudioContext may only start after a user gesture (auto-dub case): resume on the first interaction.
  for (const ev of ['pointerdown', 'keydown']) document.addEventListener(ev, resumeCtx, true);

  function b64ToBytes(b64) {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  function stopSource(sc) {
    if (sc && sc.src) {
      try { sc.src.onended = null; sc.src.stop(); } catch (_) { /* not started */ }
      try { sc.src.disconnect(); } catch (_) { /* already */ }
      sc.src = null;
    }
  }
  function stopAll() {
    for (const sc of st.scheduled.values()) stopSource(sc);
    st.scheduled.clear();
  }

  function startSource(seg, buf, p, rate, t, now) {
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.playbackRate.value = rate; // MVP: pitch shifts with rate != 1
    src.connect(gainNode);
    src.start(p.when, p.offset);
    const sc = { id: seg.id, start: seg.start, when: p.when, offset: p.offset, rate, dur: buf.duration, src, ended: false, logged: false };
    src.onended = () => {
      if (st.scheduled.get(seg.id) === sc) {
        sc.ended = true;
        try { src.disconnect(); } catch (_) { /* ignore */ }
        sc.src = null;
      }
    };
    st.scheduled.set(seg.id, sc);
    st.lastScheduled = {
      seg_id: seg.id, at_video_time: +p.atVideoTime.toFixed(3), offset: +p.offset.toFixed(3),
      when: +p.when.toFixed(3), ctx_now: +now.toFixed(3), video_time: +t.toFixed(3), rate,
    };
  }

  function scheduleTick() {
    if (!ctx || ctx.state !== 'running' || !video) return;
    const t = video.currentTime;
    const rate = video.playbackRate || 1;
    const now = ctx.currentTime;
    // 1) telemetry: clips whose start time passed → where was the video when the clip actually started?
    for (const sc of st.scheduled.values()) {
      if (!sc.logged && sc.src && now >= sc.when) {
        sc.logged = true;
        const actual = t - (now - sc.when) * rate;
        st.startedLog.push({ seg_id: sc.id, expected: +(sc.start + sc.offset).toFixed(3), actual: +actual.toFixed(3) });
        if (st.startedLog.length > 50) st.startedLog.shift();
      }
    }
    // 2) drift check → reschedule everything
    for (const sc of st.scheduled.values()) {
      if (sc.ended || !sc.src) continue;
      if (now > sc.when + (sc.dur - sc.offset) / sc.rate) continue; // finished, onended pending
      if (S.needsReschedule(sc, now, t, rate)) {
        st.reschedules++;
        stopAll();
        break;
      }
    }
    // 3) schedule decoded clips inside the horizon
    const durOf = (s) => (st.decoded.get(s.id) || {}).duration;
    for (const seg of S.toSchedule(st.sorted, t, durOf)) {
      if (st.scheduled.has(seg.id)) continue;
      const buf = st.decoded.get(seg.id);
      if (!buf) continue;
      const p = S.computeStart(seg, t, rate, now, buf.duration);
      if (p.action !== 'play') {
        st.scheduled.set(seg.id, { id: seg.id, ended: true, skipped: true });
        continue;
      }
      startSource(seg, buf, p, rate, t, now);
    }
  }

  function prefetch() {
    if (!ctx || !st.jobId || !video) return;
    const t = video.currentTime;
    const want = S.toPrefetch(st.sorted, t);
    const wantIds = new Set(want.map((s) => s.id));
    for (const s of want) {
      if (st.decoded.has(s.id) || st.decoding.has(s.id)) continue;
      const failedAt = st.failed.get(s.id);
      if (failedAt && Date.now() - failedAt < 5000) continue;
      if (st.decoding.size >= 2) break;
      decode(s);
    }
    if (st.decoded.size > 30) {
      const far = [...st.decoded.keys()]
        .filter((id) => !wantIds.has(id) && !st.scheduled.has(id))
        .map((id) => [id, Math.abs((st.segs.get(id) || { start: 1e9 }).start - t)])
        .sort((a, b) => b[1] - a[1]);
      for (const [id] of far.slice(0, st.decoded.size - 30)) st.decoded.delete(id);
    }
  }

  async function decode(seg) {
    const gen = st.generation;
    const key = S.segKey(seg);
    const jobId = st.jobId;
    st.decoding.add(seg.id);
    try {
      const r = await send({ type: 'dub:clip', jobId, audio: seg.audio });
      if (gen !== st.generation) return;
      if (r.error) throw new Error(r.error);
      const buf = await ctx.decodeAudioData(b64ToBytes(r.b64).buffer);
      const cur = st.segs.get(seg.id);
      if (gen !== st.generation || !cur || S.segKey(cur) !== key) return;
      st.decoded.set(seg.id, buf);
      st.failed.delete(seg.id);
    } catch (e) {
      if (gen === st.generation) st.failed.set(seg.id, Date.now());
      console.warn('[dubler] clip', seg.id, e && e.message);
    } finally {
      if (gen === st.generation) st.decoding.delete(seg.id);
    }
  }

  // ---------------------------------------------------------------- volume ducking
  function setVolume(v) {
    duck.expected = v;
    video.volume = v;
  }
  function applyDuck(force) {
    if (!video) return;
    if (duck.base == null) duck.base = video.volume;
    const target = Math.max(0, Math.min(1, duck.base * settings.duck));
    if (force || !duck.ducked || Math.abs(video.volume - target) > 1e-3) {
      duck.ducked = true;
      setVolume(target);
    }
  }
  function restoreVolume() {
    if (duck.ducked && video && duck.base != null) setVolume(duck.base);
    duck.ducked = false;
    duck.base = null;
  }
  function onVolumeChange() {
    if (duck.expected != null && Math.abs(video.volume - duck.expected) < 1e-3) {
      duck.expected = null; // caused by us
      return;
    }
    // mute toggles / repeated events leave the ducked value in place: not a new base
    if (duck.ducked && duck.base != null && Math.abs(video.volume - duck.base * settings.duck) < 1e-3) return;
    // the user (or YouTube UI) changed the volume: that's the new base
    duck.expected = null;
    if (duck.ducked) {
      duck.base = video.volume;
      applyDuck(true);
    }
  }

  // ---------------------------------------------------------------- video binding / events
  const videoHandlers = {
    pause: () => stopAll(),
    play: () => {
      if (st.pausedByUs && !st.weResuming) {
        st.pausedByUs = false; // user pressed play while we were waiting: respect it until coverage catches up
        st.userOverride = true;
      }
      st.weResuming = false;
    },
    playing: () => {},
    seeking: () => stopAll(),
    seeked: () => {
      stopAll();
      sendFocus();
    },
    ratechange: () => stopAll(),
    waiting: () => stopAll(),
    ended: () => stopAll(),
    emptied: () => { stopAll(); checkVideoId(); },
    loadstart: () => { stopAll(); checkVideoId(); },
    volumechange: () => onVolumeChange(),
  };
  function bindVideo(v) {
    if (video === v) return;
    if (video) {
      restoreVolume();
      stopAll();
      for (const [ev, fn] of Object.entries(videoHandlers)) video.removeEventListener(ev, fn);
    }
    video = v;
    if (video) for (const [ev, fn] of Object.entries(videoHandlers)) video.addEventListener(ev, fn);
  }

  function sendFocus() {
    if (!st.enabled || !st.jobId || !video || S.isComplete(st.job)) return;
    const now = Date.now();
    if (now - st.lastFocus < 300) return;
    st.lastFocus = now;
    send({ type: 'dub:focus', jobId: st.jobId, t: video.currentTime }).catch(() => {});
  }

  function currentVideoId() {
    return site().videoId();
  }

  function youtubeVideoId() {
    try {
      const u = new URL(location.href);
      let id = u.searchParams.get('v');
      if (!id) {
        const m = u.pathname.match(/^\/(?:shorts|live)\/([A-Za-z0-9_-]{11})/);
        id = m && m[1];
      }
      return id && C.VIDEO_ID_RE.test(id) ? id : null;
    } catch (_) {
      return null;
    }
  }

  function checkVideoId() {
    const id = currentVideoId();
    if (id === st.videoId) return;
    // SPA navigation / player switched to another video → full reset.
    // Generic (Yahoo) players switch videos inside one page (autoplay-next, inline player): keep RU on there.
    const keep = site().stickyEnabled && st.enabled;
    stopAll();
    restoreVolume();
    resetState(id);
    if (id && (settings.autoDub || keep)) enable(false);
    render();
  }

  // ---------------------------------------------------------------- dub lifecycle
  async function startDub(force) {
    const gen = st.generation;
    st.lastStart = Date.now();
    try {
      const sx = site();
      // the helper only accepts https URLs of the matching site; elsewhere it falls back to the canonical page
      const url = sx.urlOk(location) ? location.href : undefined;
      const r = await send({ type: 'dub:start', videoId: st.videoId, url, force: !!force, source: sx.source });
      if (gen !== st.generation) return;
      if (r.error) st.lastError = r.error;
      else {
        st.lastError = null;
        st.ingest = r.ingest;
      }
    } catch (e) {
      if (gen === st.generation) st.lastError = String(e.message || e);
    }
    st.lastPoll = 0;
  }

  async function pollOnce() {
    const gen = st.generation;
    st.polling = true;
    try {
      const r = await send({ type: 'dub:poll', videoId: st.videoId, sinceRev: st.rev, knownJobId: st.jobId });
      if (gen !== st.generation) return;
      if (r.unknown) {
        st.rev = null;
        if (Date.now() - st.lastStart > 5000) await startDub(false);
        return;
      }
      st.lastError = r.error || null;
      if (r.ingest) st.ingest = r.ingest;
      const m = r.manifest;
      if (m) {
        if (st.jobId && r.jobId !== st.jobId) {
          // job replaced (force) → drop everything we had
          stopAll();
          st.segs.clear(); st.decoded.clear(); st.sorted = [];
          if (r.manifest.unchanged) st.rev = null; // shouldn't happen (no since_rev for a new job); refetch fully
        }
        st.jobId = r.jobId;
        const { segments, ...job } = m;
        st.job = job;
        if (!m.unchanged && Array.isArray(segments) && segments.length) {
          const changed = S.mergeSegments(st.segs, segments);
          for (const id of changed) {
            st.decoded.delete(id);
            st.failed.delete(id);
            stopSource(st.scheduled.get(id));
            st.scheduled.delete(id);
          }
          st.sorted = [...st.segs.values()].sort((a, b) => a.start - b.start);
        }
        if (typeof m.rev === 'number') st.rev = m.rev;
      }
    } catch (e) {
      if (gen === st.generation) st.lastError = String(e.message || e);
    } finally {
      if (gen === st.generation) {
        st.polling = false;
        st.lastPoll = Date.now();
      }
    }
  }

  function pollInterval() {
    if (st.lastError) return POLL_MS_ERROR;
    if (st.job && (S.isComplete(st.job) || st.job.status === 'error')) return POLL_MS_DONE;
    return POLL_MS_ACTIVE;
  }

  function enable(userGesture) {
    if (!st.videoId) return;
    st.enabled = true;
    ensureCtx();
    if (userGesture) resumeCtx();
    if (video && video.duration === Infinity) {
      st.lastError = DublerCommon.tr('прямой эфир не поддерживается', 'live streams are not supported'); // VOD only
      st.lastErrorSticky = true;
    }
    else startDub(false);
    render();
  }

  function disable() {
    st.enabled = false;
    stopAll();
    restoreVolume();
    if (st.pausedByUs && video) {
      st.pausedByUs = false;
      st.weResuming = true;
      video.play().catch(() => {});
    }
    send({ type: 'dub:badge-clear' }).catch(() => {});
    render();
  }

  function jobForPolicy(t) {
    if (st.job) return Object.assign({}, st.job, { ready_until: S.effectiveReadyUntil(st.job, st.sorted, t) });
    if (st.ingest && st.ingest.state === 'error') return { status: 'error' };
    return { status: 'queued', ready_until: 0 }; // still ingesting → nothing ready yet
  }

  function bufferPolicy() {
    const t = video.currentTime;
    const job = jobForPolicy(t);
    const needed = S.neededNow(st.sorted, t);
    const allDecoded = needed.every((s) => st.decoded.has(s.id) || st.failed.has(s.id));
    if (st.userOverride) {
      if (S.isComplete(job) || (job.ready_until || 0) > t + S.DEFAULTS.resumeLead) st.userOverride = false;
      else return;
    }
    const d = S.bufferDecision({ mode: settings.bufferMode, t, paused: video.paused, pausedByUs: st.pausedByUs, job, allDecoded });
    if (d === 'pause') {
      st.pausedByUs = true;
      video.pause();
    } else if (d === 'resume') {
      st.pausedByUs = false;
      st.weResuming = true;
      video.play().catch(() => { st.weResuming = false; });
    }
  }

  function hasError() {
    return !!(st.lastError || (st.ingest && st.ingest.state === 'error') || (st.job && st.job.status === 'error'));
  }

  // ---------------------------------------------------------------- tick
  function tick() {
    if (!chrome.runtime || !chrome.runtime.id) return teardown();
    const sx = site();
    const player = sx.player();
    bindVideo(player ? sx.video(player) : null);
    checkVideoId();
    sx.mountUi(player);
    if (!st.enabled || !video) return render();

    if (!st.polling && !st.lastErrorSticky && Date.now() - st.lastPoll > pollInterval()) pollOnce();

    const inAd = sx.isAd(player);
    if (inAd !== st.inAd) {
      st.inAd = inAd;
      stopAll();
      if (inAd) {
        restoreVolume();
        st.pausedByUs = false;
      }
    }
    if (st.inAd) return render();

    if (hasError()) {
      stopAll();
      restoreVolume();
      if (st.pausedByUs) {
        st.pausedByUs = false; // never leave the video paused because of an error
        st.weResuming = true;
        video.play().catch(() => { st.weResuming = false; });
      }
      return render();
    }

    // duck the original only where a dub exists (matters for "skip" mode / beyond ready_until)
    const covered = st.job && ctx && ctx.state === 'running' &&
      (S.isComplete(st.job) || S.effectiveReadyUntil(st.job, st.sorted, video.currentTime) > video.currentTime);
    if (covered) applyDuck(false);
    else restoreVolume();
    prefetch();
    bufferPolicy();
    if (!video.paused && !video.seeking && video.readyState >= 3) scheduleTick();
    render();
  }

  function teardown() {
    if (tickTimer) clearInterval(tickTimer);
    tickTimer = null;
    try { stopAll(); restoreVolume(); } catch (_) { /* ignore */ }
    if (ctx) ctx.close().catch(() => {});
  }

  // ---------------------------------------------------------------- UI
  let btn = null;
  let chip = null;
  function ensureStyle() {
    if (!document.getElementById('dubler-style')) {
      const style = document.createElement('style');
      style.id = 'dubler-style';
      style.textContent = `
        .dubler-btn{font:600 13px/1 Roboto,Arial,sans-serif!important;color:#fff;opacity:.85;width:auto!important;padding:0 8px!important;vertical-align:top}
        .dubler-btn[aria-pressed="true"]{color:#ff4e45;opacity:1}
        #dubler-chip{position:absolute;top:12px;left:12px;z-index:70;pointer-events:none;background:rgba(0,0,0,.72);
          color:#fff;font:500 13px/1.3 Roboto,Arial,sans-serif;padding:5px 9px;border-radius:4px;max-width:60%}
        #dubler-chip[data-dubler-state="off"]{display:none}
        #dubler-chip[data-dubler-state="waiting"]{font-size:16px;padding:8px 12px}
        #dubler-chip[data-dubler-state="error"]{background:rgba(160,20,20,.85)}
        #dubler-overlay{position:fixed;z-index:2147483000;pointer-events:none;display:none}
        #dubler-overlay .dubler-btn{position:absolute;top:10px;right:10px;pointer-events:auto;cursor:pointer;
          height:30px;border:0;border-radius:4px;background:rgba(0,0,0,.6);padding:0 10px!important}`;
      (document.head || document.documentElement).appendChild(style);
    }
  }

  function makeButton(className) {
    const b = document.createElement('button');
    b.className = className;
    b.type = 'button';
    b.textContent = 'RU';
    b.title = DublerCommon.tr('Русский закадровый дубляж (Dubler)', 'Russian voice-over (Dubler)');
    b.setAttribute('aria-pressed', 'false');
    b.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (st.enabled) disable();
      else enable(true);
    });
    // keep the page's player from treating our clicks as "toggle play"
    for (const ev of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'dblclick']) b.addEventListener(ev, (e) => e.stopPropagation());
    return b;
  }

  function ensureUi(player) {
    if (!player) return;
    ensureStyle();
    const controls = player.querySelector('.ytp-right-controls');
    if (controls && (!btn || !controls.contains(btn))) {
      btn = makeButton('ytp-button dubler-btn');
      controls.insertBefore(btn, controls.firstChild);
    }
    if (!chip || !player.contains(chip)) {
      chip = document.getElementById('dubler-chip') || document.createElement('div');
      chip.id = 'dubler-chip';
      chip.setAttribute('data-dubler-state', 'off');
      player.appendChild(chip);
    }
  }

  // ---------------------------------------------------------------- generic player (Yahoo Finance & co.)
  // The Yahoo player is shaka in an open shadow root (<video id="shaka-player">), with no YouTube-like control bar.
  // We keep a fixed overlay (RU button + chip) over the video's bounding box.
  let overlay = null;
  let lastScan = 0;
  let scanned = null;

  function deepVideos(root, out) {
    for (const v of root.querySelectorAll('video')) out.push(v);
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot) deepVideos(el.shadowRoot, out);
    return out;
  }
  function isAdVideo(v) {
    return v.title === 'Advertisement' || !!v.closest('.shaka-client-side-ad-container');
  }
  function usable(v) {
    if (!v || !v.isConnected || isAdVideo(v)) return false;
    const r = v.getBoundingClientRect();
    return r.width >= 160 && r.height >= 90;
  }
  function findMainVideo() {
    const now = Date.now();
    if (scanned && usable(scanned) && now - lastScan < 1000) return scanned;
    lastScan = now;
    let best = null;
    let bestScore = -1;
    for (const v of deepVideos(document, [])) {
      if (!usable(v)) continue;
      const r = v.getBoundingClientRect();
      const visible = r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth;
      const score = r.width * r.height * (visible ? 4 : 1) * (v.paused ? 1 : 2) * (v.id === 'shaka-player' ? 2 : 1);
      if (score > bestScore) { best = v; bestScore = score; }
    }
    scanned = best;
    return best;
  }

  let staticIdCache = { href: null, id: null };
  function staticContentId() {
    // /video/*.html pages embed their own content uuid as "contentId" (before the player's first beacon)
    if (!/^\/video\//.test(location.pathname)) return null;
    if (staticIdCache.href !== location.href) {
      let id = null;
      for (const sc of document.querySelectorAll('script:not([src])')) {
        const m = sc.textContent.match(/"contentId"\s*:\s*"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"/);
        if (m) { id = m[1]; break; }
      }
      staticIdCache = { href: location.href, id };
    }
    return staticIdCache.id;
  }
  // Links to videos carry the target uuid in their analytics attribute (data-ylk="…;g:<uuid>;…"). Remember the uuid
  // of every clicked video link by its URL: after an SPA navigation the player does not always report the new video
  // (seen when the same video had been watched before in this browser session).
  const linkUuids = new Map(); // normalized href → uuid
  const normHref = (h) => { try { const u = new URL(h, location.href); return u.origin + u.pathname; } catch (_) { return ''; } };
  document.addEventListener('click', (e) => {
    const a = e.target && e.target.closest && e.target.closest('a[href]');
    if (!a) return;
    const holder = a.matches('[data-ylk*="g:"]') ? a : a.querySelector('[data-ylk*="g:"]') || a.closest('[data-ylk*="g:"]');
    const m = holder && holder.getAttribute('data-ylk').match(/(?:^|;)g:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/);
    if (m) linkUuids.set(normHref(a.href), m[1]);
  }, true);

  function genericVideoId() {
    // Candidates, in fallback order (signals from yahoo-main.js in the MAIN world):
    //   1. uuid of the player's latest beacon sent on the current URL      (data-dubler-vid)
    //   2. uuid of the video link the user clicked to reach this URL       (data-ylk g:)
    //   3. uuid of the player's latest asset request on the current URL     (data-dubler-asset)
    //   4. the latest beacon uuid from any URL, 5. the page's own "contentId" (/video/*.html, initial HTML)
    // If the player's metadata told us durations, the candidate whose duration matches the <video> wins.
    const root = document.documentElement;
    const href = location.href;
    const ok = (x) => (x && C.YAHOO_ID_RE.test(x) ? x : null);
    const beacon = ok(root.getAttribute('data-dubler-vid'));
    const beaconFresh = beacon && root.getAttribute('data-dubler-vid-href') === href ? beacon : null;
    const asset = ok(root.getAttribute('data-dubler-asset'));
    const assetFresh = asset && root.getAttribute('data-dubler-asset-href') === href ? asset : null;
    const cands = [beaconFresh, ok(linkUuids.get(normHref(href))), assetFresh, beacon, ok(staticContentId())]
      .filter((x, i, a) => x && a.indexOf(x) === i);
    if (!cands.length) return null;
    const pick = S.pickByDuration(cands, durationsMap(), video ? video.duration : NaN);
    if (pick) return pick;
    // metadata not loaded yet: don't flip-flop between candidates while the element is (re)loading
    if (video && video.readyState < 1 && st.videoId && cands.includes(st.videoId)) return st.videoId;
    return cands[0];
  }
  let durCache = { raw: null, map: {} };
  function durationsMap() {
    const raw = document.documentElement.getAttribute('data-dubler-durations');
    if (raw !== durCache.raw) {
      let map = {};
      try { map = JSON.parse(raw || '{}') || {}; } catch (_) { map = {}; }
      durCache = { raw, map };
    }
    return durCache.map;
  }
  function genericIsAd(v) {
    if (!v) return false;
    const root = v.getRootNode();
    const box = root.querySelector && root.querySelector('.shaka-client-side-ad-container');
    if (box && !box.classList.contains('shaka-hidden')) return true;
    for (const a of root.querySelectorAll ? root.querySelectorAll('video[title="Advertisement"]') : []) {
      const r = a.getBoundingClientRect();
      if (!a.paused && r.width > 0 && r.height > 0) return true;
    }
    return false;
  }
  function mountOverlay(v) {
    ensureStyle();
    if (!overlay || !overlay.isConnected) {
      overlay = document.getElementById('dubler-overlay') || document.createElement('div');
      overlay.id = 'dubler-overlay';
      (document.body || document.documentElement).appendChild(overlay);
    }
    if (!btn || !overlay.contains(btn)) {
      btn = makeButton('dubler-btn');
      overlay.appendChild(btn);
    }
    if (!chip || !overlay.contains(chip)) {
      chip = document.createElement('div');
      chip.id = 'dubler-chip';
      chip.setAttribute('data-dubler-state', 'off');
      overlay.appendChild(chip);
    }
    placeOverlay(v);
  }
  function placeOverlay(v) {
    if (!overlay) return;
    if (!v || !v.isConnected) {
      overlay.style.display = 'none';
      return;
    }
    const r = v.getBoundingClientRect();
    Object.assign(overlay.style, { display: 'block', left: `${r.left}px`, top: `${r.top}px`, width: `${r.width}px`, height: `${r.height}px` });
  }
  const reposition = () => placeOverlay(video);
  window.addEventListener('scroll', reposition, { passive: true, capture: true });
  window.addEventListener('resize', reposition, { passive: true });

  const SITES = {
    youtube: {
      source: 'youtube',
      stickyEnabled: false,
      player: () => document.querySelector('#movie_player'),
      video: (p) => p.querySelector('video.html5-main-video'),
      videoId: youtubeVideoId,
      urlOk: (l) => l.protocol === 'https:' && /(^|\.)youtube\.com$/.test(l.hostname),
      isAd: (p) => p.classList.contains('ad-showing'),
      mountUi: ensureUi,
    },
    generic: {
      source: 'yahoo',
      stickyEnabled: true,
      player: findMainVideo, // the "player" is the main <video> itself
      video: (v) => v,
      videoId: genericVideoId,
      urlOk: (l) => l.protocol === 'https:' && /(^|\.)yahoo\.com$/.test(l.hostname),
      isAd: genericIsAd,
      mountUi: (v) => mountOverlay(v),
    },
  };
  const IS_YOUTUBE = /(^|\.)youtube\.com$/.test(location.hostname);
  function site() {
    return IS_YOUTUBE || document.querySelector('#movie_player') ? SITES.youtube : SITES.generic;
  }

  function uiState() {
    if (!st.enabled) return 'off';
    if (st.inAd) return 'ad';
    if (hasError()) return 'error';
    if (st.pausedByUs) return 'waiting';
    if (!st.job) return 'ingest';
    if (video && video.paused) return 'paused';
    return 'playing';
  }

  function chipText(state) {
    if (state === 'ad') return DublerCommon.tr('реклама — дубляж на паузе', 'ad — dub paused');
    if (state === 'error') return st.lastError ? DublerCommon.tr(`ошибка: ${st.lastError}`, `error: ${st.lastError}`) : S.statusText(st.ingest, st.job);
    let text = S.statusText(st.ingest, st.job);
    if (state === 'waiting') text = DublerCommon.tr(`Готовлю дубляж… ${text}`, `Preparing the dub… ${text}`);
    if (ctx && ctx.state !== 'running' && st.enabled) text += DublerCommon.tr(' · кликните по видео для звука', ' · click the video for sound');
    return text;
  }

  function setAttr(el, name, value) {
    if (el.getAttribute(name) !== value) el.setAttribute(name, value);
  }

  function render() {
    if (btn) setAttr(btn, 'aria-pressed', String(st.enabled));
    if (!chip) return;
    const state = uiState();
    setAttr(chip, 'data-dubler-state', state);
    const text = state === 'off' ? '' : chipText(state);
    if (chip.textContent !== text) chip.textContent = text;
    // debug telemetry (read by e2e tests)
    let active = 0;
    for (const sc of st.scheduled.values()) if (sc.src && !sc.ended) active++;
    setAttr(chip, 'data-dubler-video', st.videoId || '');
    setAttr(chip, 'data-dubler-job', st.jobId || '');
    setAttr(chip, 'data-dubler-ready-until', String(st.job ? st.job.ready_until || 0 : 0));
    setAttr(chip, 'data-dubler-active', String(active));
    setAttr(chip, 'data-dubler-decoded', String(st.decoded.size));
    setAttr(chip, 'data-dubler-reschedules', String(st.reschedules));
    setAttr(chip, 'data-dubler-ctx', ctx ? ctx.state : 'none');
    setAttr(chip, 'data-dubler-ducked', String(duck.ducked));
    setAttr(chip, 'data-dubler-scheduled', st.lastScheduled ? JSON.stringify(st.lastScheduled) : '');
    setAttr(chip, 'data-dubler-started', JSON.stringify(st.startedLog.slice(-20)));
  }

  // ---------------------------------------------------------------- boot
  document.addEventListener('yt-navigate-finish', () => checkVideoId());
  window.addEventListener('pagehide', () => { stopAll(); restoreVolume(); });
  tickTimer = setInterval(tick, TICK_MS);
  tick();
})();
