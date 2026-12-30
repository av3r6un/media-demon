import argparse
import asyncio
import os
import re
import shutil
import sqlite3
import sys
from getpass import getpass
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar
from yarl import URL

from . import VERSION
from .convert import audio_language, convert, language, subtitles
from .metadata import download_cover, write_metadata
from .paths import media_path, output_directory
from .rezka import RezkaError, streams
from .transfer import DownloadError, cdn_session, download_video


class Progress:
  def __init__(self):
    self.last = -1

  def __call__(self, value):
    if value <= self.last:
      return
    self.last = value
    stage = 'Загрузка' if value < 50 else 'Конвертация' if value < 100 else 'Готово'
    end = '\r' if sys.stderr.isatty() and value < 100 else '\n'
    print(f'{value:3}%  {stage:<12}', file=sys.stderr, end=end, flush=True)


async def api(server, method, path, token, **kwargs):
  base = URL(server)
  local = base.host in {'localhost', '127.0.0.1', '::1'}
  if not base.host or base.user or base.password or not (base.scheme == 'https' or (local and base.scheme == 'http')):
    raise DownloadError('Для API нужен HTTPS или локальный HTTP-сервер')
  async with ClientSession(timeout=ClientTimeout(total=60), cookie_jar=DummyCookieJar()) as http:
    async with http.request(method, base.origin() / 'api' / path, allow_redirects=False,
                            headers={'Authorization': f'Bearer {token}'}, **kwargs) as result:
      try:
        payload = await result.json()
      except (ValueError, ClientError):
        raise DownloadError(f'API вернул HTTP {result.status} без JSON') from None
      if result.status not in (200, 201) or payload.get('status') != 'success':
        raise DownloadError(f"API HTTP {result.status}. {payload.get('message', 'Ошибка запроса')}")
      return payload['body']


async def download(args):
  key = os.getenv('MEDIA_CLIENT_KEY')
  cookies = os.getenv('REZKA_COOKIES')
  if not key or not cookies:
    raise DownloadError('Задайте MEDIA_CLIENT_KEY и REZKA_COOKIES')
  if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
    raise DownloadError('Нужны ffmpeg и ffprobe')
  params = {'translator_id': args.translator_id}
  if args.season is not None:
    params.update(season=args.season, episode=args.episode)
  meta = await api(args.server, 'GET', f'client/media/{args.uid}', key, params=params)
  provider = meta['provider']
  destination = output_directory(meta['media_type'], args.output) / media_path(meta)
  output = destination.parent
  output.mkdir(parents=True, exist_ok=True)
  if destination.exists():
    raise DownloadError(f'Файл уже существует. {destination}')
  sources = await streams(provider['id'], provider['path'], cookies, args.translator_id, args.season, args.episode)
  progress = Progress()
  progress(0)
  with TemporaryDirectory(dir=output, prefix='.media-') as tmp:
    folder = Path(tmp)
    async with cdn_session(args.workers) as http:
      subtitle = await subtitles(http, sources['subtitles'], args.subtitle_lang, folder)
      cover = await download_cover(http, args.server, meta.get('cover_url'), folder)
      source, duration = await download_video(http, sources['streams'], folder, args.workers, progress)
    audio = args.audio_lang or audio_language(meta['translator'])
    if audio == 'und' and not args.audio_lang:
      audio = language(meta.get('original_language'))
    result = folder / 'output.mp4'
    await convert(source, duration, subtitle, cover, audio, result, progress)
    await asyncio.to_thread(write_metadata, result, meta)
    # Publish only a complete file and never replace another launch's result.
    os.link(result, destination)
  progress(100)
  print(destination)


async def run(args):
  if args.command == 'reset-panel':
    from .daemon import state_lock
    from .settings import Store, state_path
    state = state_path()
    with state_lock(state):
      Store(state).put('admin', None)
    print('Пароль панели сброшен. Запустите демон и получите новый код из журнала.')
    return
  if args.command == 'daemon':
    from .daemon import serve
    await serve(args)
    return
  if args.command == 'download':
    await download(args)
    return
  admin = os.getenv('MEDIA_ADMIN_TOKEN') or getpass('Access JWT администратора: ')
  if args.command == 'register':
    client = await api(args.server, 'POST', 'clients', admin, json={'data': {'name': args.name}})
    print(f"Клиент {client['uid']}. Сохраните ключ, повторно он не выдаётся.", file=sys.stderr)
    print(client['key'])
  elif args.command == 'list':
    for client in await api(args.server, 'GET', 'clients', admin):
      print(client['uid'], client['name'])
  else:
    await api(args.server, 'DELETE', f'clients/{args.client_uid}', admin)
    print('Ключ отозван')


def positive(value):
  if not re.fullmatch('[1-9][0-9]{0,8}', value):
    raise argparse.ArgumentTypeError('Нужно положительное целое число до 9 цифр')
  return int(value)


def lang(value):
  if not re.fullmatch('[a-z]{3}', value):
    raise argparse.ArgumentTypeError('Нужен трёхбуквенный код языка, например rus или eng')
  return value


def create_parser():
  parser = argparse.ArgumentParser(description='Media Vault Downloader')
  parser.add_argument('--server', default=os.getenv('MEDIA_SERVER', 'https://media.xho.st'))
  parser.add_argument('--version', action='version', version=VERSION)
  commands = parser.add_subparsers(dest='command', required=True)
  commands.add_parser('reset-panel', help='Сбросить пароль панели остановленного демона')
  commands.add_parser('register', help='Выпустить ключ клиента').add_argument('name')
  commands.add_parser('list', help='Показать зарегистрированные клиенты')
  commands.add_parser('revoke', help='Отозвать ключ клиента').add_argument('client_uid')
  daemon = commands.add_parser('daemon', help='Принимать задания от Media Vault')
  daemon.add_argument('--workers', type=positive, default=12)
  job = commands.add_parser('download', help='Скачать фильм или серию')
  job.add_argument('uid')
  job.add_argument('translator_id', type=positive)
  job.add_argument('--season', type=positive)
  job.add_argument('--episode', type=positive)
  job.add_argument('--audio-lang', type=lambda s: None if s == 'auto' else lang(s),
                   default=os.getenv('MEDIA_AUDIO_LANG') or 'auto',
                   help='Язык аудиодорожки в MP4 (MEDIA_AUDIO_LANG, по умолчанию auto)')
  job.add_argument('--subtitle-lang', type=lambda s: s if s in ('auto', 'off') else lang(s),
                   default=os.getenv('MEDIA_SUBTITLE_LANG') or 'auto',
                   help='Язык субтитров или off (MEDIA_SUBTITLE_LANG, по умолчанию auto)')
  job.add_argument('--workers', type=positive, default=12)
  job.add_argument('--output', type=Path, help='Каталог для этой загрузки вместо MEDIA_OUTPUT_TV или MEDIA_OUTPUT_MOVIE')
  return parser


def main():
  parser = create_parser()
  args = parser.parse_args()
  if args.command == 'download':
    if (args.season is None) != (args.episode is None):
      parser.error('Укажите --season и --episode вместе')
    if not re.fullmatch('[A-Za-z0-9_-]{1,8}', args.uid) or args.workers > 64:
      parser.error('Проверьте UID и число параллельных загрузок (1–64)')
  if args.command == 'daemon' and args.workers > 64:
    parser.error('Число параллельных загрузок должно быть от 1 до 64')
  if args.command == 'revoke' and not re.fullmatch('[a-f0-9]{32}', args.client_uid):
    parser.error('Некорректный UID клиента')
  try:
    asyncio.run(run(args))
  except (ClientError, TimeoutError) as error:
    parser.exit(1, f'Ошибка соединения ({type(error).__name__})\n')
  except (DownloadError, RezkaError, OSError, sqlite3.Error, ValueError) as error:
    parser.exit(1, f'Ошибка. {error}\n')
  except KeyboardInterrupt:
    parser.exit(130, 'Загрузка прервана\n')


if __name__ == '__main__':
  main()
