import asyncio
import math
import re
from contextlib import suppress
from hashlib import sha256

from yarl import URL

from .transfer import DownloadError, fetch


LANGUAGES = {
  'rus': ('ru', 'русский', 'русские', 'russian'),
  'eng': ('en', 'английский', 'английские', 'english'),
  'ukr': ('uk', 'украинский', 'українська', 'украинские', 'ukrainian'),
  'jpn': ('ja', 'японский', 'japanese'),
  'deu': ('de', 'немецкий', 'deutsch', 'german'),
  'fra': ('fr', 'французский', 'français', 'french'),
  'ita': ('it', 'итальянский', 'italian'),
  'kor': ('ko', 'корейский', 'korean'),
  'zho': ('zh', 'китайский', 'chinese'),
  'por': ('pt', 'португальский', 'portuguese'),
  'pol': ('pl', 'польский', 'polish'),
  'tur': ('tr', 'турецкий', 'turkish'),
  'ara': ('ar', 'арабский', 'arabic'),
  'hin': ('hi', 'хинди', 'hindi'),
  'nld': ('nl', 'нидерландский', 'dutch'),
  'swe': ('sv', 'шведский', 'swedish'),
  'kaz': ('kk', 'казахский', 'қазақша'),
  'bel': ('be', 'белорусский', 'беларуская'),
  'spa': ('es', 'испанский', 'español', 'spanish'),
}


def language(label):
  words = set(re.findall(r'\w+', (label or '').casefold()))
  for code, aliases in LANGUAGES.items():
    if words.intersection((code, *aliases)):
      return code
  return label.lower() if label and re.fullmatch('[a-zA-Z]{3}', label) else 'und'


def audio_language(translator):
  name = translator.get('name') or ''
  code = language(name)
  if code != 'und':
    return code
  if translator['id'] == 238 or 'оригинал' in name.casefold():
    return 'und'
  return 'rus'


async def subtitles(http, tracks, preference, folder):
  preference = preference or 'auto'
  if preference == 'off':
    return []
  seen, urls, labels = set(), set(), {}
  result = []
  for track in tracks:
    code = language(track['language'])
    if preference not in ('auto', code) or track['url'] in urls:
      continue
    urls.add(track['url'])
    try:
      body, _ = await fetch(http, URL(track['url'], encoded=True), limit=12 * 1024**2)
    except DownloadError:
      continue
    text = body.decode('utf-8-sig', errors='replace').strip().replace('\r\n', '\n')
    digest = sha256(text.encode()).digest()
    if '-->' not in text or digest in seen:
      continue
    seen.add(digest)
    fmt = 'webvtt' if text.startswith('WEBVTT') else 'srt'
    path = folder / f'sub-{len(result)}.txt'
    path.write_text(text + '\n', encoding='utf-8')
    label = track['language'].strip() or code
    labels[label] = labels.get(label, 0) + 1
    if labels[label] > 1:
      label += f' ({labels[label]})'
    result.append((path, fmt, code, label))
  if not result and preference != 'auto':
    raise DownloadError(f'Нет доступных субтитров для языка {preference}')
  return result


async def terminate(process):
  if process.returncode is None:
    with suppress(ProcessLookupError):
      process.kill()
    await process.wait()


async def probe_duration(path, fmt='mov'):
  process = await asyncio.create_subprocess_exec(
    'ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-f', fmt,
    '-show_entries', 'format=duration', '-of', 'csv=p=0', str(path), stdout=asyncio.subprocess.PIPE,
  )
  try:
    output, _ = await process.communicate()
    if process.returncode:
      raise DownloadError('FFprobe не смог прочитать MP4')
    duration = float(output)
    if not math.isfinite(duration) or duration <= 0:
      raise DownloadError('Не удалось определить длительность MP4')
    return duration
  finally:
    await terminate(process)


async def convert(source, duration, subtitle, cover, audio, output, progress):
  fmt = {'.m3u8': 'hls', '.mkv': 'matroska'}.get(source.suffix.lower(), 'mov')
  if duration is None:
    duration = await probe_duration(source, fmt)
  args = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-nostats', '-progress', 'pipe:1',
          '-protocol_whitelist', 'file', '-f', fmt, '-i', str(source)]
  for path, sub_format, _, _ in subtitle or []:
    args += ['-protocol_whitelist', 'file', '-f', sub_format, '-i', str(path)]
  if cover:
    args += ['-protocol_whitelist', 'file', '-f', 'png_pipe', '-i', str(cover)]
  # Reserve room for Apple tags in the faststart header before writing video.
  args += ['-map', '0:V:0', '-map', '0:a:0', '-c:v', 'copy', '-c:a', 'copy',
           '-map_metadata', '-1', '-metadata', 'comment=' + ' ' * 2048,
           '-metadata:s:a:0', f'language={audio}']
  for index, (_, _, code, label) in enumerate(subtitle or []):
    args += ['-map', f'{index + 1}:s:0', f'-c:s:{index}', 'mov_text',
             f'-metadata:s:s:{index}', f'language={code}', f'-metadata:s:s:{index}', f'handler_name={label}']
  if cover:
    args += ['-map', f'{len(subtitle or []) + 1}:v:0', '-disposition:v:1', 'attached_pic']
  process = await asyncio.create_subprocess_exec(
    *args, '-movflags', '+faststart', str(output), stdout=asyncio.subprocess.PIPE,
  )
  try:
    async for line in process.stdout:
      if line.startswith(b'out_time_us='):
        value = line.partition(b'=')[2].strip()
        if value.isdigit():
          progress(50 + min(49, int(50 * int(value) / (duration * 1_000_000))))
    if await process.wait() or not output.stat().st_size:
      raise DownloadError('Не удалось собрать MP4')
  finally:
    await terminate(process)
