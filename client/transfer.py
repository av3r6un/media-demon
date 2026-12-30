"""Download VOD fragments in parallel, preserving playlist order on disk."""

import asyncio
import ipaddress
import math
import re
import socket
from pathlib import Path
from tempfile import mkdtemp
from shutil import rmtree

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, TCPConnector
from yarl import URL


class DownloadError(Exception):
  pass


def public_socket(address):
  family, kind, protocol, _, endpoint = address
  if not ipaddress.ip_address(endpoint[0]).is_global:
    raise DownloadError('CDN вернул непубличный адрес')
  return socket.socket(family, kind, protocol)


def cdn_session(workers):
  return ClientSession(
    connector=TCPConnector(limit=workers, socket_factory=public_socket),
    timeout=ClientTimeout(total=None, connect=15, sock_read=30),
    cookie_jar=DummyCookieJar(),
  )


async def fetch(http, url, *, path=None, limit=None, progress=None, allow_redirects=True):
  """Stream large files to disk. Retry only transient network failures."""
  if url.scheme not in ('http', 'https') or not url.host or url.user or url.password:
    raise DownloadError('Некорректная ссылка CDN')
  for attempt in range(4):
    try:
      async with http.get(url, allow_redirects=allow_redirects, max_redirects=4) as response:
        if response.status != 200:
          if response.status in (408, 429) or response.status >= 500:
            raise ClientError(f'HTTP {response.status}')
          raise DownloadError(f'CDN вернул HTTP {response.status}')
        size = 0
        data = bytearray()
        output = path.open('wb') if path else None
        try:
          async for chunk in response.content.iter_chunked(256 * 1024):
            size += len(chunk)
            if limit and size > limit:
              raise DownloadError('Превышен допустимый размер ответа CDN')
            if output:
              await asyncio.to_thread(output.write, chunk)
            else:
              data.extend(chunk)
            if hasattr(progress, 'received'):
              progress.received(size, response.content_length)
            if progress and response.content_length:
              progress(min(49, 50 * size // response.content_length))
        finally:
          if output:
            output.close()
        if not size:
          raise ClientError('Empty response')
        return data, response.url
    except (ClientError, TimeoutError):
      if attempt == 3:
        raise DownloadError('Не удалось получить данные CDN за 4 попытки') from None
      await asyncio.sleep(0.5 * 2**attempt)


async def playlist(http, url):
  for _ in range(3):
    body, base = await fetch(http, url, limit=5 * 1024**2)
    if not body.lstrip().startswith((b'#EXTM3U', b'\xef\xbb\xbf#EXTM3U')):
      raise DownloadError('Ожидался плейлист HLS')
    lines = [line.strip() for line in body.decode('utf-8-sig').splitlines() if line.strip()]
    variants = []
    for line, uri in zip(lines, lines[1:]):
      if line.startswith('#EXT-X-STREAM-INF:') and not uri.startswith('#'):
        resolution = re.search(r'RESOLUTION=\d+x(\d+)', line)
        bandwidth = re.search(r'BANDWIDTH=(\d+)', line)
        height = int(resolution[1]) if resolution else 0
        if height <= 1080:
          variants.append((height, int(bandwidth[1]) if bandwidth else 0, uri))
    if not variants:
      return local_playlist(lines, base)
    url = base.join(URL(max(variants)[2], encoded=True))
  raise DownloadError('Слишком много вложенных плейлистов')


def local_playlist(lines, base):
  # Rebuild from known tags only. FFmpeg never receives a remote URI or provider path.
  files = []
  local = ['#EXTM3U', '#EXT-X-VERSION:7']
  durations = []
  pending = False
  fragmented = False
  for line in lines:
    if line.startswith('#EXT-X-KEY:') and line != '#EXT-X-KEY:METHOD=NONE':
      raise DownloadError('Зашифрованный HLS не поддерживается')
    if line.startswith(('#EXT-X-BYTERANGE:', '#EXT-X-GAP')):
      raise DownloadError('Не поддерживаются диапазоны байтов и пропуски HLS')
    if line.startswith('#EXT-X-MAP:'):
      match = re.search(r'URI="([^"]+)"', line)
      if not match or 'BYTERANGE=' in line:
        raise DownloadError('Неподдерживаемый начальный фрагмент HLS')
      name = f'init{len(files)}.mp4'
      files.append((name, base.join(URL(match[1], encoded=True))))
      local.append(f'#EXT-X-MAP:URI="{name}"')
      fragmented = True
    elif line == '#EXT-X-DISCONTINUITY':
      local.append(line)
    elif line.startswith('#EXTINF:'):
      duration = float(line[8:].split(',')[0])
      if pending or not math.isfinite(duration) or duration <= 0:
        raise DownloadError('Некорректная длительность фрагмента')
      durations.append(duration)
      local.append(f'#EXTINF:{duration},')
      pending = True
    elif not line.startswith('#'):
      if not pending:
        raise DownloadError('Некорректная структура HLS')
      name = f'{len(files)}.m4s' if fragmented else f'{len(files)}.ts'
      files.append((name, base.join(URL(line, encoded=True))))
      local.append(name)
      pending = False
  if pending or not durations or '#EXT-X-ENDLIST' not in lines:
    raise DownloadError('Нужен завершённый плейлист HLS')
  local.insert(2, f'#EXT-X-TARGETDURATION:{math.ceil(max(durations))}')
  local.append('#EXT-X-ENDLIST')
  return files, '\n'.join(local) + '\n', sum(durations)


async def fragments(http, files, folder, workers, progress):
  queue = iter(files)
  completed = size = 0

  async def worker():
    nonlocal completed, size
    for name, url in queue:
      await fetch(http, url, path=folder / name, limit=256 * 1024**2)
      completed += 1
      size += (folder / name).stat().st_size
      if hasattr(progress, 'received'):
        progress.received(size, None)
      progress(50 * completed // len(files))

  try:
    async with asyncio.TaskGroup() as group:
      for _ in range(min(workers, len(files))):
        group.create_task(worker())
  except ExceptionGroup as errors:
    raise errors.exceptions[0] from None


def candidates(streams):
  def height(stream):
    return int(re.search(r'(\d+)p', stream['quality'], re.I)[1])

  for stream in sorted(streams, key=height, reverse=True):
    links = [URL(stream[k], encoded=True) for k in ('url', 'reserve_url') if stream.get(k)]
    manifests = [URL(stream[k], encoded=True) for k in ('manifest', 'reserve_manifest') if stream.get(k)]
    if not manifests:
      manifests = [url.with_path(url.raw_path + ':hls:manifest.m3u8', encoded=True, keep_query=True)
                   for url in links]
    for url in dict.fromkeys(manifests):
      yield url, True
    for url in dict.fromkeys(links):
      yield url, False


async def download_video(http, streams, folder: Path, workers, progress):
  error = DownloadError('Нет подходящих источников')
  for url, hls in candidates(streams):
    attempt = Path(mkdtemp(dir=folder, prefix='source-'))
    try:
      if not hls:
        path = attempt / 'source.mp4'
        await fetch(http, url, path=path, progress=progress)
        progress(50)
        return path, None
      files, manifest, duration = await playlist(http, url)
      await fragments(http, files, attempt, workers, progress)
      path = attempt / 'local.m3u8'
      path.write_text(manifest, encoding='utf-8')
      return path, duration
    except (DownloadError, ValueError) as exc:
      error = exc
      # Release failed HLS fragments before trying the next source.
      await asyncio.to_thread(rmtree, attempt)
  raise DownloadError(f'Не удалось скачать видео. {error}') from error
