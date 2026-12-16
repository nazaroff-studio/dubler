// dubler — MV3 service worker. The ONLY place that does network I/O (to the local helper).
// Stateless between wake-ups except chrome.storage.session (per-video job ids / last status).
'use strict';
importScripts('common.js');
const C = self.DublerCommon;

async function getSettings() {
  const r = await chrome.storage.local.get(C.SETTINGS_KEY);
  return C.sanitizeSettings(r[C.SETTINGS_KEY]);
}

const vkey = (videoId) => `video:${videoId}`;
async function getVideoState(videoId) {
  const r = await chrome.storage.session.get(vkey(videoId));
  return r[vkey(videoId)] || {};
}
async function setVideoState(videoId, patch) {
  const cur = await getVideoState(videoId);
  const next = Object.assign(cur, patch, { updated: Date.now() });
  await chrome.storage.session.set({ [vkey(videoId)]: next });
  return next;
}

async function fetchJson(url, init) {
  const r = await fetch(url, Object.assign({ cache: 'no-store' }, init));
  let body = null;
  try {
    body = await r.json();
  } catch (_) { /* non-JSON */ }
  return { status: r.status, ok: r.ok, body };
}

function bytesToBase64(buf) {
  const bytes = new Uint8Array(buf);
  let s = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }
  return btoa(s);
}

async function badge(tabId, text, color) {
  if (tabId == null) return;
  try {
    await chrome.action.setBadgeText({ tabId, text: text || '' });
    if (color) await chrome.action.setBadgeBackgroundColor({ tabId, color });
  } catch (_) { /* tab gone */ }
}

function badgeFor(res) {
  const j = res.manifest;
  if (res.error || (j && j.status === 'error') || (res.ingest && res.ingest.state === 'error')) return ['!', '#c62828'];
  if (j) {
    if (j.status === 'done') return ['RU', '#2e7d32'];
    const p = j.progress || {};
    const x = j.status === 'synthesizing' ? p.tts : j.status === 'translating' ? p.mt : p.asr;
    return [`${Math.round((x || 0) * 100)}%`, '#1565c0'];
  }
  if (res.ingest && res.ingest.state === 'downloading') return ['↓', '#6a1b9a'];
  return ['…', '#555'];
}

// ---- message handlers -----------------------------------------------------------------

async function startDub({ videoId, url, force, source }) {
  if (!C.ID_RE.test(String(videoId))) return { error: 'bad video id' };
  if (source !== 'youtube' && source !== 'yahoo') source = C.YAHOO_ID_RE.test(String(videoId)) ? 'yahoo' : 'youtube';
  const s = await getSettings();
  const r = await fetchJson(`${s.helperUrl}/helper/dub`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ video_id: videoId, url, force: !!force, source }),
  });
  if (!r.ok) return { error: (r.body && r.body.error) || `helper HTTP ${r.status}` };
  await setVideoState(videoId, { ingest: r.body, job_id: r.body.job_id || null });
  return { ingest: r.body };
}

async function poll({ videoId, sinceRev, knownJobId }) {
  if (!C.ID_RE.test(String(videoId))) return { error: 'bad video id' };
  const s = await getSettings();
  const st = await getVideoState(videoId);
  let ingest = st.ingest || null;
  let jobId = st.job_id || null;
  if (!jobId) {
    const r = await fetchJson(`${s.helperUrl}/helper/ingest/${videoId}`);
    if (r.status === 404) return { unknown: true }; // helper restarted / never started → caller re-starts
    if (!r.ok) return { error: `helper HTTP ${r.status}` };
    ingest = r.body;
    jobId = ingest.job_id || null;
    await setVideoState(videoId, { ingest, job_id: jobId });
    if (!jobId) return { ingest };
  }
  // since_rev only makes sense for the job the caller already has segments of
  const q = knownJobId === jobId && Number.isInteger(sinceRev) && sinceRev >= 0 ? `?since_rev=${sinceRev}` : '';
  const r = await fetchJson(`${s.helperUrl}/api/jobs/${encodeURIComponent(jobId)}/manifest${q}`);
  if (r.status === 404) {
    await setVideoState(videoId, { job_id: null, ingest: null });
    return { unknown: true }; // job deleted on the server → re-ingest
  }
  if (!r.ok) return { ingest, error: `server HTTP ${r.status}` };
  const m = r.body || {};
  await setVideoState(videoId, { status: m.status, ready_until: m.ready_until, rev: m.rev });
  return { ingest, jobId, manifest: m };
}

async function clip({ jobId, audio }) {
  const s = await getSettings();
  const url = C.clipUrl(s.helperUrl, jobId, audio);
  if (!url) return { error: 'rejected clip url' };
  const r = await fetch(url, { cache: 'no-store' }); // re-synthesized clips may reuse the same path
  if (!r.ok) return { error: `clip HTTP ${r.status}` };
  const buf = await r.arrayBuffer();
  if (buf.byteLength > 20 * 1024 * 1024) return { error: 'clip too large' };
  return { b64: bytesToBase64(buf) };
}

async function focus({ jobId, t }) {
  if (!C.JOB_ID_RE.test(String(jobId)) || typeof t !== 'number' || !isFinite(t)) return { error: 'bad args' };
  const s = await getSettings();
  const r = await fetchJson(`${s.helperUrl}/api/jobs/${encodeURIComponent(jobId)}/focus`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ t }),
  });
  return { ok: r.ok };
}

async function health() {
  const s = await getSettings();
  try {
    const r = await fetchJson(`${s.helperUrl}/helper/health`);
    return r.ok ? r.body : { ok: false, error: `HTTP ${r.status}` };
  } catch (e) {
    return { ok: false, error: String(e && e.message || e) };
  }
}

const HANDLERS = { 'dub:start': startDub, 'dub:poll': poll, 'dub:clip': clip, 'dub:focus': focus, 'helper:health': health };

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  const h = msg && HANDLERS[msg.type];
  if (!h) return false;
  // only our own extension pages / content scripts can reach onMessage (no externally_connectable)
  const tabId = sender.tab && sender.tab.id;
  h(msg)
    .then(async (res) => {
      if (msg.type === 'dub:poll' || msg.type === 'dub:start') {
        const [text, color] = badgeFor(res);
        await badge(tabId, text, color);
      }
      sendResponse(res);
    })
    .catch(async (e) => {
      const err = String((e && e.message) || e);
      if (msg.type === 'dub:poll' || msg.type === 'dub:start') await badge(tabId, '!', '#c62828');
      sendResponse({ error: /Failed to fetch|NetworkError/i.test(err) ? DublerCommon.tr('helper недоступен', 'helper unreachable') : err });
    });
  return true; // async response
});

chrome.runtime.onMessage.addListener((msg, sender) => {
  if (msg && msg.type === 'dub:badge-clear' && sender.tab) badge(sender.tab.id, '');
});

chrome.storage.session.setAccessLevel && chrome.storage.session.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' });
