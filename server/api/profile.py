import base64
import datetime
import hashlib
import hmac
import time
import uuid
from flask import jsonify, request
from server.common import create_session_token, login_required, rate_limit, verify_session_token
from server.config import DEPRECATED_BLOB_KINDS, SESSION_HASH_SALT, TURN_CRED_TTL, TURN_STATIC_SECRET, TURN_URLS
from server.db import db
from server.events import add_event_to_user_devices
from flask import Blueprint

bp = Blueprint('profile', __name__)


def _notify_profile_photos(user, version):
    conn = db.get_connection()
    try:
        rows = conn.execute('SELECT contact_owner FROM contacts WHERE contact_login = ?', (user['login'],)).fetchall()
    finally:
        conn.close()
    targets = {user['user_id']}
    for row in rows:
        owner = db.get_user_by_login(row[0])
        if owner:
            targets.add(owner['user_id'])
    for target in targets:
        add_event_to_user_devices(target, 'avatar_updated', {'user_id': user['user_id'], 'new_version': version})


@bp.route('/api/profile_photos', methods=['POST'])
@rate_limit
@login_required
def profile_photos(user, data):
    action = data.get('action') or 'list'
    if action not in ('list', 'get', 'add', 'primary', 'delete', 'background'):
        return jsonify({'success': False, 'error': 'Неизвестное действие'}), 400
    login = data.get('target_login') or user['login']
    if not isinstance(login, str) or len(login) > 64:
        return jsonify({'success': False, 'error': 'Некорректный профиль'}), 400
    target = user if login == user['login'] else db.get_user_by_login(login)
    if not target:
        return jsonify({'success': False, 'error': 'Профиль не найден'}), 404
    if action not in ('list', 'get') and target['user_id'] != user['user_id']:
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    try:
        photo_id = int(data['photo_id']) if data.get('photo_id') is not None else None
        cursor = int(data['cursor']) if data.get('cursor') is not None else None
        if photo_id is not None and photo_id <= 0 or cursor is not None and cursor <= 0:
            raise ValueError()
    except (TypeError, ValueError, OverflowError):
        return jsonify({'success': False, 'error': 'Некорректный номер фотографии'}), 400
    if action == 'get':
        image = db.profile_photo_get(target['user_id'], photo_id)
        if image is None:
            return jsonify({'success': False, 'error': 'Фотография удалена'}), 404
        if data.get('thumbnail') is True:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(image)) as source:
                source.thumbnail((160, 160))
                output = io.BytesIO()
                source.convert('RGB').save(output, format='JPEG', quality=75)
                image = output.getvalue()
        return jsonify({'success': True, 'photo_id': photo_id, 'image': base64.b64encode(image).decode('ascii')})
    if action == 'add':
        encoded = data.get('image')
        if not isinstance(encoded, str) or not encoded or len(encoded) > 2 * 1024 * 1024:
            return jsonify({'success': False, 'error': 'Некорректное изображение'}), 400
        try:
            import io
            from PIL import Image
            raw = base64.b64decode(encoded, validate=True)
            with Image.open(io.BytesIO(raw)) as image:
                if image.width <= 0 or image.height <= 0 or image.width * image.height > 20000000:
                    raise ValueError('Изображение слишком большое')
                image.verify()
            success, version = db.update_user_avatar(user['user_id'], raw)
        except Exception:
            return jsonify({'success': False, 'error': 'Не удалось прочитать изображение'}), 400
        if not success:
            return jsonify({'success': False, 'error': version}), 409
        _notify_profile_photos(user, version)
    elif action in ('primary', 'delete', 'background'):
        success, version = db.profile_photo_change(user['user_id'], photo_id, action)
        if not success:
            return jsonify({'success': False, 'error': version}), 404
        _notify_profile_photos(user, version)
    result = db.profile_photos_list(target['user_id'], cursor if action == 'list' else None)
    return jsonify(dict(result, success=True, owner=target['user_id'] == user['user_id']))


@bp.route('/api/info', methods=['GET', 'POST'])
@rate_limit
@login_required
def info(user, data):
    if request.method == 'GET':
        include_avatar = request.args.get('include_avatar', 'false').lower() == 'true'
    else:
        include_avatar = data.get('include_avatar', False)
    avatar_version = db.get_user_avatar_version(user['user_id'])
    response = {
        'success': True,
        'user_id': user['user_id'],
        'username': user['username'],
        'avatar_version': avatar_version
    }
    if include_avatar:
        avatar_data = db.get_avatar_data(user['user_id'])
        if avatar_data:
            response['avatar'] = base64.b64encode(avatar_data).decode('utf-8')
    return jsonify(response)


@bp.route('/api/get_sessions', methods=['POST'])
@rate_limit
@login_required
def get_sessions(user, data):
    sessions = db.get_user_sessions(user['user_id'])
    raw_session = None
    if request.headers.get('X-Session-Token'):
        raw_session = verify_session_token(request.headers.get('X-Session-Token'), user['user_id'])
    if not raw_session:
        raw_session = request.headers.get('X-User-Token')
    current_hashed = (
        hashlib.sha256((SESSION_HASH_SALT + raw_session).encode('utf-8')).hexdigest()
        if raw_session else None
    )
    formatted = []
    for s in sessions:
        expires_at = datetime.datetime.fromisoformat(s['expires_at'])
        expires_in = max(0, (expires_at - datetime.datetime.now()).total_seconds())
        formatted.append({
            'session_id': s['session_id'],
            'created_at': s['created_at'],
            'last_used_at': s['last_used_at'],
            'expires_at': s['expires_at'],
            'expires_in': int(expires_in),
            'is_active': bool(s['is_active']),
            'is_current': s['session_id'] == current_hashed,
            'device_id': s.get('device_id'),
            'device_label': s.get('device_label')
        })
    return jsonify({'success': True, 'sessions': formatted})


@bp.route('/api/session_rotate', methods=['POST'])
@rate_limit
@login_required
def session_rotate(user, data):
    device_id = request.headers.get('X-Device-ID')
    raw_session = None
    if request.headers.get('X-Session-Token'):
        raw_session = verify_session_token(request.headers.get('X-Session-Token'), user['user_id'])
    if not raw_session:
        return jsonify({'success': False, 'error': 'Нет активной сессии'}), 401
    new_session_id = str(uuid.uuid4())
    if not db.rotate_user_session(user['user_id'], raw_session, new_session_id, device_id):
        return jsonify({'success': False, 'error': 'Сессия не найдена'}), 401
    return jsonify({'success': True, 'session_token': create_session_token(new_session_id, user['user_id'])})


@bp.route('/api/logout_session', methods=['POST'])
@rate_limit
@login_required
def logout_session(user, data):
    target = data.get('target_session_id')
    if not target:
        return jsonify({'success': False, 'error': 'Не указана сессия'})
    db.deactivate_session_by_hash(target, user['user_id'])
    return jsonify({'success': True})


@bp.route('/api/logout_all_sessions', methods=['POST'])
@rate_limit
@login_required
def logout_all_sessions(user, data):
    current = request.headers.get('X-User-Token') or verify_session_token(request.headers.get('X-Session-Token'),
                                                                          user['user_id']) if request.headers.get(
        'X-Session-Token') else None
    if current:
        db.deactivate_all_sessions_except(user['user_id'], current)
    else:
        db.deactivate_all_sessions(user['user_id'])
    return jsonify({'success': True})


@bp.route('/api/get_cleanup_interval', methods=['POST'])
@rate_limit
@login_required
def get_cleanup_interval(user, data):
    interval = db.get_cleanup_interval(user['user_id'])
    return jsonify({'success': True, 'cleanup_interval': interval})


@bp.route('/api/set_cleanup_interval', methods=['POST'])
@rate_limit
@login_required
def set_cleanup_interval(user, data):
    interval = data.get('interval')
    if interval is None or interval < 0:
        return jsonify({'success': False, 'error': 'Интервал не может быть отрицательным'})
    db.set_cleanup_interval(user['user_id'], interval)
    return jsonify({'success': True})


@bp.route('/api/update_profile', methods=['POST'])
@rate_limit
@login_required
def update_profile(user, data):
    username = data.get('username')
    avatar = data.get('avatar')
    if username:
        conn = db.get_connection()
        cur = conn.cursor()
        cur.execute('SELECT * FROM users WHERE username = ? AND login != ?', (username, user['login']))
        if cur.fetchone():
            conn.close()
            return jsonify({'success': False, 'error': 'Имя пользователя уже занято'})
        conn.close()
        conn = db.get_connection()
        cur = conn.cursor()
        cur.execute('UPDATE users SET username = ? WHERE login = ?', (username, user['login']))
        conn.commit()
        conn.close()
    if avatar:
        avatar_bytes = base64.b64decode(avatar)
        success, res = db.update_user_avatar(user['user_id'], avatar_bytes)
        if not success:
            return jsonify({'success': False, 'error': res})
        avatar_version = res
        conn = db.get_connection()
        cur = conn.cursor()
        cur.execute('SELECT contact_owner FROM contacts WHERE contact_login = ?', (user['login'],))
        owners = cur.fetchall()
        conn.close()
        for owner in owners:
            owner_user = db.get_user_by_login(owner[0])
            if owner_user:
                add_event_to_user_devices(owner_user['user_id'], 'avatar_updated', {
                    'user_id': user['user_id'],
                    'new_version': avatar_version
                })
        avatar_data = db.get_avatar_data(user['user_id'])
        if avatar_data:
            return jsonify({
                'success': True,
                'avatar_version': avatar_version,
                'avatar': base64.b64encode(avatar_data).decode('utf-8')
            })
        else:
            return jsonify({'success': True, 'avatar_version': avatar_version})
    return jsonify({'success': True})


@bp.route('/api/get_avatar_versions', methods=['POST'])
@rate_limit
@login_required
def get_avatar_versions(user, data):
    user_ids = data.get('user_ids', [])
    versions = db.get_avatar_versions(user_ids)
    return jsonify({'success': True, 'versions': versions})


@bp.route('/api/get_avatar', methods=['POST'])
@rate_limit
@login_required
def get_avatar(user, data):
    target_id = data.get('target_user_id')
    if not target_id:
        return jsonify({'success': False, 'error': 'Не указан ID'})
    avatar_data = db.get_avatar_data(target_id)
    if avatar_data:
        return jsonify({
            'success': True,
            'avatar': base64.b64encode(avatar_data).decode('utf-8')
        })
    else:
        return jsonify({'success': False, 'error': 'Аватар не найден'})


@bp.route('/api/turn_credentials', methods=['POST'])
@rate_limit
@login_required
def turn_credentials(user, data):
    if not TURN_STATIC_SECRET:
        return jsonify({'success': True, 'available': False})
    username = '%d:%d' % (int(time.time()) + TURN_CRED_TTL, user['user_id'])
    password = base64.b64encode(
        hmac.new(TURN_STATIC_SECRET.encode(), username.encode(), hashlib.sha1).digest()
    ).decode('ascii')
    urls = [u.strip() for u in TURN_URLS.split(',') if u.strip()]
    return jsonify({'success': True, 'available': True, 'username': username,
                    'credential': password, 'urls': urls, 'ttl': TURN_CRED_TTL})


@bp.route('/api/user_blob_get', methods=['POST'])
@rate_limit
@login_required
def user_blob_get(user, data):
    kind = data.get('kind')
    if not kind or not isinstance(kind, str):
        return jsonify({'success': False, 'error': 'Нет kind'}), 400
    if len(kind) > 64:
        return jsonify({'success': False, 'error': 'Длинный kind'}), 400
    blob = db.user_blob_get(user['user_id'], kind)
    return jsonify({'success': True, 'blob': blob})


@bp.route('/api/user_blob_put', methods=['POST'])
@rate_limit
@login_required
def user_blob_put(user, data):
    kind = data.get('kind')
    ciphertext = data.get('ciphertext')
    nonce = data.get('nonce')
    expected_version = int(data.get('expected_version') or 0)
    if not kind or not ciphertext or not nonce:
        return jsonify({'success': False,
                        'error': 'Мало полей'}), 400
    if len(kind) > 64:
        return jsonify({'success': False, 'error': 'Длинный kind'}), 400
    if kind.startswith(DEPRECATED_BLOB_KINDS):
        return jsonify({'success': False, 'error': 'Kind убран'}), 410
    if len(ciphertext) > 256 * 1024:
        return jsonify({'success': False, 'error': 'Блоб большой'}), 413
    ok, current_version = db.user_blob_put(
        user['user_id'], kind, ciphertext, nonce, expected_version,
    )
    return jsonify({
        'success': ok,
        'error': None if ok else 'version conflict',
        'current_version': current_version,
    })
