import os
import shutil
import subprocess
import sys

from kivy.logger import Logger

import ffpyplayer  # noqa: F401  # adds the bundled ffmpeg/ffprobe binaries to PATH

_ffmpeg_path = None
_ffprobe_path = None
_nvenc = None


def _find_binary(name):
    path = shutil.which(name)
    if path:
        return path

    base = os.path.join(sys.prefix, 'share', 'ffpyplayer', 'ffmpeg', 'bin')
    for candidate in (os.path.join(base, name), os.path.join(base, name + '.exe')):
        if os.path.exists(candidate):
            return candidate

    return name


def ffmpeg_binary():
    global _ffmpeg_path
    if _ffmpeg_path is None:
        _ffmpeg_path = _find_binary('ffmpeg')
    return _ffmpeg_path


def ffprobe_binary():
    global _ffprobe_path
    if _ffprobe_path is None:
        _ffprobe_path = _find_binary('ffprobe')
    return _ffprobe_path


def _run(args, progress=None, expected_duration=None):
    if progress is None:
        Logger.debug('ffmpeg_tools: ' + ' '.join(args))
        result = subprocess.run(args, capture_output=True)
        if result.returncode != 0:
            stderr = result.stderr.decode('utf-8', 'replace')
            Logger.error(f'ffmpeg_tools: command failed ({result.returncode}):\n{stderr}')
            return False
        return True

    command = [args[0], '-progress', 'pipe:1', '-nostats'] + args[1:]
    Logger.debug('ffmpeg_tools: ' + ' '.join(command))
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding='utf-8', errors='replace', bufsize=1)

    tail = []
    for line in process.stdout:
        line = line.strip()
        tail.append(line)
        if len(tail) > 20:
            tail.pop(0)

        if line.startswith('out_time_us='):
            try:
                seconds = int(line.split('=', 1)[1]) / 1_000_000.0
            except ValueError:
                continue
            if expected_duration:
                progress(max(0.0, min(1.0, seconds / expected_duration)))
        elif line == 'progress=end':
            progress(1.0)

    returncode = process.wait()
    if returncode != 0:
        Logger.error(f'ffmpeg_tools: command failed ({returncode}):\n' + '\n'.join(tail))
        return False
    return True


def duration(path):
    if not path or not os.path.exists(path):
        return 0.0

    result = subprocess.run(
        [ffprobe_binary(), '-v', 'error', '-show_entries', 'format=duration',
         '-of', 'default=nw=1:nk=1', path],
        capture_output=True, text=True)

    try:
        return float(result.stdout.strip())
    except (TypeError, ValueError):
        return 0.0


def _parse_keyframes(stdout):
    values = []
    for line in stdout.splitlines():
        try:
            values.append(float(line.strip().rstrip(',')))
        except ValueError:
            continue
    return values


def keyframes(path):
    """Sorted list of all video keyframe timestamps (seconds)."""
    result = subprocess.run(
        [ffprobe_binary(), '-v', 'error', '-select_streams', 'v:0', '-skip_frame', 'nokey',
         '-show_entries', 'frame=pts_time', '-of', 'csv=p=0', path],
        capture_output=True, text=True)
    return _parse_keyframes(result.stdout)


def keyframes_in_range(path, start_seconds, end_seconds):
    """Keyframe timestamps over a time range (ffprobe seeks, so this is quick)."""
    result = subprocess.run(
        [ffprobe_binary(), '-v', 'error', '-select_streams', 'v:0', '-skip_frame', 'nokey',
         '-show_entries', 'frame=pts_time', '-read_intervals',
         f'{start_seconds:.3f}%{end_seconds:.3f}', '-of', 'csv=p=0', path],
        capture_output=True, text=True)
    return _parse_keyframes(result.stdout)


def keyframe_before(path, start_seconds, keyframe_list=None):
    """Timestamp of the last video keyframe at or before start_seconds."""
    keyframe = 0.0
    for pts in (keyframe_list if keyframe_list is not None else keyframes(path)):
        if pts <= start_seconds + 0.001:
            keyframe = pts
        else:
            break
    return keyframe


def keyframe_after(path, end_seconds, keyframe_list=None):
    """Timestamp of the first video keyframe at or after end_seconds."""
    for pts in (keyframe_list if keyframe_list is not None else keyframes(path)):
        if pts >= end_seconds - 0.001:
            return pts
    return None


def has_nvenc():
    global _nvenc
    if _nvenc is None:
        result = subprocess.run([ffmpeg_binary(), '-hide_banner', '-encoders'],
                                capture_output=True, text=True)
        _nvenc = 'h264_nvenc' in result.stdout
        Logger.debug(f'ffmpeg_tools: nvenc available = {_nvenc}')
    return _nvenc


def _output_format(target):
    # Proxies (.lrf / .lrv) are MP4 based but ffmpeg does not know the extension.
    if os.path.splitext(target)[1].lower() in ('.lrf', '.lrv'):
        return ['-f', 'mp4']
    return []


def trim(source, target, start_seconds, end_seconds, progress=None):
    start_seconds = max(start_seconds, 0.0)
    end_seconds = max(end_seconds, start_seconds + 0.1)

    # Stream copy can only start on a keyframe, so snap the out points onto
    # keyframes: the start back to the previous keyframe, the end forward to the
    # next one. This is much faster than re-encoding and is deterministic.
    # Look keyframes up with a bounded range probe so we don't scan the whole
    # (possibly multi-GB) file.
    window = 60.0

    before = keyframes_in_range(source, max(0.0, start_seconds - window), start_seconds + 0.5)
    if not before:
        before = keyframes(source)

    if not before:
        Logger.warning('ffmpeg_tools: no keyframes found, re-encoding trim')
        return _trim_encode(source, target, start_seconds, end_seconds - start_seconds, progress)

    start = keyframe_before(source, start_seconds, before)

    after = keyframes_in_range(source, max(0.0, end_seconds - 0.5), end_seconds + window)
    end = keyframe_after(source, end_seconds, after)
    if end is None:
        end = keyframe_after(source, end_seconds, keyframes(source))
    if end is None:
        end = end_seconds
    if end <= start:
        end = start_seconds + 0.1
    if start > start_seconds:
        start = start_seconds

    Logger.info(f'ffmpeg_tools: stream copy trim {start_seconds:.2f}->{end_seconds:.2f} '
                f'snapped to keyframes {start:.2f}->{end:.2f}')

    if _trim_copy(source, target, start, end, progress):
        return True

    Logger.warning('ffmpeg_tools: stream copy failed, re-encoding trim')
    return _trim_encode(source, target, start, max(end - start, 0.1), progress)


def _trim_copy(source, target, start_seconds, end_seconds, progress=None):
    return _run([
        ffmpeg_binary(), '-y', '-hide_banner',
        '-ss', f'{start_seconds:.3f}', '-to', f'{end_seconds:.3f}', '-i', source,
        '-c', 'copy', '-avoid_negative_ts', 'make_zero',
    ] + _output_format(target) + [target],
        progress=progress, expected_duration=max(end_seconds - start_seconds, 0.1))


def _trim_encode(source, target, start_seconds, duration_seconds, progress=None):
    if has_nvenc():
        video_args = ['-c:v', 'h264_nvenc', '-cq', '23']
    else:
        video_args = ['-c:v', 'libx264', '-crf', '20', '-preset', 'veryfast']

    return _run([
        ffmpeg_binary(), '-y', '-hide_banner',
        '-ss', f'{start_seconds:.3f}', '-i', source,
        '-t', f'{duration_seconds:.3f}',
    ] + video_args + ['-c:a', 'copy'] + _output_format(target) + [target],
        progress=progress, expected_duration=max(duration_seconds, 0.1))


def extract_frame(source_file, target_file, position_seconds):
    position_seconds = max(position_seconds, 0.0)
    seek_time = max(position_seconds - 0.5, 0.0)

    return _run([
        ffmpeg_binary(), '-y', '-hide_banner',
        '-copyts', '-ss', f'{seek_time:.3f}', '-i', source_file,
        '-vf', f"select='gte(t,{position_seconds:.3f})'",
        '-frames:v', '1', '-q:v', '2', target_file])
