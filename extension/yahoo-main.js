// dubler — MAIN-world hook for Yahoo Finance (runs at document_start, before the page's player).
// The Yahoo player ("evplayer", shaka) reports every playback event to bats.video.yahoo.com via navigator.sendBeacon
// with `vid=<content uuid>` of the video that is currently loaded — including autoplay-next and inline-player switches.
// We observe those beacons (no data is changed or blocked) and publish the uuid on <html data-dubler-vid>, which the
// isolated-world content script reads. Nothing is sent anywhere by this script.
(() => {
  'use strict';
  if (window.__dublerYahooHook) return;
  window.__dublerYahooHook = true;
  const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
  const root = document.documentElement;

  // `v_api` beacons log API calls (e.g. the live channel's periodic stream refresh after an inline switch), not the
  // video on screen → ignored. The player's asset request for the video it loads (…/evp/asset?rssId=<uuid>) is a
  // second signal, used when beacons are late or missing.
  const IGNORED_EVTS = new Set(['v_api']);
  function publish(vid, how) {
    if (root.getAttribute('data-dubler-vid') !== vid) root.setAttribute('data-dubler-vid', vid);
    root.setAttribute('data-dubler-vid-evt', how);
    root.setAttribute('data-dubler-vid-href', location.href); // lets the content script spot SPA navigations since
  }
  function inspect(url) {
    try {
      const u = new URL(String(url), location.href);
      if (u.hostname === 'bats.video.yahoo.com') {
        const vid = (u.searchParams.get('vid') || '').toLowerCase();
        const evt = u.searchParams.get('evt') || '';
        if (UUID.test(vid) && !IGNORED_EVTS.has(evt)) publish(vid, evt);
      } else if (u.hostname === 'tb.pbs.yahoo.com' && u.pathname.endsWith('/evp/asset')) {
        const vid = (u.searchParams.get('rssId') || '').toLowerCase();
        if (UUID.test(vid)) {
          root.setAttribute('data-dubler-asset', vid);
          root.setAttribute('data-dubler-asset-href', location.href);
        }
      }
    } catch (_) { /* never break the page */ }
  }

  // The player's own metadata responses (…/sapi/streams/<uuid>[,<uuid>…]) give duration + live flag per uuid. The
  // content script uses them to pick, among candidate uuids, the one whose duration matches the playing <video>
  // (beacons can lag behind an inline switch and still carry the previous uuid).
  const durations = {};
  function recordStreams(json) {
    try {
      const objs = (((json || {}).query || {}).results || {}).mediaObj || [];
      for (const o of objs) {
        const id = String(o.id || '').toLowerCase();
        if (!UUID.test(id)) continue;
        const meta = o.meta || {};
        const live = !!(meta.uplynk_live || meta.live_with_ads || (o.streams || []).some((x) => x && x.live));
        durations[id] = { d: Number(meta.duration) || 0, live };
      }
      const keys = Object.keys(durations);
      for (const k of keys.slice(0, Math.max(0, keys.length - 60))) delete durations[k];
      root.setAttribute('data-dubler-durations', JSON.stringify(durations));
    } catch (_) { /* ignore */ }
  }
  const isStreams = (url) => {
    try { const u = new URL(String(url), location.href); return u.hostname === 'video-api.yql.yahoo.com' && u.pathname.includes('/sapi/streams/'); } catch (_) { return false; }
  };

  const nav = window.navigator;
  if (nav && typeof nav.sendBeacon === 'function') {
    const orig = nav.sendBeacon;
    nav.sendBeacon = function (url, data) {
      inspect(url);
      return orig.call(this, url, data);
    };
  }
  if (typeof window.fetch === 'function') {
    const origFetch = window.fetch;
    window.fetch = function (input, init) {
      const url = input && typeof input === 'object' && 'url' in input ? input.url : input;
      inspect(url);
      const res = origFetch.apply(this, arguments);
      if (isStreams(url)) {
        res.then((r) => r.clone().json()).then(recordStreams, () => {});
      }
      return res;
    };
  }
  const origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    inspect(url);
    if (isStreams(url)) {
      this.addEventListener('load', function () {
        try { recordStreams(JSON.parse(this.responseText)); } catch (_) { /* ignore */ }
      });
    }
    return origOpen.apply(this, arguments);
  };
})();
