"""Apple TV metadata for the completed MP4."""

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from io import BytesIO

from aiohttp import ClientSession, DummyCookieJar
from mutagen import MutagenError
from mutagen.mp4 import MP4
from PIL import Image
from yarl import URL

from .transfer import DownloadError, fetch


COVER_LIMIT = 12 * 1024**2
TMDB_GENRES = {
  12: 'Adventure', 14: 'Fantasy', 16: 'Animation', 18: 'Drama', 27: 'Horror', 28: 'Action',
  35: 'Comedy', 36: 'History', 37: 'Western', 53: 'Thriller', 80: 'Crime', 99: 'Documentary',
  878: 'Science Fiction', 9648: 'Mystery', 10402: 'Music', 10749: 'Romance', 10751: 'Family',
  10752: 'War', 10759: 'Action & Adventure', 10762: 'Kids', 10763: 'News', 10764: 'Reality',
  10765: 'Sci-Fi & Fantasy', 10766: 'Soap', 10767: 'Talk', 10768: 'War & Politics', 10770: 'TV Movie',
}


def episode_index(episode):
  return f"S{episode['season']:02d}E{episode['episode']:02d}"


def media_title(meta):
  return (meta.get('episode') or {}).get('title') or meta['title'] or meta['original_title']


def release_year(release):
  if not release:
    return None
  if 1000 <= release <= 9999:
    return str(release)
  # Media Vault stores dates at midnight in the database time zone (UTC+3).
  return str(datetime.fromtimestamp(release, timezone(timedelta(hours=3))).year)


def apple_tags(meta):
  tags = {'©nam': [media_title(meta)]}
  episode = meta.get('episode') or {}
  year = release_year(episode.get('release') or meta.get('release'))
  if year:
    tags['©day'] = [year]
  genre = meta.get('genre')
  if genre:
    name = genre['name']
    if genre.get('provider') == 'tmdb':
      name = TMDB_GENRES.get(genre['id'], name)
    tags['©gen'] = [name]
  if episode:
    tags.update(tvsh=[meta['title'] or meta['original_title']], tvsn=[episode['season']],
                tves=[episode['episode']], sonm=[episode_index(episode)])
    if episode.get('uid'):
      tags['tven'] = [episode['uid']]
  return tags


def png_cover(data, path):
  with Image.open(BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as image:
    if image.width * image.height > 16_000_000:
      raise ValueError('Слишком большое изображение')
    image.convert('RGB').save(path, format='PNG')
    return path


async def download_cover(http, server, url, folder):
  if not url:
    return None
  try:
    origin = URL(server).origin()
    target = origin.join(URL(url))
    async with asyncio.timeout(30):
      if target.origin() == origin:
        # The configured API may be local. Never follow it to another host.
        async with ClientSession(cookie_jar=DummyCookieJar()) as local:
          data, _ = await fetch(local, target, limit=COVER_LIMIT, allow_redirects=False)
      else:
        data, _ = await fetch(http, target, limit=COVER_LIMIT)
    return await asyncio.to_thread(png_cover, data, folder / 'cover.png')
  except (DownloadError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
    print('Не удалось получить обложку. MP4 будет сохранён без неё.', file=sys.stderr)
    return None


def write_metadata(path, meta):
  try:
    mp4 = MP4(path)
    if mp4.tags is None:
      mp4.add_tags()
    # Replace the space reserved by FFmpeg without shifting the video data.
    mp4.tags.pop('©cmt', None)
    mp4.tags.update(apple_tags(meta))
    mp4.save()
  except MutagenError as error:
    raise DownloadError('Не удалось записать метаданные MP4') from error
