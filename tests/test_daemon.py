"""Run the CLI as a separate worker against a loopback-only fake Vault."""

import asyncio
import hashlib
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipIf
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from client.daemon import Daemon
from client.library import Library, inspect_mp4


class WorkerTest(IsolatedAsyncioTestCase):
  def setUp(self):
    self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
    self.env = dict(PATH=os.environ['PATH'], MEDIA_STATE=str(self.root / 'state'),
                    MEDIA_WEB_HOST='127.0.0.1', MEDIA_WEB_PORT='0',
                    MEDIA_OUTPUT=str(self.root / 'plex'), MEDIA_CLIENT_KEY='mvc_local_fixture',
                    REZKA_COOKIES='session=fixture', MEDIA_KEEP_LOCAL='false',
                    APP_VERSION='7.21', MEDIA_SERVER='http://127.0.0.1:1')

  async def launch(self, *args, **env):
    process = await asyncio.create_subprocess_exec(
      sys.executable, '-m', 'client', *args, env=self.env | env,
      stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )

    async def cleanup():
      if process.returncode is None:
        process.kill()
        await process.wait()

    self.addAsyncCleanup(cleanup)
    return process

  async def test_upload_limit_is_reported_once_without_secrets(self):
    requests = []
    app = web.Application()

    async def upload(request):
      requests.append(request.method)
      if request.method == 'POST':
        return web.json_response(dict(body=dict(offset=0)))
      raise web.HTTPRequestEntityTooLarge(max_size=1, actual_size=request.content_length)

    app.router.add_route('*', '/api/client/uploads/12', upload)
    path = self.root / 'clip.mp4'
    path.write_bytes(b'local sample')
    self.enterContext(patch.dict(os.environ, self.env, clear=True))
    self.enterContext(patch('client.daemon.shutil.which', return_value='/test'))
    self.enterContext(patch('client.daemon.inspect_mp4', return_value=dict(video=dict(height=536), subs=[])))
    errors = StringIO()
    async with TestServer(app) as server, ClientSession() as http:
      daemon = Daemon(SimpleNamespace(server=str(server.make_url('/')), workers=1))
      daemon.assignment = dict(id=12, lease='a'*32)
      daemon.http = http
      daemon.socket = SimpleNamespace(closed=False, send_json=AsyncMock())
      daemon.prepare = AsyncMock(return_value=path)
      with redirect_stderr(errors):
        await asyncio.wait_for(daemon.work(), 5)
    self.assertEqual(requests, ['POST', 'PUT'])
    self.assertEqual(daemon.outcome, 'too_large')
    self.assertIn('HTTP 413', errors.getvalue())
    self.assertNotIn('fixture', errors.getvalue())
    self.assertNotIn(daemon.lease, errors.getvalue())

  async def test_config_and_version(self):
    proc = await self.launch('--version')
    self.assertEqual((await proc.communicate())[0].strip(), b'7.21')
    proc = await self.launch('daemon', MEDIA_KEEP_LOCAL='noo')
    _, error = await asyncio.wait_for(proc.communicate(), 10)
    self.assertEqual(proc.returncode, 1)
    self.assertIn(b'MEDIA_KEEP_LOCAL', error)
    self.assertNotIn(b'fixture', error)
    proc = await self.launch('daemon', MEDIA_CLIENT_KEY='', REZKA_COOKIES='')
    line = await asyncio.wait_for(proc.stderr.readline(), 10)
    self.assertIn(b'http://127.0.0.1:', line)
    self.assertIn('Одноразовый код', (await proc.stderr.readline()).decode())

  async def test_index_upgrade_and_read_only_scan(self):
    with closing(sqlite3.connect(self.root / 'library.sqlite')) as db, db:
      db.execute('CREATE TABLE files(path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, inode INTEGER, '
                 'info TEXT, origin TEXT)')
      db.execute("INSERT INTO files VALUES ('Film (2024).mp4',1,1,1,'{}','null')")
      with patch.dict(os.environ, self.env, clear=True):
        db.commit()
        library = Library(self.root, keep=False)
        self.assertEqual(db.execute('SELECT lookup FROM files').fetchone(), ('name:film',))
        library.scan()
        self.assertEqual(library.count, 0)
        self.assertFalse((self.root / 'plex').exists())

  @skipIf(os.getenv('SKIP_FFMPEG_TESTS') == '1', 'Docker smoke image omits FFmpeg')
  async def test_reconnect_remux_retry_and_shutdown(self):
    source = self.root / 'plex' / 'Film.mp4'
    source.parent.mkdir()
    await asyncio.to_thread(subprocess.run, [
      'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:size=1920x1080:rate=1',
      '-f', 'lavfi', '-i', 'anullsrc', '-t', '3', '-c:v', 'libx264', '-c:a', 'aac',
      '-metadata:s:a:0', 'language=eng', str(source),
    ], check=True)
    original = source.read_bytes()
    state = self.root / 'state'
    state.mkdir()
    (state / 'active.json').write_text('{broken')
    ready = asyncio.Event()
    lease = 'a' * 32
    hello, metadata, reservations, sent = [], [], [], []
    assignment = dict(type='run', id=12, lease=lease,
                      request=dict(media_uid='film', translator_id=238, season=None, episode=None),
                      profile=dict(format='mp4-1080-v1', subtitles='off', audio='auto'))

    async def events(request):
      if request.headers.get('Authorization') != 'Bearer mvc_local_fixture':
        raise web.HTTPUnauthorized()
      ws = web.WebSocketResponse()
      await ws.prepare(request)
      hello.append(await ws.receive_json())
      await ws.send_json(dict(type='reset'))
      if len(hello) == 1:
        await ws.close()
        return ws
      started = False
      async for frame in ws:
        message = frame.json()
        if message['type'] == 'idle':
          if not started:
            await ws.send_json(assignment)
            started = True
          elif sent:
            ready.set()
        elif message['type'] == 'progress':
          await ws.send_json(dict(type='ack', lease=lease))
      return ws

    async def media(request):
      metadata.append(request.query.get('translator_id'))
      if len(metadata) == 1:
        raise web.HTTPServiceUnavailable()
      return web.json_response(dict(body=dict(uid='film', media_type='movie', title='Film', release=2024,
                                              original_language='en', translator={'id': 238},
                                              runtime=1, provider={})))

    async def upload(request):
      if request.headers.get('X-Lease') != lease:
        raise web.HTTPConflict()
      if request.method == 'POST':
        reservations.append((await request.json())['data'])
        if len(sent) == 1:
          return web.json_response(dict(body=dict(offset=len(sent[0]))))
        if sent:
          proof = dict(confirmed=True, size=len(sent[0]), sha256=hashlib.sha256(sent[0]).hexdigest())
          return web.json_response(dict(body=proof))
        return web.json_response(dict(body=dict(offset=0)))
      offset = len(sent[0]) if sent else 0
      if request.headers.get('Upload-Offset') != str(offset):
        raise web.HTTPConflict()
      sent.append(await request.read())
      # The bytes were persisted but the response was lost at the gateway.
      raise web.HTTPBadGateway()

    app = web.Application()
    app.router.add_get('/api/client/events', events)
    app.router.add_get('/api/client/media/film', media)
    app.router.add_route('*', '/api/client/uploads/12', upload)
    async with TestServer(app) as server:
      self.env['MEDIA_SERVER'] = str(server.make_url('/'))
      worker = await self.launch('daemon')
      try:
        await asyncio.wait_for(ready.wait(), 30)
        duplicate = await self.launch('daemon')
        _, error = await asyncio.wait_for(duplicate.communicate(), 10)
        self.assertEqual(duplicate.returncode, 1)
        self.assertIn('MEDIA_STATE', error.decode())
      finally:
        if worker.returncode is None:
          worker.terminate()
        _, error = await asyncio.wait_for(worker.communicate(), 10)
      self.assertEqual(worker.returncode, 0, error.decode())
      self.assertNotIn(b'fixture', error)
    self.assertEqual([msg['version'] for msg in hello], ['7.21', '7.21'])
    self.assertIsNone(hello[0]['lease'])
    self.assertEqual(metadata, ['238', '238'])
    self.assertEqual(len(sent), 2)
    self.assertEqual(sent[1], b'')
    self.assertEqual(len(reservations), 3)
    self.assertEqual(reservations[0]['sha256'], hashlib.sha256(sent[0]).hexdigest())
    result = self.root / 'uploaded.mp4'
    result.write_bytes(sent[0])
    self.assertEqual(inspect_mp4(result)['tags']['title'], 'Film')
    self.assertEqual(source.read_bytes(), original)
    self.assertFalse((state / 'active.json').exists())
    self.assertFalse(list((state / '.pending').iterdir()))
