"""Incremental, read-only inspection of Plex files. Provenance lives outside the MP4."""

import json
import math
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory

from .convert import language
from .metadata import apple_tags
from .paths import media_path, output_directory


def inspect_mp4(path):
  result = subprocess.run([
    'ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-f', 'matroska' if path.suffix.lower() == '.mkv' else 'mov',
    '-show_entries', 'format=duration:format_tags:stream=codec_name,codec_type,width,height:'
    'stream_tags=language,handler_name,title:stream_disposition=attached_pic,comment,dub',
    '-of', 'json', str(path.absolute()),
  ], capture_output=True, timeout=60, check=True)
  data = json.loads(result.stdout)
  streams = data['streams']
  video = next(s for s in streams if s['codec_type'] == 'video' and not s['disposition']['attached_pic'])
  audio = [s for s in streams if s['codec_type'] == 'audio']
  subs = [s for s in streams if s['codec_type'] == 'subtitle']
  duration = float(data['format']['duration'])
  if not math.isfinite(duration) or duration <= 0 or not audio:
    raise ValueError('Некорректная длительность или отсутствует аудио')
  return dict(tags=data['format'].get('tags', {}), duration=duration,
              video=video, audio=audio, subs=subs,
              cover=any(s['codec_name'] == 'png' and s['disposition']['attached_pic'] for s in streams))


def normalized(value):
  return re.sub(r'[\W_]+', '', (value or '').casefold())


SERIES = re.compile(r'[. _-]*S(\d{1,9})E(\d{1,9})\b', re.I)
YEAR = re.compile(r'[. _(-]+((?:19|20)\d{2})\)?$')


def lookup_key(path, info, origin):
  if origin:
    return 'uid:' + origin['uid']
  tags = (info or {}).get('tags', {})
  series = SERIES.search(path.stem)
  if series or tags.get('show') or 'episode_sort' in tags:
    title = tags.get('show') or (path.stem[:series.start()] if series else path.stem)
  else:
    title = tags.get('title') or YEAR.sub('', path.stem)
  return 'name:' + normalized(title)


def match(path, info, origin, meta, profile):
  """2: ready, 1: remux a copy, 0: ambiguous or incompatible."""
  if not info or len(info['audio']) != 1:
    return 0
  tags, video, audio = info['tags'], info['video'], info['audio'][0]
  episode = meta.get('episode')
  expected = apple_tags(meta)
  if origin and (origin['uid'] != meta['uid'] or origin['translator_id'] != 238
                 or origin['episode'] != (episode or {}).get('uid')):
    return 0
  # A previous lossy encode is not a source for another preset.
  previous = origin['profile'].get('preset', 'speed') if origin else 'speed'
  preset = profile.get('preset', 'speed')
  if previous != 'speed' and origin['profile'] != profile:
    return 0
  if tags.get('episode_id') and tags['episode_id'] != (episode or {}).get('uid'):
    return 0
  if tags.get('date') and expected.get('©day') and tags['date'][:4] != expected['©day'][0]:
    return 0
  stem = path.stem
  series = SERIES.search(stem)
  if episode:
    if series:
      if tuple(map(int, series.groups())) != (episode['season'], episode['episode']):
        return 0
      stem = stem[:series.start()]
    for key, field in [('season_number', 'season'), ('episode_sort', 'episode')]:
      if key in tags and tags[key] != str(episode[field]):
        return 0
      if not series and key not in tags and not origin:
        return 0
    title = tags.get('show')
  else:
    if series or any(k in tags for k in ('show', 'season_number', 'episode_sort')):
      return 0
    title = tags.get('title')
  names = {normalized(meta.get(k)) for k in ('title', 'original_title')} - {''}
  if not origin and episode and tags.get('title'):
    episode_names = {normalized(episode.get(k)) for k in ('title', 'original_title')}
    if normalized(tags['title']) not in episode_names:
      return 0
  if title and normalized(title) not in names:
    return 0
  if not episode:
    year = YEAR.search(stem)
    if year:
      if expected.get('©day') and year[1] != expected['©day'][0]:
        return 0
      stem = stem[:year.start()]
  if not origin and not title and normalized(stem) not in names:
    return 0
  runtime = (episode or meta).get('runtime')
  if not runtime and not origin:
    return 0
  if runtime and abs(info['duration'] - runtime * 60) > max(90, runtime * 3):
    return 0
  if (video['codec_name'] not in ('h264', 'hevc') or audio['codec_name'] not in ('aac', 'ac3', 'eac3', 'alac')
      or not 1 <= video['height'] <= 1080 or video['width'] > 1920
      or (not origin and video['height'] < 1080 and video['width'] < 1920)):
    return 0
  track = audio.get('tags', {})
  lang = language(meta.get('original_language'))
  if not origin and (lang == 'und' or language(track.get('language')) != lang):
    return 0
  if (audio['disposition'].get('dub') or audio['disposition'].get('comment')
      or re.search('комментар|дубляж|закадр|dubbed|commentary', str(track), re.I)):
    return 0
  if preset != previous or path.suffix.lower() != '.mp4':
    return 1
  fields = {'©nam': 'title', '©gen': 'genre', '©day': 'date', 'tvsh': 'show',
            'tvsn': 'season_number', 'tves': 'episode_sort', 'sonm': 'sort_name', 'tven': 'episode_id'}
  if any(tags.get(fields[k]) != str(v[0]) for k, v in expected.items()):
    return 1
  if meta.get('cover_url') and (not info['cover'] or (origin and origin['cover'] != meta['cover_url'])):
    return 1
  if profile['audio'] != 'auto' and track.get('language') != profile['audio']:
    return 1
  subs = info['subs']
  if any(s['codec_name'] != 'mov_text' or not s.get('tags', {}).get('handler_name') for s in subs):
    return 1
  if origin and origin['profile'] != profile:
    return 1
  preference = profile['subtitles']
  if preference == 'off':
    return 1 if subs else 2
  if preference == 'auto':
    # Without provenance, there is no evidence all language variants were included.
    return 2 if origin else 1
  return 2 if subs and all(s['tags'].get('language') == preference for s in subs) else 1


class Library:
  def __init__(self, state, keep=True, roots=None):
    self.keep = keep
    self.db = state / 'library.sqlite'
    self.roots = roots or {kind: output_directory(kind).resolve() for kind in ('movie', 'tv')}
    self.status = 'scanning'
    self.state = state.resolve()
    self.count = 0
    with closing(sqlite3.connect(self.db)) as db, db:
      db.execute('''CREATE TABLE IF NOT EXISTS files (
        path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, inode INTEGER, info TEXT, origin TEXT)''')

      if 'lookup' not in {row[1] for row in db.execute('PRAGMA table_info(files)')}:
        db.execute('ALTER TABLE files ADD COLUMN lookup TEXT')
      for name, info, origin in db.execute('SELECT path,info,origin FROM files WHERE lookup IS NULL'):
        key = lookup_key(Path(name), json.loads(info), json.loads(origin))
        db.execute('UPDATE files SET lookup=? WHERE path=?', (key, name))
      db.execute('CREATE INDEX IF NOT EXISTS ix_files_lookup ON files(lookup)')

  @staticmethod
  def signature(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, str(stat.st_ino)

  def index(self, path, origin=None):
    signature = self.signature(path)
    try:
      info = inspect_mp4(path)
    except (subprocess.SubprocessError, ValueError, KeyError, StopIteration):
      info = None
    if signature != self.signature(path):
      return
    with closing(sqlite3.connect(self.db)) as db, db:
      # A rescan racing with a just-published file must not erase its provenance.
      db.execute('''INSERT INTO files(path,size,mtime,inode,info,origin,lookup) VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime,
                    inode=excluded.inode, info=excluded.info, origin=excluded.origin, lookup=excluded.lookup
                    WHERE excluded.origin != 'null' OR files.size != excluded.size
                       OR files.mtime != excluded.mtime OR files.inode != excluded.inode''',
                 (str(path), *signature, json.dumps(info), json.dumps(origin), lookup_key(path, info, origin)))

  def scan(self, stop=None):
    def inaccessible(error):
      raise error

    self.status = 'scanning'
    with closing(sqlite3.connect(self.db)) as db:
      previous = {Path(p): (s, t, str(i)) for p, s, t, i in db.execute('SELECT path,size,mtime,inode FROM files')}
      for root in set(self.roots.values()):
        if self.keep:
          root.mkdir(parents=True, exist_ok=True)
          # Exercise the actual publication operation, including on mounted filesystems.
          with TemporaryDirectory(dir=root, prefix='.media-check-') as name:
            check = Path(name) / 'test'
            check.write_bytes(b'check')
            os.link(check, check.with_suffix('.link'))
        elif not root.exists():
          continue
        for directory, folders, files in root.walk(on_error=inaccessible):
          folders[:] = [f for f in folders if not f.startswith('.') and directory / f != self.state]
          for name in files:
            if stop and stop.is_set():
              return
            path = directory / name
            if path.suffix.lower() not in ('.mp4', '.mkv', '.mov', '.m4v') or path.is_symlink() or not path.is_file():
              continue
            try:
              if previous.pop(path, None) != self.signature(path):
                self.index(path)
            except OSError:
              continue
      with db:
        db.executemany('DELETE FROM files WHERE path=?', [(str(p),) for p in previous])
      self.count = db.execute('SELECT count(*) FROM files').fetchone()[0]
    self.status = 'ready'

  def find(self, meta, profile):
    best = (0, None)
    root = self.roots[meta['media_type']]
    keys = ('uid:' + meta['uid'], 'name:' + normalized(meta['title']), 'name:' + normalized(meta.get('original_title')))
    with closing(sqlite3.connect(self.db)) as db:
      entries = db.execute('SELECT path,size,mtime,inode,info,origin FROM files WHERE lookup IN (?,?,?)', keys)
      for name, size, mtime, inode, info, origin in entries:
        path = Path(name)
        if not path.is_relative_to(root):
          continue
        rank = match(path, json.loads(info), json.loads(origin), meta, profile)
        if rank <= best[0]:
          continue
        try:
          if path.resolve() == path and self.signature(path) == (size, mtime, str(inode)):
            best = rank, path
        except OSError:
          continue
    return best

  def save(self, source, meta, profile, cancelled=None):
    root = self.roots[meta['media_type']]
    relative = media_path(meta)
    destination = root / relative
    if destination.exists():
      destination = root / 'MediaVault' / meta['uid'] / relative
    if not destination.parent.resolve().is_relative_to(root):
      raise ValueError('Некорректный каталог библиотеки')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix='.media-') as tmp:
      prepared = Path(tmp) / 'complete.mp4'
      try:
        os.link(source, prepared)
      except OSError:
        # Docker volumes often live on different filesystems. Stop a large
        # cross-volume copy before publishing if the lease has been cancelled.
        with source.open('rb') as src, prepared.open('xb') as dst:
          while chunk := src.read(1024 * 1024):
            if cancelled and cancelled.is_set():
              return
            dst.write(chunk)
      if cancelled and cancelled.is_set():
        return
      try:
        os.link(prepared, destination)
      except FileExistsError:
        # Keep a separate version, even if another launch just won the name.
        destination = destination.with_stem(destination.stem + '.' + token_hex(6))
        os.link(prepared, destination)
    self.index(destination, dict(uid=meta['uid'], episode=(meta.get('episode') or {}).get('uid'),
                                 translator_id=meta['translator']['id'], profile=profile, cover=meta.get('cover_url')))
    self.count += 1
    return destination
