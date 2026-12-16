// Playwright e2e: real extension (test copy) + real Python helper + mock server + fake YouTube DOM.
// Run: cd tests/ext && npx playwright test
'use strict';
const { test: base, expect, chromium } = require('@playwright/test');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const H = require('./harness');

const VIDS = {
  sync: 'vidSync0001', seek: 'vidSeek0001', ad: 'vidAds00001', mute: 'vidMute0001',
  wait: 'vidWait0001', skip: 'vidSkip0001', spa1: 'vidSpa00001', spa2: 'vidSpa00002', rate: 'vidRate0001', auto: 'vidAuto0001',
  y1: 'fc228d3b-c478-46fe-9536-e05caaa88902', y2: '94cca8b6-d8be-45ab-afa9-cd753f35eec9',
  y3: '56350e55-4450-4c75-86b0-0c6b07ca2bca', yAd: '81513c4d-22c8-49d3-ad23-52423a5037c5',
};
const TOL = 0.15;

const test = base.extend({
  env: [async ({}, use) => {
    const media = H.genMedia();
    const mock = new H.MockServer(media);
    const fixturePort = await H.freePort();
    await mock.listen(fixturePort);
    const helper = await H.startHelper(fixturePort, Object.values(VIDS), media.clip);
    const extDir = H.makeTestExtension(fixturePort, helper.port);
    const userDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dubler-e2e-profile-'));
    const context = await chromium.launchPersistentContext(userDir, {
      channel: 'chromium',
      headless: !process.env.HEADED,
      args: [
        `--disable-extensions-except=${extDir}`, `--load-extension=${extDir}`,
        '--autoplay-policy=no-user-gesture-required', '--mute-audio',
        '--lang=ru',
      ],
      locale: 'ru-RU',  // the assertions below read the Russian chip texts
    });
    // the fake Yahoo player's analytics beacons never leave the machine
    await context.route('https://bats.video.yahoo.com/**', (r) => r.fulfill({ status: 204, body: '' }));
    let [sw] = context.serviceWorkers();
    if (!sw) sw = await context.waitForEvent('serviceworker');
    await use({ mock, fixturePort, helper, context, sw });
    await context.close();
    helper.proc.kill('SIGTERM');
    await mock.close();
    for (const d of [extDir, userDir, helper.cache]) fs.rmSync(d, { recursive: true, force: true });
  }, { scope: 'worker' }],
});

async function setSettings(env, s) {
  await env.sw.evaluate(async (s) => chrome.storage.local.set({ settings: s }),
    Object.assign({ helperUrl: `http://127.0.0.1:${env.helper.port}`, duck: 0.2, dubVolume: 1, bufferMode: 'wait', autoDub: false }, s));
}

async function open(env, vid, settings, yahooQuery) {
  await setSettings(env, settings || {});
  const page = await env.context.newPage();
  page.on('console', (m) => { if (process.env.DUBLER_E2E_VERBOSE) console.log('[page]', m.text()); });
  if (yahooQuery !== undefined) {
    await page.goto(`http://127.0.0.1:${env.fixturePort}/video/fake-${vid.slice(0, 8)}.html?uuid=${vid}${yahooQuery}`);
    await expect(page.locator('#dubler-overlay .dubler-btn')).toHaveText('RU');
  } else {
    await page.goto(`http://127.0.0.1:${env.fixturePort}/watch?v=${vid}`);
    await expect(page.locator('#movie_player .ytp-right-controls .dubler-btn')).toHaveText('RU');
  }
  if (!(yahooQuery || '').includes('live=1')) {
    await page.evaluate((FIND) => new Promise((r) => {
      const v = eval(FIND);
      if (v.readyState >= 3) r(); else v.addEventListener('canplay', () => r(), { once: true });
    }), FIND_VIDEO);
  }
  return page;
}

const FIND_VIDEO = `(document.querySelector('video') ||
  (document.querySelector('.evp-player') && document.querySelector('.evp-player').shadowRoot.querySelector('#shaka-player')))`;
const tel = (page) => page.evaluate((FIND) => {
  const c = document.getElementById('dubler-chip');
  const v = eval(FIND);
  const a = (n) => c.getAttribute(`data-dubler-${n}`);
  return {
    state: a('state'), text: c.textContent, active: +a('active'), ctx: a('ctx'), job: a('job'),
    readyUntil: +a('ready-until'), ducked: a('ducked') === 'true',
    scheduled: a('scheduled') ? JSON.parse(a('scheduled')) : null, started: JSON.parse(a('started') || '[]'),
    t: v.currentTime, paused: v.paused, volume: v.volume, muted: v.muted, rate: v.playbackRate,
    vid: a('video'), pressed: (document.querySelector('.dubler-btn') || {}).ariaPressed || null,
  };
}, FIND_VIDEO);
const video = (page, fn, arg) => page.evaluate(([src, arg, FIND]) => {
  const v = eval(FIND);
  return new Function('v', 'arg', src)(v, arg);
}, [fn, arg, FIND_VIDEO]);

async function waitStarted(page, n, pred = () => true) {
  await expect.poll(async () => (await tel(page)).started.filter(pred).length, { timeout: 20000 }).toBeGreaterThanOrEqual(n);
  return (await tel(page)).started.filter(pred);
}

function assertInSync(entries) {
  for (const e of entries) {
    expect(Math.abs(e.actual - e.expected), `seg ${e.seg_id}: started at video ${e.actual}, expected ${e.expected}`).toBeLessThanOrEqual(TOL);
  }
}

test('RU button is injected and clips start at their segment times (±150 ms), original is ducked', async ({ env }) => {
  const page = await open(env, VIDS.sync);
  await video(page, 'v.volume = 0.8');
  await page.locator('.dubler-btn').click();
  await expect(page.locator('.dubler-btn')).toHaveAttribute('aria-pressed', 'true');
  await video(page, 'return v.play()');
  const started = await waitStarted(page, 2);
  const t = await tel(page);
  expect(t.ctx).toBe('running');
  expect(t.job).toBe(`j_${VIDS.sync}_1`);
  expect(started.map((e) => e.seg_id).slice(0, 2)).toEqual([0, 1]);
  expect(started[0].expected).toBeCloseTo(H.SEG_STARTS[0], 3);
  assertInSync(started);
  expect(t.volume).toBeCloseTo(0.16, 3);
  expect(t.ducked).toBe(true);
  expect(t.text).toBe('дубляж готов');
  await page.close();
});

test('pause stops sources; seek reschedules (incl. mid-clip offset) and sends a focus hint', async ({ env }) => {
  env.mock.setReadyUntil(VIDS.seek, 58); // not complete → focus hints are sent
  const page = await open(env, VIDS.seek);
  await page.locator('.dubler-btn').click();
  await video(page, 'v.currentTime = 1.5; return v.play()');
  await waitStarted(page, 1, (e) => e.seg_id === 0);
  await video(page, 'v.pause()');
  await expect.poll(async () => (await tel(page)).active).toBe(0);
  expect((await tel(page)).state).toBe('paused');

  // seek into the middle of segment 4 (starts at 22) → starts immediately with offset ≈ 0.5
  const focusBefore = env.mock.focus.length;
  await video(page, 'v.currentTime = 22.5');
  await expect.poll(() => env.mock.focus.length).toBeGreaterThan(focusBefore);
  expect(env.mock.focus.at(-1).t).toBeCloseTo(22.5, 1);
  await video(page, 'return v.play()');
  const mid = await waitStarted(page, 1, (e) => e.seg_id === 4);
  expect(mid[0].expected).toBeGreaterThan(22.4);
  expect(mid[0].expected).toBeLessThan(22.8);
  assertInSync(mid);
  // the scheduled-telemetry history shows seg 4 was started with a buffer offset (not from 0)
  expect(mid[0].expected - H.SEG_STARTS[4]).toBeGreaterThan(0.4);

  // seek while playing → next clip (seg 6 @ 32) scheduled from scratch
  await video(page, 'v.currentTime = 30.5');
  const next = await waitStarted(page, 1, (e) => e.seg_id === 6);
  expect(next[0].expected).toBeCloseTo(32, 3);
  assertInSync(next);
  await page.close();
});

test('playbackRate 1.5 keeps clips aligned', async ({ env }) => {
  const page = await open(env, VIDS.rate);
  await page.locator('.dubler-btn').click();
  await video(page, 'v.playbackRate = 1.5; v.currentTime = 5; return v.play()');
  const s = await waitStarted(page, 2, (e) => e.seg_id >= 1);
  assertInSync(s);
  await page.close();
});

test('ad-showing stops the dub and restores volume; resumes after the ad', async ({ env }) => {
  const page = await open(env, VIDS.ad);
  await video(page, 'v.volume = 0.8');
  await page.locator('.dubler-btn').click();
  await video(page, 'v.currentTime = 1; return v.play()');
  await waitStarted(page, 1);
  await expect.poll(async () => (await tel(page)).volume).toBeCloseTo(0.16, 3);

  await page.evaluate(() => document.getElementById('movie_player').classList.add('ad-showing'));
  await expect.poll(async () => (await tel(page)).state).toBe('ad');
  let t = await tel(page);
  expect(t.active).toBe(0);
  expect(t.volume).toBeCloseTo(0.8, 3);
  expect(t.text).toContain('реклама');
  // time passes during the ad: no clip may start
  const n = t.started.length;
  await page.waitForTimeout(1500);
  expect((await tel(page)).started.length).toBe(n);

  await page.evaluate(() => document.getElementById('movie_player').classList.remove('ad-showing'));
  await expect.poll(async () => (await tel(page)).state).toBe('playing');
  await expect.poll(async () => (await tel(page)).volume).toBeCloseTo(0.16, 3);
  t = await tel(page);
  const s = await waitStarted(page, n + 1);
  assertInSync(s.slice(n));
  await page.close();
});

test('mute toggle and user volume changes while ducked; RU off restores the user volume', async ({ env }) => {
  const page = await open(env, VIDS.mute);
  await video(page, 'v.volume = 0.8');
  await page.locator('.dubler-btn').click();
  await video(page, 'return v.play()');
  await expect.poll(async () => (await tel(page)).volume).toBeCloseTo(0.16, 3);
  await video(page, 'v.muted = true');
  await page.waitForTimeout(300);
  await video(page, 'v.muted = false');
  await page.waitForTimeout(300);
  expect((await tel(page)).volume).toBeCloseTo(0.16, 3); // no compounding
  // user sets a new volume → new base 0.5, re-ducked to 0.1
  await video(page, 'v.volume = 0.5');
  await expect.poll(async () => (await tel(page)).volume).toBeCloseTo(0.1, 3);
  await page.locator('.dubler-btn').click();
  await expect.poll(async () => (await tel(page)).state).toBe('off');
  const t = await tel(page);
  expect(t.volume).toBeCloseTo(0.5, 3);
  expect(t.active).toBe(0);
  await page.close();
});

test('"wait" mode pauses the video when the dub is not ready and resumes when ready_until > t+10', async ({ env }) => {
  env.mock.setReadyUntil(VIDS.wait, 15);
  const page = await open(env, VIDS.wait, { bufferMode: 'wait' });
  await page.locator('.dubler-btn').click();
  await video(page, 'v.currentTime = 2; return v.play()');
  // plays (15 > 2+10), then runs dry ~1 s before ready_until
  await expect.poll(async () => (await tel(page)).t, { timeout: 20000 }).toBeGreaterThan(5);
  await expect.poll(async () => (await tel(page)).state, { timeout: 20000 }).toBe('waiting');
  let t = await tel(page);
  expect(t.paused).toBe(true);
  expect(t.t).toBeGreaterThan(13.5);
  expect(t.t).toBeLessThan(14.6);
  expect(t.text).toContain('Готовлю дубляж');
  assertInSync(t.started);
  await page.waitForTimeout(1500);
  expect((await tel(page)).paused).toBe(true); // stays paused while not ready

  env.mock.setReadyUntil(VIDS.wait, 20); // t+10 not reached yet
  await page.waitForTimeout(2500);
  expect((await tel(page)).paused).toBe(true);

  env.mock.setReadyUntil(VIDS.wait, 40);
  await expect.poll(async () => (await tel(page)).paused, { timeout: 10000 }).toBe(false);
  await expect.poll(async () => (await tel(page)).state).toBe('playing');
  const s = await waitStarted(page, 1, (e) => e.seg_id === 3);
  assertInSync(s);
  await page.close();
});

test('"skip" mode never pauses', async ({ env }) => {
  env.mock.setReadyUntil(VIDS.skip, 5);
  const page = await open(env, VIDS.skip, { bufferMode: 'skip' });
  await page.locator('.dubler-btn').click();
  await video(page, 'v.currentTime = 2; return v.play()');
  await expect.poll(async () => (await tel(page)).t, { timeout: 15000 }).toBeGreaterThan(8);
  const t = await tel(page);
  expect(t.paused).toBe(false);
  expect(t.state).toBe('playing');
  expect(t.ducked).toBe(false); // beyond coverage: original is not ducked
  await page.close();
});

test('SPA navigation (yt-navigate-finish + new video id) fully resets and restores volume', async ({ env }) => {
  const page = await open(env, VIDS.spa1);
  await video(page, 'v.volume = 0.8');
  await page.locator('.dubler-btn').click();
  await video(page, 'return v.play()');
  await expect.poll(async () => (await tel(page)).volume).toBeCloseTo(0.16, 3);
  await page.evaluate((vid) => {
    history.pushState({}, '', `/watch?v=${vid}`);
    document.dispatchEvent(new CustomEvent('yt-navigate-finish'));
  }, VIDS.spa2);
  await expect.poll(async () => (await tel(page)).state).toBe('off');
  const t = await tel(page);
  expect(t.volume).toBeCloseTo(0.8, 3);
  expect(t.active).toBe(0);
  expect(t.job).toBe('');
  await expect(page.locator('.dubler-btn')).toHaveAttribute('aria-pressed', 'false');
  await page.close();
});

test('auto-dub starts without a click on a direct page load', async ({ env }) => {
  const page = await open(env, VIDS.auto, { autoDub: true });
  await expect(page.locator('.dubler-btn')).toHaveAttribute('aria-pressed', 'true');
  await video(page, 'return v.play()');
  const s = await waitStarted(page, 1);
  assertInSync(s);
  expect((await tel(page)).job).toBe(`j_${VIDS.auto}_1`);
  await page.close();
});

test('popup shows helper health and saves settings', async ({ env }) => {
  await setSettings(env, {});
  const extId = new URL(env.sw.url()).host;
  const page = await env.context.newPage();
  await page.goto(`chrome-extension://${extId}/popup.html`);
  await expect(page.locator('#status')).toContainText('helper: ок');
  await expect(page.locator('#status')).toContainText('сервер на этом Mac');
  await expect(page.locator('#status')).toContainText('сервер: mock');
  await expect(page.locator('#helperUrl')).toHaveValue(`http://127.0.0.1:${env.helper.port}`);
  await page.locator('input[name=bufferMode][value=skip]').check();
  await page.locator('#autoDub').check();
  await page.evaluate(() => {
    const d = document.getElementById('duck');
    d.value = '0.35';
    d.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await expect(page.locator('#duckVal')).toHaveText('35%');
  await expect.poll(() => env.sw.evaluate(async () => (await chrome.storage.local.get('settings')).settings))
    .toMatchObject({ bufferMode: 'skip', autoDub: true, duck: 0.35 });
  // invalid helper URL is rejected, previous value kept in storage
  await page.locator('#helperUrl').fill('http://evil.example:8790');
  await expect(page.locator('#status')).toContainText('Адрес helper должен быть');
  const saved = await env.sw.evaluate(async () => (await chrome.storage.local.get('settings')).settings);
  expect(saved.helperUrl).toBe(`http://127.0.0.1:${env.helper.port}`);
  await page.close();
});

// ------------------------------------------------------------------ Yahoo Finance (generic player mode)

const yopen = (env, vid, settings, q = '') => open(env, vid, settings, q);

test('yahoo: overlay RU button over the shadow-DOM player, uuid from player beacons, clips in sync', async ({ env }) => {
  const page = await yopen(env, VIDS.y1);
  await expect.poll(() => page.evaluate(() => document.documentElement.getAttribute('data-dubler-vid'))).toBe(VIDS.y1);
  await expect.poll(async () => (await tel(page)).vid).toBe(VIDS.y1);
  // overlay covers the video
  const [ob, vb] = await page.evaluate((FIND) => [document.getElementById('dubler-overlay').getBoundingClientRect().toJSON(),
    eval(FIND).getBoundingClientRect().toJSON()], FIND_VIDEO);
  for (const k of ['x', 'y', 'width', 'height']) expect(Math.abs(ob[k] - vb[k])).toBeLessThan(1.5);
  await video(page, 'v.volume = 0.8');
  await page.locator('#dubler-overlay .dubler-btn').click();
  await video(page, 'return v.play()');
  const started = await waitStarted(page, 2);
  assertInSync(started);
  const t = await tel(page);
  expect(t.job).toBe(`j_${VIDS.y1}_1`);
  expect(t.volume).toBeCloseTo(0.16, 3);
  // the page is not on *.yahoo.com, so no URL is forwarded (the helper uses the uuid's canonical page instead)
  expect(env.mock.posted.find((x) => x.video_id === VIDS.y1)).toBeTruthy();
  // overlay follows the video on scroll
  await page.evaluate(() => { document.body.style.height = '3000px'; window.scrollTo(0, 100); });
  await expect.poll(() => page.evaluate((FIND) => Math.round(document.getElementById('dubler-overlay').getBoundingClientRect().top -
    eval(FIND).getBoundingClientRect().top), FIND_VIDEO)).toBe(0);
  await page.close();
});

test('yahoo: falls back to the page contentId when no beacon was seen', async ({ env }) => {
  const page = await yopen(env, VIDS.y3, {}, '&beacon=0');
  await expect.poll(async () => (await tel(page)).vid).toBe(VIDS.y3);
  expect(await page.evaluate(() => document.documentElement.getAttribute('data-dubler-vid'))).toBeNull();
  await page.close();
});

test('yahoo: autoplay-next / inline switch resets the dub and keeps RU on for the new uuid', async ({ env }) => {
  const page = await yopen(env, VIDS.y1);
  await expect.poll(async () => (await tel(page)).vid).toBe(VIDS.y1);
  await page.locator('#dubler-overlay .dubler-btn').click();
  await video(page, 'return v.play()');
  await waitStarted(page, 1);
  await page.evaluate((vid) => window.__yf.switchTo(vid), VIDS.y2);
  await expect.poll(async () => (await tel(page)).vid).toBe(VIDS.y2);
  await expect.poll(async () => (await tel(page)).job).toBe(`j_${VIDS.y2}_1`);
  expect((await tel(page)).pressed).toBe('true');
  const s = await waitStarted(page, 1);
  assertInSync(s);
  await page.close();
});

test('yahoo: IMA ad container visible → dub stopped and volume restored, resumes after', async ({ env }) => {
  const page = await yopen(env, VIDS.yAd);
  await expect.poll(async () => (await tel(page)).vid).toBe(VIDS.yAd);
  await video(page, 'v.volume = 0.8');
  await page.locator('#dubler-overlay .dubler-btn').click();
  await video(page, 'v.currentTime = 1; return v.play()');
  await waitStarted(page, 1);
  await page.evaluate(() => window.__yf.ad(true));
  await expect.poll(async () => (await tel(page)).state).toBe('ad');
  const t = await tel(page);
  expect(t.active).toBe(0);
  expect(t.volume).toBeCloseTo(0.8, 3);
  await page.evaluate(() => window.__yf.ad(false));
  await expect.poll(async () => (await tel(page)).state).toBe('playing');
  await expect.poll(async () => (await tel(page)).volume).toBeCloseTo(0.16, 3);
  await page.close();
});

test('yahoo: live stream (duration Infinity) is refused without contacting the helper', async ({ env }) => {
  const live = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee';
  const page = await yopen(env, live, {}, '&live=1');
  await expect.poll(async () => (await tel(page)).vid).toBe(live);
  await expect.poll(() => video(page, 'return v.duration')).toBe(Infinity);
  await page.locator('#dubler-overlay .dubler-btn').click();
  await expect.poll(async () => (await tel(page)).state).toBe('error');
  expect((await tel(page)).text).toContain('прямой эфир не поддерживается');
  await page.waitForTimeout(1500);
  expect(env.mock.posted.find((x) => x.video_id === live)).toBeUndefined();
  await page.close();
});
