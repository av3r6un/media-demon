from contextlib import chdir
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch


import build_version as build

MASTER = 'refs/heads/master'


class BuildVersionTests(unittest.TestCase):
  def test_branch_does_not_access_state(self):
    with patch.object(build, 'read_state') as state:
      self.assertEqual(build.resolve_version('push', 'refs/heads/topic', 'abc', '1'), 'ci-abc')
      state.assert_not_called()

  @patch.dict(os.environ, GITHUB_REPOSITORY='owner/repo')
  @patch.object(build.time, 'sleep')
  @patch.object(build.subprocess, 'run')
  def test_pr_lookup(self, run, sleep):
    pr = dict(merged_at='today', base={'ref': 'master'}, merge_commit_sha='abc',
              head={'label': 'owner:feature/test'}, number=42)
    run.return_value.stdout = json.dumps([[dict(pr, merged_at=None), dict(pr, merge_commit_sha='def'),
                                           dict(pr, base={'ref': 'other'})], [pr]])
    self.assertEqual(build.release_source('abc'), 'merge owner:feature/test (#42)')
    run.return_value.stdout = '[[]]'
    with patch.object(build, 'git', return_value='tree a\nparent b\nparent c\n\nmessage'):
      self.assertEqual(build.release_source('abc'), 'merge')
    with patch.object(build, 'git', return_value='tree a\nparent b\n\nparent fake'):
      self.assertEqual(build.release_source('abc'), 'direct master')
    run.side_effect = subprocess.CalledProcessError(1, 'gh')
    with self.assertRaises(subprocess.CalledProcessError):
      build.release_source('abc')

  def test_release_history(self):
    with tempfile.TemporaryDirectory() as directory, chdir(directory):
      build.git('init', '-q')
      build.git('init', '-q', '--bare', 'remote.git')
      build.git('remote', 'add', 'origin', 'remote.git')
      tree = build.git('mktree', input='')
      parent = []
      for record in ['2.3 1 old master', '2.4 2 test branch']:
        head = build.git('-c', 'user.name=test', '-c', 'user.email=test@example.com',
                         'commit-tree', tree, *parent, '-m', record)
        parent = ['-p', head]
      build.git('push', 'origin', f'{head}:{build.STATE_REF}')
      with patch.object(build, 'release_source', side_effect=['merge owner:topic (#1)', 'direct master']):
        self.assertEqual(build.resolve_version('push', MASTER, 'abc', '3'), '2.4')
        self.assertEqual(build.git('log', '-1', '--format=%b', build.read_state()[0]), 'merge owner:topic (#1)')
        self.assertEqual(build.resolve_version('push', MASTER, 'def', '4'), '3.0')
        self.assertEqual(build.resolve_version('push', MASTER, 'abc', '3'), '2.4')
        self.assertEqual(build.resolve_version('workflow_dispatch', MASTER, 'abc', '5'), '2.4')
        self.assertEqual(len(build.read_state()[1]), 4)
