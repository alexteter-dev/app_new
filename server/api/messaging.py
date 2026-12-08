import json
import threading
import time
import uuid

from flask import Blueprint, jsonify, request

from server.api.files import _file_info_dict
from server.common import login_required, rate_limit
from server.db import db
from server.db.messages import NonceReused
from server.events import add_event_to_device, add_event_to_user_devices, message_event_payload

bp = Blueprint('messaging', __name__)

_TOUCH_INTERVAL = 600
_touched = {}
_touch_lock = threading.Lock()


def touch_device_throttled(user_id, device_id):
    key = (user_id, device_id)
    now = time.time()
    with _touch_lock:
        if now - _touched.get(key, 0) < _TOUCH_INTERVAL:
            return
        _touched[key] = now
        if len(_touched) > 50000:
            _touched.clear()
    db.touch_device(user_id, device_id)


def attach_file_info(messages):
    metas = db.get_files_meta(m.get('file_id') for m in messages if m.get('file_id'))
    for msg in messages:
        if msg.get('file_id'):
            msg['file_info'] = _file_info_dict(metas.get(msg['file_id']))


@bp.route('/api/send_message', methods=['POST'])
@rate_limit
@login_required
def send_message(user, data):
    sender_device_id = request.headers.get('X-Device-ID')
    if not sender_device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400
    if not db.device_exists(user['user_id'], sender_device_id):
        return jsonify({'success': False, 'error': 'Девайс незнаком'}), 400

    receiver = data.get('receiver_login')
    envelopes = data.get('envelopes')
    file_id = data.get('file_id')
    client_timestamp = data.get('client_timestamp')
    nonce = data.get('nonce')
    archive_self = data.get('archive_self')
    message_group_id = data.get('message_group_id') or str(uuid.uuid4())

    if not receiver:
        return jsonify({'success': False, 'error': 'Не указан получатель'})
    if not isinstance(envelopes, list) or not envelopes:
        return jsonify({'success': False, 'error': 'Пустые envelopes'})

    receiver_user = db.get_user_by_login(receiver)
    if not receiver_user:
        return jsonify({'success': False, 'error': 'Получатель не найден'})
    if not db.mutual_contacts(user['login'], receiver_user['login']):
        return jsonify({'success': False, 'error': 'Нет в контактах'}), 403

    allowed_user_ids = {user['user_id'], receiver_user['user_id']}
    candidates = []
    for env in envelopes:
        if not isinstance(env, dict):
            return jsonify({'success': False, 'error': 'Битый конверт'}), 400
        target_user_id = env.get('target_user_id')
        target_device_id = env.get('target_device_id')
        wire = env.get('wire')
        if target_user_id not in allowed_user_ids:
            return jsonify({'success': False,
                            'error': 'Чужой конверт'}), 400
        if not target_device_id or wire is None:
            return jsonify({'success': False,
                            'error': 'Конверт без девайса'}), 400
        candidates.append((target_user_id, str(target_device_id), wire))

    existing = db.existing_devices({(u, d) for u, d, _ in candidates})
    rows = []
    seen = set()
    for target_user_id, target_device_id, wire in candidates:
        key_pair = (target_user_id, target_device_id)
        if key_pair not in existing or key_pair == (user['user_id'], sender_device_id) or key_pair in seen:
            continue
        seen.add(key_pair)
        rows.append({
            'message_group_id': message_group_id,
            'sender_user_id': user['user_id'],
            'sender_login': user['login'],
            'sender_device_id': sender_device_id,
            'receiver_user_id': target_user_id,
            'receiver_login': user['login'] if target_user_id == user['user_id'] else receiver_user['login'],
            'target_device_id': target_device_id,
            'wire': wire if isinstance(wire, str) else json.dumps(wire, separators=(',', ':')),
            'file_id': file_id,
            'client_timestamp': client_timestamp,
            'nonce': nonce,
        })

    archive_entry = None
    if archive_self and isinstance(archive_self, dict):
        ct = archive_self.get('ciphertext')
        nn = archive_self.get('nonce')
        peer_handle = archive_self.get('peer_handle')
        if ct and nn and peer_handle:
            archive_entry = {'user_id': user['user_id'], 'peer_handle': peer_handle, 'ciphertext': ct,
                             'nonce': nn, 'message_group_id': message_group_id}

    try:
        server_ms, inserted = db.store_envelopes(rows, nonce_user_id=user['user_id'], nonce=nonce, file_id=file_id,
                                                 access_user_ids=allowed_user_ids, archive_entry=archive_entry)
    except NonceReused:
        return jsonify({'success': False, 'error': 'Дублирующееся сообщение отклонено'}), 409

    file_info = _file_info_dict(db.get_file_meta(file_id)) if file_id else None
    for msg_row in inserted:
        msg_row['file_info'] = file_info
        add_event_to_device(msg_row['receiver_user_id'], msg_row['target_device_id'], 'new_message',
                            message_event_payload(msg_row))

    return jsonify({
        'success': True,
        'message_group_id': message_group_id,
        'inserted_count': len(inserted),
        'server_ms': server_ms,
        'envelopes': inserted,
    })


@bp.route('/api/get_messages', methods=['POST'])
@rate_limit
@login_required
def get_messages(user, data):
    device_id = request.headers.get('X-Device-ID')
    if not device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400
    other = data.get('other_user_login')
    if not other:
        return jsonify({'success': False, 'error': 'Не указан пользователь'})
    other_user = db.get_user_by_login(other)
    if not other_user:
        return jsonify({'success': False, 'error': 'Пользователь не найден'})
    messages = db.get_messages_for_device(
        viewer_user_id=user['user_id'], viewer_device_id=device_id,
        peer_user_id=other_user['user_id'], since_id=0,
    )
    attach_file_info(messages)
    return jsonify({'success': True, 'messages': messages})


@bp.route('/api/get_messages_since', methods=['POST'])
@rate_limit
@login_required
def get_messages_since(user, data):
    device_id = request.headers.get('X-Device-ID')
    if not device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400
    contact_login = data.get('contact_login')
    since_id = data.get('since_id', 0)
    if not contact_login:
        return jsonify({'success': False, 'error': 'Не указан контакт'})
    contact = db.get_user_by_login(contact_login)
    if not contact:
        return jsonify({'success': False, 'error': 'Контакт не найден'})
    messages = db.get_messages_for_device(
        viewer_user_id=user['user_id'], viewer_device_id=device_id,
        peer_user_id=contact['user_id'], since_id=since_id,
    )
    attach_file_info(messages)
    return jsonify({'success': True, 'messages': messages})


@bp.route('/api/inbox_since', methods=['POST'])
@rate_limit
@login_required
def inbox_since(user, data):
    device_id = request.headers.get('X-Device-ID')
    if not device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400
    try:
        since_id = max(0, int(data.get('since_id') or 0))
        limit = max(1, min(int(data.get('limit') or 200), 500))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Битый since_id'}), 400
    touch_device_throttled(user['user_id'], device_id)
    messages, has_more = db.get_inbox_for_device(user['user_id'], device_id, since_id, limit)
    attach_file_info(messages)
    return jsonify({'success': True, 'messages': messages, 'has_more': has_more,
                    'server_now_ms': int(time.time() * 1000)})


@bp.route('/api/archive_upload', methods=['POST'])
@rate_limit
@login_required
def archive_upload(user, data):
    entries = data.get('entries')
    if not isinstance(entries, list) or not entries:
        return jsonify({'success': False, 'error': 'Пусто'})
    if len(entries) > 200:
        return jsonify({'success': False, 'error': 'Много записей'})
    clean = []
    now_ms = int(time.time() * 1000)
    for entry in entries:
        if not isinstance(entry, dict):
            return jsonify({'success': False, 'error': 'Битая запись'})
        peer_handle = entry.get('peer_handle')
        ciphertext = entry.get('ciphertext')
        nonce = entry.get('nonce')
        if not peer_handle or not ciphertext or not nonce:
            return jsonify({'success': False,
                            'error': 'Мало полей'})
        if not isinstance(peer_handle, str) or len(peer_handle) > 128:
            return jsonify({'success': False, 'error': 'Битый handle'})
        server_ms = entry.get('server_ms')
        if not isinstance(server_ms, int) or isinstance(server_ms, bool) or not 0 < server_ms <= now_ms + 60000:
            server_ms = None
        clean.append({'peer_handle': peer_handle, 'ciphertext': ciphertext, 'nonce': nonce,
                      'message_group_id': entry.get('message_group_id'), 'server_ms': server_ms})
    inserted_ids = db.archive_insert_many(user['user_id'], clean)
    return jsonify({'success': True, 'inserted': inserted_ids})


@bp.route('/api/archive_fetch', methods=['POST'])
@rate_limit
@login_required
def archive_fetch(user, data):
    peer_handle = data.get('peer_handle')
    since_archive_id = int(data.get('since_archive_id') or 0)
    limit = int(data.get('limit') or 500)
    limit = max(1, min(limit, 1000))
    if peer_handle is not None and (not isinstance(peer_handle, str)
                                    or len(peer_handle) > 128):
        return jsonify({'success': False, 'error': 'Битый handle'})
    entries = db.archive_fetch(user['user_id'], peer_handle,
                               since_archive_id, limit)
    return jsonify({'success': True, 'entries': entries})


@bp.route('/api/delete_message_everywhere', methods=['POST'])
@rate_limit
@login_required
def delete_message_everywhere(user, data):
    mgid = data.get('message_group_id')
    if not mgid:
        return jsonify({'success': False, 'error': 'Нет mgid'}), 400
    res = db.delete_message_group(mgid, user['user_id'])
    if res is None:
        return jsonify({'success': True, 'deleted': 0})
    if res is False:
        return jsonify({'success': False, 'error': 'Только автор'}), 403
    for (ruid, rdev) in res:
        add_event_to_device(ruid, rdev, 'msg_deleted', {'message_group_id': mgid})
    return jsonify({'success': True, 'deleted': len(res)})


@bp.route('/api/archive_clear', methods=['POST'])
@rate_limit
@login_required
def archive_clear(user, data):
    ph = data.get('peer_handle')
    if not ph:
        return jsonify({'success': False, 'error': 'Нет handle'}), 400
    conn = db.get_connection()
    cursor = conn.cursor()
    cursor.execute('DELETE FROM archive WHERE user_id = ? AND peer_handle = ?', (user['user_id'], ph))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


@bp.route('/api/clear_conversation', methods=['POST'])
@rate_limit
@login_required
def clear_conversation(user, data):
    peer = data.get('peer_login')
    peer_user = db.get_user_by_login(peer) if peer else None
    if not peer_user:
        return jsonify({'success': False, 'error': 'Получатель не найден'}), 400
    a, b = user['user_id'], peer_user['user_id']
    cleared = db.clear_conversation(a, b)
    add_event_to_user_devices(b, 'chat_cleared', {'peer_login': user['login']})
    return jsonify({'success': True, 'cleared': cleared})


@bp.route('/api/last_archive_per_peer', methods=['POST'])
@rate_limit
@login_required
def last_archive_per_peer(user, data):
    conn = db.get_connection()
    cursor = conn.cursor()
    cursor.execute(
        'SELECT a.peer_handle AS peer_handle, a.ciphertext AS ciphertext, a.nonce AS nonce, a.archive_id AS archive_id, '
        'a.server_ms AS server_ms '
        'FROM archive a '
        'JOIN (SELECT peer_handle, MAX(archive_id) AS mx FROM archive WHERE user_id = ? GROUP BY peer_handle) t '
        'ON a.peer_handle = t.peer_handle AND a.archive_id = t.mx '
        'WHERE a.user_id = ?',
        (user['user_id'], user['user_id']))
    entries = [{'peer_handle': r['peer_handle'], 'ciphertext': r['ciphertext'], 'nonce': r['nonce'],
                'archive_id': r['archive_id'], 'server_ms': r['server_ms']} for r in cursor.fetchall()]
    conn.close()
    return jsonify({'success': True, 'entries': entries})
