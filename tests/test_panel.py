import os
import subprocess
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipIf
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from client.convert import convert
from client.daemon import Daemon
from client.encoding import Encoder, candidates, detect, plans
from client.library import inspect_mp4
from client.panel import Panel
from client.settings import Store


class SettingsTest(IsolatedAsyncioTestCase):
  async def asyncSetUp(self):
    self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
    self.enterContext(patch.dict(os.environ, {'MEDIA_STATE': str(self.root / 'state'),
                                             'MEDIA_OUTPUT': str(self.root / 'library')}, clear=True))
    self.args = SimpleNamespace(server='https://media.example.org', workers=12)
    self.store = Store(self.root)
    self.panel = Panel(self.args, self.store)
    self.system = dict(ffmpeg='7', cores=4, encoders={'quality': ['libx265'], 'balance': ['libx265']})
    self.panel.system = self.system
    self.http = TestClient(TestServer(self.panel.app()))
    await self.http.start_server()
    self.addAsyncCleanup(self.http.close)
    self.headers = {'X-Media-Demon': '1', 'Origin': str(self.http.make_url('/').origin())}

  async def post(self, path, status=200, **values):
    response = await self.http.post('/api/'+path, headers=self.headers, json=values)
    self.assertEqual(response.status, status, await response.text())
    if status == 200:
      return await response.json()

  async def test_setup_session_secret_redaction_and_restart(self):
    for name in ('', 'panel.css', 'panel.js', 'logo.svg', 'cinema-pattern.svg'):
      async with self.http.get('/'+name) as response:
        self.assertEqual(response.status, 200)
        self.assertTrue(await response.read())
    self.assertEqual((await self.http.get('/settings.sqlite')).status, 404)
    self.assertEqual(await (await self.http.get('/api/state')).json(), dict(authenticated=False, setup=True))
    await self.post('settings', 401)
    self.assertEqual((await self.http.post('/api/login', json={})).status, 403)
    password = 'password-for-testing'
    await self.post('login', 400, password=password, code='wrong')
    code = self.panel.code
    await self.post('login', password=password, code=code)
    self.assertFalse(self.panel.code)
    state = await (await self.http.get('/api/state')).json()
    self.assertEqual(state['config']['preset'], 'balance')
    await self.post('settings', key='mvc_fixture', cookies='test=hidden')
    await self.post('settings', key='', cookies='', preset='quality', workers=4)
    state = await (await self.http.get('/api/state')).text()
    for secret in ('mvc_fixture', 'test=hidden', password, code):
      self.assertNotIn(secret, state)
    await self.post('settings', 400, server='https://new.example.org')
    await self.post('settings', 400, workers=0)
    await self.post('settings', 400, preset='-y')
    await self.post('settings', 400, cookies='bad\nheader')
    await self.post('settings', 400, movies='relative')
    await self.post('settings', 400, audio='off')
    await self.post('logout')
    await self.post('settings', 401)
    await self.post('login', 400, password='wrong', code=code)
    await self.post('login', password=password)
    again = Panel(self.args, self.store)
    self.assertEqual(again.config.preset, 'quality')
    self.assertEqual(again.config.key, 'mvc_fixture')
    self.assertEqual(again.config.cookies, 'test=hidden')
    self.assertFalse(again.code)
    self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)

  async def test_pending_change_and_profiles(self):
    await self.post('login', password='login-for-test', code=self.panel.code)
    await self.post('settings', key='mvc_example', cookies='a=b')
    with patch('client.daemon.shutil.which', return_value='/test'):
      daemon = self.panel.worker = Daemon(self.args, self.panel.config, self.system)
    profile = {'audio': 'auto', 'subtitles': 'auto'}
    daemon.assignment = dict(lease='a'*32, request={}, profile=daemon.settings.profile(profile))
    previous = daemon.prepared
    self.assertTrue((await self.post('settings', preset='quality', audio='eng'))['pending'])
    self.assertFalse(daemon.stop.is_set())
    self.assertEqual(daemon.assignment['profile']['preset'], 'balance')
    self.assertEqual(self.panel.config.profile(profile)['audio'], 'eng')
    await self.post('settings', 400, key='mvc_new')
    daemon.assignment['profile'] = self.panel.config.profile(profile)
    self.assertNotEqual(daemon.prepared, previous)
    await daemon.reset('ready')
    self.assertTrue(daemon.stop.is_set())
    self.assertEqual(replace(daemon.settings, preset='speed').profile(profile), profile)

  async def test_larger_encode_keeps_smaller_original(self):
    source, output = self.root / 'clip.mp4', self.root / 'output.mp4'
    source.write_bytes(b'original')

    async def simulate(src, duration, subs, cover, audio, dst, progress, encoder):
      dst.write_bytes(src.read_bytes() if encoder.name == 'copy' else b'much larger encode')

    with patch('client.convert.encode', side_effect=simulate):
      await convert(source, 1, [], None, 'eng', output, None, [Encoder('libx265')])
    self.assertEqual(output.read_bytes(), source.read_bytes())

  def test_encoder_choices(self):
    speed = plans(None, 'speed')[0]
    self.assertEqual(speed.arguments(), ['-c:v:0', 'copy'])
    for preset, nv, cq in [('balance', 'p5', '26'), ('quality', 'p6', '22')]:
      enc = next(candidates(preset, 8, ''))
      self.assertEqual(enc.name, 'hevc_nvenc')
      self.assertIn(nv, enc.arguments())
      self.assertIn(cq, enc.arguments())
      self.assertEqual(plans(self.system, preset)[0].name, 'libx265')


@skipIf(os.getenv('SKIP_FFMPEG_TESTS') == '1', 'Docker smoke image omits FFmpeg')
class ConversionTest(IsolatedAsyncioTestCase):
  async def test_presets_and_fallback_with_streams(self):
    import asyncio
    root = Path(self.enterContext(TemporaryDirectory()))
    source = root / 'source.mp4'
    cover = root / 'cover.png'
    Image.new('RGB', (160, 90), 'green').save(cover)
    track = root / 'en.vtt'
    track.write_text('WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n')
    await asyncio.to_thread(subprocess.run, [
      'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=24',
      '-f', 'lavfi', '-i', 'anullsrc', '-t', '1', '-c:v', 'libx264', '-crf', '8', '-c:a', 'aac', str(source),
    ], check=True)
    system = await asyncio.to_thread(detect)
    for preset in ('speed', 'balance', 'quality'):
      encoders = plans(system, preset)
      self.assertTrue(encoders)
      if preset == 'quality':
        encoders = [Encoder('missing_test_encoder'), *[e for e in encoders if e.name.startswith('lib')]]
      result = root / f'{preset}.mp4'
      await convert(source, 1, [(track, 'webvtt', 'eng', 'English')], cover, 'eng', result,
                    lambda value: None, encoders)
      info = await asyncio.to_thread(inspect_mp4, result)
      self.assertTrue(info['cover'])
      self.assertEqual(info['audio'][0]['tags']['language'], 'eng')
      self.assertEqual(info['subs'][0]['codec_name'], 'mov_text')
      expected = 'h264' if encoders[0 if preset != 'quality' else 1].name in ('copy', 'libx264') else 'hevc'
      self.assertEqual(info['video']['codec_name'], expected)
      self.assertAlmostEqual(info['duration'], 1, delta=.2)
