"""Probe the exact video settings with FFmpeg. Never accept arbitrary command lines."""

import os
import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


PRESETS = ('balance', 'speed', 'quality')


@dataclass(frozen=True)
class Encoder:
  name: str
  options: tuple = ()
  device: tuple = ()

  def arguments(self):
    if self.name == 'copy':
      return ['-c:v:0', 'copy']
    tag = ['-tag:v:0', 'hvc1'] if self.name != 'libx264' else []
    return ['-c:v:0', self.name, *self.options, *tag]


def candidates(preset, cores, render):
  quality = preset == 'quality'
  cq = '22' if quality else '26'
  yield Encoder('hevc_nvenc', ('-preset:v:0', 'p6' if quality else 'p5', '-rc:v:0', 'vbr',
                               '-cq:v:0', cq, '-b:v:0', '0'))
  yield Encoder('hevc_qsv', ('-preset:v:0', 'medium' if quality else 'fast', '-global_quality:v:0', cq))
  yield Encoder('hevc_videotoolbox', ('-q:v:0', '65' if quality else '48', '-allow_sw:v:0', '0'))
  if render:
    yield Encoder('hevc_vaapi', ('-filter:v:0', 'format=nv12,hwupload', '-qp:v:0', cq),
                  ('-vaapi_device', render))
  threads = min(8, max(1, cores - 1))
  speed = 'medium' if quality else ('veryfast' if cores < 4 else 'fast')
  yield Encoder('libx265', ('-preset:v:0', speed, '-crf:v:0', cq, '-pix_fmt:v:0', 'yuv420p',
                            '-x265-params:v:0', f'pools={threads}:log-level=error'))
  yield Encoder('libx264', ('-preset:v:0', speed, '-crf:v:0', '19' if quality else '23',
                            '-pix_fmt:v:0', 'yuv420p', '-threads:v:0', str(threads)))


def plans(system, preset):
  if preset == 'speed':
    return [Encoder('copy')]
  usable = system['encoders'].get(preset, [])
  return [enc for enc in candidates(preset, system['cores'], system.get('render'))
          if enc.name in usable]


def probe(encoder):
  try:
    result = subprocess.run(
      ['ffmpeg', '-nostdin', '-v', 'error', *encoder.device, '-f', 'lavfi', '-i',
       'testsrc2=size=1280x720:rate=24', '-frames:v', '4', *encoder.arguments(),
       '-f', 'mp4', '-movflags', 'frag_keyframe+empty_moov', 'pipe:1'],
      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
    )
    return result.returncode == 0
  except (OSError, subprocess.TimeoutExpired):
    return False


def detect():
  cores = os.process_cpu_count() or 1
  render = next((str(p) for p in sorted(Path('/dev/dri').glob('renderD*')) if os.access(p, os.R_OK | os.W_OK)), '')
  system = dict(platform=platform.system(), arch=platform.machine(), cores=cores, render=render,
                ffmpeg='', encoders={'balance': [], 'quality': []})
  if not shutil.which('ffprobe'):
    return system
  try:
    output = subprocess.check_output(['ffmpeg', '-hide_banner', '-encoders'], stderr=subprocess.DEVNULL, timeout=8)
    version = subprocess.check_output(['ffmpeg', '-version'], stderr=subprocess.DEVNULL, timeout=8)
    system['ffmpeg'] = version.decode(errors='replace').split()[2]
  except (IndexError, OSError, subprocess.SubprocessError):
    return system
  for preset, names in system['encoders'].items():
    for enc in candidates(preset, cores, render):
      if enc.name.encode() in output and probe(enc):
        names.append(enc.name)
  return system
