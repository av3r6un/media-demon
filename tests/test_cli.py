import io
import os
from contextlib import redirect_stderr
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from client.__main__ import create_parser, media_path, output_directory
from client.metadata import apple_tags, media_title
from client.transfer import DownloadError


class LanguageSettingsTest(TestCase):
  def languages(self, *options):
    args = create_parser().parse_args(['download', 'show', '238', '--season', '1', '--episode', '2', *options])
    return args.audio_lang, args.subtitle_lang

  def test_language_defaults_and_overrides(self):
    with patch.dict(os.environ, clear=True):
      self.assertEqual(self.languages(), (None, 'auto'))
      os.environ.update(MEDIA_AUDIO_LANG='', MEDIA_SUBTITLE_LANG='')
      self.assertEqual(self.languages(), (None, 'auto'))
      os.environ.update(MEDIA_AUDIO_LANG='eng', MEDIA_SUBTITLE_LANG='rus')
      self.assertEqual(self.languages(), ('eng', 'rus'))
      self.assertEqual(self.languages('--audio-lang', 'jpn'), ('jpn', 'rus'))
      self.assertEqual(self.languages('--subtitle-lang', 'off'), ('eng', 'off'))
      self.assertEqual(self.languages('--audio-lang', 'auto', '--subtitle-lang', 'auto'), (None, 'auto'))

  def test_invalid_language_can_be_overridden(self):
    for key, option in [('MEDIA_AUDIO_LANG', '--audio-lang'), ('MEDIA_SUBTITLE_LANG', '--subtitle-lang')]:
      with self.subTest(key=key), patch.dict(os.environ, {key: 'ru'}, clear=True):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
          self.languages()
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.languages(option, 'auto'), (None, 'auto'))


class OutputDirectoryTest(TestCase):
  def test_movie_path_uses_original_title_and_release_year(self):
    meta = dict(media_type='movie', title='Дюна', original_title='Dune', release=2021)
    self.assertEqual(media_path(meta), Path('Dune.2021.mp4'))
    self.assertEqual(media_path(dict(meta, release=1984)), Path('Dune.1984.mp4'))
    # 2014-01-01 at midnight UTC+3 is still 2013 in UTC.
    movie = dict(meta, original_title='Big Hero 6', release=1388523600)
    self.assertEqual(media_path(movie), Path('Big_Hero_6.2014.mp4'))
    self.assertEqual(apple_tags(movie)['©day'], ['2014'])
    self.assertEqual(media_path(dict(meta, original_title='')), Path('Dyuna.2021.mp4'))
    self.assertEqual(media_path(dict(meta, release=None)), Path('Dune.mp4'))

  def test_episode_path_and_title(self):
    meta = dict(media_type='tv', title='Задача трёх тел', original_title='3 Body Problem',
                episode=dict(season=1, episode=4, title='Господь'))
    self.assertEqual(media_path(meta), Path('3_Body_Problem/3_Body_Problem.S01E04.mp4'))
    self.assertEqual(media_title(meta), 'Господь')
    meta['episode']['title'] = None
    self.assertEqual(media_title(meta), 'Задача трёх тел')
    self.assertEqual(apple_tags(meta), {'©nam': ['Задача трёх тел'], 'tvsh': ['Задача трёх тел'],
                                      'tvsn': [1], 'tves': [4], 'sonm': ['S01E04']})
    for title, slug in [('Задача трёх тел', 'Zadacha_tryokh_tel'), ('../Café:   Noir / ?!', 'Cafe_Noir'),
                        ('.../..', 'Series')]:
      self.assertEqual(media_path(dict(meta, title=title, original_title='')), Path(slug) / f'{slug}.S01E04.mp4')

  def test_output_priority(self):
    with patch.dict(os.environ, {'MEDIA_OUTPUT_TV': '/media/TV_Shows', 'MEDIA_OUTPUT': '/downloads'}, clear=True):
      self.assertEqual(output_directory('tv'), Path('/media/TV_Shows'))
      self.assertEqual(output_directory('movie'), Path('/downloads'))
      self.assertEqual(output_directory('tv', Path('custom')), Path('custom'))
      os.environ['MEDIA_OUTPUT_MOVIE'] = 'relative/Movies'
      with self.assertRaisesRegex(DownloadError, 'MEDIA_OUTPUT_MOVIE'):
        output_directory('movie')
