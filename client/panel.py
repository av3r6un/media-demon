"""Local setup, authenticated settings and worker lifecycle."""

import asyncio
import hashlib
import ipaddress
import os
import secrets
import signal
import socket
import sqlite3
import sys
import time
from dataclasses import asdict
from pathlib import Path

from aiohttp import web

from . import VERSION
from .daemon import Daemon, state_lock
from .encoding import PRESETS, detect, plans
from .settings import Settings, Store, state_path
from .transfer import DownloadError


WEB = Path(__file__).with_name('web')
ASSETS = {'index.html', 'panel.css', 'panel.js', 'logo.svg', 'cinema-pattern.svg'}
COOKIE = 'media_demon_session'


def derive(password, salt):
  return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=3, maxmem=64*1024**2).hex()


def check_access(request):
  peer = ipaddress.ip_address(request.remote)
  if not (peer.is_private or peer.is_loopback or peer in ipaddress.ip_network('100.64.0.0/10')):
    raise web.HTTPForbidden()
  if request.method == 'POST':
    if (request.headers.get('X-Media-Demon') != '1' or request.content_type != 'application/json'
        or request.headers.get('Origin') != f'{request.scheme}://{request.host}'):
      raise web.HTTPForbidden()


@web.middleware
async def protect(request, handler):
  check_access(request)
  try:
    response = await handler(request)
  except (DownloadError, ValueError, UnicodeError) as error:
    message = str(error) if isinstance(error, DownloadError) else 'Не удалось прочитать данные'
    response = web.json_response({'error': message}, status=400)
  except (OSError, sqlite3.Error):
    response = web.json_response({'error': 'Проверьте доступ к каталогу состояния и свободное место'}, status=503)
  response.headers.update({
    'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
    'Content-Security-Policy': "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'",
  })
  return response


async def body(request):
  value = await request.json()
  if not isinstance(value, dict):
    raise DownloadError('Нужен объект настроек')
  return value


async def asset(request):
  name = request.match_info.get('name', 'index.html')
  if name not in ASSETS:
    raise web.HTTPNotFound()
  return web.FileResponse(WEB / name)


class Panel:
  def __init__(self, args, store):
    self.args = args
    self.store = store
    saved = store.get('config')
    self.config = Settings(**saved) if saved else Settings.environment(args)
    self.admin = store.get('admin')
    self.code = '' if self.admin else secrets.token_urlsafe(15)
    self.sessions = {}
    self.auth_lock = asyncio.Lock()
    self.failures = []
    self.worker = self.system = None
    self.changed = asyncio.Event()
    self.stop = asyncio.Event()
    self.error = ''

  def app(self):
    app = web.Application(client_max_size=64*1024, middlewares=[protect])
    app.add_routes([
      web.get('/', asset), web.get('/{name}', asset), web.get('/api/state', self.status),
      web.post('/api/login', self.login), web.post('/api/logout', self.logout),
      web.post('/api/settings', self.save),
    ])
    return app

  def authenticated(self, request):
    return self.sessions.get(request.cookies.get(COOKIE), 0) > time.monotonic()

  async def login(self, request):
    data = await body(request)
    password, code = data.get('password'), data.get('code', '')
    if not isinstance(password, str) or not isinstance(code, str) or len(password) > 256:
      raise DownloadError('Проверьте пароль')
    async with self.auth_lock:
      now = time.monotonic()
      self.failures = [t for t in self.failures if now - t < 60]
      if len(self.failures) >= 8:
        return web.json_response({'error': 'Слишком много попыток. Повторите через минуту'}, status=429)
      self.failures.append(now)
      if not self.admin:
        if not secrets.compare_digest(code.encode(), self.code.encode()):
          raise DownloadError('Проверьте одноразовый код в журнале демона')
        if len(password) < 12:
          raise DownloadError('Задайте пароль длиной от 12 символов')
        salt = secrets.token_hex(16)
        admin = dict(salt=salt, digest=await asyncio.to_thread(derive, password, salt))
        self.store.put('admin', admin)
        self.admin, self.code = admin, ''
      else:
        digest = await asyncio.to_thread(derive, password, self.admin['salt'])
        if not secrets.compare_digest(digest, self.admin['digest']):
          raise DownloadError('Неверный пароль')
      self.failures.clear()
      self.sessions = {key: t for key, t in self.sessions.items() if t > now}
      if len(self.sessions) >= 16:
        self.sessions.pop(next(iter(self.sessions)))
      token = secrets.token_urlsafe(32)
      self.sessions[token] = now + 43200
      response = web.json_response({'ok': True})
      response.set_cookie(COOKIE, token, httponly=True, samesite='Strict', secure=request.secure, max_age=43200)
      return response

  async def logout(self, request):
    self.sessions.pop(request.cookies.get(COOKIE), None)
    response = web.json_response({'ok': True})
    response.del_cookie(COOKIE)
    return response

  async def status(self, request):
    if not self.authenticated(request):
      return web.json_response(dict(authenticated=False, setup=not self.admin))
    daemon = self.worker
    system = self.system
    options = {}
    if system:
      for preset in PRESETS:
        encoders = plans(system, preset)
        if encoders and system['ffmpeg']:
          options[preset] = dict(name=encoders[0].name, args=encoders[0].arguments())
    return web.json_response(dict(
      authenticated=True, version=VERSION, config=self.config.public(), system=system, options=options,
      connected=bool(daemon and daemon.socket and not daemon.socket.closed),
      error=self.error or (daemon.connection_error if daemon else ''),
      pending=bool(daemon and daemon.reload_pending), count=daemon.library.count if daemon else 0,
      library=daemon.library.status if daemon else '', working=bool(daemon and daemon.lease),
      stage=daemon.meter.status if daemon and daemon.lease else '',
      progress=daemon.meter.data.get('progress') if daemon and daemon.lease else None,
    ))

  async def save(self, request):
    if not self.authenticated(request):
      raise web.HTTPUnauthorized()
    values = await body(request)
    config = self.config.update(values)
    if not self.system or not self.system['ffmpeg']:
      raise DownloadError('Проверка FFmpeg и FFprobe не завершена')
    if not plans(self.system, config.preset):
      raise DownloadError('Кодировщик недоступен. Выберите «Скорость»')
    daemon = self.worker
    if daemon and daemon.lease and (self.config.server, self.config.internal, self.config.key) != (
        config.server, config.internal, config.key):
      raise DownloadError('Дождитесь завершения задания перед сменой сервера или ключа')
    self.store.put('config', asdict(config))
    self.config = config
    if daemon and daemon.settings != config:
      daemon.reload_pending = True
      if not daemon.lease:
        daemon.stop.set()
    self.changed.set()
    return web.json_response(dict(pending=bool(daemon and daemon.lease and daemon.reload_pending)))

  async def supervise(self):
    # Recheck on each start: GPU visibility can change when a container is recreated.
    self.system = await asyncio.to_thread(detect)
    self.store.put('hardware', self.system)
    while not self.stop.is_set():
      self.changed.clear()
      self.error = ''
      try:
        if not self.system['ffmpeg']:
          raise DownloadError('Не найдены FFmpeg и FFprobe. Установите их и перезапустите демон')
        if not plans(self.system, self.config.preset):
          raise DownloadError('Нет доступных кодировщиков. Выберите «Скорость»')
        self.worker = Daemon(self.args, self.config, self.system)
      except (DownloadError, OSError, sqlite3.Error) as exc:
        self.error = str(exc) if isinstance(exc, DownloadError) else 'Проверьте каталог состояния'
        print(self.error, file=sys.stderr)
        await self.changed.wait()
        continue
      try:
        print(f'Media Vault {VERSION} • {self.config.preset} • {plans(self.system, self.config.preset)[0].name}',
              file=sys.stderr)
        await self.worker.run_locked()
      finally:
        self.worker = None

  def shutdown(self):
    self.stop.set()
    self.changed.set()
    if self.worker:
      self.worker.stop.set()


async def serve_panel(args):
  host = os.getenv('MEDIA_WEB_HOST', '0.0.0.0')
  port = int(os.getenv('MEDIA_WEB_PORT', '8787'))
  state = state_path()
  state.mkdir(mode=0o700, parents=True, exist_ok=True)
  loop = asyncio.get_running_loop()
  with state_lock(state):
    panel = Panel(args, Store(state))
    for sig in (signal.SIGINT, signal.SIGTERM):
      loop.add_signal_handler(sig, panel.shutdown)
    runner = web.AppRunner(panel.app(), access_log=None, shutdown_timeout=3)
    await runner.setup()
    try:
      await web.TCPSite(runner, host, port).start()
      port = runner.addresses[0][1]
      address = os.getenv('MEDIA_WEB_ADDRESS') or host
      if address == '0.0.0.0':
        address = '127.0.0.1'
        try:
          address = socket.gethostbyname(socket.gethostname())
        except OSError:
          pass
      print(f'Панель Media Demon • http://{address}:{port}/ • в Docker используйте IP хоста в локальной сети',
            file=sys.stderr, flush=True)
      if panel.code:
        print(f'Первоначальная настройка. Одноразовый код входа • {panel.code}', file=sys.stderr, flush=True)
      await panel.supervise()
    finally:
      await runner.cleanup()
