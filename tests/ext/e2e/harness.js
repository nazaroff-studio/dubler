// e2e harness: generated media, a mock YouTube page + mock dubler server (one node http server),
// the REAL Python helper (--no-tunnel → mock server), and a test copy of the extension.
'use strict';
const http = require('node:http');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const net = require('node:net');
const { execFileSync, spawn } = require('node:child_process');

const ROOT = path.resolve(__dirname, '../../..');
const GEN = path.resolve(__dirname, '../.gen');
const FFMPEG = fs.existsSync('/opt/homebrew/bin/ffmpeg') ? '/opt/homebrew/bin/ffmpeg' : 'ffmpeg';

const SEG_DUR = 2.0;
const VIDEO_DUR = 60;
// a clip every 5 s: starts at 2, 7, 12, ... 57
const SEG_STARTS = Array.from({ length: 12 }, (_, i) => 2 + 5 * i);

function genMedia() {
  fs.mkdirSync(GEN, { recursive: true });
  const mp4 = path.join(GEN, 'test.mp4');
  if (!fs.existsSync(mp4)) {
    execFileSync(FFMPEG, ['-v', 'error', '-y',
      '-f', 'lavfi', '-i', `testsrc=size=320x180:rate=15:duration=${VIDEO_DUR}`,
      '-f', 'lavfi', '-i', `anullsrc=r=48000:cl=stereo`,
      '-t', String(VIDEO_DUR), '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-g', '15',
      '-c:a', 'aac', '-b:a', '32k', '-movflags', '+faststart', '-shortest', mp4]);
  }
  const clip = path.join(GEN, 'tone.ogg');
  if (!fs.existsSync(clip)) {
    execFileSync(FFMPEG, ['-v', 'error', '-y', '-f', 'lavfi', '-i', `sine=frequency=660:duration=${SEG_DUR}`,
      '-ac', '1', '-ar', '48000', '-c:a', 'libopus', '-b:a', '32k', clip]);
  }
  return { mp4, clip };
}

function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.listen(0, '127.0.0.1', () => {
      const { port } = s.address();
      s.close(() => resolve(port));
    });
    s.on('error', reject);
  });
}

const FIXTURE_HTML = `<!doctype html><html><head><meta charset="utf-8"><title>fake youtube</title></head>
<body style="margin:0;background:#111">
<div id="movie_player" class="html5-video-player" style="position:relative;width:640px;height:360px">
  <div class="html5-video-container">
    <video class="video-stream html5-main-video" src="/media/test.mp4" preload="auto" playsinline style="width:640px;height:360px"></video>
  </div>
  <div class="ytp-chrome-bottom" style="position:absolute;bottom:0;right:0;height:40px">
    <div class="ytp-right-controls"><button class="ytp-button ytp-settings-button">⚙</button></div>
  </div>
</div>
</body></html>`;

// Mimics finance.yahoo.com/video/*.html: shaka <video id="shaka-player"> inside an open shadow root (no control bar),
// a hidden IMA ad container, a "contentId" in inline JSON and analytics beacons to bats.video.yahoo.com with vid=<uuid>
// (intercepted by the test; window.__yf.switchTo(uuid) simulates autoplay-next).
const YAHOO_HTML = (uuid, beacons, live) => `<!doctype html><html><head><meta charset="utf-8"><title>fake yahoo finance</title>
<script>window.__INITIAL={"article":{"contentId":"${uuid}","type":"video"}}</script></head>
<body style="margin:0;background:#fff">
<div style="height:120px">header</div>
<section data-testid="video-player" style="width:640px;height:360px;margin-left:40px"><div class="evp-player" style="width:100%;height:100%"></div></section>
<script>
  const host = document.querySelector('.evp-player');
  const sr = host.attachShadow({ mode: 'open' });
  sr.innerHTML = '<div class="shaka-video-container" style="position:relative;width:100%;height:100%">' +
    '<video id="shaka-player" class="shaka-video" src="/media/test.mp4" preload="auto" playsinline style="width:100%;height:100%;background:#000"></video>' +
    '<div class="shaka-client-side-ad-container shaka-hidden"><div><div><video title="Advertisement" playsinline></video></div></div></div></div>';
  const beacon = (evt, vid) => navigator.sendBeacon('https://bats.video.yahoo.com/p?_V=test&evt=' + evt + '&vid=' + vid + '&cont=1');
  window.__yf = {
    vid: '${uuid}',
    beacon,
    switchTo(vid) { this.vid = vid; const v = sr.querySelector('#shaka-player'); v.src = '/media/test.mp4?v=' + vid; beacon('content_update', vid); v.play(); },
    ad(on) { sr.querySelector('.shaka-client-side-ad-container').classList.toggle('shaka-hidden', !on); },
  };
  ${beacons ? "setTimeout(() => { beacon('p_init', '" + uuid + "'); beacon('v_start', '" + uuid + "'); }, 300);" : ''}
  ${live ? "{ const v = sr.querySelector('#shaka-player'); v.removeAttribute('src'); const ms = new MediaSource();" +
    " ms.addEventListener('sourceopen', () => { ms.duration = Infinity; }); v.src = URL.createObjectURL(ms); }" : ''}
</script>
</body></html>`;

// Mock dubler server (the GPU-server side) + fixture page, on one port.
class MockServer {
  constructor(media) {
    this.media = media;
    this.jobs = new Map(); // job_id → {job, readyUntil}
    this.scenarios = new Map(); // video_id → {readyUntil, status?}
    this.focus = []; // {job_id, t}
    this.clipRequests = 0;
    this.posted = [];
    this.server = http.createServer((req, res) => this.handle(req, res).catch((e) => {
      res.writeHead(500); res.end(String(e));
    }));
  }

  listen(port) {
    return new Promise((r) => this.server.listen(port, '127.0.0.1', r));
  }
  close() {
    return new Promise((r) => { this.server.closeAllConnections(); this.server.close(r); });
  }

  setReadyUntil(videoId, readyUntil) {
    const sc = this.scenarios.get(videoId) || {};
    sc.readyUntil = readyUntil;
    this.scenarios.set(videoId, sc);
    for (const j of this.jobs.values()) if (j.video_id === videoId) { j.readyUntil = readyUntil; j.rev++; }
  }

  manifest(j, sinceRev) {
    const done = j.readyUntil >= VIDEO_DUR;
    const ru = Math.min(j.readyUntil, VIDEO_DUR);
    const base = {
      job_id: j.job_id, video_id: j.video_id, title: 'test', duration: VIDEO_DUR,
      status: done ? 'done' : 'synthesizing', ready_until: ru,
      progress: { asr: 1, mt: 1, tts: ru / VIDEO_DUR }, error: null, rev: j.rev,
    };
    if (sinceRev != null && sinceRev >= j.rev) return Object.assign(base, { segments: [], unchanged: true });
    base.segments = SEG_STARTS.map((start, id) => {
      const ready = start + SEG_DUR <= ru || done;
      return {
        id, start, end: start + SEG_DUR + 0.5, src_start: start, src_end: start + SEG_DUR,
        text_en: `segment ${id}`, text_ru: `сегмент ${id}`, status: ready ? 'ready' : 'pending',
        audio: ready ? `clips/${id}.ogg` : null, audio_dur: SEG_DUR, rate: 1.0,
      };
    });
    return base;
  }

  async handle(req, res) {
    const u = new URL(req.url, 'http://x');
    const json = (code, obj) => { res.writeHead(code, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(obj)); };
    const body = await new Promise((r) => { const b = []; req.on('data', (c) => b.push(c)); req.on('end', () => r(Buffer.concat(b))); });
    let m;
    if (u.pathname === '/watch') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      return res.end(FIXTURE_HTML);
    }
    if (u.pathname.startsWith('/video/')) {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      return res.end(YAHOO_HTML(u.searchParams.get('uuid'), u.searchParams.get('beacon') !== '0', u.searchParams.get('live') === '1'));
    }
    if (u.pathname === '/media/test.mp4') return this.serveFile(req, res, this.media.mp4, 'video/mp4');
    if (u.pathname === '/api/health') return json(200, { ok: true, version: 'mock', engines: {}, gpu: { used_mb: 1, total_mb: 2 } });
    if ((m = u.pathname.match(/^\/api\/videos\/([\w-]{6,64})$/))) {
      const j = [...this.jobs.values()].find((x) => x.video_id === m[1]);
      return j ? json(200, { job_id: j.job_id, status: 'synthesizing' }) : json(404, { error: 'not found' });
    }
    if (u.pathname === '/api/jobs' && req.method === 'POST') {
      const vid = (body.toString('latin1').match(/name="video_id"\r\n\r\n([\w-]{6,64})\r\n/) || [])[1];
      const src = (body.toString('latin1').match(/name="source_url"\r\n\r\n([^\r]*)\r\n/) || [])[1];
      this.posted.push({ video_id: vid, source_url: src });
      if (!vid || !body.includes(Buffer.from('OggS'))) return json(400, { error: 'bad multipart' });
      const sc = this.scenarios.get(vid) || { readyUntil: VIDEO_DUR };
      const job = { job_id: `j_${vid}_1`, video_id: vid, readyUntil: sc.readyUntil, rev: 1 };
      this.jobs.set(job.job_id, job);
      return json(200, { job_id: job.job_id, status: 'queued' });
    }
    if ((m = u.pathname.match(/^\/api\/jobs\/([\w-]+)\/manifest$/))) {
      const j = this.jobs.get(m[1]);
      if (!j) return json(404, { error: 'no job' });
      const sr = u.searchParams.get('since_rev');
      return json(200, this.manifest(j, sr == null ? null : Number(sr)));
    }
    if ((m = u.pathname.match(/^\/api\/jobs\/([\w-]+)\/clips\/(\d+)\.ogg$/))) {
      this.clipRequests++;
      return this.serveFile(req, res, this.media.clip, 'audio/ogg');
    }
    if ((m = u.pathname.match(/^\/api\/jobs\/([\w-]+)\/focus$/)) && req.method === 'POST') {
      this.focus.push({ job_id: m[1], t: JSON.parse(body.toString()).t });
      return json(200, { ok: true });
    }
    json(404, { error: 'not found' });
  }

  serveFile(req, res, file, type) {
    const size = fs.statSync(file).size;
    const range = req.headers.range && req.headers.range.match(/bytes=(\d*)-(\d*)/);
    if (range) {
      const start = range[1] ? +range[1] : 0;
      const end = range[2] ? Math.min(+range[2], size - 1) : size - 1;
      res.writeHead(206, { 'Content-Type': type, 'Content-Length': end - start + 1, 'Accept-Ranges': 'bytes',
        'Content-Range': `bytes ${start}-${end}/${size}` });
      return fs.createReadStream(file, { start, end }).pipe(res);
    }
    res.writeHead(200, { 'Content-Type': type, 'Content-Length': size, 'Accept-Ranges': 'bytes', 'Access-Control-Allow-Origin': '*' });
    fs.createReadStream(file).pipe(res);
  }
}

async function waitHttp(url, timeoutMs = 10000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    try {
      const r = await fetch(url);
      if (r.ok) return;
    } catch (_) { /* not yet */ }
    await new Promise((r) => setTimeout(r, 100));
  }
  throw new Error(`timeout waiting for ${url}`);
}

// Start the real Python helper against the mock server. Audio for `videoIds` is pre-cached (no YouTube).
async function startHelper(mockPort, videoIds, clip) {
  const port = await freePort();
  const cache = fs.mkdtempSync(path.join(os.tmpdir(), 'dubler-e2e-cache-'));
  for (const v of videoIds) fs.copyFileSync(clip, path.join(cache, `${v}.dub.ogg`));
  const py = fs.existsSync(path.join(ROOT, '.venv/bin/python')) ? path.join(ROOT, '.venv/bin/python') : 'python3';
  const proc = spawn(py, [path.join(ROOT, 'helper/dubler_helper.py'), '--no-tunnel',
    '--upstream', `http://127.0.0.1:${mockPort}`, '--port', String(port), '--cache-dir', cache],
  { stdio: ['ignore', 'ignore', process.env.DUBLER_E2E_VERBOSE ? 'inherit' : 'ignore'] });
  await waitHttp(`http://127.0.0.1:${port}/helper/health`);
  return { port, proc, cache };
}

// Copy extension/ and widen matches + host_permissions for the local fixture and helper ports.
function makeTestExtension(fixturePort, helperPort) {
  const dst = fs.mkdtempSync(path.join(os.tmpdir(), 'dubler-e2e-ext-'));
  fs.cpSync(path.join(ROOT, 'extension'), dst, { recursive: true });
  const mf = JSON.parse(fs.readFileSync(path.join(dst, 'manifest.json'), 'utf8'));
  for (const cs of mf.content_scripts) cs.matches.push(`http://127.0.0.1:${fixturePort}/*`);
  mf.host_permissions.push(`http://127.0.0.1:${helperPort}/*`);
  fs.writeFileSync(path.join(dst, 'manifest.json'), JSON.stringify(mf, null, 2));
  return dst;
}

module.exports = { genMedia, freePort, MockServer, startHelper, makeTestExtension, SEG_STARTS, SEG_DUR, VIDEO_DUR, ROOT };
