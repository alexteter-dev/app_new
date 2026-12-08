import os

from flask import Blueprint, jsonify

from server.api.video import _can_publish, _can_watch, _signed, begin_upload, finish_upload
from server.common import login_required, rate_limit
from server.db import db
from server.media.storage import _storage_full_path
from server.search.text import expand
from server.workers import queue as jq
from server.workers.transcode import PREPARE_PRIORITY

bp = Blueprint('music', __name__)


def _row(user, data, owner=False):
    row = db.video_row(data.get('track_id'))
    if not row or row.get('media_kind') != 'audio' or (owner and row['author_user_id'] != user['user_id']):
        return None
    return row


def _metadata_valid(data):
    return all(data.get(key) is None or (isinstance(data[key], str) and len(data[key]) <= 200) for key in ('artist', 'album'))


def _metadata_write(track_id, data):
    if not any(isinstance(data.get(key), str) for key in ('artist', 'album')):
        return
    previous = db.music_metadata(track_id) or {}
    db.music_metadata_set(track_id, data.get('artist') if data.get('artist') is not None else previous.get('artist', ''),
                          data.get('album') if data.get('album') is not None else previous.get('album', ''))


def track_card(row, metadata=None):
    if metadata is None:
        metadata = db.music_metadata(row['id']) or {}
    fields = ('channel_id', 'title', 'description', 'duration_ms', 'state', 'stage', 'progress', 'error',
              'visibility', 'created_ms', 'published_ms', 'comments_enabled', 'downloads_enabled', 'ai_made')
    card = {key: row.get(key) for key in fields}
    card.update({'track_id': row['id'], 'artist': metadata.get('artist') or '', 'album': metadata.get('album') or ''})
    for key in ('channel_name', 'channel_username', 'likes', 'my_rate', 'comments'):
        if key in row:
            card[key] = row[key]
    if row.get('cover_file_id'):
        card['cover_url'] = _signed(row['id'], 'cover')
    return card


@bp.route('/api/music_feed', methods=['POST'])
@rate_limit
@login_required
def music_feed(user, data):
    scope = data.get('scope') or 'home'
    query = data.get('query', '')
    if scope not in ('home', 'subs', 'channel', 'mine', 'library') or not isinstance(query, str) or len(query) > 200:
        return jsonify({'success': False, 'error': 'Проверьте параметры поиска'}), 400
    try:
        limit = int(data.get('limit', 24))
        cursor = int(data['cursor']) if data.get('cursor') is not None else None
        channel_id = int(data['channel_id']) if data.get('channel_id') is not None else None
        if limit <= 0 or (cursor is not None and cursor <= 0) or (channel_id is not None and channel_id <= 0):
            raise ValueError()
        limit = min(limit, 40)
    except (TypeError, ValueError, OverflowError):
        return jsonify({'success': False, 'error': 'Проверьте параметры страницы'}), 400
    if scope == 'channel' and not channel_id:
        return jsonify({'success': False, 'error': 'Канал не выбран'}), 400
    if channel_id:
        channel = db.channel_row(channel_id)
        if not channel:
            return jsonify({'success': False, 'error': 'Канал не найден'}), 404
        role, _rights = db.channel_rights(channel_id, user['user_id'])
        if not channel['is_public'] and role is None:
            return jsonify({'success': False, 'error': 'Нет доступа'}), 403
    parsed = expand(query)
    terms = parsed['terms']
    if len(terms) > 12:
        return jsonify({'success': False, 'error': 'Слишком длинный запрос'}), 400
    ids = db.music_list(user['user_id'], scope, terms=terms, cursor=cursor, limit=limit, channel_id=channel_id)
    page = ids[:limit]
    cards = db.video_cards(page, user['user_id'], media_kind='audio')
    metadata = db.music_metadata_map(page)
    saved = db.music_saved_map(user['user_id'], page)
    items = [dict(track_card(cards[i], metadata.get(i, {})), saved=i in saved) for i in page if i in cards]
    if query.strip() and not cursor:
        db.query_note(user['user_id'], parsed['norm'], len(items), bool(db.prefs(user['user_id']).get('search_history', 1)))
    return jsonify({'success': True, 'items': items,
                    'has_more': len(ids) > limit, 'next_cursor': page[-1] if len(ids) > limit and page else None})


def _upload_result(result, user):
    if isinstance(result, tuple):
        return result
    body = result.get_json()
    if body.get('success'):
        if 'video_id' in body:
            body['track_id'] = body.pop('video_id')
        if 'video' in body:
            row = db.video_row(body['video']['video_id'])
            body['track'] = track_card(row)
            body.pop('video')
    return jsonify(body)


@bp.route('/api/music_begin', methods=['POST'])
@rate_limit
@login_required
def music_begin(user, data):
    if not _metadata_valid(data):
        return jsonify({'success': False, 'error': 'Проверьте исполнителя и альбом'}), 400
    payload = dict(data, is_short=False, width=0, height=0)
    payload.setdefault('file_name', 'track.m4a')
    payload.setdefault('file_type', 'audio/mp4')
    result = begin_upload(user, payload, 'audio')
    if not isinstance(result, tuple):
        body = result.get_json()
        if body.get('success'):
            _metadata_write(body['video_id'], data)
    return _upload_result(result, user)


@bp.route('/api/music_finish', methods=['POST'])
@rate_limit
@login_required
def music_finish(user, data):
    row = _row(user, data, owner=True)
    if not row:
        return jsonify({'success': False, 'error': 'Запись не найдена'}), 404
    _channel, error = _can_publish(user, row['channel_id'])
    if error:
        return error
    if not _metadata_valid(data):
        return jsonify({'success': False, 'error': 'Проверьте исполнителя и альбом'}), 400
    if row['state'] in ('queued', 'processing', 'ready'):
        return jsonify({'success': True, 'track': track_card(row)})
    if row['state'] != 'uploading':
        return jsonify({'success': False, 'error': 'Нужна повторная обработка'}), 409
    _metadata_write(row['id'], data)
    payload = dict(data, video_id=row['id'], is_short=False, width=0, height=0, publish_post=False)
    return _upload_result(finish_upload(user, payload, 'audio'), user)


@bp.route('/api/music_manifest', methods=['POST'])
@rate_limit
@login_required
def music_manifest(user, data):
    row = _row(user, data)
    if not row:
        return jsonify({'success': False, 'error': 'Запись не найдена'}), 404
    allowed, why = _can_watch(user, row)
    if not allowed:
        return jsonify({'success': False, 'error': why}), 403
    variants = []
    if row['state'] == 'ready':
        for variant in db.video_variants(row['id']):
            variants.append({'name': variant['name'], 'codecs': variant['codecs'], 'mime': 'audio/mp4',
                             'bitrate': variant['bitrate'], 'bytes': variant['bytes'], 'url': _signed(row['id'], variant['name'])})
    variants.sort(key=lambda v: (v['name'] != 'standard', v['name']))
    channel = db.channel_row(row['channel_id']) or {}
    position = db.video_pos_get(user['user_id'], [row['id']]).get(row['id'])
    rates = db.video_rate_counts(row['id'], user['user_id'])
    card = dict(track_card(row), saved=row['id'] in db.music_saved_map(user['user_id'], [row['id']]),
                my_rate=rates['my_rate'], likes=rates['likes'])
    return jsonify({'success': True, 'track': card, 'variants': variants, 'position': position,
                    'channel': {'channel_id': row['channel_id'], 'name': channel.get('name', ''), 'username': channel.get('username')}})


@bp.route('/api/music_retry', methods=['POST'])
@rate_limit
@login_required
def music_retry(user, data):
    row = _row(user, data, owner=True)
    if not row:
        return jsonify({'success': False, 'error': 'Запись не найдена'}), 404
    _channel, error = _can_publish(user, row['channel_id'])
    if error:
        return error
    if row['state'] not in ('failed', 'queued'):
        return jsonify({'success': False, 'error': 'Повтор не требуется'}), 409
    source = db.get_file_row(row['source_file_id']) if row.get('source_file_id') else None
    path = _storage_full_path(source.get('storage_path')) if source else None
    if not path or not os.path.isfile(path) or not source.get('is_complete'):
        return jsonify({'success': False, 'error': 'Исходник недоступен. Загрузите файл заново'}), 409
    if row['state'] == 'failed':
        previous = jq.get_job(row['job_id']) if row.get('job_id') else None
        if previous and previous['status'] in ('queued', 'running'):
            return jsonify({'success': False, 'error': 'Обработка ещё завершается'}), 409
        if not db.music_retry_queue(row['id'], user['user_id']):
            row = db.video_row(row['id'])
            if not row or row['state'] != 'queued':
                return jsonify({'success': False, 'error': 'Состояние записи изменилось'}), 409
    job_id = jq.enqueue('video.prepare', {'video_id': row['id']}, priority=PREPARE_PRIORITY,
                        owner_user_id=user['user_id'], dedupe_key='video.prepare.%d' % row['id'])
    db.video_update(row['id'], {'job_id': job_id})
    return jsonify({'success': True, 'job_id': job_id})
