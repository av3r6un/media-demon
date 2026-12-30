'use strict';

const $ = id => document.getElementById(id);
const form = $('settings');
const fields = form.elements;
const login = $('login');
const names = {balance: 'Баланс', speed: 'Скорость', quality: 'Качество'};
const chips = {
  hevc_nvenc: 'NVIDIA NVENC', hevc_qsv: 'Intel Quick Sync', hevc_vaapi: 'VA-API',
  hevc_videotoolbox: 'Apple VideoToolbox', libx265: 'CPU • x265', libx264: 'CPU • x264',
};
const stages = {checking: 'Проверка', downloading: 'Загрузка', converting: 'Конвертация',
  finalizing: 'Сборка MP4', uploading: 'Передача на сервер'};
let current, busy = false, sequence = 0;

async function request(path, data) {
  const options = data ? {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Media-Demon': '1'},
    body: JSON.stringify(data)} : {};
  const response = await fetch('/api/' + path, {...options, signal: AbortSignal.timeout(10000)});
  if (response.status === 401) {
    await refresh();
    throw new Error('Войдите снова');
  }
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || 'Ошибка запроса');
  return value;
}

function tab(name) {
  for (const section of document.querySelectorAll('.tab')) section.hidden = section.id !== name;
  for (const button of document.querySelectorAll('[data-tab]')) {
    button.setAttribute('aria-pressed', String(button.dataset.tab === name));
  }
}
for (const button of document.querySelectorAll('[data-tab]')) button.onclick = () => tab(button.dataset.tab);

function preview() {
  const preset = fields.preset.value;
  const system = current.system;
  const option = current.options[preset];
  $('save').disabled = busy || !option;
  $('machine').textContent = system ?
    [system.platform, system.arch, system.cores + ' логич. ядер', 'FFmpeg ' + (system.ffmpeg || 'недоступен')].join(' • ') : '';
  $('encoder').textContent = !system ? 'Проверяем оборудование…' : !option ? 'Кодировщик недоступен' :
    preset === 'speed' ? 'Копирование потоков' :
    (option.name === 'libx264' ? 'H.264' : 'HEVC') + ' • ' + chips[option.name];
  $('flags').textContent = option ? [...option.args, '-c:a', 'copy'].join(' ') : 'Нет параметров';
  const fallback = system?.encoders[preset]?.slice(1).map(name => chips[name]);
  $('fallback').textContent = fallback?.length ? 'Резервные кодировщики — ' + fallback.join(', ') : '';
  $('save').textContent = current.config.key_set && current.config.cookies_set ? 'Сохранить' : 'Запустить демон';
}

function render(value, reset) {
  $('loading').hidden = true;
  $('gate').hidden = value.authenticated;
  $('app').hidden = !value.authenticated;
  if (!value.authenticated) {
    current = null;
    form.reset();
    $('code-label').hidden = !value.setup;
    login.elements.code.required = value.setup;
    login.elements.password.autocomplete = value.setup ? 'new-password' : 'current-password';
    login.elements.password.minLength = value.setup ? 12 : 1;
    $('welcome').textContent = value.setup ? 'Первый запуск' : 'Вход в панель';
    $('instructions').textContent = value.setup ?
      'Введите код из журнала демона и придумайте пароль для локальной панели.' : 'Используйте пароль локальной панели.';
    $('password-label').textContent = value.setup ? 'Новый пароль • от 12 символов' : 'Пароль';
    $('enter').textContent = value.setup ? 'Продолжить' : 'Войти';
    return;
  }
  const c = value.config;
  const setup = !c.key_set || !c.cookies_set;
  if (!current || reset) {
    for (const key of ['server','internal','preset','movies','shows','audio','subtitles','workers']) {
      fields[key].value = c[key];
    }
    fields.keep.checked = c.keep;
    for (const key of ['key','cookies']) {
      fields[key].value = '';
      fields[key].placeholder = c[key + '_set'] ? 'Сохранено' : key === 'key' ? 'mvc_…' : 'Введите cookies';
      fields[key].required = !c[key + '_set'];
    }
    if (!current) tab(setup ? 'connection' : 'video');
  }
  current = value;
  $('title').textContent = setup ? 'Настройка демона' : 'Настройки';
  $('status').classList.toggle('online', value.connected);
  $('status').textContent = value.connected ? 'В сети' : setup ? 'Настройка' : 'Не в сети';
  $('summary').textContent = setup ? 'Подключите сервер, затем выберите пресет и каталоги медиатеки.' :
    value.working ? [stages[value.stage] || 'В работе', value.progress == null ? '' : value.progress + '%'].filter(Boolean).join(' • ') :
    'Текущий пресет — ' + names[c.preset] + (value.connected ? ' • Ожидаем задание' : '');
  const warning = value.pending ? 'Настройки применятся после текущего задания.' :
    setup && value.error.includes('MEDIA_CLIENT_KEY') ? '' : value.error ||
    (value.library === 'error' ? 'Не удалось прочитать медиатеку. Проверьте каталоги и права доступа.' : '');
  $('warning').textContent = warning;
  $('warning').hidden = !warning;
  $('info').textContent = 'Media Demon ' + value.version + ' • ' +
    (value.library === 'scanning' ? 'Идёт сканирование' : 'Файлов в индексе — ' + value.count);
  preview();
}

async function refresh(reset = false) {
  const id = ++sequence;
  try {
    const value = await request('state');
    if (sequence === id) render(value, reset);
  } catch {
    if (id !== sequence) return;
    $('loading').textContent = 'Нет связи с демоном. Повторяем подключение…';
    $('status').textContent = 'Нет связи';
    $('status').classList.remove('online');
  }
}
login.onsubmit = async event => {
  event.preventDefault();
  $('enter').disabled = true;
  $('auth-error').textContent = '';
  try {
    await request('login', Object.fromEntries(new FormData(login)));
    login.reset();
    await refresh(true);
  } catch (error) {
    $('auth-error').textContent = error.message;
  } finally { $('enter').disabled = false; }
};
$('logout').onclick = async () => {
  try {
    await request('logout', {});
    $('feedback').textContent = '';
    await refresh();
  } catch { $('feedback').textContent = 'Нет связи с демоном'; }
};
form.oninput = () => {
  $('feedback').textContent = '';
  preview();
};
form.onsubmit = async event => {
  event.preventDefault();
  if (busy) return;
  const invalid = form.querySelector('input:invalid');
  if (invalid) {
    tab(invalid.closest('.tab').id);
    invalid.reportValidity();
    return;
  }
  const data = Object.fromEntries(new FormData(form));
  data.keep = fields.keep.checked;
  data.workers = Number(data.workers);
  busy = true;
  $('save').disabled = true;
  $('feedback').classList.remove('error');
  try {
    const first = !current.config.key_set || !current.config.cookies_set;
    const result = await request('settings', data);
    fields.key.value = fields.cookies.value = '';
    $('feedback').textContent = result.pending ? 'Сохранено для следующего задания' : 'Настройки сохранены';
    if (first) tab('video');
    await refresh(true);
  } catch (error) {
    $('feedback').classList.add('error');
    $('feedback').textContent = error.message;
  } finally {
    busy = false;
    if (current) preview();
  }
};
refresh();
setInterval(() => { if (!document.hidden && !busy) refresh(); }, 4000);
