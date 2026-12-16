// dubler — pure scheduling logic (no DOM, no chrome.*).
// Loaded as a classic content script (defines globalThis.DublerScheduler) and by node tests (module.exports).
(function (root) {
  'use strict';

  // English or Russian, by the browser language; globalThis.DUBLER_LANG = 'ru'|'en' overrides it.
  // Without chrome.* (node unit tests) the texts are Russian, as the tests expect.
  function lang() {
    if (root.DUBLER_LANG === 'ru' || root.DUBLER_LANG === 'en') return root.DUBLER_LANG;
    if (typeof chrome === 'undefined') return 'ru';
    try {
      // the browser's preferred language (Settings → Languages), then its UI language
      const l = (typeof navigator !== 'undefined' && navigator.language) ||
        (chrome.i18n && chrome.i18n.getUILanguage && chrome.i18n.getUILanguage()) || 'en';
      return /^ru/i.test(l) ? 'ru' : 'en';
    } catch (_) { return 'en'; }
  }
  const tr = (ru, en) => (lang() === 'ru' ? ru : en);

  const DEFAULTS = {
    minRemaining: 0.3,     // don't start a clip with less than this many seconds left
    driftTolerance: 0.15,  // reschedule when a scheduled clip is off by more than this (video seconds)
    horizon: 8,            // schedule AudioBufferSourceNodes this far ahead (video seconds)
    prefetchCount: 5,      // decode at most this many upcoming clips ...
    prefetchSeconds: 30,   // ... or this far ahead, whichever is larger in coverage
    waitLead: 1.0,         // "wait" mode: pause when coverage is less than this ahead of currentTime
    resumeLead: 10,        // "wait" mode: resume when ready_until > currentTime + this
    endEpsilon: 0.5,       // treat ready_until within this of duration as complete
  };

  function isPlayable(seg) {
    return !!seg && seg.status === 'ready' && !!seg.audio;
  }

  // Duration of the clip in seconds of buffer time; prefers the decoded buffer's real duration.
  function clipDuration(seg, decodedDur) {
    if (typeof decodedDur === 'number' && decodedDur > 0) return decodedDur;
    if (typeof seg.audio_dur === 'number' && seg.audio_dur > 0) return seg.audio_dur;
    return Math.max(0, (seg.end || seg.start) - seg.start);
  }

  // Where/when to start a clip so that its sample at buffer offset 0 coincides with video time seg.start.
  //   ctxNow: AudioContext.currentTime, t: video.currentTime, rate: video.playbackRate.
  // Returns {action:'play', when, offset, duration, atVideoTime} or {action:'skip', reason}.
  function computeStart(seg, t, rate, ctxNow, dur, opts) {
    const o = Object.assign({}, DEFAULTS, opts);
    rate = rate > 0 ? rate : 1;
    if (seg.start >= t) {
      return { action: 'play', when: ctxNow + (seg.start - t) / rate, offset: 0, duration: dur, atVideoTime: seg.start };
    }
    const offset = t - seg.start; // buffer plays at `rate`, video advances at `rate`: offsets match 1:1
    const left = dur - offset;
    if (left < o.minRemaining) return { action: 'skip', reason: left <= 0 ? 'past' : 'too-short' };
    return { action: 'play', when: ctxNow, offset, duration: dur, atVideoTime: t };
  }

  // Signed drift of a scheduled clip in video seconds: >0 means audio is behind the video.
  //   sched: {start (seg.start), when, offset, rate} as recorded when the source was started.
  function drift(sched, ctxNow, t) {
    const bufPos = sched.offset + (ctxNow - sched.when) * sched.rate;
    return (t - sched.start) - bufPos;
  }

  function needsReschedule(sched, ctxNow, t, rate, opts) {
    const o = Object.assign({}, DEFAULTS, opts);
    if (Math.abs((rate || 1) - sched.rate) > 1e-6) return true;
    return Math.abs(drift(sched, ctxNow, t)) > o.driftTolerance;
  }

  // Segments (sorted by start) that should have a source node now: playable, still audible at t, within horizon.
  function toSchedule(segments, t, durOf, opts) {
    const o = Object.assign({}, DEFAULTS, opts);
    const out = [];
    for (const s of segments) {
      if (!isPlayable(s)) continue;
      if (s.start > t + o.horizon) continue;
      const d = clipDuration(s, durOf ? durOf(s) : undefined);
      if (s.start + d - t < o.minRemaining) continue;
      out.push(s);
    }
    return out.sort((a, b) => a.start - b.start);
  }

  // Segments to decode next: everything audible at t, then upcoming ones — up to prefetchCount clips,
  // but always everything starting within prefetchSeconds ... capped at 2*prefetchCount to bound memory.
  function toPrefetch(segments, t, opts) {
    const o = Object.assign({}, DEFAULTS, opts);
    const cand = segments
      .filter((s) => isPlayable(s) && s.start + clipDuration(s) > t)
      .sort((a, b) => a.start - b.start);
    const out = [];
    for (const s of cand) {
      if (out.length < o.prefetchCount || (s.start <= t + o.prefetchSeconds && out.length < 2 * o.prefetchCount)) out.push(s);
      else break;
    }
    return out;
  }

  // Segments that must be decoded before playback at t can proceed in "wait" mode (playable clips covering
  // [t, t+lookahead]).
  function neededNow(segments, t, lookahead) {
    const la = typeof lookahead === 'number' ? lookahead : 1.0;
    return segments.filter((s) => isPlayable(s) && s.start <= t + la && s.start + clipDuration(s) > t + 0.05);
  }

  function isComplete(job, opts) {
    const o = Object.assign({}, DEFAULTS, opts);
    if (!job) return false;
    if (job.status === 'done') return true;
    return typeof job.duration === 'number' && job.duration > 0 && (job.ready_until || 0) >= job.duration - o.endEpsilon;
  }

  // ready_until is contiguous from 0, so after a forward seek it can stay behind t for a long time even though the
  // focus hint made the server synthesize around t. While synthesizing with ASR done (list complete) we also count the
  // run of non-pending segments starting at t. Returns max(job.ready_until, local coverage).
  function effectiveReadyUntil(job, sorted, t) {
    const ru = (job && job.ready_until) || 0;
    if (!job || job.status !== 'synthesizing' || ru >= t || !sorted || !sorted.length) return ru;
    // segments stream in during ASR: the list is complete only once ASR has finished
    if (!job.progress || !(job.progress.asr >= 1)) return ru;
    let local = t;
    for (const s of sorted) {
      if (s.end <= t) continue;
      // coverage runs up to the first pending clip (gaps without speech count as covered)
      if (s.status === 'pending') return Math.max(ru, local, s.start);
      local = Math.max(local, s.end);
    }
    return Math.max(ru, typeof job.duration === 'number' && job.duration > 0 ? job.duration : local);
  }

  // Generic players: among candidate ids (fallback order), the first whose known duration matches the <video>.
  //   durations: {id: {d: seconds, live: bool}}, videoDur: video.duration (NaN while loading, Infinity for live).
  // Returns null when nothing can be decided from durations.
  function pickByDuration(cands, durations, videoDur, tol) {
    tol = typeof tol === 'number' ? tol : 1.5;
    const known = cands.filter((c) => durations && durations[c]);
    if (!known.length) return null;
    if (videoDur === Infinity) return known.find((c) => durations[c].live) || null;
    if (!(videoDur > 0) || !isFinite(videoDur)) return null;
    return known.find((c) => !durations[c].live && Math.abs(durations[c].d - videoDur) <= tol) || null;
  }

  // Buffer-dry policy. Returns 'pause' | 'resume' | 'none'.
  //   st: {mode:'wait'|'skip', t, paused (video.paused), pausedByUs, job, allDecoded (neededNow decoded)}
  function bufferDecision(st, opts) {
    const o = Object.assign({}, DEFAULTS, opts);
    if (st.mode !== 'wait' || !st.job || st.job.status === 'error') {
      return st.pausedByUs ? 'resume' : 'none';
    }
    const complete = isComplete(st.job, o);
    const ru = st.job.ready_until || 0;
    const covered = complete || ru >= st.t + o.waitLead;
    if (st.pausedByUs) {
      const enough = complete || ru > st.t + o.resumeLead;
      return enough && st.allDecoded ? 'resume' : 'none';
    }
    if (st.paused) return 'none';
    if (!covered || !st.allDecoded) return 'pause';
    return 'none';
  }

  // Key to detect a changed segment between manifest revisions (drop stale decoded audio).
  function segKey(s) {
    return [s.status, s.audio, s.start, s.end, s.audio_dur, s.rate].join('|');
  }

  // Merge manifest segments into a Map(id → seg). Returns ids whose content changed.
  function mergeSegments(map, segments) {
    const changed = [];
    for (const s of segments || []) {
      const prev = map.get(s.id);
      if (!prev || segKey(prev) !== segKey(s)) {
        if (prev) changed.push(s.id);
        map.set(s.id, s);
      }
    }
    return changed;
  }

  function fmtTime(sec) {
    sec = Math.max(0, Math.floor(sec || 0));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const mm = String(m).padStart(h ? 2 : 2, '0'), ss = String(s).padStart(2, '0');
    return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
  }

  const pct = (x) => `${Math.round(Math.max(0, Math.min(1, x || 0)) * 100)}%`;

  // Status chip text (Russian) from ingest + job state.
  function statusText(ingest, job) {
    if (job) {
      if (job.status === 'error') return tr(`ошибка: ${job.error || 'сервер'}`, `error: ${job.error || 'server'}`);
      if (isComplete(job)) return tr('дубляж готов', 'dub ready');
      const p = job.progress || {};
      const ru = job.ready_until || 0;
      const tail = ru > 0 ? tr(` · готово до ${fmtTime(ru)}`, ` · ready to ${fmtTime(ru)}`) : '';
      switch (job.status) {
        case 'queued': return tr('в очереди', 'queued');
        case 'asr': return tr(`распознаю ${pct(p.asr)}`, `recognizing ${pct(p.asr)}`);
        case 'translating': return tr(`перевожу ${pct(p.mt)}`, `translating ${pct(p.mt)}`) + tail;
        case 'synthesizing': return tr(`озвучиваю ${pct(p.tts)}`, `voicing ${pct(p.tts)}`) + tail;
        default: return tr(`готово до ${fmtTime(ru)}`, `ready to ${fmtTime(ru)}`);
      }
    }
    if (ingest) {
      switch (ingest.state) {
        case 'checking': return tr('проверяю…', 'checking…');
        case 'downloading': return tr(`скачиваю ${pct(ingest.progress)}`, `downloading ${pct(ingest.progress)}`);
        case 'uploading': return tr('отправляю на сервер…', 'sending to the server…');
        case 'done': return tr('в очереди', 'queued');
        case 'error': return tr(`ошибка: ${ingest.error || 'helper'}`, `error: ${ingest.error || 'helper'}`);
      }
    }
    return tr('запускаю…', 'starting…');
  }

  const api = {
    DEFAULTS, isPlayable, clipDuration, computeStart, drift, needsReschedule, toSchedule, toPrefetch,
    neededNow, isComplete, effectiveReadyUntil, pickByDuration, bufferDecision, segKey, mergeSegments, fmtTime, statusText,
  };
  root.DublerScheduler = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
