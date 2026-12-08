import json
import math
import subprocess
import tempfile
import time
from pathlib import Path

from . import packaging

AUDIO_PROFILES = {'standard': 128000, 'high': 256000}
DEMUXERS = 'aac,flac,mp3,wav,ogg,mov,matroska,webm'


def _tag(value):
    if not isinstance(value, str):
        return ''
    return ''.join(' ' if ord(c) < 32 or ord(c) == 127 else c for c in value).strip()[:200]


def _duration(value):
    try:
        seconds = float(value)
        return seconds if math.isfinite(seconds) and seconds > 0 else None
    except (TypeError, ValueError):
        return None


def _details(path):
    try:
        source = Path(path)
        if not source.is_file():
            return None, 'Нужен локальный аудиофайл'
    except (OSError, ValueError):
        return None, 'Нужен локальный аудиофайл'
    exe = packaging.tool('ffprobe')
    if not exe:
        return None, 'Нет ffprobe'
    entries = ('format=duration,format_name:format_tags=title,artist,album:'
               'stream=index,codec_type,codec_name,profile,codec_tag_string,duration,sample_rate,channels,'
               'width,height,extradata,bit_rate:stream_disposition=attached_pic:stream_tags=title,artist,album')
    try:
        ok, raw = packaging.run([exe, '-v', 'error', '-max_alloc', '16777216',
                                 '-protocol_whitelist', 'file', '-format_whitelist', DEMUXERS,
                                 '-show_entries', entries, '-show_data', '-of', 'json', str(source.resolve())], timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None, 'Аудиофайл не читается'
    if not ok or len(raw) > 2 * 1024 * 1024:
        return None, 'Аудиофайл не читается'
    try:
        return json.loads(raw), None
    except (ValueError, TypeError):
        return None, 'Аудиофайл не читается'


def _audio_info(data):
    streams = data.get('streams') or []
    audio = next((s for s in streams if s.get('codec_type') == 'audio'), None)
    if audio is None:
        return None, 'Нет аудиодорожки'
    if any(s.get('codec_type') == 'video' and not (s.get('disposition') or {}).get('attached_pic') for s in streams):
        return None, 'Для музыки нужен аудиофайл без видео'
    seconds = _duration(audio.get('duration')) or _duration((data.get('format') or {}).get('duration'))
    if seconds is None:
        return None, 'Не удалось определить длительность'
    try:
        rate = int(audio.get('sample_rate') or 0)
        channels = int(audio.get('channels') or 0)
        index = int(audio.get('index'))
    except (TypeError, ValueError):
        return None, 'Неизвестный формат аудио'
    if not 8000 <= rate <= 192000 or not 1 <= channels <= 8:
        return None, 'Неизвестный формат аудио'
    tags = {str(k).lower(): v for k, v in ((data.get('format') or {}).get('tags') or {}).items()}
    tags.update({str(k).lower(): v for k, v in (audio.get('tags') or {}).items()})
    cover = next((s.get('index') for s in streams if s.get('codec_type') == 'video' and (s.get('disposition') or {}).get('attached_pic')), None)
    return {'media_kind': 'audio', 'audio_stream': index, 'cover_stream': cover,
            'duration_ms': round(seconds * 1000), 'sample_rate': rate, 'channels': channels,
            'source_codec': audio.get('codec_name'), 'title': _tag(tags.get('title')),
            'artist': _tag(tags.get('artist')), 'album': _tag(tags.get('album'))}, None


def probe_audio(path):
    data, error = _details(path)
    if not data:
        return None, error
    return _audio_info(data)


def encoded_audio(path):
    data, error = _details(path)
    if not data:
        return None, error
    streams = data.get('streams') or []
    formats = set(str((data.get('format') or {}).get('format_name') or '').split(','))
    if len(streams) != 1 or streams[0].get('codec_type') != 'audio' or not formats.intersection({'mov', 'mp4', 'm4a'}):
        return None, 'Неверный контейнер аудио'
    stream = streams[0]
    try:
        extra = packaging._codec_bytes(stream)
        object_type = extra[0] >> 3 if extra else None
    except (ValueError, IndexError):
        object_type = None
    if stream.get('codec_name') != 'aac' or stream.get('profile') != 'LC' or object_type != 2:
        return None, 'Неверный кодек аудио'
    info, error = _audio_info(data)
    if not info:
        return None, error
    info.update({'codecs': 'mp4a.40.%d' % object_type, 'mime': 'audio/mp4',
                 'bytes': Path(path).stat().st_size, 'bitrate': int(stream.get('bit_rate') or 0)})
    return info, None


def extract_cover(source, target):
    data, error = _details(source)
    if not data:
        return None, error
    cover = next((s for s in data.get('streams', []) if s.get('codec_type') == 'video' and (s.get('disposition') or {}).get('attached_pic')), None)
    if not cover or not 0 < int(cover.get('width') or 0) * int(cover.get('height') or 0) <= 16777216:
        return None, 'Нет подходящей обложки'
    exe = packaging.tool('ffmpeg')
    if not exe:
        return None, 'Нет ffmpeg'
    try:
        src, dst = Path(source).resolve(), Path(target).resolve()
        if src == dst or Path(target).is_symlink() or (dst.exists() and dst.stat().st_size):
            return None, 'Нужен отдельный файл обложки'
        args = [exe, '-v', 'error', '-nostdin', '-y', '-max_alloc', '16777216',
                '-protocol_whitelist', 'file', '-format_whitelist', DEMUXERS, '-i', str(src),
                '-map', '0:%d' % int(cover['index']), '-map_metadata', '-1', '-an', '-sn', '-dn',
                '-frames:v', '1', '-vf', "scale=w='min(512,iw)':h='min(512,ih)':force_original_aspect_ratio=decrease",
                '-c:v', 'mjpeg', '-q:v', '3', '-f', 'image2', '-update', '1', str(dst)]
        ok, _error = packaging.run(args, timeout=60)
        if not ok:
            return None, 'Не удалось прочитать обложку'
        from PIL import Image
        with Image.open(dst) as image:
            if image.format != 'JPEG' or max(image.size) > 512:
                return None, 'Не удалось прочитать обложку'
            image.verify()
        return {'bytes': dst.stat().st_size, 'mime': 'image/jpeg'}, None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, 'Не удалось прочитать обложку'


def encode_audio(source, target, quality='standard', metadata=None, beat=None, timeout=1800):
    if quality not in AUDIO_PROFILES:
        return None, 'Неизвестное качество аудио'
    try:
        src, dst = Path(source).resolve(), Path(target).resolve()
        if src == dst or Path(target).is_symlink() or (dst.exists() and dst.stat().st_size):
            return None, 'Нужен отдельный пустой файл результата'
    except (OSError, ValueError):
        return None, 'Неверный путь аудиофайла'
    info, error = probe_audio(str(src))
    if not info:
        return None, error
    exe = packaging.tool('ffmpeg')
    if not exe:
        return None, 'Нет ffmpeg'
    tags = {key: _tag((metadata or {}).get(key, info[key])) for key in ('title', 'artist', 'album')}
    rate = info['sample_rate'] if info['sample_rate'] in (44100, 48000) else 48000
    args = [exe, '-v', 'error', '-nostdin', '-y', '-max_alloc', '16777216',
            '-protocol_whitelist', 'file', '-format_whitelist', DEMUXERS, '-threads', '1', '-i', str(src),
            '-map', '0:%d' % info['audio_stream'], '-map_metadata', '-1', '-map_chapters', '-1',
            '-vn', '-sn', '-dn', '-c:a', 'aac', '-profile:a', 'aac_low', '-b:a', str(AUDIO_PROFILES[quality]),
            '-ac', str(min(2, info['channels'])), '-ar', str(rate), '-threads:a', '1']
    for key, value in tags.items():
        if value:
            args += ['-metadata', key + '=' + value]
    args += ['-movflags', '+faststart', '-f', 'mp4', str(dst)]
    proc = None
    try:
        with tempfile.TemporaryFile() as errors:
            if beat:
                beat(0)
            proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=errors,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            started = time.monotonic()
            while True:
                try:
                    proc.wait(timeout=2)
                    break
                except subprocess.TimeoutExpired:
                    elapsed = time.monotonic() - started
                    if elapsed > timeout:
                        raise TimeoutError()
                    if beat:
                        beat(elapsed)
            if proc.returncode:
                raise RuntimeError()
        result, error = encoded_audio(str(dst))
        if not result:
            raise RuntimeError(error)
        result['quality'] = quality
        return result, None
    except Exception:
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()
        try:
            dst.unlink(missing_ok=True)
        except OSError:
            pass
        return None, 'Не удалось обработать аудио'
