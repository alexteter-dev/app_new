import hashlib
import hmac
import io
import os
import time

from flask import Blueprint, Response, jsonify, request, send_file

from server.common import _b64_exceeds, _b64d, _take_token, login_required, rate_limit
from server.config import MEDIA_ACCEL_PREFIX, MEDIA_BUCKET_CAPACITY, MEDIA_BUCKET_REFILL_PER_SEC, MEDIA_URL_KEY
from server.db import db
from server.media import storage

bp = Blueprint('images', __name__)

IMAGE_MAX_INPUT = 8 * 1024 * 1024
IMAGE_URL_STEP = 6 * 3600
IMAGE_KINDS = {'avatar': (640, 640), 'cover': (1280, 720), 'banner': (1600, 600)}


def image_signature(file_id, exp):
    msg = ('img|%d|%d' % (int(file_id), int(exp))).encode('ascii')
    return hmac.new(MEDIA_URL_KEY, msg, hashlib.sha256).hexdigest()[:40]


def image_url(file_id):
    if not file_id:
        return None
    exp = (int(time.time()) // IMAGE_URL_STEP + 2) * IMAGE_URL_STEP
    return '/api/pimg/%d/%d/%s' % (int(file_id), exp, image_signature(file_id, exp))


def owned_image(file_id, login):
    try:
        fid = int(file_id)
    except (TypeError, ValueError):
        return None
    row = db.get_file_row(fid)
    if not row or row.get('uploaded_by') != login or row.get('file_type') != 'image/jpeg':
        return None
    if not str(row.get('file_name') or '').startswith('img-'):
        return None
    return fid


def _encode(raw, kind):
    from PIL import Image, ImageOps
    box = IMAGE_KINDS[kind]
    img = Image.open(io.BytesIO(raw))
    img.load()
    img = ImageOps.exif_transpose(img)
    if img.mode not in ('RGB', 'L'):
        bg = Image.new('RGB', img.size, (255, 255, 255))
        if img.mode in ('RGBA', 'LA', 'P'):
            img = img.convert('RGBA')
            bg.paste(img, mask=img.split()[-1])
        else:
            bg.paste(img.convert('RGB'))
        img = bg
    elif img.mode == 'L':
        img = img.convert('RGB')
    if kind == 'avatar':
        side = min(img.size)
        left = (img.size[0] - side) // 2
        top = (img.size[1] - side) // 2
        img = img.crop((left, top, left + side, top + side))
    img.thumbnail(box, Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, 'JPEG', quality=86, optimize=True, progressive=True)
    return out.getvalue(), img.size


@bp.route('/api/image_upload', methods=['POST'])
@rate_limit
@login_required
def image_upload(user, data):
    kind = str(data.get('kind') or 'avatar')
    if kind not in IMAGE_KINDS:
        return jsonify({'success': False, 'error': 'Не тот вид'}), 400
    if _b64_exceeds(data.get('data'), IMAGE_MAX_INPUT):
        return jsonify({'success': False, 'error': 'Картинка большая'}), 413
    raw = _b64d(data.get('data'))
    if not raw:
        return jsonify({'success': False, 'error': 'Пустая картинка'}), 400
    try:
        jpeg, size = _encode(raw, kind)
    except Exception:
        return jsonify({'success': False, 'error': 'Не картинка'}), 400
    name = storage.new_storage_name()
    storage.write_atomic(name, jpeg)
    file_id = db.video_register_file(name, 'img-%s.jpg' % kind, 'image/jpeg', user['login'], len(jpeg))
    return jsonify({'success': True, 'file_id': file_id, 'url': image_url(file_id), 'width': size[0],
                    'height': size[1]})


@bp.route('/api/pimg/<int:file_id>/<int:exp>/<sig>', methods=['GET', 'HEAD'])
def image_get(file_id, exp, sig):
    key = 'pimg:' + (request.headers.get('X-Real-IP') or request.remote_addr or 'anon')
    if not _take_token(key, MEDIA_BUCKET_CAPACITY * 4, MEDIA_BUCKET_REFILL_PER_SEC * 4):
        return jsonify({'success': False, 'error': 'Слишком часто'}), 429
    now = int(time.time())
    if exp < now or exp > now + IMAGE_URL_STEP * 2 + 60:
        return jsonify({'success': False, 'error': 'Ссылка истекла'}), 403
    if not hmac.compare_digest(str(sig), image_signature(file_id, exp)):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    row = db.get_file_row(file_id)
    if not row or row.get('file_type') != 'image/jpeg' or not str(row.get('file_name') or '').startswith('img-'):
        return jsonify({'success': False, 'error': 'Нет картинки'}), 404
    max_age = max(0, exp - now)
    if MEDIA_ACCEL_PREFIX:
        resp = Response(status=200)
        resp.headers['X-Accel-Redirect'] = MEDIA_ACCEL_PREFIX + row['storage_path']
        resp.headers['Content-Type'] = 'image/jpeg'
        resp.headers['Cache-Control'] = 'private, max-age=%d, immutable' % max_age
        return resp
    full = storage._storage_full_path(row['storage_path'])
    if not full or not os.path.exists(full):
        return jsonify({'success': False, 'error': 'Нет картинки'}), 404
    resp = send_file(full, mimetype='image/jpeg', conditional=True, max_age=max_age, etag=False)
    resp.headers['Cache-Control'] = 'private, max-age=%d, immutable' % max_age
    return resp
