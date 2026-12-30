"""Private per-installation configuration, separate from the disposable Plex index."""

import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path

from yarl import URL

from .encoding import PRESETS
from .paths import output_directory
from .transfer import DownloadError


def state_path():
  return Path(os.getenv('MEDIA_STATE') or 'downloads/.vault').resolve()


class Store:
  def __init__(self, state):
    self.path = state / 'settings.sqlite'
    self.path.touch(mode=0o600, exist_ok=True)
    self.path.chmod(0o600)
    with closing(sqlite3.connect(self.path)) as db, db:
      db.execute('CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)')

  def get(self, name):
    with closing(sqlite3.connect(self.path)) as db:
      row = db.execute('SELECT value FROM settings WHERE name=?', (name,)).fetchone()
      return json.loads(row[0]) if row else None

  def put(self, name, value):
    with closing(sqlite3.connect(self.path)) as db, db:
      db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (name, json.dumps(value)))


@dataclass(frozen=True)
class Settings:
  server: str
  internal: str
  key: str
  cookies: str
  keep: bool
  movies: str
  shows: str
  workers: int
  audio: str
  subtitles: str
  preset: str

  @classmethod
  def environment(cls, args):
    keep = os.getenv('MEDIA_KEEP_LOCAL', 'true').strip().lower()
    if keep not in ('1', 'true', 'yes', '0', 'false', 'no'):
      raise DownloadError('MEDIA_KEEP_LOCAL должен быть true или false')
    key = os.getenv('MEDIA_CLIENT_KEY', '').strip()
    cookies = os.getenv('REZKA_COOKIES', '').strip()
    default = 'speed' if key and cookies else 'balance'
    return cls(args.server, os.getenv('MEDIA_INTERNAL_SERVER', '').strip(), key, cookies,
               keep in ('1', 'true', 'yes'), str(output_directory('movie').resolve()),
               str(output_directory('tv').resolve()), args.workers, os.getenv('MEDIA_AUDIO_LANG') or 'server',
               os.getenv('MEDIA_SUBTITLE_LANG') or 'server', os.getenv('MEDIA_PRESET') or default)

  def validate(self):
    for name, value in asdict(self).items():
      if name not in ('keep', 'workers') and (not isinstance(value, str) or re.search(r'[\x00-\x1f\x7f]', value)):
        raise DownloadError('Проверьте текстовые поля. Переносы строк недопустимы')
    if not self.key or not self.cookies:
      raise DownloadError('Заполните ключ клиента и cookies (MEDIA_CLIENT_KEY и REZKA_COOKIES)')
    if not re.fullmatch(r'mvc_[\w.-]+', self.key, re.ASCII) or len(self.key) > 1024:
      raise DownloadError('Проверьте формат MEDIA_CLIENT_KEY')
    for address in (self.server, self.internal or self.server):
      try:
        url = URL(address)
        if (url.scheme not in ('http', 'https') or not url.host or url.user is not None or url.password
            or url.path != '/' or url.query_string or url.fragment or not url.port
            or re.search(r'\s', address) or '\\' in address):
          raise ValueError
        if address == self.server and url.scheme == 'http' and url.host not in ('localhost', '127.0.0.1', '::1'):
          raise ValueError
      except ValueError:
        raise DownloadError('Укажите HTTPS-адрес сервера без пути. HTTP разрешён для внутреннего адреса и localhost') from None
    if type(self.keep) is not bool or type(self.workers) is not int or not 1 <= self.workers <= 64:
      raise DownloadError('Число параллельных загрузок должно быть от 1 до 64')
    if self.preset not in PRESETS:
      raise DownloadError('Выберите один из трёх пресетов')
    if (not re.fullmatch('server|auto|[a-z]{3}', self.audio) or self.audio == 'off'
        or not re.fullmatch('server|auto|[a-z]{3}', self.subtitles)):
      raise DownloadError('Укажите трёхбуквенный код языка, например eng')
    for folder in (self.movies, self.shows):
      path = Path(folder)
      if not path.is_absolute() or path.resolve() == Path('/') or path.resolve().is_relative_to(state_path()):
        raise DownloadError('Нужны абсолютные пути библиотек за пределами каталога состояния')

  def public(self):
    data = asdict(self)
    for name in ('key', 'cookies'):
      data[name + '_set'] = bool(data.pop(name))
    return data

  def update(self, values):
    data = asdict(self)
    if values.keys() - data.keys():
      raise DownloadError('Неизвестный параметр')
    for name, value in values.items():
      if isinstance(value, str):
        value = value.strip()
      if name not in ('key', 'cookies') or value:
        data[name] = value
    updated = Settings(**data)
    updated.validate()
    if ((self.internal or self.server) != (updated.internal or updated.server)
        and self.key and not str(values.get('key', '')).strip()):
      raise DownloadError('При смене адреса заново введите ключ клиента')
    return updated

  def profile(self, request):
    result = dict(request)
    for name in ('audio', 'subtitles'):
      if (value := getattr(self, name)) != 'server':
        result[name] = value
    # Preserve pre-upgrade identities for resumable copy jobs.
    if self.preset != 'speed':
      result['preset'] = self.preset
    return result
