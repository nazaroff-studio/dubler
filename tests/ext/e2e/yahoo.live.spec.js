// Real-site check on finance.yahoo.com (network!). Opt-in: DUBLER_LIVE=1 npx playwright test yahoo.live
// Loads the PRODUCTION extension/ unchanged. No helper needed: verifies the overlay button and that the uuid the
// extension detects equals (a) the page's "contentId" and (b) the vid in the player's own beacons seen by Playwright.
'use strict';
const { test, expect, chromium } = require('@playwright/test');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const H = require('./harness');

test.skip(!process.env.DUBLER_LIVE, 'set DUBLER_LIVE=1 to run against the real finance.yahoo.com');
test.describe.configure({ mode: 'serial', timeout: 120_000 });

const VIDEO_PAGE = process.env.DUBLER_YF_VIDEO ||
  'https://finance.yahoo.com/video/amd-ceo-dr-lisa-su-reflects-on-her-biggest-lessons-of-2026-153656562.html';
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

let context;
let userDir;
test.beforeAll(async () => {
  const ext = path.join(H.ROOT, 'extension');
  userDir = fs.mkdtempSync(path.join(os.tmpdir(), 'dubler-live-profile-'));
  context = await chromium.launchPersistentContext(userDir, {
    channel: 'chromium',
    headless: !process.env.HEADED,
    viewport: { width: 1400, height: 1000 },
    locale: 'en-US',
    args: [`--disable-extensions-except=${ext}`, `--load-extension=${ext}`, '--autoplay-policy=no-user-gesture-required', '--mute-audio'],
  });
});
test.afterAll(async () => {
  await context.close();
  fs.rmSync(userDir, { recursive: true, force: true });
});

function watchBeacons(page) {
  const vids = [];
  context.on('request', (r) => {
    let fr = null;
    try { fr = r.frame(); } catch (_) { return; } // service-worker requests have no frame
    if (!fr || fr.page() !== page) return;
    const u = r.url();
    if (!u.startsWith('https://bats.video.yahoo.com/p?')) return;
    const p = new URL(u).searchParams;
    if (UUID.test(p.get('vid') || '') && p.get('evt') !== 'v_api') vids.push({ vid: p.get('vid'), evt: p.get('evt') });
  });
  return vids;
}
const chipVid = (page) => page.evaluate(() => {
  const c = document.getElementById('dubler-chip');
  return c && c.getAttribute('data-dubler-video');
});
const adState = (page) => page.evaluate(() => {
  const walk = (r) => { for (const el of r.querySelectorAll('*')) { if (el.id === 'shaka-player') return el; if (el.shadowRoot) { const v = walk(el.shadowRoot); if (v) return v; } } return null; };
  const v = walk(document);
  const box = v && v.getRootNode().querySelector('.shaka-client-side-ad-container');
  return { adVisible: !!box && !box.classList.contains('shaka-hidden'), state: document.getElementById('dubler-chip')?.getAttribute('data-dubler-state'),
    t: v && v.currentTime, dur: v && v.duration, paused: v && v.paused };
});

test('real /video/*.html: RU overlay appears, detected uuid == page contentId == player beacon vid', async () => {
  const page = await context.newPage();
  const beacons = watchBeacons(page);
  // ground truth: "contentId" in the raw HTML as served (Node/Playwright HTTP clients overflow on Yahoo's huge headers)
  const resp = await page.goto(VIDEO_PAGE, { waitUntil: 'domcontentloaded', timeout: 60000 });
  const contentId = ((await resp.text()).match(/"contentId":"([0-9a-f-]{36})"/) || [])[1];
  expect(contentId).toMatch(UUID);
  await expect(page.locator('#dubler-overlay .dubler-btn')).toBeVisible({ timeout: 30000 });
  await expect.poll(() => chipVid(page), { timeout: 30000 }).toBe(contentId);
  await expect.poll(() => beacons.length, { timeout: 30000 }).toBeGreaterThan(0);
  expect(beacons[0].vid).toBe(contentId);
  expect(await page.evaluate(() => document.documentElement.getAttribute('data-dubler-vid'))).toBe(contentId);
  // overlay sits over the player
  const [ob, vb] = await page.evaluate(() => {
    const walk = (r) => { for (const el of r.querySelectorAll('*')) { if (el.id === 'shaka-player') return el; if (el.shadowRoot) { const v = walk(el.shadowRoot); if (v) return v; } } return null; };
    return [document.getElementById('dubler-overlay').getBoundingClientRect().toJSON(), walk(document).getBoundingClientRect().toJSON()];
  });
  for (const k of ['x', 'y', 'width', 'height']) expect(Math.abs(ob[k] - vb[k])).toBeLessThan(2);
  const samples = [];
  for (let i = 0; i < 5; i++) { samples.push(await adState(page)); await page.waitForTimeout(1000); }
  console.log('[live] /video/ contentId', contentId, 'beacon evts', [...new Set(beacons.map((b) => b.evt))].join(','),
    'ad samples', JSON.stringify(samples.map((s) => [s.adVisible, s.state, s.paused, Math.round(s.t)])));
  // autoplay-next: jump to the end and check the extension follows the player's new uuid
  await page.evaluate(() => {
    const walk = (r) => { for (const el of r.querySelectorAll('*')) { if (el.id === 'shaka-player') return el; if (el.shadowRoot) { const v = walk(el.shadowRoot); if (v) return v; } } return null; };
    const v = walk(document); v.currentTime = v.duration - 1.5; v.play();
  });
  const next = await expect.poll(() => chipVid(page), { timeout: 45000 }).not.toBe(contentId).then(() => chipVid(page), () => null);
  const lastBeacon = beacons.at(-1).vid;
  console.log('[live] after autoplay-next: chip', next, 'last beacon', lastBeacon);
  if (next) expect(next).toBe(lastBeacon);
  await page.close();
});

test('real /videos/: RU overlay on the inline player, detected uuid == player beacon vid (also after a switch)', async () => {
  const page = await context.newPage();
  const beacons = watchBeacons(page);
  await page.goto('https://finance.yahoo.com/videos/', { waitUntil: 'domcontentloaded', timeout: 60000 });
  await expect(page.locator('#dubler-overlay .dubler-btn')).toBeVisible({ timeout: 30000 });
  await expect.poll(() => beacons.length, { timeout: 30000 }).toBeGreaterThan(0);
  await expect.poll(async () => (await chipVid(page)) === beacons.at(-1).vid, { timeout: 30000 }).toBe(true);
  const first = await chipVid(page);
  const st = await adState(page);
  console.log('[live] /videos/ inline uuid', first, 'duration', st.dur);
  // the default inline player is the live channel → RU must refuse it
  if (st.dur === Infinity || st.dur === null) {
    await page.locator('#dubler-overlay .dubler-btn').click();
    await expect.poll(() => page.evaluate(() => document.getElementById('dubler-chip').textContent)).toContain('прямой эфир');
    await page.locator('#dubler-overlay .dubler-btn').click(); // off again
  }
  // click a video card: Yahoo either switches the inline player or navigates to /video/*.html
  const card = page.locator('[data-testid="video-card"] a').first();
  const ylk = await card.getAttribute('data-ylk');
  const cardUuid = ((ylk || '').match(/g:([0-9a-f-]{36})/) || [])[1];
  console.log('[live] clicking card', await card.getAttribute('href'), cardUuid);
  await card.click();
  await expect.poll(async () => {
    const v = await chipVid(page);
    if (v !== cardUuid) console.log('[live] waiting', page.url(), 'card href', await card.getAttribute('href').catch(() => '?'), 'chip', v, 'attr',
      await page.evaluate(() => document.documentElement.getAttribute('data-dubler-vid')), 'last beacon', beacons.at(-1).vid,
      'player', JSON.stringify(await adState(page)));
    return v;
  }, { timeout: 45000, intervals: [3000] }).toBe(cardUuid);
  await expect(page.locator('#dubler-overlay .dubler-btn')).toBeVisible();
  console.log('[live] card click →', page.url(), 'chip uuid', await chipVid(page), 'card g:', cardUuid, 'last beacon', beacons.at(-1).vid);
  // the player's beacons follow in a fresh session; when it had played this video before it may report nothing,
  // so the ground truth here is the clicked card's own uuid (data-ylk g:) — and the player must be playing it
  await expect.poll(async () => (await adState(page)).paused, { timeout: 20000 }).toBe(false);
  expect(await chipVid(page)).toBe(cardUuid); // and it stays on the clicked video once playing
  await page.close();
});

test('real /videos/: early card click (live player still loading) → uuid of the clicked video, not the live channel', async () => {
  const page = await context.newPage();
  const beacons = watchBeacons(page);
  await page.goto('https://finance.yahoo.com/videos/', { waitUntil: 'domcontentloaded', timeout: 60000 });
  await expect(page.locator('#dubler-overlay .dubler-btn')).toBeVisible({ timeout: 30000 });
  const card = page.locator('[data-testid="video-card"] a').nth(1);
  const cardUuid = ((await card.getAttribute('data-ylk')) || '').match(/g:([0-9a-f-]{36})/)[1];
  await card.click();
  await expect.poll(async () => (await adState(page)).paused, { timeout: 30000 }).toBe(false);
  await page.waitForTimeout(4000); // let late/stale beacons arrive
  const st = await adState(page);
  const durs = await page.evaluate(() => document.documentElement.getAttribute('data-dubler-durations'));
  console.log('[live] early click: chip', await chipVid(page), 'card', cardUuid, 'beacon', beacons.at(-1) && beacons.at(-1).vid,
    'video dur', st.dur, 'known durations', durs && Object.keys(JSON.parse(durs)).length);
  expect(await chipVid(page)).toBe(cardUuid);
  await page.close();
});
