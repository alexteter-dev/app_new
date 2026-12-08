import hashlib
import hmac
import json
import os
import time

from flask import Blueprint, Response, jsonify, request, send_file

from server.common import _take_token, login_required, rate_limit
from server.config import (FILESTORE_DIR, MAX_CHUNK_BYTES, MAX_VIDEO_UPLOAD_BYTES, MEDIA_ACCEL_PREFIX,
                           MEDIA_BUCKET_CAPACITY, MEDIA_BUCKET_REFILL_PER_SEC, MIN_FREE_DISK_BYTES,
                           USER_STORAGE_QUOTA_BYTES, VIDEO_DESC_MAX, VIDEO_TITLE_MAX, VIDEO_URL_KEY,
                           VIDEO_URL_TTL, _free_disk_bytes)
from server.db import db
from server.search import find
from server.search.rank import attach_why, feed_page, stage_check
from server.events import publish_to_users
from server.media import packaging
from server.media.storage import _storage_full_path


def now_ms():
    return int(time.time() * 1000)
from server.workers import queue as jq
from server.workers.transcode import PREPARE_PRIORITY

from server.api.images import image_url, owned_image

bp = Blueprint('video', __name__)


def video_signature(video_id, name, exp):
    msg = ('%d|%s|%d' % (int(video_id), str(name), int(exp))).encode('utf-8')
    return hmac.new(VIDEO_URL_KEY, msg, hashlib.sha256).hexdigest()[:40]


def _signed(video_id, name):
    step = max(60, VIDEO_URL_TTL // 2)
    exp = (int(time.time()) // step + 2) * step
    return '/api/vfile/%d/%s/%d/%s' % (int(video_id), name, exp, video_signature(video_id, name, exp))


def _can_watch(user, video):
    if video['author_user_id'] == user['user_id']:
        return True, None
    if video['visibility'] == 'private':
        return False, 'Ролик скрыт'
    channel = db.channel_row(video['channel_id'])
    if not channel:
        return False, 'Нет канала'
    if channel['is_public']:
        return True, None
    role, _rights = db.channel_rights(channel['id'], user['user_id'])
    if role is None:
        return False, 'Нет доступа'
    return True, None


def _can_publish(user, channel_id):
    channel = db.channel_row(channel_id)
    if not channel:
        return None, (jsonify({'success': False, 'error': 'Нет канала'}), 404)
    role, rights = db.channel_rights(channel['id'], user['user_id'])
    if role != 'owner' and not rights.get('post'):
        return None, (jsonify({'success': False, 'error': 'Нет прав'}), 403)
    return channel, None


def _space_error(user, size):
    free = _free_disk_bytes(FILESTORE_DIR)
    if free is not None and free - size < MIN_FREE_DISK_BYTES:
        return jsonify({'success': False, 'error': 'Мало места'}), 507
    if USER_STORAGE_QUOTA_BYTES > 0 and db.storage_used_by(user['login']) + size > USER_STORAGE_QUOTA_BYTES:
        return jsonify({'success': False, 'error': 'Лимит хранилища'}), 413
    return None


def _card(item, user_id, with_urls=True):
    out = dict(item)
    out['video_id'] = out.pop('id')
    out['is_short'] = bool(out.get('is_short'))
    out['comments_enabled'] = bool(out.get('comments_enabled'))
    out['downloads_enabled'] = bool(out.get('downloads_enabled'))
    out['ready'] = out.get('state') == 'ready'
    out['ai_made'] = bool(out.get('ai_made'))
    if with_urls and out.get('cover_file_id'):
        out['cover_url'] = _signed(out['video_id'], 'cover')
    if with_urls and out.get('board_file_id'):
        out['board_url'] = _signed(out['video_id'], 'board')
    if with_urls and out.get('channel_avatar'):
        out['channel_avatar_url'] = image_url(out.get('channel_avatar'))
    return out


@bp.route('/api/video_begin', methods=['POST'])
@rate_limit
@login_required
def video_begin(user, data):
    return begin_upload(user, data, 'video')


def begin_upload(user, data, media_kind):
    channel, err = _can_publish(user, data.get('channel_id'))
    if err:
        return err
    try:
        total = int(data.get('total_size') or 0)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Не тот размер'}), 400
    if total <= 0 or total > MAX_VIDEO_UPLOAD_BYTES:
        return jsonify({'success': False, 'error': 'Файл большой'}), 413
    space = _space_error(user, total)
    if space:
        return space
    if not packaging.available() and total > MAX_VIDEO_UPLOAD_BYTES:
        return jsonify({'success': False, 'error': 'Файл большой'}), 413
    name = str(data.get('file_name') or 'video.mp4')[:120]
    file_id, _storage = db.create_pending_file(name, str(data.get('file_type') or 'video/mp4')[:64],
                                               user['login'], '', False)
    title = str(data.get('title') or '')[:VIDEO_TITLE_MAX]
    video_id = db.video_create(channel['id'], user, file_id, title, bool(data.get('is_short')) if media_kind == 'video' else False, media_kind)
    fields = {'ai_made': 1 if data.get('ai_made') else 0}
    if data.get('cover_file_id'):
        cover = owned_image(data.get('cover_file_id'), user['login'])
        if cover:
            fields['cover_file_id'] = cover
    for key in ('duration_ms', 'width', 'height'):
        try:
            if data.get(key):
                fields[key] = int(data[key])
        except (TypeError, ValueError):
            pass
    if fields:
        db.video_update(video_id, fields)
    return jsonify({'success': True, 'video_id': video_id, 'file_id': file_id,
                    'chunk_size': MAX_CHUNK_BYTES, 'raw_chunk': True,
                    'ladder': packaging.available()})


@bp.route('/api/upload_resume', methods=['POST'])
@rate_limit
@login_required
def upload_resume(user, data):
    video = db.video_row(data.get('video_id'))
    if not video or video['author_user_id'] != user['user_id']:
        return jsonify({'success': False, 'error': 'Нет ролика'}), 404
    if not video.get('source_file_id'):
        return jsonify({'success': True, 'done': True, 'received': 0, 'state': video['state']})
    meta = db.get_file_row(video['source_file_id'])
    if not meta:
        return jsonify({'success': False, 'error': 'Нет исходника'}), 404
    full = _storage_full_path(meta.get('storage_path'))
    received = 0
    if full and os.path.exists(full):
        received = os.path.getsize(full)
    return jsonify({'success': True, 'video_id': video['id'], 'file_id': video['source_file_id'],
                    'received': received, 'chunk_size': MAX_CHUNK_BYTES,
                    'done': bool(meta.get('is_complete')), 'state': video['state']})


@bp.route('/api/video_finish', methods=['POST'])
@rate_limit
@login_required
def video_finish(user, data):
    return finish_upload(user, data, 'video')


def finish_upload(user, data, media_kind):
    video = db.video_row(data.get('video_id'))
    if not video or video.get('media_kind') != media_kind or video['author_user_id'] != user['user_id']:
        return jsonify({'success': False, 'error': 'Нет материала'}), 404
    meta = db.get_file_row(video['source_file_id']) if video.get('source_file_id') else None
    if not meta:
        return jsonify({'success': False, 'error': 'Нет исходника'}), 404
    full = _storage_full_path(meta.get('storage_path'))
    if not full or not os.path.exists(full):
        return jsonify({'success': False, 'error': 'Нет исходника'}), 404
    size = os.path.getsize(full)
    if size <= 0:
        return jsonify({'success': False, 'error': 'Пустой файл'}), 400
    db.finish_file(video['source_file_id'], size)
    fields = {'state': 'queued', 'stage': 'queue', 'progress': 0.01, 'error': None}
    if isinstance(data.get('title'), str) and data['title'].strip():
        fields['title'] = data['title'].strip()[:VIDEO_TITLE_MAX]
    if isinstance(data.get('description'), str):
        fields['description'] = data['description'][:VIDEO_DESC_MAX]
    if data.get('visibility') in ('public', 'link', 'private'):
        fields['visibility'] = data['visibility']
    if 'comments_enabled' in data:
        fields['comments_enabled'] = 1 if data['comments_enabled'] else 0
    if 'downloads_enabled' in data:
        fields['downloads_enabled'] = 1 if data['downloads_enabled'] else 0
    if 'is_short' in data:
        fields['is_short'] = 1 if data['is_short'] else 0
    if 'ai_made' in data:
        fields['ai_made'] = 1 if data['ai_made'] else 0
    for key in ('duration_ms', 'width', 'height'):
        try:
            if data.get(key):
                fields[key] = int(data[key])
        except (TypeError, ValueError):
            pass
    if data.get('cover_file_id'):
        cover = owned_image(data['cover_file_id'], user['login'])
        if cover:
            fields['cover_file_id'] = cover
    if not fields.get('title') and not video.get('title'):
        return jsonify({'success': False, 'error': 'Нужно название'}), 400
    db.video_update(video['id'], fields)
    job_id = jq.enqueue('video.prepare', {'video_id': video['id']}, priority=PREPARE_PRIORITY,
                        owner_user_id=user['user_id'], dedupe_key='video.prepare.%d' % video['id'])
    if job_id:
        db.video_update(video['id'], {'job_id': job_id})
    fresh = db.video_row(video['id'])
    post = None
    if media_kind == 'video' and data.get('publish_post', True):
        channel, err = _can_publish(user, video['channel_id'])
        if not err:
            created, duplicate = db.channel_post_insert(video['channel_id'], user, {
                'mgid': 'v%d' % video['id'], 'text': None, 'attachments': None,
                'ct': data.get('post_ct'), 'nonce': data.get('post_nonce'),
                'epoch': channel['epoch'] if not channel['is_public'] else None,
                'video_id': video['id'], 'silent': data.get('silent'),
            })
            post = created['id']
            if not duplicate:
                targets = db.channel_member_ids(video['channel_id'], skip_muted=True)
                if targets and not data.get('silent'):
                    publish_to_users(targets, 'channel_post',
                                     {'channel_id': video['channel_id'], 'post_id': created['id']})
    return jsonify({'success': True, 'video': _card(fresh, user['user_id']), 'post_id': post,
                    'job_id': job_id})


@bp.route('/api/video_status', methods=['POST'])
@rate_limit
@login_required
def video_status(user, data):
    ids = data.get('video_ids')
    if not isinstance(ids, list):
        ids = [data.get('video_id')]
    out = {}
    for vid in ids[:50]:
        if not vid:
            continue
        row = db.video_row(vid)
        if not row:
            continue
        if row['author_user_id'] != user['user_id']:
            ok, _why = _can_watch(user, row)
            if not ok:
                continue
        out[str(row['id'])] = {'state': row['state'], 'stage': row.get('stage'),
                               'progress': row.get('progress') or 0, 'error': row.get('error'),
                               'ladder_done': bool(row.get('ladder_done')),
                               'duration_ms': row.get('duration_ms') or 0}
    return jsonify({'success': True, 'status': out})


@bp.route('/api/video_manifest', methods=['POST'])
@rate_limit
@login_required
def video_manifest(user, data):
    row = db.video_row(data.get('video_id'))
    if not row or row.get('media_kind') != 'video':
        return jsonify({'success': False, 'error': 'Нет ролика'}), 404
    ok, why = _can_watch(user, row)
    if not ok:
        return jsonify({'success': False, 'error': why}), 403
    if not db.impression_seen(user['user_id'], row['id'], 86400000):
        db.impressions_add(user['user_id'], [row['id']], str(data.get('place') or 'player')[:24], 'open')
    db.impression_open(user['user_id'], row['id'])
    variants = db.video_variants(row['id'])
    out = []
    for v in variants:
        item = {'name': v['name'], 'height': v.get('height'), 'width': v.get('width'),
                'bitrate': v.get('bitrate'), 'codecs': v.get('codecs'), 'bytes': v.get('bytes'),
                'init_len': v.get('init_len'), 'url': _signed(row['id'], v['name']),
                'progressive': not v.get('init_len')}
        if v.get('init_len'):
            item['segments'] = db.video_segments(row['id'], v['name'])
        out.append(item)
    channel = db.channel_row(row['channel_id'])
    counts = db.channel_counts([row['channel_id']]).get(row['channel_id'], {})
    rates = db.video_rate_counts(row['id'], user['user_id'])
    pos = db.video_pos_get(user['user_id'], [row['id']]).get(row['id'])
    saved = db.video_saved_state(user['user_id'], row['id'])
    card = _card(row, user['user_id'])
    card.update({'likes': rates['likes'], 'my_rate': rates['my_rate']})
    card['saved'] = bool(saved.get('later'))
    if row['author_user_id'] == user['user_id']:
        card['dislikes'] = rates['dislikes']
    member = db.channel_member(row['channel_id'], user['user_id']) if channel else None
    return jsonify({'success': True, 'video': card, 'variants': out,
                    'channel': {'channel_id': row['channel_id'],
                                'name': channel['name'] if channel else '',
                                'username': channel.get('username') if channel else None,
                                'avatar_file_id': channel.get('avatar_file_id') if channel else None,
                                'is_public': bool(channel['is_public']) if channel else True,
                                'subscribers': counts.get('subscribers', 0),
                                'subscribed': member is not None,
                                'muted': bool(member.get('muted')) if member else False},
                    'position': pos, 'saved': saved,
                    'transcript_state': row.get('transcript_state')})


@bp.route('/api/vfile/<int:video_id>/<name>/<int:exp>/<sig>', methods=['GET', 'HEAD'])
def vfile(video_id, name, exp, sig):
    key = 'vfile:' + (request.headers.get('X-Real-IP') or request.remote_addr or 'anon')
    if not _take_token(key, MEDIA_BUCKET_CAPACITY, MEDIA_BUCKET_REFILL_PER_SEC):
        return jsonify({'success': False, 'error': 'Слишком часто'}), 429
    now = int(time.time())
    if exp < now or exp > now + VIDEO_URL_TTL + 60:
        return jsonify({'success': False, 'error': 'Ссылка истекла'}), 403
    if not hmac.compare_digest(str(sig), video_signature(video_id, name, exp)):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    row = db.video_row(video_id)
    if not row:
        return jsonify({'success': False, 'error': 'Нет ролика'}), 404
    file_id = None
    mime = 'audio/mp4' if row.get('media_kind') == 'audio' else 'video/mp4'
    if name == 'cover':
        file_id, mime = row.get('cover_file_id'), 'image/jpeg'
    elif name == 'board':
        file_id, mime = row.get('board_file_id'), 'image/jpeg'
    else:
        for v in db.video_variants(video_id):
            if v['name'] == name:
                file_id = v.get('file_id')
                break
    if not file_id:
        return jsonify({'success': False, 'error': 'Нет дорожки'}), 404
    meta = db.get_file_row(file_id)
    if not meta or not meta.get('storage_path'):
        return jsonify({'success': False, 'error': 'Нет дорожки'}), 404
    max_age = max(0, exp - now)
    if MEDIA_ACCEL_PREFIX:
        resp = Response(status=200)
        resp.headers['X-Accel-Redirect'] = MEDIA_ACCEL_PREFIX + meta['storage_path']
        resp.headers['Content-Type'] = mime
        resp.headers['Cache-Control'] = 'private, max-age=%d' % max_age
        return resp
    full = _storage_full_path(meta['storage_path'])
    if not full or not os.path.exists(full):
        return jsonify({'success': False, 'error': 'Нет дорожки'}), 404
    resp = send_file(full, mimetype=mime, conditional=True, max_age=max_age, etag=False)
    resp.headers['Cache-Control'] = 'private, max-age=%d' % max_age
    return resp


@bp.route('/api/video_update', methods=['POST'])
@rate_limit
@login_required
def video_update(user, data):
    row = db.video_row(data.get('video_id'))
    if not row or row.get('media_kind') != 'video':
        return jsonify({'success': False, 'error': 'Нет ролика'}), 404
    role, rights = db.channel_rights(row['channel_id'], user['user_id'])
    if row['author_user_id'] != user['user_id'] and role != 'owner' and not rights.get('edit_others'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    fields = {}
    body = data.get('fields') if isinstance(data.get('fields'), dict) else data
    if isinstance(body.get('title'), str) and body['title'].strip():
        fields['title'] = body['title'].strip()[:VIDEO_TITLE_MAX]
    if isinstance(body.get('description'), str):
        fields['description'] = body['description'][:VIDEO_DESC_MAX]
    if body.get('visibility') in ('public', 'link', 'private'):
        fields['visibility'] = body['visibility']
    if 'comments_enabled' in body:
        fields['comments_enabled'] = 1 if body['comments_enabled'] else 0
    if 'downloads_enabled' in body:
        fields['downloads_enabled'] = 1 if body['downloads_enabled'] else 0
    if 'ai_made' in body:
        fields['ai_made'] = 1 if body['ai_made'] else 0
    if body.get('cover_file_id'):
        cover = owned_image(body['cover_file_id'], user['login'])
        if not cover:
            return jsonify({'success': False, 'error': 'Не та картинка'}), 400
        fields['cover_file_id'] = cover
    if not fields:
        return jsonify({'success': False, 'error': 'Пусто'}), 400
    db.video_update(row['id'], fields)
    return jsonify({'success': True, 'video': _card(db.video_row(row['id']), user['user_id'])})


@bp.route('/api/video_delete', methods=['POST'])
@rate_limit
@login_required
def video_delete(user, data):
    row = db.video_row(data.get('video_id'))
    if not row:
        return jsonify({'success': True, 'deleted': True})
    role, rights = db.channel_rights(row['channel_id'], user['user_id'])
    if row['author_user_id'] != user['user_id'] and role != 'owner' and not rights.get('delete'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    paths = db.video_delete(row['id'])
    from server.media import storage
    for path in paths:
        storage.remove(path)
    return jsonify({'success': True, 'deleted': True, 'files': len(paths)})


@bp.route('/api/video_retry', methods=['POST'])
@rate_limit
@login_required
def video_retry(user, data):
    row = db.video_row(data.get('video_id'))
    if not row or row.get('media_kind') != 'video' or row['author_user_id'] != user['user_id']:
        return jsonify({'success': False, 'error': 'Нет ролика'}), 404
    if row['state'] not in ('failed', 'queued'):
        return jsonify({'success': False, 'error': 'Уже готов'}), 409
    db.video_update(row['id'], {'state': 'queued', 'error': None, 'progress': 0.01, 'stage': 'queue'})
    job_id = jq.enqueue('video.prepare', {'video_id': row['id']}, priority=PREPARE_PRIORITY,
                        owner_user_id=user['user_id'], dedupe_key='video.prepare.r%d' % row['id'])
    return jsonify({'success': True, 'job_id': job_id})


def _feed_ids(user, kind, cursor, limit, channel_id=None):
    where = "v.state = 'ready' AND v.visibility = 'public' AND c.is_public = 1 AND v.is_short = ?"
    args = [1 if kind == 'short' else 0]
    if channel_id:
        where += ' AND v.channel_id = ?'
        args.append(int(channel_id))
    if cursor:
        where += ' AND v.id < ?'
        args.append(int(cursor))
    where += (' AND NOT EXISTS (SELECT 1 FROM video_hidden h WHERE h.user_id = ? '
              "AND ((h.kind = 'video' AND h.target_id = v.id) OR (h.kind = 'channel' AND h.target_id = v.channel_id)))")
    args.append(user['user_id'])
    return db.video_list(where, args, limit=limit, order='v.id DESC')


@bp.route('/api/video_feed', methods=['POST'])
@rate_limit
@login_required
def video_feed(user, data):
    kind = 'short' if data.get('kind') == 'short' else 'long'
    try:
        limit = max(1, min(int(data.get('limit') or 20), 40))
    except (TypeError, ValueError):
        limit = 20
    scope = data.get('scope')
    if scope == 'subs':
        ids = []
        for ch in db.channels_of_user(user['user_id']):
            ids.extend(_feed_ids(user, kind, data.get('cursor'), limit, ch['id']))
        ids = sorted(set(ids), reverse=True)[:limit + 1]
    elif scope == 'channel' and data.get('channel_id'):
        ids = _feed_ids(user, kind, data.get('cursor'), limit, data.get('channel_id'))
    elif scope == 'mine':
        where = 'v.author_user_id = ? AND v.is_short = ?'
        args = [user['user_id'], 1 if kind == 'short' else 0]
        if data.get('cursor'):
            try:
                cursor = int(data['cursor'])
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'Некорректный курсор'}), 400
            where += ' AND v.id < ?'
            args.append(cursor)
        ids = db.video_list(where, args, limit=limit)
    else:
        snap = data.get('snap')
        offset = 0
        try:
            offset = max(0, int(data.get('offset') or 0))
        except (TypeError, ValueError):
            offset = 0
        exclude = data.get('exclude') if isinstance(data.get('exclude'), list) else []
        exclude = [int(x) for x in exclude[:800] if isinstance(x, int) or str(x).isdigit()]
        snap, page, has_more, nxt = feed_page(user, snap, offset, limit, kind, exclude=exclude)
        ids = [p['id'] for p in page]
        cards = db.video_cards(ids, user['user_id'])
        items = [_card(cards[i], user['user_id']) for i in ids if i in cards]
        attach_why(user, items, page)
        if items:
            by_id = {p['id']: p.get('source') for p in page}
            mine = {c['id'] for c in db.channels_of_user(user['user_id'])}
            for source in {by_id.get(i['video_id']) for i in items}:
                part = [i['video_id'] for i in items if by_id.get(i['video_id']) == source]
                db.impressions_add(user['user_id'], part, 'feed', source, subscriber_of=mine)
                db.counter_bump('impressions', len(part))
                if source == 'explore':
                    db.counter_bump('impressions_explore', len(part))
        return jsonify({'success': True, 'items': items, 'has_more': has_more, 'snap': snap,
                        'offset': nxt, 'kind': kind})
    has_more = len(ids) > limit
    ids = ids[:limit]
    cards = db.video_cards(ids, user['user_id'])
    items = [_card(cards[i], user['user_id']) for i in ids if i in cards]
    if items and scope not in ('mine',):
        db.impressions_add(user['user_id'], [i['video_id'] for i in items], scope or 'feed', 'direct')
    return jsonify({'success': True, 'items': items, 'has_more': has_more,
                    'cursor': ids[-1] if ids else None, 'kind': kind})


@bp.route('/api/video_recommend', methods=['POST'])
@rate_limit
@login_required
def video_recommend(user, data):
    exclude = data.get('exclude_video_id')
    try:
        limit = min(int(data.get('limit') or 12), 30)
    except (TypeError, ValueError):
        limit = 12
    snap = data.get('snap')
    offset = 0
    try:
        offset = max(0, int(data.get('offset') or 0))
    except (TypeError, ValueError):
        offset = 0
    snap, page, has_more, nxt = feed_page(user, snap, offset, limit + 1, 'long')
    ids = [p['id'] for p in page if not exclude or int(p['id']) != int(exclude)][:limit]
    cards = db.video_cards(ids, user['user_id'])
    items = [_card(cards[i], user['user_id']) for i in ids if i in cards]
    attach_why(user, items, page)
    if items:
        db.impressions_add(user['user_id'], [i['video_id'] for i in items], 'player', 'recommend')
    return jsonify({'success': True, 'items': items, 'snap': snap,
                    'offset': nxt, 'has_more': has_more})


@bp.route('/api/video_search', methods=['POST'])
@rate_limit
@login_required
def video_search(user, data):
    query = str(data.get('query') or '').strip()
    if len(query) < 2 and not data.get('snap'):
        return jsonify({'success': True, 'items': [], 'weak': True})
    try:
        offset = max(0, int(data.get('offset') or 0))
    except (TypeError, ValueError):
        offset = 0
    out = find.search_videos(user, query, data.get('filters'), str(data.get('sort') or 'match'),
                             data.get('snap'), offset, 20)
    cards = db.video_cards(out['ids'], user['user_id'])
    visible = db.video_meta_for_rank(out['ids'], public_only=True)
    marks = {m['id']: m for m in out['marks']}
    items = []
    for vid in out['ids']:
        if vid not in cards or vid not in visible:
            continue
        card = _card(cards[vid], user['user_id'])
        mark = marks.get(vid) or {}
        if mark.get('at_ms') is not None:
            card['hit_at_ms'] = mark['at_ms']
            card['hit_quote'] = mark.get('quote')
        items.append(card)
    if not data.get('snap'):
        prefs = db.prefs(user['user_id'])
        exact = isinstance(data.get('filters'), dict) and data['filters'].get('exact') is True
        db.query_note(user['user_id'], find.prepare(query, 'video', exact=exact)['norm'], len(items),
                      bool(prefs.get('search_history', 1)))
    if items:
        db.impressions_add(user['user_id'], [i['video_id'] for i in items], 'search', 'search')
    return jsonify({'success': True, 'items': items, 'has_more': out['has_more'], 'snap': out['snap'],
                    'offset': out['offset'] + len(out['ids']), 'fixed': out.get('fixed'),
                    'weak': out.get('weak'), 'topic': out.get('topic')})


@bp.route('/api/video_rate', methods=['POST'])
@rate_limit
@login_required
def video_rate(user, data):
    row = db.video_row(data.get('video_id'))
    if not row:
        return jsonify({'success': False, 'error': 'Нет ролика'}), 404
    ok, why = _can_watch(user, row)
    if not ok:
        return jsonify({'success': False, 'error': why}), 403
    value = data.get('value')
    mapped = 1 if value == 'like' else (-1 if value == 'dislike' else 0)
    db.video_rate(row['id'], user['user_id'], mapped)
    if mapped == 1:
        db.agg_bump(row['id'], 'likes')
    elif mapped == -1:
        db.agg_bump(row['id'], 'dislikes')
        db.negative_add(user['user_id'], 'dislike', row['id'], 0)
    db.video_save(user['user_id'], row['id'], 'liked', mapped == 1)
    rates = db.video_rate_counts(row['id'], user['user_id'])
    out = {'success': True, 'likes': rates['likes'], 'my_rate': rates['my_rate']}
    if row['author_user_id'] == user['user_id']:
        out['dislikes'] = rates['dislikes']
    return jsonify(out)


@bp.route('/api/video_not_interested', methods=['POST'])
@rate_limit
@login_required
def video_not_interested(user, data):
    kind = 'channel' if data.get('kind') == 'channel' or data.get('reason') == 'channel' else 'video'
    target = data.get('channel_id') if kind == 'channel' else data.get('video_id')
    if kind == 'channel' and not target and data.get('video_id'):
        src = db.video_row(data.get('video_id'))
        target = src['channel_id'] if src else None
    if not target:
        return jsonify({'success': False, 'error': 'Мало полей'}), 400
    if data.get('undo'):
        db.video_unhide(user['user_id'], kind, int(target))
        db.negative_drop(user['user_id'], kind, int(target))
        return jsonify({'success': True, 'undone': True})
    db.video_hide(user['user_id'], kind, int(target))
    db.negative_add(user['user_id'], kind, int(target), 0)
    if kind == 'video':
        db.agg_bump(int(target), 'not_interested')
        agg = db.agg_row(int(target)) or {}
        if agg.get('topic'):
            db.interest_penalty(user['user_id'], agg['topic'], 0.85, now_ms())
    return jsonify({'success': True})


@bp.route('/api/video_save', methods=['POST'])
@rate_limit
@login_required
def video_save(user, data):
    row = db.video_row(data.get('video_id'))
    if not row:
        return jsonify({'success': False, 'error': 'Нет ролика'}), 404
    allowed, why = _can_watch(user, row)
    if not allowed:
        return jsonify({'success': False, 'error': why}), 403
    kind = data.get('kind') if data.get('kind') in ('later', 'liked') else 'later'
    saved = bool(data.get('saved', True))
    db.video_save(user['user_id'], row['id'], kind, saved)
    return jsonify({'success': True, 'saved': saved, 'kind': kind})


@bp.route('/api/video_saved', methods=['POST'])
@rate_limit
@login_required
def video_saved(user, data):
    kind = data.get('kind') if data.get('kind') in ('later', 'liked') else 'later'
    where = ('v.id IN (SELECT video_id FROM video_saved WHERE user_id = ? AND kind = ?)')
    args = [user['user_id'], kind]
    if data.get('cursor'):
        where += ' AND v.id < ?'
        args.append(int(data['cursor']))
    ids = db.video_list(where, args, limit=25)
    has_more = len(ids) > 24
    ids = ids[:24]
    cards = db.video_cards(ids, user['user_id'])
    items = [_card(cards[i], user['user_id']) for i in ids if i in cards and _can_watch(user, cards[i])[0]]
    return jsonify({'success': True, 'items': items, 'has_more': has_more,
                    'cursor': ids[-1] if ids else None, 'kind': kind})


@bp.route('/api/video_history', methods=['POST'])
@rate_limit
@login_required
def video_history(user, data):
    if data.get('clear'):
        db.watch_history_clear(user['user_id'], data.get('video_id'))
        return jsonify({'success': True, 'cleared': True})
    rows = db.watch_history(user['user_id'], data.get('cursor'), limit=41)
    has_more = len(rows) > 40
    rows = rows[:40]
    ids = [r['video_id'] for r in rows]
    cards = db.video_cards(ids, user['user_id'])
    items = []
    for r in rows:
        card = cards.get(r['video_id'])
        if not card or not _can_watch(user, card)[0]:
            continue
        item = _card(card, user['user_id'])
        item['position_ms'] = r['position_ms']
        item['watched_ms'] = r['created_ms']
        items.append(item)
    return jsonify({'success': True, 'items': items, 'has_more': has_more,
                    'cursor': rows[-1]['wid'] if rows else None})


@bp.route('/api/video_playback_report', methods=['POST'])
@rate_limit
@login_required
def video_playback_report(user, data):
    row = db.video_row(data.get('video_id'))
    if not row:
        return jsonify({'success': False, 'error': 'Нет ролика'}), 404
    ok, why = _can_watch(user, row)
    if not ok:
        return jsonify({'success': False, 'error': why}), 403
    prefs = db.prefs(user['user_id'])
    keep = bool(data.get('keep_history', True)) and bool(prefs.get('watch_history', 1))
    watched = 0
    try:
        watched = int(data.get('watched_ms') or 0)
    except (TypeError, ValueError):
        watched = 0
    duration = int(row['duration_ms'] or 0)
    long_enough = watched >= 3000 and (not duration or watched >= duration * 0.1)
    seen_card = db.impression_seen(user['user_id'], row['id'], 86400000)
    fresh = False
    if long_enough and seen_card:
        fresh = db.video_view(row['id'], user['user_id'])
    marks = db.watch_record(user['user_id'], row['id'], data, keep, duration, fresh)
    if fresh:
        db.impression_open(user['user_id'], row['id'])
        agg = db.agg_row(row['id']) or {}
        if prefs.get('interests', 1):
            db.interest_touch(user['user_id'], db.video_topics_map([row['id']]).get(row['id']) or {},
                              marks['share'], agg.get('level'))
        stage_check(row['id'])
        db.counter_bump('views_counted')
    elif marks['skipped']:
        db.negative_add(user['user_id'], 'skip', row['id'], now_ms() + 30 * 86400000)
        if prefs.get('interests', 1):
            for slug in (db.video_topics_map([row['id']]).get(row['id']) or {}):
                db.interest_penalty(user['user_id'], slug, 0.85, now_ms())
    try:
        position = int(data.get('position_ms') or 0)
    except (TypeError, ValueError):
        position = 0
    if position > 0 and keep:
        db.video_pos_set(user['user_id'], row['id'], position, data.get('device_label'))
    return jsonify({'success': True, 'counted': fresh, 'share': marks['share']})


@bp.route('/api/playback_pos', methods=['POST'])
@rate_limit
@login_required
def playback_pos(user, data):
    if 'position_ms' in data:
        video_id = data.get('video_id')
        if not video_id:
            return jsonify({'success': False, 'error': 'Нет ролика'}), 400
        row = db.video_row(video_id)
        if not row:
            return jsonify({'success': False, 'error': 'Нет ролика'}), 404
        allowed, why = _can_watch(user, row)
        if not allowed:
            return jsonify({'success': False, 'error': why}), 403
        try:
            position = int(data.get('position_ms') or 0)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'Не та позиция'}), 400
        if position < 0 or position >= 2**63:
            return jsonify({'success': False, 'error': 'Не та позиция'}), 400
        if row.get('media_kind') == 'video' and not db.prefs(user['user_id']).get('watch_history', 1):
            return jsonify({'success': True, 'stored': False})
        duration = int(row.get('duration_ms') or 0)
        db.video_pos_set(user['user_id'], row['id'], min(position, duration) if duration else position, data.get('device_label'))
        return jsonify({'success': True})
    ids = data.get('video_ids')
    if not isinstance(ids, list):
        ids = [data.get('video_id')]
    return jsonify({'success': True, 'positions': {str(k): v for k, v in
                                                   db.video_pos_get(user['user_id'], ids).items()}})


@bp.route('/api/video_stats_author', methods=['POST'])
@rate_limit
@login_required
def video_stats_author(user, data):
    row = db.video_row(data.get('video_id'))
    if not row:
        return jsonify({'success': False, 'error': 'Нет ролика'}), 404
    role, rights = db.channel_rights(row['channel_id'], user['user_id'])
    if row['author_user_id'] != user['user_id'] and role != 'owner':
        return jsonify({'success': False, 'error': 'Только автор'}), 403
    stats = db.video_author_stats(row['id'])
    stats['views'] = row.get('views') or 0
    stats['duration_ms'] = row.get('duration_ms') or 0
    share = 0.0
    if stats['duration_ms'] and stats['avg_watch_ms']:
        share = round(min(1.0, stats['avg_watch_ms'] / float(stats['duration_ms'])), 3)
    stats['retention'] = share
    stats['stage'] = 'без ограничений' if row['visibility'] == 'public' else 'ограничен доступом'
    stats['reason'] = 'Рекомендации включатся с подбором' if row['visibility'] == 'public' else 'Виден по ссылке'
    return jsonify({'success': True, 'stats': stats})


@bp.route('/api/video_transcript', methods=['POST'])
@rate_limit
@login_required
def video_transcript(user, data):
    row = db.video_row(data.get('video_id'))
    if not row:
        return jsonify({'success': False, 'error': 'Нет ролика'}), 404
    ok, why = _can_watch(user, row)
    if not ok:
        return jsonify({'success': False, 'error': why}), 403
    raw = db.video_transcript(row['id'])
    try:
        cues = json.loads(raw) if raw else []
    except Exception:
        cues = []
    return jsonify({'success': True, 'cues': cues, 'state': row.get('transcript_state')})
