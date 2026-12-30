import re
from base64 import b64decode, b64encode
from itertools import product
from time import time_ns

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar
from bs4 import BeautifulSoup
from yarl import URL

_ORIGIN = 'https://rezka.fi'
_TRASH = tuple(
  b64encode(''.join(chars).encode()).decode()
  for length in (2, 3)
  for chars in product('@#!^$', repeat=length)
)


class RezkaError(Exception):
  pass


def _error(message='HDRezka did not return playable streams'):
  return RezkaError(message)


def _decode(value: str) -> str:
  value = value.strip()
  if value.startswith('['):
    return value
  encoded = value.removeprefix('#h').replace('//_//', '')
  for token in _TRASH:
    encoded = encoded.replace(token, '')
  try:
    return b64decode(encoded + '===').decode()
  except (UnicodeError, ValueError):
    raise _error() from None


def _links(value: str) -> list[str]:
  links = []
  for candidate in value.split(' or '):
    try:
      url = URL(candidate.strip())
    except ValueError:
      continue
    if url.scheme in {'http', 'https'} and url.host:
      links.append(str(url))
  return links


def _groups(value: str):
  for group in re.split(r',(?=\[)', value):
    match = re.fullmatch(r'\[([^]]+)](.+)', group.strip())
    if match:
      yield BeautifulSoup(match[1], 'html.parser').get_text(' ', strip=True), _links(match[2])


def _streams(value: str) -> list[dict]:
  result = []
  for quality, links in _groups(_decode(value)):
    if re.search(r'1080p\s*ultra\b', quality, re.IGNORECASE):
      continue
    height = re.search(r'(?<![0-9])([0-9]{3,4})p(?![0-9])', quality, re.IGNORECASE)
    if not height or int(height[1]) > 1080:
      continue
    manifests = [link for link in links if URL(link).path.lower().endswith('.m3u8')]
    videos = [link for link in links if URL(link).path.lower().endswith('.mp4')]
    if manifests or videos:
      result.append({
        'quality': quality,
        'url': videos[0] if videos else None,
        'reserve_url': videos[1] if len(videos) > 1 else None,
        'manifest': manifests[0] if manifests else None,
        'reserve_manifest': manifests[1] if len(manifests) > 1 else None,
      })
  return result


def _subtitles(value) -> list[dict]:
  if not isinstance(value, str):
    return []
  return [
    {'language': language, 'url': link}
    for language, links in _groups(value)
    for link in links
  ]


async def streams(media_id, path: str, cookies: str, translator: int, season=None, episode=None) -> dict:
  if not cookies:
    raise RezkaError('Configure HDRezka cookies first')
  data = {'id': str(media_id), 'translator_id': str(translator)}
  if season is None:
    data['action'] = 'get_movie'
  else:
    data.update(action='get_stream', season=str(season), episode=str(episode))
  headers = {
    'Cookie': cookies,
    'Origin': _ORIGIN,
    'Referer': _ORIGIN + '/' + path.lstrip('/'),
    'X-Requested-With': 'XMLHttpRequest',
  }
  try:
    async with ClientSession(
      timeout=ClientTimeout(total=20), cookie_jar=DummyCookieJar(),
    ) as client:
      async with client.post(
        _ORIGIN + '/ajax/get_cdn_series/',
        params={'t': str(time_ns() // 1_000_000)},
        data=data,
        headers=headers,
        allow_redirects=False,
      ) as response:
        if response.status != 200:
          raise _error(f'HDRezka responded with HTTP {response.status}')
        payload = await response.json(content_type=None)
  except (ClientError, TimeoutError, ValueError):
    raise _error('Could not request HDRezka streams') from None
  if not isinstance(payload, dict) or not payload.get('success'):
    raise _error()
  raw = payload.get('url')
  if not isinstance(raw, str):
    raise _error()
  streams = _streams(raw)
  if not streams:
    raise _error()
  return {'streams': streams, 'subtitles': _subtitles(payload.get('subtitle'))}
