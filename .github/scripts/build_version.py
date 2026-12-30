import json
import os
import subprocess
import time


STATE_REF = 'refs/tags/media-version-state'


def git(*args, **kwargs):
  return subprocess.run(['git', *args], text=True, capture_output=True, check=True, **kwargs).stdout.strip()


def read_state():
  if not git('ls-remote', '--refs', 'origin', STATE_REF):
    return '', []

  git('fetch', '--no-tags', 'origin', STATE_REF)
  head = git('rev-parse', 'FETCH_HEAD')
  records = [line.split() for line in git('log', '--format=%s', head).splitlines()]
  return head, records


def release_source(sha):
  endpoint = f"repos/{os.environ['GITHUB_REPOSITORY']}/commits/{sha}/pulls"
  # GitHub may still be linking the PR when the push workflow starts.
  for delay in (0, 2, 5):
    if delay:
      time.sleep(delay)
    pages = subprocess.run(
      ['gh', 'api', '--paginate', '--slurp', endpoint], text=True, capture_output=True, check=True,
    ).stdout
    for page in json.loads(pages):
      for pr in page:
        if pr['merged_at'] and pr['base']['ref'] == 'master' and pr['merge_commit_sha'] == sha:
          return f"merge {pr['head']['label']} (#{pr['number']})"

  # Read raw headers because checkout uses a shallow clone.
  headers = git('cat-file', '-p', sha).split('\n\n', 1)[0]
  if sum(line.startswith('parent ') for line in headers.splitlines()) > 1:
    return 'merge'
  return 'direct master'


def resolve_version(event, ref, sha, run_id):
  if ref != 'refs/heads/master':
    return f'ci-{sha}'
  if event == 'workflow_dispatch':
    _, records = read_state()
    for version, _, release_sha, release_channel in records:
      if release_sha == sha and release_channel == 'master':
        return version
    raise SystemExit('This master commit has no version yet. Run its push workflow first.')

  source = None
  for _ in range(20):
    head, records = read_state()
    for version, recorded_run, _, _ in records:
      if recorded_run == run_id:
        return version

    if source is None:
      source = release_source(sha)
    previous = next((row[0] for row in records if row[3] == 'master'), '0.0')
    major, minor = map(int, previous.split('.'))
    version = f'{major}.{minor + 1}' if source.startswith('merge') else f'{major + 1}.0'
    tree = git('mktree', input='')
    parents = ['-p', head] if head else []
    commit = git(
      '-c', 'user.name=github-actions[bot]',
      '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com',
      'commit-tree', tree, *parents, '-m', f'{version} {run_id} {sha} master', '-m', source,
    )
    try:
      git('push', f'--force-with-lease={STATE_REF}:{head}', 'origin', f'{commit}:{STATE_REF}')
    except subprocess.CalledProcessError:
      # Retry if another push claimed this version or this push reached GitHub before the connection failed.
      current, _ = read_state()
      if current == head:
        raise
      time.sleep(1)
    else:
      return version

  raise SystemExit('Could not reserve a build version after 20 attempts.')


if __name__ == '__main__':
  try:
    version = resolve_version(os.environ['GITHUB_EVENT_NAME'], os.environ['GITHUB_REF'],
                              os.environ['GITHUB_SHA'], os.environ['GITHUB_RUN_ID'])
  except subprocess.CalledProcessError as error:
    raise SystemExit(error.stderr.strip() or str(error)) from None

  with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
    print(f'version={version}', file=output)
  with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
    print(f'Build version **{version}**', file=summary)
