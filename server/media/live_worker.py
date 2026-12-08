import os
import subprocess
import sys
import time

from server.db import db
from server.media.live import directory
from server.media.packaging import tool


def main(stream_id):
    row = db.live_row(stream_id)
    if not row or row['state'] != 'starting':
        return
    path = directory(stream_id).resolve()
    path.mkdir(parents=True, exist_ok=True)
    ffmpeg = tool('ffmpeg')
    if not ffmpeg:
        db.live_change(stream_id, state='failed', error='На сервере недоступен обработчик эфиров', ended_ms=int(time.time() * 1000))
        return
    options = {'stdin': subprocess.PIPE, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL, 'cwd': str(path)}
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    args = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-fflags', '+genpts', '-protocol_whitelist', 'pipe', '-f', 'matroska' if row['mime'].startswith('video/webm') else 'mov', '-i', 'pipe:0', '-threads', '2', '-map', '0:v:0', '-map', '0:a:0?', '-vf', "scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2", '-c:v', 'libx264', '-preset', 'veryfast', '-profile:v', 'main', '-level:v', '3.1', '-pix_fmt', 'yuv420p', '-r', '25', '-g', '50', '-keyint_min', '50', '-sc_threshold', '0', '-b:v', '1500k', '-maxrate', '1800k', '-bufsize', '3600k', '-c:a', 'aac', '-profile:a', 'aac_low', '-b:a', '96k', '-ar', '48000', '-ac', '2', '-f', 'hls', '-hls_time', '2', '-hls_list_size', '6', '-hls_delete_threshold', '2', '-hls_segment_type', 'fmp4', '-hls_fmp4_init_filename', 'init.mp4', '-hls_flags', 'delete_segments+independent_segments+temp_file', '-hls_segment_filename', str(path / 'seg%d.m4s'), str(path / 'index.m3u8')]
    proc = None
    try:
        proc = subprocess.Popen(args, **options)
        sequence, started = 0, time.monotonic()
        while proc.poll() is None:
            row = db.live_row(stream_id)
            if not row or row['state'] not in ('starting', 'live', 'ending') or (row['state'] == 'ending' and sequence > row['last_seq']) or row['heartbeat_ms'] < int(time.time() * 1000) - 40000 or time.monotonic() - started > 21600:
                break
            channel = db.channel_row(row['channel_id'])
            if not channel or not channel['is_public']:
                break
            chunk = path / f'in{sequence}.part'
            if not chunk.exists():
                time.sleep(0.15)
                continue
            with chunk.open('rb') as source:
                while data := source.read(65536):
                    proc.stdin.write(data)
            proc.stdin.flush()
            chunk.unlink(missing_ok=True)
            db.live_change(stream_id, consumed_seq=sequence, state='live' if (path / 'index.m3u8').exists() else 'starting')
            sequence += 1
        proc.stdin.close()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        row = db.live_row(stream_id)
        if row:
            failed = proc.returncode != 0 and row['state'] not in ('ending', 'ended')
            db.live_change(stream_id, state='failed' if failed else 'ended', ended_ms=int(time.time() * 1000), error='Не удалось обработать поток' if failed else '')
    except Exception:
        db.live_change(stream_id, state='failed', ended_ms=int(time.time() * 1000), error='Обработка эфира остановлена')
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stderr:
                proc.stderr.close()
        for part in path.glob('in*.part'):
            part.unlink(missing_ok=True)


if __name__ == '__main__':
    main(int(sys.argv[1]))
