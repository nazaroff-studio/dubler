// dubler — shared settings + URL helpers (service worker via importScripts, popup, content script, node tests).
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

  const SETTINGS_KEY = 'settings';
  const DEFAULT_SETTINGS = {
    helperUrl: 'http://127.0.0.1:8790',
    duck: 0.2,        // original volume multiplier while the dub plays (0..1)
    dubVolume: 1.0,   // WebAudio gain for the dub (0..1.5)
    bufferMode: 'wait', // 'wait' | 'skip'
    autoDub: false,
  };

  const clamp = (x, lo, hi, d) => (typeof x === 'number' && isFinite(x) ? Math.min(hi, Math.max(lo, x)) : d);

  // Helper base must be a plain http URL on loopback; returns normalized origin or null.
  function normalizeHelperUrl(u) {
    try {
      const url = new URL(String(u));
      if (url.protocol !== 'http:') return null;
      if (!['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)) return null;
      if (url.username || url.password) return null;
      return url.origin;
    } catch (_) {
      return null;
    }
  }

  function sanitizeSettings(s) {
    s = Object.assign({}, DEFAULT_SETTINGS, s || {});
    return {
      helperUrl: normalizeHelperUrl(s.helperUrl) || DEFAULT_SETTINGS.helperUrl,
      duck: clamp(Number(s.duck), 0, 1, DEFAULT_SETTINGS.duck),
      dubVolume: clamp(Number(s.dubVolume), 0, 1.5, DEFAULT_SETTINGS.dubVolume),
      bufferMode: s.bufferMode === 'skip' ? 'skip' : 'wait',
      autoDub: !!s.autoDub,
    };
  }

  const JOB_ID_RE = /^[A-Za-z0-9_.-]{1,128}$/;
  const VIDEO_ID_RE = /^[A-Za-z0-9_-]{11}$/; // YouTube
  const YAHOO_ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/; // Yahoo content uuid
  const ID_RE = /^[A-Za-z0-9_-]{6,64}$/; // anything the server accepts

  // Build the absolute clip URL for a manifest `audio` path and verify it stays under
  // `${base}/api/jobs/${jobId}/`. Returns the URL string or null.
  function clipUrl(base, jobId, audio) {
    const origin = normalizeHelperUrl(base);
    if (!origin || !JOB_ID_RE.test(String(jobId)) || typeof audio !== 'string' || !audio) return null;
    const prefix = `${origin}/api/jobs/${jobId}/`;
    let url;
    try {
      url = new URL(audio, prefix);
    } catch (_) {
      return null;
    }
    if (url.origin !== origin) return null;
    const full = url.origin + url.pathname;
    if (!full.startsWith(prefix) || url.pathname.includes('..') || url.search || url.hash) return null;
    return full;
  }

  const api = { tr, lang, SETTINGS_KEY, DEFAULT_SETTINGS, normalizeHelperUrl, sanitizeSettings, clipUrl, JOB_ID_RE, VIDEO_ID_RE, YAHOO_ID_RE, ID_RE };
  root.DublerCommon = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
