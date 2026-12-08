import base64
import hashlib
import hmac
import os
import time

from flask import Blueprint, jsonify, request

from server.api.channels import _access
from server.api.images import image_url
from server.api.playlists import positive
from server.common import _b64d, _b64_exceeds, login_required, rate_limit
from server.config import FILESTORE_DIR, MIN_FREE_DISK_BYTES, _free_disk_bytes
from server.db import db
from server.media.live import MEDIA_NAME, cleanup, directory, launch, token
from server.media.packaging import tool

bp = Blueprint('live', __name__)


def card(row, user):
    channel = db.channel_row(row['channel_id'])
    return {'stream_id': row['id'], 'channel_id': row['channel_id'], 'channel_name': channel['name'], 'channel_avatar_url': image_url(channel.get('avatar_file_id')), 'title': row['title'], 'state': row['state'], 'created_ms': row['created_ms'], 'ended_ms': row['ended_ms'], 'error': row['error'], 'owner': row['owner_user_id'] == user['user_id']}


@bp.route('/api/live', methods=['POST'])
@rate_limit
@login_required
def live(user, data):
    action = data.get('action') or 'list'
    try:
        stream_id = positive(data['stream_id']) if data.get('stream_id') is not None else None
        channel_id = positive(data['channel_id']) if data.get('channel_id') is not None else None
        before = positive(data['before']) if data.get('before') is not None else None
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Не тот эфир'}), 400
    if action == 'list':
        rows = db.live_list(channel_id, before, user['user_id'] if data.get('mine') is True else None)
        return jsonify({'success': True, 'items': [card(row, user) for row in rows[:40]], 'has_more': len(rows) > 40, 'cursor': rows[39]['id'] if len(rows) > 40 else None, 'available': bool(tool('ffmpeg'))})
    if action == 'start':
        channel, role, rights, err = _access(user, channel_id, 'post')
        if err:
            return err
        if not channel['is_public']:
            return jsonify({'success': False, 'error': 'Видеоэфиры доступны в публичных каналах'}), 400
        title, mime = data.get('title'), data.get('mime')
        if not isinstance(title, str) or not title.strip() or len(title) > 120 or mime not in ('video/webm;codecs=vp8,opus', 'video/webm;codecs=vp9,opus', 'video/webm', 'video/mp4'):
            return jsonify({'success': False, 'error': 'Проверьте название и формат эфира'}), 400
        if not tool('ffmpeg'):
            return jsonify({'success': False, 'error': 'На сервере недоступен обработчик эфиров'}), 503
        cleanup()
        free = _free_disk_bytes(FILESTORE_DIR)
        if free is not None and free < MIN_FREE_DISK_BYTES + 96 * 1024 * 1024:
            return jsonify({'success': False, 'error': 'На сервере недостаточно места'}), 507
        stream_id, error = db.live_start(channel_id, user['user_id'], title.strip(), mime)
        if error:
            return jsonify({'success': False, 'error': error}), 409
        try:
            directory(stream_id).mkdir(parents=True, exist_ok=True)
            launch(stream_id)
        except OSError:
            db.live_change(stream_id, state='failed', error='Не удалось запустить обработку эфира', ended_ms=int(time.time() * 1000))
            return jsonify({'success': False, 'error': 'Не удалось запустить обработку эфира'}), 503
        return jsonify({'success': True, 'stream': card(db.live_row(stream_id), user), 'publish_token': token(stream_id, user['user_id'], request.headers.get('X-Device-ID', ''))})
    row = db.live_row(stream_id) if stream_id else None
    if not row:
        return jsonify({'success': False, 'error': 'Эфир не найден'}), 404
    channel, role, rights, err = _access(user, row['channel_id'], read_only=True)
    if err:
        return err
    if not channel['is_public']:
        return jsonify({'success': False, 'error': 'Эфир недоступен'}), 404
    if row['state'] in ('starting', 'live') and row['heartbeat_ms'] < int(time.time() * 1000) - 45000:
        db.live_change(stream_id, state='ended', ended_ms=int(time.time() * 1000), error='Соединение автора потеряно')
        row = db.live_row(stream_id)
    if action == 'status':
        return jsonify({'success': True, 'stream': card(row, user), 'received': row['last_seq']})
    if action == 'end':
        if not rights.get('post') or (row['owner_user_id'] != user['user_id'] and role != 'owner'):
            return jsonify({'success': False, 'error': 'Нет прав завершить эфир'}), 403
        if row['state'] in ('starting', 'live'):
            db.live_change(stream_id, state='ending', ended_ms=int(time.time() * 1000))
        return jsonify({'success': True})
    if action == 'media':
        name = data.get('name') or 'index.m3u8'
        if not isinstance(name, str) or not MEDIA_NAME.fullmatch(name):
            return jsonify({'success': False, 'error': 'Нет фрагмента'}), 400
        path = directory(stream_id) / name
        try:
            if path.stat().st_size > 2 * 1024 * 1024:
                raise OSError()
            raw = path.read_bytes()
        except OSError:
            return jsonify({'success': False, 'error': 'Фрагмент ещё не готов', 'state': row['state']}), 404
        return jsonify({'success': True, 'data': base64.b64encode(raw).decode('ascii'), 'state': row['state']})
    if action != 'chunk':
        return jsonify({'success': False, 'error': 'Неизвестное действие'}), 400
    expected = token(stream_id, user['user_id'], request.headers.get('X-Device-ID', ''))
    if row['owner_user_id'] != user['user_id'] or not rights.get('post') or not isinstance(data.get('publish_token'), str) or not hmac.compare_digest(expected, data['publish_token']):
        return jsonify({'success': False, 'error': 'Нет прав передавать эфир'}), 403
    sequence = data.get('sequence')
    if isinstance(sequence, bool) or not isinstance(sequence, int) or not 0 <= sequence <= 86400 or _b64_exceeds(data.get('data'), 1024 * 1024):
        return jsonify({'success': False, 'error': 'Неверный фрагмент эфира'}), 400
    raw = _b64d(data.get('data'))
    if not raw or len(raw) > 1024 * 1024:
        return jsonify({'success': False, 'error': 'Неверный фрагмент эфира'}), 400
    digest = hashlib.sha256(raw).hexdigest()
    conn = db.get_connection()
    temporary = None
    try:
        conn.execute('BEGIN IMMEDIATE')
        current = conn.execute('SELECT * FROM live_streams WHERE id = ?', (stream_id,)).fetchone()
        if current['last_seq'] == sequence and current['last_digest'] == digest:
            return jsonify({'success': True, 'received': sequence, 'duplicate': True})
        if current['state'] not in ('starting', 'live') or int(time.time() * 1000) - current['created_ms'] > 21600000:
            return jsonify({'success': False, 'error': 'Эфир завершён'}), 409
        if sequence != current['last_seq'] + 1:
            return jsonify({'success': False, 'error': 'Нарушен порядок фрагментов', 'received': current['last_seq']}), 409
        if sequence - current['consumed_seq'] > 30:
            return jsonify({'success': False, 'error': 'Обработка эфира отстаёт'}), 429
        free = _free_disk_bytes(FILESTORE_DIR)
        if free is not None and free < MIN_FREE_DISK_BYTES + len(raw):
            return jsonify({'success': False, 'error': 'На сервере недостаточно места'}), 507
        path = directory(stream_id) / f'in{sequence}.part'
        temporary = path.with_suffix('.tmp')
        with temporary.open('wb') as target:
            target.write(raw)
        os.replace(temporary, path)
        conn.execute('UPDATE live_streams SET last_seq = ?, last_digest = ?, heartbeat_ms = ? WHERE id = ?', (sequence, digest, int(time.time() * 1000), stream_id))
        conn.commit()
        return jsonify({'success': True, 'received': sequence})
    finally:
        conn.close()
        if temporary:
            temporary.unlink(missing_ok=True)
