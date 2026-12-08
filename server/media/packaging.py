import json
import os
import shutil
import struct
import subprocess
import time

LADDER = (
    ('240p', 240, 300, 64),
    ('360p', 360, 700, 96),
    ('480p', 480, 1300, 128),
    ('720p', 720, 2800, 128),
    ('1080p', 1080, 5200, 160),
    ('1440p', 1440, 10000, 160),
    ('2160p', 2160, 20000, 192),
)

SEGMENT_SECONDS = 3.0
FIRST_SEGMENT_SECONDS = 1.0
BOARD_COLS = 5
BOARD_ROWS = 5
BOARD_TILE_WIDTH = 160


def tool(name):
    found = shutil.which(name)
    if found:
        return found
    for base in ('/usr/bin/', '/usr/local/bin/'):
        if os.path.exists(base + name):
            return base + name
    return None


def available():
    return bool(tool('ffmpeg') and tool('ffprobe'))


def run(args, timeout=1800):
    proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if proc.returncode != 0:
        tail = (proc.stderr or b'').decode('utf-8', 'replace')[-600:]
        return False, tail
    return True, (proc.stdout or b'').decode('utf-8', 'replace')


def probe(path):
    exe = tool('ffprobe')
    if not exe:
        return None, 'Нет ffprobe'
    ok, out = run([exe, '-v', 'error', '-print_format', 'json', '-show_format', '-show_streams', path], timeout=120)
    if not ok:
        return None, 'Файл не читается'
    try:
        info = json.loads(out)
    except Exception:
        return None, 'Файл не читается'
    video = None
    audio = None
    for stream in info.get('streams') or ():
        if stream.get('codec_type') == 'video' and video is None:
            video = stream
        elif stream.get('codec_type') == 'audio' and audio is None:
            audio = stream
    if video is None:
        return None, 'Нет видео'
    duration = 0.0
    for src in (video.get('duration'), (info.get('format') or {}).get('duration')):
        try:
            duration = max(duration, float(src))
        except (TypeError, ValueError):
            pass
    fps = 25.0
    rate = video.get('avg_frame_rate') or video.get('r_frame_rate') or ''
    if '/' in str(rate):
        num, den = str(rate).split('/', 1)
        try:
            if float(den) > 0:
                fps = float(num) / float(den)
        except (TypeError, ValueError):
            pass
    return {
        'duration_ms': int(duration * 1000),
        'width': int(video.get('width') or 0),
        'height': int(video.get('height') or 0),
        'fps': round(fps, 3) if fps > 0 else 25.0,
        'has_audio': audio is not None,
        'rotated': str(video.get('side_data_list') or '').find('rotation') >= 0,
    }, None


def pick_ladder(height, width=0):
    src = int(height or 0)
    out = []
    for name, h, vbit, abit in LADDER:
        if src and h > src:
            continue
        out.append({'name': name, 'height': h, 'bitrate': vbit * 1000, 'audio': abit})
    if not out:
        out = [{'name': LADDER[1][0], 'height': LADDER[1][1], 'bitrate': LADDER[1][2] * 1000,
                'audio': LADDER[1][3]}]
    if src and src > 2160:
        out = out[-4:]
    return out


def _codec_bytes(stream):
    data = []
    for line in str(stream.get('extradata') or '').splitlines():
        if ':' in line:
            data.append(line.split(':', 1)[1].strip().split('  ', 1)[0])
    return bytes.fromhex(' '.join(data))


def encoded_codecs(path):
    exe = tool('ffprobe')
    if not exe:
        return None, 'Нет ffprobe'
    ok, raw = run([exe, '-v', 'error', '-show_streams', '-show_data', '-show_entries',
                   'stream=codec_type,codec_name,codec_tag_string,extradata', '-of', 'json', path], timeout=120)
    if not ok:
        return None, 'Дорожки не читаются'
    try:
        streams = json.loads(raw).get('streams') or []
        video = next(stream for stream in streams if stream.get('codec_type') == 'video')
        config = _codec_bytes(video)
        tag = video.get('codec_tag_string')
        if video.get('codec_name') != 'h264' or tag not in ('avc1', 'avc3') or len(config) < 4 or config[0] != 1:
            return None, 'Неизвестная видеодорожка'
        codecs = [tag + '.' + config[1:4].hex()]
        audio = next((stream for stream in streams if stream.get('codec_type') == 'audio'), None)
        if audio:
            config = _codec_bytes(audio)
            if audio.get('codec_name') != 'aac' or len(config) < 2:
                return None, 'Неизвестная аудиодорожка'
            object_type = config[0] >> 3
            if object_type == 31:
                object_type = 32 + ((config[0] & 7) << 3) + (config[1] >> 5)
            if object_type <= 0:
                return None, 'Неизвестная аудиодорожка'
            codecs.append('mp4a.40.%d' % object_type)
        return ','.join(codecs), None
    except (ValueError, TypeError, StopIteration, AttributeError):
        return None, 'Дорожки не читаются'


def keyframe_list(duration_s, first=FIRST_SEGMENT_SECONDS, seg=SEGMENT_SECONDS):
    times = [0.0]
    if duration_s > first:
        times.append(first)
        t = first + seg
        while t < duration_s - 0.3:
            times.append(round(t, 3))
            t += seg
    return times


def encode_variant(src, dst, variant, duration_s, has_audio, threads=1):
    exe = tool('ffmpeg')
    if not exe:
        return False, 'Нет ffmpeg'
    bitrate = int(variant['bitrate'])
    times = keyframe_list(duration_s)
    args = [exe, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', src, '-map', '0:v:0']
    if has_audio:
        args += ['-map', '0:a:0']
    args += [
        '-c:v', 'libx264', '-preset', 'veryfast', '-profile:v', 'main', '-level', '4.0',
        '-pix_fmt', 'yuv420p',
        '-vf', 'scale=w=-2:h=%d' % int(variant['height']),
        '-b:v', '%dk' % (bitrate // 1000), '-maxrate', '%dk' % int(bitrate * 1.07 // 1000),
        '-bufsize', '%dk' % (bitrate * 2 // 1000),
        '-sc_threshold', '0', '-force_key_frames', ','.join('%.3f' % t for t in times),
        '-threads', str(max(1, int(threads))),
    ]
    if has_audio:
        args += ['-c:a', 'aac', '-b:a', '%dk' % int(variant['audio']), '-ac', '2', '-ar', '44100']
    args += ['-movflags', '+frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', dst]
    ok, err = run(args)
    if not ok:
        return False, err
    return True, None


def _video_args(variant, times, threads):
    bitrate = int(variant['bitrate'])
    return [
        '-c:v', 'libx264', '-preset', 'veryfast', '-profile:v', 'main', '-level', '4.0',
        '-pix_fmt', 'yuv420p',
        '-b:v', '%dk' % (bitrate // 1000), '-maxrate', '%dk' % int(bitrate * 1.07 // 1000),
        '-bufsize', '%dk' % (bitrate * 2 // 1000),
        '-sc_threshold', '0', '-force_key_frames', ','.join('%.3f' % t for t in times),
        '-threads', str(max(1, int(threads))),
    ]


def board_step(duration_s):
    return max(1.0, duration_s / float(BOARD_COLS * BOARD_ROWS))


def encode_multi(src, outputs, duration_s, has_audio, threads=1, beat=None, timeout=5400):
    exe = tool('ffmpeg')
    if not exe:
        return False, 'Нет ffmpeg'
    if not outputs:
        return False, 'Нечего кодировать'
    times = keyframe_list(duration_s)
    branches = len(outputs)
    parts = ['[0:v:0]split=%d%s' % (branches, ''.join('[s%d]' % i for i in range(branches)))]
    for i, (_dst, variant) in enumerate(outputs):
        parts.append('[s%d]scale=w=-2:h=%d[v%d]' % (i, int(variant['height']), i))
    args = [exe, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', src,
            '-filter_complex', ';'.join(parts)]
    for i, (dst, variant) in enumerate(outputs):
        args += ['-map', '[v%d]' % i]
        if has_audio:
            args += ['-map', '0:a:0']
        args += _video_args(variant, times, threads)
        if has_audio:
            args += ['-c:a', 'aac', '-b:a', '%dk' % int(variant['audio']), '-ac', '2', '-ar', '44100']
        args += ['-movflags', '+frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', dst]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    started = time.time()
    while True:
        try:
            proc.wait(timeout=15)
            break
        except subprocess.TimeoutExpired:
            if beat:
                try:
                    beat(time.time() - started)
                except Exception:
                    pass
            if time.time() - started > timeout:
                proc.kill()
                proc.wait()
                return False, 'Слишком долго'
    err = proc.stderr.read() if proc.stderr else b''
    if proc.returncode != 0:
        return False, (err or b'').decode('utf-8', 'replace')[-600:]
    return True, None


def make_cover(src, at_s, dst, width=1280):
    exe = tool('ffmpeg')
    if not exe:
        return False, 'Нет ffmpeg'
    return run([exe, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-ss', '%.3f' % max(0.0, at_s),
                '-i', src, '-frames:v', '1', '-vf', 'scale=%d:-2' % width, '-q:v', '3',
                '-c:v', 'mjpeg', '-f', 'image2', dst], timeout=180)


def make_board(src, duration_s, dst):
    exe = tool('ffmpeg')
    if not exe:
        return None, 'Нет ffmpeg'
    step = board_step(duration_s)
    ok, err = run([exe, '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-i', src,
                   '-vf', 'fps=1/%.4f,scale=%d:-2,tile=%dx%d' % (step, BOARD_TILE_WIDTH, BOARD_COLS, BOARD_ROWS),
                   '-frames:v', '1', '-q:v', '5', '-c:v', 'mjpeg', '-f', 'image2', dst], timeout=600)
    if not ok:
        return None, err
    return {'cols': BOARD_COLS, 'rows': BOARD_ROWS, 'step_ms': int(step * 1000)}, None


def _boxes(buf, start, end):
    pos = start
    while pos + 8 <= end:
        size = struct.unpack('>I', buf[pos:pos + 4])[0]
        kind = buf[pos + 4:pos + 8]
        head = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack('>Q', buf[pos + 8:pos + 16])[0]
            head = 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            break
        yield kind, pos, head, size
        pos += size


def _video_track(buf, moov_start, moov_head, moov_size):
    timescales = {}
    video_id = None
    for kind, pos, head, size in _boxes(buf, moov_start + moov_head, moov_start + moov_size):
        if kind != b'trak':
            continue
        track_id = None
        timescale = None
        handler = None
        for k2, p2, h2, s2 in _boxes(buf, pos + head, pos + size):
            if k2 == b'tkhd':
                version = buf[p2 + h2]
                off = p2 + h2 + (20 if version == 1 else 12)
                if off + 4 <= p2 + s2:
                    track_id = struct.unpack('>I', buf[off:off + 4])[0]
            elif k2 == b'mdia':
                for k3, p3, h3, s3 in _boxes(buf, p2 + h2, p2 + s2):
                    if k3 == b'mdhd':
                        version = buf[p3 + h3]
                        off = p3 + h3 + (4 + 16 if version == 1 else 4 + 8)
                        if off + 4 <= p3 + s3:
                            timescale = struct.unpack('>I', buf[off:off + 4])[0]
                    elif k3 == b'hdlr':
                        off = p3 + h3 + 8
                        if off + 4 <= p3 + s3:
                            handler = buf[off:off + 4]
        if track_id:
            timescales[track_id] = timescale or 1000
            if handler == b'vide' and video_id is None:
                video_id = track_id
    return video_id, timescales


def _traf_time(buf, moof_start, moof_head, moof_size, video_id, timescales):
    best = None
    for kind, pos, head, size in _boxes(buf, moof_start + moof_head, moof_start + moof_size):
        if kind != b'traf':
            continue
        track_id = None
        decode_time = None
        for k2, p2, h2, s2 in _boxes(buf, pos + head, pos + size):
            if k2 == b'tfhd':
                off = p2 + h2 + 4
                if off + 4 <= p2 + s2:
                    track_id = struct.unpack('>I', buf[off:off + 4])[0]
            elif k2 == b'tfdt':
                version = buf[p2 + h2]
                off = p2 + h2 + 4
                if version == 1:
                    if off + 8 <= p2 + s2:
                        decode_time = struct.unpack('>Q', buf[off:off + 8])[0]
                elif off + 4 <= p2 + s2:
                    decode_time = struct.unpack('>I', buf[off:off + 4])[0]
        if decode_time is None or not track_id:
            continue
        scale = timescales.get(track_id) or 1000
        ms = int(decode_time * 1000 // scale)
        if track_id == video_id:
            return ms
        if best is None:
            best = ms
    return best


def fragment_index(path, duration_ms=0):
    with open(path, 'rb') as f:
        buf = f.read()
    total = len(buf)
    init_len = 0
    video_id = None
    timescales = {}
    moof_positions = []
    for kind, pos, head, size in _boxes(buf, 0, total):
        if kind in (b'ftyp', b'moov'):
            init_len = pos + size
            if kind == b'moov':
                video_id, timescales = _video_track(buf, pos, head, size)
        elif kind == b'moof':
            moof_positions.append((pos, head, size))
    if init_len <= 0 or not moof_positions:
        return None, 0
    starts = []
    for pos, head, size in moof_positions:
        ms = _traf_time(buf, pos, head, size, video_id, timescales)
        starts.append(0 if ms is None else ms)
    segments = []
    for i, (pos, head, size) in enumerate(moof_positions):
        begin = pos
        end = moof_positions[i + 1][0] if i + 1 < len(moof_positions) else total
        start_ms = starts[i]
        if i + 1 < len(moof_positions):
            dur = max(1, starts[i + 1] - start_ms)
        else:
            dur = max(1, (duration_ms or start_ms) - start_ms)
        segments.append({'idx': i, 'offset': begin, 'length': end - begin,
                         'start_ms': start_ms, 'dur_ms': dur})
    return segments, init_len
