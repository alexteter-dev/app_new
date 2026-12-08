import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import uuid
from flask import jsonify, request
from server.common import anonymous_rate_limit, login_required, rate_limit
from server.config import SEALED_TOKEN_PREFIX, SEALED_TOKEN_TTL, SECRET_KEY
from server.db import db
from server.db.messages import NonceReused
from server.events import add_event_to_device, message_event_payload
from flask import Blueprint

bp = Blueprint('sealed', __name__)


SEALED_USED_TOKENS = {}


SEALED_USED_LOCK = threading.Lock()


def _rcpt_tag(receiver_login):
    raw = SEALED_TOKEN_PREFIX + b'|rcpt|' + str(receiver_login or '').encode('utf-8')
    return hmac.new(SECRET_KEY, raw, hashlib.sha256).digest()[:16]


def _make_sealed_token(receiver_login):
    nonce = secrets.token_bytes(16)
    expiry = int(time.time()) + SEALED_TOKEN_TTL
    body = nonce + expiry.to_bytes(8, 'big') + _rcpt_tag(receiver_login)
    sig = hmac.new(SECRET_KEY, SEALED_TOKEN_PREFIX + body,
                   hashlib.sha256).digest()
    raw = body + sig
    return base64.urlsafe_b64encode(raw).decode('ascii')


def _validate_sealed_token(token_str, receiver_login):
    try:
        raw = base64.urlsafe_b64decode(token_str.encode('ascii'))
    except Exception:
        return False, 'Битый токен'
    if len(raw) != 16 + 8 + 16 + 32:
        return False, 'Не та длина'
    nonce = raw[:16]
    expiry = int.from_bytes(raw[16:24], 'big')
    if not hmac.compare_digest(raw[24:40], _rcpt_tag(receiver_login)):
        return False, 'Чужой токен'
    sig = raw[40:]
    expected = hmac.new(SECRET_KEY, SEALED_TOKEN_PREFIX + raw[:40],
                        hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        return False, 'Не та подпись'
    if expiry < int(time.time()):
        return False, 'Токен истёк'
    now_ts = int(time.time())
    with SEALED_USED_LOCK:
        if nonce in SEALED_USED_TOKENS:
            return False, 'Токен уже был'
        if len(SEALED_USED_TOKENS) > 50000:
            for k, exp in list(SEALED_USED_TOKENS.items()):
                if exp <= now_ts:
                    SEALED_USED_TOKENS.pop(k, None)
        SEALED_USED_TOKENS[nonce] = expiry
    return True, None


@bp.route('/api/sealed_inbox_since', methods=['POST'])
@rate_limit
@login_required
def sealed_inbox_since(user, data):
    device_id = request.headers.get('X-Device-ID')
    if not device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400
    since_id = int(data.get('since_id') or 0)
    msgs = db.get_sealed_messages_for_device(
        viewer_user_id=user['user_id'],
        viewer_device_id=device_id,
        since_id=since_id,
    )
    return jsonify({'success': True, 'messages': msgs})


@bp.route('/api/sealed_token', methods=['POST'])
@rate_limit
@login_required
def sealed_token(user, data):
    count = int(data.get('count') or 1)
    count = max(1, min(count, 64))
    receiver_login = data.get('receiver_login')
    if not receiver_login:
        return jsonify({'success': False, 'error': 'Не указан получатель'}), 400
    if not db.mutual_contacts(user['login'], receiver_login):
        return jsonify({'success': False, 'error': 'Нет в контактах'}), 403
    tokens = [_make_sealed_token(receiver_login) for _ in range(count)]
    db.audit_log_event('sealed_token_issued', user_id=user['user_id'],
                       extra={'count': count})
    return jsonify({'success': True, 'tokens': tokens,
                    'ttl_seconds': SEALED_TOKEN_TTL})


@bp.route('/api/sealed_send', methods=['POST'])
@anonymous_rate_limit
def sealed_send():
    data = request.get_json(silent=True) or {}
    token = data.get('sealed_token')
    if not token:
        return jsonify({'success': False, 'error': 'Нет токена'}), 401
    receiver_login = data.get('receiver_login')
    ok, why = _validate_sealed_token(token, receiver_login)
    if not ok:
        return jsonify({'success': False, 'error': f'Токен: {why}'}), 401

    envelopes = data.get('envelopes')
    file_id = data.get('file_id')
    client_timestamp = data.get('client_timestamp')
    nonce = data.get('nonce')
    message_group_id = data.get('message_group_id') or str(uuid.uuid4())

    if not receiver_login:
        return jsonify({'success': False, 'error': 'Не указан получатель'})
    if not isinstance(envelopes, list) or not envelopes:
        return jsonify({'success': False, 'error': 'Пустые envelopes'})

    receiver_user = db.get_user_by_login(receiver_login)
    if not receiver_user:
        return jsonify({'success': False, 'error': 'Получатель не найден'})

    candidates = []
    for env in envelopes:
        if not isinstance(env, dict):
            return jsonify({'success': False,
                            'error': 'Битый конверт'}), 400
        target_user_id = env.get('target_user_id')
        target_device_id = env.get('target_device_id')
        sealed_blob = env.get('sealed')
        if target_user_id != receiver_user['user_id']:
            return jsonify({'success': False,
                            'error': 'Чужой конверт'}), 400
        if not target_device_id or sealed_blob is None:
            return jsonify({'success': False,
                            'error': 'Конверт без девайса'}), 400
        candidates.append((target_user_id, str(target_device_id), sealed_blob))
    existing = db.existing_devices({(u, d) for u, d, _ in candidates})
    rows = []
    seen = set()
    for target_user_id, target_device_id, sealed_blob in candidates:
        key_pair = (target_user_id, target_device_id)
        if key_pair not in existing or key_pair in seen:
            continue
        seen.add(key_pair)
        rows.append({
            'message_group_id': message_group_id,
            'sender_user_id': 0,
            'sender_login': '*sealed*',
            'sender_device_id': '*sealed*',
            'receiver_user_id': target_user_id,
            'receiver_login': receiver_user['login'],
            'target_device_id': target_device_id,
            'wire': json.dumps({'type': 'sealed', 'sealed': sealed_blob}, separators=(',', ':')),
            'file_id': file_id,
            'client_timestamp': client_timestamp,
            'nonce': nonce,
        })
    try:
        server_ms, inserted = db.store_envelopes(rows, nonce_user_id=receiver_user['user_id'], nonce=nonce,
                                                 file_id=file_id, access_user_ids={receiver_user['user_id']})
    except NonceReused:
        return jsonify({'success': False, 'error': 'Дублирующийся envelope'}), 409
    for msg_row in inserted:
        add_event_to_device(msg_row['receiver_user_id'], msg_row['target_device_id'],
                            'new_message', message_event_payload(msg_row))

    return jsonify({
        'success': True,
        'message_group_id': message_group_id,
        'inserted_count': len(inserted),
        'server_ms': server_ms,
    })
