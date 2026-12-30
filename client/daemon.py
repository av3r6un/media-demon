"""Outbound worker connection, one durable assignment and a resumable HTTP sender."""

import asyncio
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from aiohttp import ClientError, ClientResponseError, ClientSession, ClientTimeout, DummyCookieJar, WSMsgType
from yarl import URL

from . import VERSION
from .convert import audio_language, convert, language, subtitles
from .encoding import detect, plans
from .settings import Settings, state_path
from .library import Library, inspect_mp4
from .metadata import download_cover, write_metadata
from .rezka import RezkaError, streams
from .transfer import DownloadError, cdn_session, download_video


def digest(path):
  with path.open('rb') as file:
    return hashlib.file_digest(file, 'sha256').hexdigest()


class Meter:
  def __init__(self):
    self.details = {}
    self.stage('checking')

  def stage(self, status, offset=0):
    self.status = status
    self.data = {}
    self.previous = offset
    self.start = monotonic()

  def __call__(self, value):
    if value >= 50 and self.status != 'converting':
      self.stage('converting')
    self.data['progress'] = value * 2 if value < 50 else (value - 50) * 2

  def received(self, size, total):
    self.data.update(received=size, total=total)
    if total:
      self.data['progress'] = size * 100 // total
    if size < self.previous:
      self.previous, self.start = size, monotonic()
      self.data.pop('speed', None)

  def report(self):
    current = self.data.get('received')
    elapsed = monotonic() - self.start
    if current is not None and elapsed >= 1:
      self.data['speed'] = int((current - self.previous) / elapsed) or None
      self.previous, self.start = current, monotonic()
    return dict(status=self.status, **self.data, **self.details)


class Daemon:
  def __init__(self, args, settings=None, system=None):
    self.settings = settings or Settings.environment(args)
    self.settings.validate()
    self.system = system
    self.reload_pending = False
    self.connection_error = ''
    self.workers = self.settings.workers
    self.server = URL(self.settings.internal or self.settings.server).origin()
    self.key = self.settings.key
    self.cookies = self.settings.cookies
    self.headers = {'Authorization': f'Bearer {self.key}'}
    self.keep = self.settings.keep
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
      raise DownloadError('Нужны ffmpeg и ffprobe')
    self.state = state_path()
    self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    self.spool = self.state / '.pending'
    self.spool.mkdir(mode=0o700, exist_ok=True)
    self.library = Library(self.state, self.keep, {
      'movie': Path(self.settings.movies).resolve(), 'tv': Path(self.settings.shows).resolve(),
    })
    self.journal = self.state / 'active.json'
    self.assignment = self.read_assignment()
    self.stop = asyncio.Event()
    self.stopping = threading.Event()
    self.socket = self.task = None
    self.meter = Meter()
    self.last_ack = monotonic()
    self.outcome = None

  def read_assignment(self):
    if not self.journal.is_file():
      return {}
    try:
      entry = json.loads(self.journal.read_text())
      if (isinstance(entry, dict) and entry.get('type') == 'run' and type(entry.get('id')) is int
          and isinstance(entry.get('request'), dict) and isinstance(entry.get('profile'), dict)
          and isinstance(entry.get('lease'), str) and re.fullmatch('[a-f0-9]{32}', entry['lease'])
          and entry.get('server', str(self.server)) == str(self.server)):
        return entry
    except (ValueError, UnicodeError):
      pass
    print('Журнал назначения недействителен. Ожидаем решение сервера.', file=sys.stderr)
    return {}

  def stats(self):
    paths = [self.state, *self.library.roots.values()] if self.keep else [self.state]
    try:
      free = min(shutil.disk_usage(path).free for path in paths if path.is_dir())
    except (OSError, ValueError):
      free = None
    return dict(version=VERSION, keep=self.keep, count=self.library.count, library=self.library.status, free=free)

  @property
  def lease(self):
    return self.assignment.get('lease')

  @property
  def prepared(self):
    if not re.fullmatch('[a-f0-9]{32}', self.lease or ''):
      raise ValueError('Некорректное назначение')
    # A failed transfer can be retried under a new lease without re-fetching
    # the only completed copy. Scope it to the originating server and profile.
    identity = [str(self.server), self.assignment['request'], self.assignment['profile']]
    name = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return self.spool / f'{name}.mp4'

  async def send(self, kind, **data):
    if self.socket and not self.socket.closed:
      await self.socket.send_json(dict(type=kind, lease=self.lease, **data))

  async def save_local(self, meta, profile):
    stop = threading.Event()
    copy = asyncio.create_task(asyncio.to_thread(self.library.save, self.prepared, meta, profile, stop))
    try:
      await asyncio.shield(copy)
    except asyncio.CancelledError:
      stop.set()
      await asyncio.gather(copy, return_exceptions=True)
      raise

  async def metadata(self, uid, params):
    for attempt in range(5):
      try:
        async with self.http.get(self.server / 'api/client/media' / uid, params=params,
                                 headers=self.headers, allow_redirects=False) as response:
          if response.status in (400, 401, 403, 404):
            raise DownloadError('Сервер отклонил запрос метаданных')
          response.raise_for_status()
          return (await response.json())['body']
      except (ClientError, TimeoutError):
        if attempt == 4:
          raise
        await asyncio.sleep(2**attempt)

  async def prepare(self):
    request = self.assignment['request']
    profile = self.assignment['profile']
    uid = request['media_uid']
    params = {k: v for k, v in request.items() if k != 'media_uid' and v is not None}
    meta = await self.metadata(uid, params)
    if meta['uid'] != uid or meta['translator']['id'] != 238:
      raise DownloadError('Метаданные не соответствуют назначению')
    rank, local = await asyncio.to_thread(self.library.find, meta, profile)
    if self.prepared.is_file():
      if self.keep and rank != 2:
        await self.save_local(meta, profile)
      return self.prepared
    if rank == 2:
      return local
    provider = meta['provider']
    sources = {'subtitles': []}
    if not local or profile['subtitles'] != 'off':
      sources = await streams(provider['id'], provider['path'], self.cookies, request['translator_id'],
                              request['season'], request['episode'])
    with TemporaryDirectory(dir=self.state, prefix='.media-') as name:
      tmp = Path(name)
      async with cdn_session(self.workers) as http:
        tracks = await subtitles(http, sources['subtitles'], profile['subtitles'], tmp)
        self.meter.details['subtitles'] = [t[3] for t in tracks]
        cover = await download_cover(http, self.server, meta.get('cover_url'), tmp)
        if local:
          source, duration = local, None
        else:
          self.meter.stage('downloading')
          source, duration = await download_video(http, sources['streams'], tmp, self.workers, self.meter)
      self.meter.stage('converting')
      audio = profile['audio']
      if audio == 'auto':
        audio = language(meta.get('original_language'))
        if audio == 'und':
          audio = audio_language(meta['translator'])
      output = tmp / 'output.mp4'
      preset = profile.get('preset', 'speed')
      if preset != 'speed' and self.system is None:
        self.system = await asyncio.to_thread(detect)
      encoders = plans(self.system, preset)
      await convert(source, duration, tracks, cover, audio, output, self.meter, encoders)
      self.meter.stage('finalizing')
      await asyncio.to_thread(write_metadata, output, meta)
      await asyncio.to_thread(inspect_mp4, output)
      # Both directories belong to the same private state volume.
      output.replace(self.prepared)
    if self.keep:
      await self.save_local(meta, profile)
    return self.prepared

  async def chunks(self, path, offset, size, deadline):
    loop = asyncio.get_running_loop()
    with path.open('rb') as file:
      file.seek(offset)
      while offset < size:
        chunk = await asyncio.to_thread(file.read, min(512 * 1024, size - offset))
        if not chunk:
          raise DownloadError('Изменился размер файла')
        yield chunk
        offset += len(chunk)
        self.meter.received(offset, size)
        deadline.reschedule(loop.time() + 90)
    # Once the body has drained, leave time for server-side SHA-256 verification.
    deadline.reschedule(loop.time() + 600)

  async def upload(self, path):
    self.meter.stage('finalizing')
    info = await asyncio.to_thread(inspect_mp4, path)
    self.meter.details.update(height=info['video']['height'],
                              subtitles=[s.get('tags', {}).get('handler_name', '') for s in info['subs']])
    size = path.stat().st_size
    sha = await asyncio.to_thread(digest, path)
    url = self.server / 'api/client/uploads' / str(self.assignment['id'])
    headers = {**self.headers, 'X-Lease': self.lease}
    proof = dict(size=size, sha256=sha)
    self.meter.stage('uploading')
    for attempt in range(10):
      method = 'POST'
      try:
        if not self.socket or self.socket.closed:
          raise ConnectionError
        async with self.http.post(url, json=dict(data={**proof, **self.meter.details}),
                                  headers=headers, allow_redirects=False) as response:
          if response.status == 507:
            raise OSError(errno.ENOSPC, 'Недостаточно места')
          response.raise_for_status()
          result = (await response.json())['body']
          if result == dict(confirmed=True, **proof):
            return
          offset = result.get('offset')
          if type(offset) is not int or not 0 <= offset <= size:
            raise DownloadError('Сервер вернул некорректное смещение')
        self.meter.stage('uploading', offset)
        self.meter.received(offset, size)
        await self.send('progress', **self.meter.report())
        method = 'PUT'
        print(f"Задание {self.assignment['id']}. PUT, попытка {attempt+1}/10, смещение {offset} из {size}",
              file=sys.stderr)
        upload_headers = {**headers, 'Upload-Offset': str(offset), 'Content-Length': str(size-offset)}
        # sock_read does not cover a proxy that stops accepting request bytes.
        # A long healthy transfer has no fixed total duration.
        async with asyncio.timeout(90 if offset < size else 600) as deadline:
          body = self.chunks(path, offset, size, deadline) if offset < size else b''
          timeout = ClientTimeout(total=None, connect=15, sock_read=600)
          async with self.http.put(url, data=body, headers=upload_headers,
                                   allow_redirects=False, timeout=timeout) as response:
            if response.status == 507:
              raise OSError(errno.ENOSPC, 'Недостаточно места')
            response.raise_for_status()
            if (await response.json())['body'] == proof:
              return
          raise DownloadError('Неверное подтверждение передачи')
      except (ClientError, ConnectionError, TimeoutError, DownloadError) as exc:
        # Never log headers, signed URLs or the response body.
        status = exc.status if isinstance(exc, ClientResponseError) else None
        reason = f'HTTP {status}' if status else type(exc).__name__
        print(f"Задание {self.assignment['id']}. {method}, попытка {attempt+1}/10, ошибка {reason}",
              file=sys.stderr)
        if status in (400, 401, 403, 404, 405, 413):
          raise
        # Re-read the authoritative offset after any ambiguous write.
        if attempt < 9:
          await asyncio.sleep(min(2**attempt, 12))
    raise DownloadError('Передача не подтверждена')

  async def work(self):
    try:
      path = await self.prepare()
      await self.upload(path)
      self.outcome = 'ready'
    except Exception as exc:
      print(f'Не удалось выполнить задание ({type(exc).__name__})', file=sys.stderr)
      if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
        self.outcome = 'space'
      elif isinstance(exc, ClientResponseError) and exc.status == 413 and self.meter.status == 'uploading':
        self.outcome = 'too_large'
      elif isinstance(exc, RezkaError):
        self.outcome = 'source'
      else:
        self.outcome = 'transfer' if self.meter.status == 'uploading' else 'processing'

  async def reset(self, outcome):
    if self.task:
      self.task.cancel()
      await asyncio.gather(self.task, return_exceptions=True)
    if self.lease:
      # Only the daemon's private spool is disposable. Never unlink library paths.
      if outcome in ('ready', 'cancelled'):
        self.prepared.unlink(missing_ok=True)
      self.journal.unlink(missing_ok=True)
    self.assignment = {}
    self.task = self.outcome = None
    if self.reload_pending:
      self.stop.set()
    elif self.library.status == 'ready':
      await self.send('idle')

  async def handle(self, data):
    if self.stop.is_set():
      return
    kind = data['type']
    if kind == 'probe':
      rank, _ = await asyncio.to_thread(self.library.find, data['media'], self.settings.profile(data['profile']))
      await self.send('probe', token=data['token'], rank=rank)
    elif kind == 'reset':
      await self.reset(data.get('outcome'))
    elif kind in ('cancel', 'abandon') and self.lease == data['lease']:
      await self.reset('cancelled' if kind == 'cancel' else None)
    elif kind == 'run':
      if self.lease and data['lease'] != self.lease:
        raise ValueError('Конфликт назначения')
      self.last_ack = monotonic()
      if self.task is None:
        # Pin the local preset across reconnects and restarts of the same lease.
        profile = self.assignment['profile'] if self.lease else self.settings.profile(data['profile'])
        entry = dict(data, server=str(self.server), profile=profile)
        tmp = self.journal.with_suffix('.tmp')
        with tmp.open('w') as stream:
          json.dump(entry, stream)
          stream.flush()
          os.fsync(stream.fileno())
        tmp.replace(self.journal)
        self.assignment = entry
        self.meter = Meter()
        self.task = asyncio.create_task(self.work())
    elif kind == 'ack' and self.lease == data.get('lease'):
      self.last_ack = monotonic()

  async def report(self):
    tick = 0
    while True:
      await asyncio.sleep(1)
      tick += 1
      if self.task and monotonic() - self.last_ack > 50:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.task = self.outcome = None
        if self.socket:
          await self.socket.close()
      if not self.socket or self.socket.closed:
        continue
      try:
        if tick % 10 == 0:
          await self.send('heartbeat', **self.stats())
        if self.outcome:
          if self.outcome != 'ready':
            await self.send('failed', reason=self.outcome)
          await self.reset(self.outcome)
        elif self.task:
          await self.send('progress', **self.meter.report())
      except (ConnectionError, ClientError):
        continue

  async def scan(self):
    while True:
      try:
        self.library.status = 'scanning'
        with suppress(ConnectionError, ClientError):
          await self.send('heartbeat', **self.stats())
        await asyncio.to_thread(self.library.scan, self.stopping)
      except Exception as exc:
        self.library.status = 'error'
        print(f'Ошибка индекса ({type(exc).__name__})', file=sys.stderr)
      with suppress(ConnectionError, ClientError):
        await self.send('heartbeat', **self.stats())
        if not self.lease and self.library.status == 'ready':
          await self.send('idle')
      if self.library.status == 'ready':
        print(f'Индекс готов. Файлов: {self.library.count}', file=sys.stderr)
      await asyncio.sleep(900 if self.library.status == 'ready' else 30)

  async def connect(self):
    delay = 1
    while True:
      try:
        async with self.http.ws_connect(self.server / 'api/client/events', headers=self.headers,
                                        heartbeat=15, max_msg_size=65536) as ws:
          await ws.send_json(dict(type='hello', lease=self.lease, id=self.assignment.get('id'), **self.stats()))
          first = await ws.receive_json(timeout=15)
          self.socket = ws
          self.connection_error = ''
          print('Соединение с Media Vault установлено', file=sys.stderr)
          await self.handle(first)
          delay = 1
          async for frame in ws:
            if frame.type != WSMsgType.TEXT:
              break
            await self.handle(frame.json())
      except (ClientError, ConnectionError, TimeoutError, ValueError, TypeError, OSError, sqlite3.Error) as exc:
        status = getattr(exc, 'status', None)
        reason = {401: 'ключ недействителен', 409: 'ключ уже подключён'}.get(status, type(exc).__name__)
        self.connection_error = {401: 'Сервер отклонил ключ клиента', 409: 'Ключ уже используется другим демоном'}.get(
          status, 'Нет связи с Media Vault. Повторяем подключение…')
        print(f'Повторное подключение через {delay} с ({reason})', file=sys.stderr)
      finally:
        self.socket = None
      await asyncio.sleep(delay)
      delay = min(delay * 2, 30)

  async def run(self):
    with state_lock(self.state):
      self.assignment = self.read_assignment()
      print(f'Media Vault {VERSION}. Запускаем демон', file=sys.stderr)
      await self.run_locked()

  async def run_locked(self):
    async with ClientSession(timeout=ClientTimeout(total=60), cookie_jar=DummyCookieJar()) as self.http:
      tasks = [asyncio.create_task(fn()) for fn in (self.connect, self.report, self.scan, self.stop.wait)]
      try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
          task.result()
      finally:
        self.stopping.set()
        if self.task:
          tasks.append(self.task)
        for task in tasks:
          task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@contextmanager
def state_lock(state):
  import fcntl
  with (state / '.daemon.lock').open('a') as lock:
    try:
      fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
      raise DownloadError('Каталог MEDIA_STATE уже используется демоном') from None
    yield


async def serve(args):
  from .panel import serve_panel
  await serve_panel(args)
