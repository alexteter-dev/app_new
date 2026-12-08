import base64
import hashlib
import hmac
import json
import os
import time

from flask import Blueprint, Response, jsonify, request, send_file

from server.common import _b64_exceeds, _b64d, _take_token, login_required, rate_limit
from server.config import (FILESTORE_DIR, MAX_CHUNK_BYTES, MAX_FILE_BYTES, MAX_THUMBNAIL_BYTES, MAX_UPLOAD_BYTES,
                           MAX_VIDEO_BYTES, MEDIA_ACCEL_PREFIX, MEDIA_BUCKET_CAPACITY, MEDIA_BUCKET_REFILL_PER_SEC,
                           MEDIA_URL_KEY, MEDIA_URL_TTL, MIN_FREE_DISK_BYTES, USER_STORAGE_QUOTA_BYTES,
                           _free_disk_bytes)
from server.db import db
from server.media.storage import _storage_full_path

bp = Blueprint('files', __name__)


def _file_info_dict(file):
    if not file:
        return None
    return {
        'id': file['id'],
        'name': file['file_name'],
        'type': file['file_type'],
        'size': file['file_size'],
        'is_image_only': bool(file['is_image_only']),
        'nonce_file': file['nonce_file'],
        'nonce_thumbnail': file['nonce_thumbnail'],
    }


def _space_error(user, size):
    free = _free_disk_bytes(FILESTORE_DIR)
    if free is not None and free - size < MIN_FREE_DISK_BYTES:
        return jsonify({'success': False, 'error': 'На сервере недостаточно места'}), 507
    if USER_STORAGE_QUOTA_BYTES > 0 and db.storage_used_by(user['login']) + size > USER_STORAGE_QUOTA_BYTES:
        return jsonify({'success': False, 'error': 'Превышен лимит хранилища аккаунта'}), 413
    return None


@bp.route('/api/upload_file', methods=['POST'])
@rate_limit
@login_required
def upload_file(user, data):
    file_data = data.get('file_data')
    file_name = data.get('file_name')
    file_type = data.get('file_type')
    is_image_only = data.get('is_image_only', False)
    nonce_file = data.get('nonce_file')
    thumbnail = data.get('thumbnail')
    nonce_thumbnail = data.get('nonce_thumbnail')

    if not file_data or not file_name or not file_type or not nonce_file:
        return jsonify({'success': False, 'error': 'Нет данных'})

    is_video = isinstance(file_type, str) and file_type.lower().startswith('video/')
    limit = MAX_VIDEO_BYTES if is_video else MAX_FILE_BYTES

    if _b64_exceeds(file_data, limit + 16) or _b64_exceeds(thumbnail, MAX_THUMBNAIL_BYTES):
        return jsonify({'success': False, 'error': 'Файл большой'}), 413

    file_bytes = _b64d(file_data)
    if file_bytes is None:
        return jsonify({'success': False, 'error': 'Битые данные'}), 400
    if len(file_bytes) > limit + 16:
        return jsonify({'success': False, 'error': 'Файл большой'}), 413

    thumb_bytes = _b64d(thumbnail) if thumbnail else None
    if thumb_bytes and len(thumb_bytes) > MAX_THUMBNAIL_BYTES:
        return jsonify({'success': False, 'error': 'Превью большое'}), 413
    upload_key = data.get('upload_key')
    upload_digest = None
    if upload_key is not None:
        if not isinstance(upload_key, str) or not 1 <= len(upload_key) <= 140 or not upload_key.isascii() or not all(character.isalnum() or character in '_-' for character in upload_key) or not all(isinstance(value, str) for value in (file_name, file_type, nonce_file)):
            return jsonify({'success': False, 'error': 'Не тот идентификатор загрузки'}), 400
        digest = hashlib.sha256(file_bytes)
        digest.update(thumb_bytes or b'')
        digest.update(json.dumps([file_name, file_type, nonce_file, nonce_thumbnail, bool(is_image_only)], ensure_ascii=True, separators=(',', ':')).encode('ascii'))
        upload_digest = digest.hexdigest()
        previous = db.file_upload_existing(user['login'], upload_key, upload_digest)
        if previous:
            success, result = previous
            return jsonify({'success': True, 'file_id': result, 'duplicate': True}) if success else (jsonify({'success': False, 'error': result}), 409)
    err = _space_error(user, len(file_bytes))
    if err:
        return err
    success, result = db.save_file(
        file_bytes, file_name, file_type, user['login'],
        nonce_file=nonce_file,
        is_image_only=is_image_only,
        thumbnail_data=thumb_bytes,
        nonce_thumbnail=nonce_thumbnail,
        upload_key=upload_key, upload_digest=upload_digest
    )
    if success:
        return jsonify({'success': True, 'file_id': result})
    return jsonify({'success': False, 'error': result})


@bp.route('/api/file_begin', methods=['POST'])
@rate_limit
@login_required
def file_begin(user, data):
    file_name = data.get('file_name')
    file_type = data.get('file_type')
    nonce_file = data.get('nonce_file')
    is_image_only = bool(data.get('is_image_only', False))
    total_size = data.get('total_size')
    if not file_name or not file_type or not nonce_file:
        return jsonify({'success': False, 'error': 'Мало полей'}), 400
    try:
        total_size = int(total_size or 0)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Не тот размер'}), 400
    if total_size <= 0 or total_size > MAX_UPLOAD_BYTES:
        return jsonify({'success': False, 'error': 'Файл слишком большой'}), 413
    err = _space_error(user, total_size)
    if err:
        return err
    file_id, _storage = db.create_pending_file(
        file_name, file_type, user['login'], nonce_file, is_image_only)
    return jsonify({'success': True, 'file_id': file_id,
                    'chunk_size': MAX_CHUNK_BYTES, 'raw_chunk': True})


def _append_chunk(user, file_id, chunk, expected):
    if len(chunk) > MAX_CHUNK_BYTES + 4096:
        return jsonify({'success': False, 'error': 'Кусок большой'}), 413
    try:
        expected = int(expected) if expected is not None else None
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Не то смещение'}), 400
    result, error, status = db.append_file_chunk(file_id, user['login'], chunk, expected)
    return jsonify(result or {'success': False, 'error': error}), status


@bp.route('/api/file_chunk', methods=['POST'])
@rate_limit
@login_required
def file_chunk(user, data):
    file_id = data.get('file_id')
    chunk_b64 = data.get('data')
    if not file_id or not chunk_b64:
        return jsonify({'success': False, 'error': 'Нет file_id'}), 400
    if _b64_exceeds(chunk_b64, MAX_CHUNK_BYTES + 4096):
        return jsonify({'success': False, 'error': 'Кусок большой'}), 413
    chunk = _b64d(chunk_b64)
    if chunk is None:
        return jsonify({'success': False, 'error': 'Битый кусок'}), 400
    return _append_chunk(user, file_id, chunk, data.get('offset'))


@bp.route('/api/file_chunk_raw/<int:file_id>', methods=['PUT', 'POST'])
@rate_limit
@login_required
def file_chunk_raw(user, data, file_id):
    length = request.content_length
    if length is None or length > MAX_CHUNK_BYTES + 4096:
        return jsonify({'success': False, 'error': 'Кусок большой'}), 413
    chunk = request.get_data(cache=False)
    if not chunk:
        return jsonify({'success': False, 'error': 'Пустой кусок'}), 400
    return _append_chunk(user, file_id, chunk, request.args.get('offset'))


@bp.route('/api/file_finish', methods=['POST'])
@rate_limit
@login_required
def file_finish(user, data):
    file_id = data.get('file_id')
    thumbnail = data.get('thumbnail')
    nonce_thumbnail = data.get('nonce_thumbnail')
    if not file_id:
        return jsonify({'success': False, 'error': 'Нет file_id'}), 400
    row = db.get_file_row(file_id)
    if not row or not row.get('storage_path'):
        return jsonify({'success': False, 'error': 'Файл не найден'}), 404
    if row['uploaded_by'] != user['login']:
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    full = _storage_full_path(row['storage_path'])
    if not full or not os.path.exists(full):
        return jsonify({'success': False, 'error': 'Файл не найден'}), 404
    if _b64_exceeds(thumbnail, MAX_THUMBNAIL_BYTES):
        return jsonify({'success': False, 'error': 'Превью большое'}), 413
    thumb_bytes = _b64d(thumbnail) if thumbnail else None
    size = os.path.getsize(full)
    db.finish_file(file_id, size, thumb_bytes, nonce_thumbnail)
    return jsonify({'success': True, 'file_id': file_id, 'file_size': size})


@bp.route('/api/file_chunk_get', methods=['POST'])
@rate_limit
@login_required
def file_chunk_get(user, data):
    file_id = data.get('file_id')
    if not file_id:
        return jsonify({'success': False, 'error': 'Нет file_id'}), 400
    try:
        offset = int(data.get('offset') or 0)
        length = int(data.get('length') or MAX_CHUNK_BYTES)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Не тот диапазон'}), 400
    if offset < 0 or length <= 0 or length > MAX_CHUNK_BYTES + 4096:
        return jsonify({'success': False, 'error': 'Не тот диапазон'}), 400
    row = db.get_file_row(file_id)
    if not row:
        return jsonify({'success': False, 'error': 'Файл не найден'}), 404
    if not db.user_can_access_file(user['user_id'], user['login'], file_id):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    if not row['is_complete']:
        return jsonify({'success': False, 'error': 'Файл ещё загружается'}), 409
    full = _storage_full_path(row.get('storage_path'))
    if not full or not os.path.exists(full):
        return jsonify({'success': False, 'error': 'Файл не найден'}), 404
    total = os.path.getsize(full)
    with open(full, 'rb') as f:
        f.seek(offset)
        chunk = f.read(length)
    return jsonify({
        'success': True,
        'data': base64.b64encode(chunk).decode('utf-8'),
        'offset': offset,
        'total_size': total,
        'eof': offset + len(chunk) >= total,
    })


@bp.route('/api/get_file', methods=['POST'])
@rate_limit
@login_required
def get_file(user, data):
    file_id = data.get('file_id')
    include_data = data.get('include_data', True)
    include_thumbnail = data.get('include_thumbnail', False)
    if not file_id:
        return jsonify({'success': False, 'error': 'Нет file_id'})

    meta = db.get_file_row(file_id)
    if not meta:
        return jsonify({'success': False, 'error': 'Нет файла'})

    if not db.user_can_access_file(user['user_id'], user['login'], file_id):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403

    layout = meta.get('layout')
    file = db.get_file(file_id, include_data=bool(include_data) and layout != 'chunked',
                       include_thumbnail=bool(include_thumbnail))
    if not file:
        return jsonify({'success': False, 'error': 'Нет файла'})

    response = {
        'success': True,
        'file_id': file['id'],
        'file_name': file['file_name'],
        'file_type': file['file_type'],
        'file_size': file['file_size'],
        'is_image_only': bool(file['is_image_only']),
        'nonce_file': file['nonce_file'],
        'nonce_thumbnail': file['nonce_thumbnail'],
        'direct': layout in ('blob', 'chunked') and bool(file.get('is_complete')),
    }

    if layout == 'chunked':
        response['chunked'] = True
        full = _storage_full_path(file.get('storage_path'))
        disk_size = os.path.getsize(full) if (full and os.path.exists(full)) else 0
        response['file_size'] = disk_size
        response['is_complete'] = bool(file.get('is_complete', 1))
        if include_data:
            if disk_size and disk_size <= MAX_CHUNK_BYTES:
                with open(full, 'rb') as f:
                    response['file_data'] = base64.b64encode(f.read()).decode('utf-8')
            else:
                response['too_large_for_single_response'] = True
    elif include_data and file.get('file_data'):
        response['file_data'] = base64.b64encode(file['file_data']).decode('utf-8')
    if include_thumbnail and file.get('thumbnail_data'):
        response['thumbnail'] = base64.b64encode(file['thumbnail_data']).decode('utf-8')

    return jsonify(response)


def media_signature(file_id, exp):
    msg = ('%d|%d' % (int(file_id), int(exp))).encode('ascii')
    return hmac.new(MEDIA_URL_KEY, msg, hashlib.sha256).hexdigest()[:40]


def _media_url_for(row):
    exp = int(time.time()) + MEDIA_URL_TTL
    return {'url': '/api/media/%d/%d/%s' % (row['id'], exp, media_signature(row['id'], exp)),
            'expires': exp, 'size': row.get('file_size'), 'layout': row.get('layout')}


@bp.route('/api/file_url', methods=['POST'])
@rate_limit
@login_required
def file_url(user, data):
    ids = data.get('file_ids')
    single = ids is None
    if single:
        ids = [data.get('file_id')]
    if not isinstance(ids, list) or not ids or len(ids) > 100:
        return jsonify({'success': False, 'error': 'Нет file_ids'}), 400
    out = {}
    for fid in ids:
        try:
            fid = int(fid)
        except (TypeError, ValueError):
            continue
        row = db.get_file_row(fid)
        if not row or not row.get('is_complete') or row.get('layout') not in ('blob', 'chunked'):
            out[str(fid)] = None
            continue
        if not db.user_can_access_file(user['user_id'], user['login'], fid):
            out[str(fid)] = None
            continue
        out[str(fid)] = _media_url_for(row)
    if single:
        entry = next(iter(out.values()), None)
        if not entry:
            return jsonify({'success': False, 'error': 'Файл недоступен для прямой загрузки', 'direct': False}), 404
        entry.update({'success': True, 'direct': True})
        return jsonify(entry)
    return jsonify({'success': True, 'urls': out})


@bp.route('/api/media/<int:file_id>/<int:exp>/<sig>', methods=['GET', 'HEAD'])
def media_get(file_id, exp, sig):
    key = 'media:' + (request.headers.get('X-Real-IP') or request.remote_addr or 'anon')
    if not _take_token(key, MEDIA_BUCKET_CAPACITY, MEDIA_BUCKET_REFILL_PER_SEC):
        return jsonify({'success': False, 'error': 'Слишком часто'}), 429
    now = int(time.time())
    if exp < now or exp > now + MEDIA_URL_TTL + 60:
        return jsonify({'success': False, 'error': 'Ссылка истекла'}), 403
    if not hmac.compare_digest(str(sig), media_signature(file_id, exp)):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    row = db.get_file_row(file_id)
    if not row or not row.get('is_complete') or row.get('layout') not in ('blob', 'chunked'):
        return jsonify({'success': False, 'error': 'Файл не найден'}), 404
    max_age = max(0, exp - now)
    if MEDIA_ACCEL_PREFIX:
        resp = Response(status=200)
        resp.headers['X-Accel-Redirect'] = MEDIA_ACCEL_PREFIX + row['storage_path']
        resp.headers['Content-Type'] = 'application/octet-stream'
        resp.headers['Cache-Control'] = 'private, max-age=%d' % max_age
        return resp
    full = _storage_full_path(row['storage_path'])
    if not full or not os.path.exists(full):
        return jsonify({'success': False, 'error': 'Файл не найден'}), 404
    resp = send_file(full, mimetype='application/octet-stream', conditional=True, max_age=max_age, etag=False)
    resp.headers['Cache-Control'] = 'private, max-age=%d' % max_age
    return resp
