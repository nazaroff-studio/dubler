// node --test tests/ext/unit/
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const S = require('../../../extension/scheduler.js');
const C = require('../../../extension/common.js');

const seg = (id, start, dur = 2, extra = {}) =>
  Object.assign({ id, start, end: start + dur + 0.5, status: 'ready', audio: `clips/${id}.ogg`, audio_dur: dur }, extra);
const near = (a, b, eps = 1e-9) => assert.ok(Math.abs(a - b) < eps, `${a} != ${b}`);

test('computeStart: future segment', () => {
  const p = S.computeStart(seg(1, 12), 10, 1, 100, 2);
  assert.equal(p.action, 'play');
  near(p.when, 102);
  near(p.offset, 0);
  near(p.atVideoTime, 12);
});

test('computeStart: future segment at 2x rate', () => {
  const p = S.computeStart(seg(1, 12), 10, 2, 100, 2);
  near(p.when, 101);
});

test('computeStart: already started → offset', () => {
  const p = S.computeStart(seg(1, 10), 11.2, 1.5, 50, 4);
  assert.equal(p.action, 'play');
  near(p.when, 50);
  near(p.offset, 1.2);
  near(p.atVideoTime, 11.2);
});

test('computeStart: skip when < 0.3 s left or past', () => {
  assert.equal(S.computeStart(seg(1, 10), 11.8, 1, 0, 2).action, 'skip');
  assert.equal(S.computeStart(seg(1, 10), 13, 1, 0, 2).reason, 'past');
  assert.equal(S.computeStart(seg(1, 10), 11.6, 1, 0, 2).action, 'play');
});

test('drift is ~0 for a correctly scheduled clip before and after start', () => {
  const p = S.computeStart(seg(1, 12), 10, 1.25, 100, 2);
  const sched = { start: 12, when: p.when, offset: p.offset, rate: 1.25 };
  // 1 s of wall time later the video advanced 1.25 s
  near(S.drift(sched, 101, 11.25), 0);
  // after start
  near(S.drift(sched, 102, 12.5), 0);
  // video jumped 0.2 s ahead → audio behind by 0.2
  near(S.drift(sched, 102, 12.7), 0.2, 1e-9);
  assert.equal(S.needsReschedule(sched, 102, 12.7, 1.25), true);
  assert.equal(S.needsReschedule(sched, 102, 12.6, 1.25), false);
  assert.equal(S.needsReschedule(sched, 102, 12.5, 1.0), true, 'rate change forces reschedule');
});

test('toSchedule: horizon, playable, remaining', () => {
  const segs = [seg(1, 0), seg(2, 5), seg(3, 9.5), seg(4, 20), seg(5, 6, 2, { status: 'pending', audio: null }), seg(6, 3.9)];
  const ids = S.toSchedule(segs, 5.8, null).map((s) => s.id);
  // seg1 ended; seg6 ends 5.9 (<0.3 left); seg2 playing; seg3 in horizon; seg4 beyond; seg5 pending
  assert.deepEqual(ids, [2, 3]);
  // decoded duration overrides audio_dur
  assert.deepEqual(S.toSchedule([seg(1, 0, 1)], 2, () => 3).map((s) => s.id), [1]);
});

test('toPrefetch: at least 5 clips, everything within 30 s (capped at 10)', () => {
  const sparse = [0, 20, 40, 60, 80, 100, 120].map((t, i) => seg(i, t));
  assert.deepEqual(S.toPrefetch(sparse, 1).map((s) => s.id), [0, 1, 2, 3, 4]);
  const dense = Array.from({ length: 20 }, (_, i) => seg(i, i * 2));
  assert.equal(S.toPrefetch(dense, 0).length, 10);
  assert.deepEqual(S.toPrefetch(dense, 30).map((s) => s.id).slice(0, 2), [15, 16]);
});

test('neededNow', () => {
  const segs = [seg(1, 0), seg(2, 2.5), seg(3, 10), seg(4, 1.5, 2, { status: 'failed', audio: null })];
  assert.deepEqual(S.neededNow(segs, 1.9).map((s) => s.id), [1, 2]);
  assert.deepEqual(S.neededNow(segs, 5).map((s) => s.id), []);
});

test('bufferDecision: wait mode', () => {
  const job = (ru, extra) => Object.assign({ status: 'synthesizing', duration: 60, ready_until: ru }, extra);
  const D = (o) => S.bufferDecision(Object.assign({ mode: 'wait', t: 0, paused: false, pausedByUs: false, allDecoded: true }, o));
  assert.equal(D({ t: 3, job: job(5) }), 'none');
  assert.equal(D({ t: 4.5, job: job(5) }), 'pause');
  assert.equal(D({ t: 3, job: job(5), allDecoded: false }), 'pause');
  assert.equal(D({ t: 4.5, job: job(5), paused: true }), 'none', 'never pause a video the user paused');
  assert.equal(D({ t: 4.5, job: job(14), paused: true, pausedByUs: true }), 'none', 'needs > t+10');
  assert.equal(D({ t: 4.5, job: job(14.6), paused: true, pausedByUs: true }), 'resume');
  assert.equal(D({ t: 4.5, job: job(14.6), paused: true, pausedByUs: true, allDecoded: false }), 'none');
  assert.equal(D({ t: 58, job: job(59.6), paused: true, pausedByUs: true }), 'resume', 'complete near end');
  assert.equal(D({ t: 58, job: job(10, { status: 'done' }) }), 'none', 'done = fully covered');
  assert.equal(D({ t: 4.5, job: job(0, { status: 'error' }), paused: true, pausedByUs: true }), 'resume');
  assert.equal(D({ t: 0, job: { status: 'queued', ready_until: 0 } }), 'pause');
});

test('bufferDecision: skip mode never pauses', () => {
  const D = (o) => S.bufferDecision(Object.assign({ mode: 'skip', t: 30, paused: false, allDecoded: false, job: { status: 'asr', ready_until: 0 } }, o));
  assert.equal(D({}), 'none');
  assert.equal(D({ pausedByUs: true, paused: true }), 'resume', 'switching to skip releases our pause');
});

test('mergeSegments reports changed ids only', () => {
  const m = new Map();
  assert.deepEqual(S.mergeSegments(m, [seg(1, 0), seg(2, 5, 2, { status: 'pending', audio: null })]), []);
  assert.deepEqual(S.mergeSegments(m, [seg(1, 0), seg(2, 5)]), [2]);
  assert.deepEqual(S.mergeSegments(m, [seg(1, 0, 2.5)]), [1]);
  assert.equal(m.get(1).audio_dur, 2.5);
});

test('statusText / fmtTime (Russian chip stages)', () => {
  assert.equal(S.fmtTime(132.4), '02:12');
  assert.equal(S.fmtTime(3725), '1:02:05');
  assert.equal(S.statusText({ state: 'downloading', progress: 0.42 }, null), 'скачиваю 42%');
  assert.equal(S.statusText(null, { status: 'asr', progress: { asr: 0.5 } }), 'распознаю 50%');
  assert.equal(S.statusText(null, { status: 'translating', progress: { mt: 0.1 }, ready_until: 0 }), 'перевожу 10%');
  assert.equal(S.statusText(null, { status: 'synthesizing', duration: 900, progress: { tts: 0.3 }, ready_until: 132.4 }),
    'озвучиваю 30% · готово до 02:12');
  assert.equal(S.statusText(null, { status: 'done', ready_until: 900 }), 'дубляж готов');
  assert.match(S.statusText(null, { status: 'error', error: 'gpu' }), /^ошибка: gpu/);
});

test('clipUrl only allows clips under the helper base', () => {
  const base = 'http://127.0.0.1:8790';
  assert.equal(C.clipUrl(base, 'j_abc_1', 'clips/12.ogg'), 'http://127.0.0.1:8790/api/jobs/j_abc_1/clips/12.ogg');
  for (const bad of ['http://evil.example/x.ogg', '//evil.example/x.ogg', '../../helper/health', '/helper/health',
    'clips/../../other/clips/1.ogg', 'clips/%2e%2e/%2e%2e/x', 'clips/1.ogg?x=1', '', null]) {
    assert.equal(C.clipUrl(base, 'j_abc_1', bad), null, String(bad));
  }
  assert.equal(C.clipUrl(base, '../x', 'clips/1.ogg'), null);
  assert.equal(C.clipUrl('https://evil.example', 'j', 'clips/1.ogg'), null);
});

test('settings sanitize + helper url', () => {
  assert.equal(C.normalizeHelperUrl('http://localhost:8790/'), 'http://localhost:8790');
  assert.equal(C.normalizeHelperUrl('http://10.0.0.1:8790'), null);
  assert.equal(C.normalizeHelperUrl('https://127.0.0.1:8790'), null);
  const s = C.sanitizeSettings({ duck: 5, bufferMode: 'x', helperUrl: 'http://evil.example' });
  assert.deepEqual(s, { helperUrl: 'http://127.0.0.1:8790', duck: 1, dubVolume: 1, bufferMode: 'wait', autoDub: false });
});

test('effectiveReadyUntil counts ready clips after a forward seek', () => {
  const job = { status: 'synthesizing', duration: 60, ready_until: 5, progress: { asr: 1, mt: 1, tts: 0.5 } };
  const segs = [seg(1, 2), seg(2, 30), seg(3, 35), seg(4, 45, 2, { status: 'pending', audio: null }), seg(5, 50)];
  assert.equal(S.effectiveReadyUntil(job, segs, 3), 5, 'ru ahead of t → unchanged');
  assert.equal(S.effectiveReadyUntil(job, segs, 30), 45, 'up to the first pending clip');
  assert.equal(S.effectiveReadyUntil(job, segs, 46), 46, 'pending clip covers t → nothing');
  assert.equal(S.effectiveReadyUntil(job, segs, 48), 60, 'only ready clips left → duration');
  assert.equal(S.effectiveReadyUntil(Object.assign({}, job, { status: 'translating' }), segs, 30), 5, 'segment list incomplete');
  assert.equal(S.effectiveReadyUntil(Object.assign({}, job, { progress: { asr: 0.7 } }), segs, 30), 5, 'ASR still running');
});

test('pickByDuration arbitrates generic-player uuid candidates', () => {
  const D = { a: { d: 95, live: false }, b: { d: 153, live: false }, l: { d: 0, live: true } };
  assert.equal(S.pickByDuration(['l', 'a'], D, 95.12), 'a', 'stale live beacon loses to the 95 s clip');
  assert.equal(S.pickByDuration(['a', 'b'], D, 153.7), 'b');
  assert.equal(S.pickByDuration(['a', 'l'], D, Infinity), 'l');
  assert.equal(S.pickByDuration(['a', 'b'], D, NaN), null, 'loading → undecided');
  assert.equal(S.pickByDuration(['x', 'y'], D, 95), null, 'no metadata → undecided');
  assert.equal(S.pickByDuration(['a'], D, 120), null, 'no match → undecided');
});
