import os
import re
import unicodedata
from pathlib import Path

from .metadata import episode_index, release_year
from .transfer import DownloadError


_CYRILLIC = {
  'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'yo', 'ж': 'zh',
  'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n', 'о': 'o',
  'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u', 'ф': 'f', 'х': 'kh', 'ц': 'ts',
  'ч': 'ch', 'ш': 'sh', 'щ': 'shch', 'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu',
  'я': 'ya', 'і': 'i', 'ї': 'yi', 'є': 'ye', 'ґ': 'g',
}
_TRANSLITERATION = str.maketrans(_CYRILLIC | {k.upper(): v.capitalize() for k, v in _CYRILLIC.items()})


def original_title(meta):
  return (meta.get('original_title') or '').strip() or meta['title']


def media_path(meta):
  latin = unicodedata.normalize('NFKD', original_title(meta).translate(_TRANSLITERATION))
  plain = ''.join(char for char in latin if not unicodedata.combining(char))
  slug = re.sub('[^A-Za-z0-9]+', '_', plain).strip('_')[:200].rstrip('_')
  if meta['media_type'] == 'movie':
    year = release_year(meta.get('release'))
    name = slug or 'Movie'
    return Path(f'{name}.{year}.mp4' if year else f'{name}.mp4')
  slug = slug or 'Series'
  return Path(slug) / f"{slug}.{episode_index(meta['episode'])}.mp4"


def output_directory(media_type, override=None):
  if override is not None:
    return override
  variable = f'MEDIA_OUTPUT_{media_type.upper()}'
  configured = os.getenv(variable)
  if not configured:
    return Path(os.getenv('MEDIA_OUTPUT') or 'downloads')
  directory = Path(configured)
  if not directory.is_absolute():
    raise DownloadError(f'{variable} должен содержать абсолютный путь')
  return directory
