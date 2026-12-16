const T = globalThis.DublerCommon.tr;
const POPUP_TEXT = {
  title: ['Dubler — русский дубляж', 'Dubler — Russian voice-over'],
  helperUrl: ['Адрес helper', 'Helper address'],
  duck: ['Громкость оригинала под дубляжом', 'Original volume under the dub'],
  dubVolume: ['Громкость дубляжа', 'Dub volume'],
  notReady: ['Если дубляж ещё не готов', 'If the dub is not ready yet'],
  wait: ['ждать (пауза)', 'wait (pause)'],
  skip: ['пропускать', 'skip'],
  autoDub: ['Включать дубляж автоматически', 'Turn the dub on automatically'],
  check: ['Проверить helper', 'Check helper'],
  hint: ['Кнопка «RU» в плеере YouTube или поверх видео Yahoo Finance включает и выключает дубляж.',
    'The “RU” button in the YouTube player or over a Yahoo Finance video turns the dub on and off.'],
};
document.documentElement.lang = T('ru', 'en');
for (const el of document.querySelectorAll('[data-i18n]')) {
  const pair = POPUP_TEXT[el.dataset.i18n];
  if (pair) el.textContent = T(pair[0], pair[1]);
}
'use strict';
const C = globalThis.DublerCommon;
const $ = (id) => document.getElementById(id);
const pct = (x) => `${Math.round(x * 100)}%`;

async function load() {
  const r = await chrome.storage.local.get(C.SETTINGS_KEY);
  const s = C.sanitizeSettings(r[C.SETTINGS_KEY]);
  $('helperUrl').value = s.helperUrl;
  $('duck').value = s.duck;
  $('dubVolume').value = s.dubVolume;
  $('autoDub').checked = s.autoDub;
  document.querySelector(`input[name=bufferMode][value=${s.bufferMode}]`).checked = true;
  labels();
}

function labels() {
  $('duckVal').textContent = pct(+$('duck').value);
  $('dubVolumeVal').textContent = pct(+$('dubVolume').value);
}

async function save() {
  labels();
  const raw = {
    helperUrl: $('helperUrl').value.trim(),
    duck: +$('duck').value,
    dubVolume: +$('dubVolume').value,
    bufferMode: document.querySelector('input[name=bufferMode]:checked').value,
    autoDub: $('autoDub').checked,
  };
  if (!C.normalizeHelperUrl(raw.helperUrl)) {
    status(T('Адрес helper должен быть http://127.0.0.1:порт или http://localhost:порт', 'The helper address must be http://127.0.0.1:port or http://localhost:port'), false);
    return;
  }
  await chrome.storage.local.set({ [C.SETTINGS_KEY]: C.sanitizeSettings(raw) });
}

function status(text, ok) {
  const el = $('status');
  el.textContent = text;
  el.className = 'status ' + (ok === true ? 'ok' : ok === false ? 'bad' : '');
}

async function check() {
  status(T('проверяю…', 'checking…'));
  const h = await chrome.runtime.sendMessage({ type: 'helper:health' });
  if (!h || !h.ok) return status(T(`helper недоступен: ${(h && h.error) || 'нет ответа'}`, `helper unreachable: ${(h && h.error) || 'no answer'}`), false);
  const srv = h.server;
  const link = h.backend === 'local'
    ? T('сервер на этом Mac', 'server on this Mac')
    : T(`туннель: ${h.tunnel === 'up' ? 'есть' : 'нет'}`, `tunnel: ${h.tunnel === 'up' ? 'up' : 'down'}`);
  const parts = [T('helper: ок', 'helper: ok'), link,
    srv ? T(`сервер: ${srv.version || 'ок'}`, `server: ${srv.version || 'ok'}`) : T('сервер: недоступен', 'server: unreachable')];
  if (srv && srv.gpu && srv.gpu.total_mb) parts.push(T(`GPU ${srv.gpu.used_mb}/${srv.gpu.total_mb} МБ`, `GPU ${srv.gpu.used_mb}/${srv.gpu.total_mb} MB`));
  status(parts.join(' · '), h.tunnel === 'up' && !!srv);
}

$('f').addEventListener('input', save);
$('f').addEventListener('change', save);
$('check').addEventListener('click', check);
load().then(check);
