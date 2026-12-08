import json
from flask import jsonify, request
from server.common import login_required, rate_limit
from server.config import DEVICE_STALE_DAYS
from server.db import db
from server.events import remove_event_queue_for_device
from flask import Blueprint

bp = Blueprint('keys', __name__)


@bp.route('/api/publish_public_key', methods=['POST'])
@rate_limit
@login_required
def publish_public_key(user, data):
    public_key = data.get('public_key')
    signature = data.get('signature')
    if not public_key or not signature:
        return jsonify({'success': False, 'error': 'Мало полей'})
    db.save_user_public_key(user['user_id'], public_key, signature)
    return jsonify({'success': True})


@bp.route('/api/get_public_key', methods=['POST'])
@rate_limit
@login_required
def get_public_key(user, data):
    contact_login = data.get('contact_login')
    if not contact_login:
        return jsonify({'success': False, 'error': 'Нет контакта'})
    contact = db.get_user_by_login(contact_login)
    if not contact:
        return jsonify({'success': False, 'error': 'Нет контакта'})
    key_data = db.get_user_public_key(contact['user_id'])
    if key_data:
        return jsonify({'success': True, 'public_key': key_data['public_key'], 'signature': key_data['signature']})
    else:
        return jsonify({'success': False, 'error': 'Нет ключа'})


@bp.route('/api/register_device', methods=['POST'])
@rate_limit
@login_required
def register_device(user, data):
    device_id = request.headers.get('X-Device-ID')
    device_label = (data.get('device_label') or '').strip()[:100]
    dev_ik = data.get('dev_ik')
    dev_ik_signature = data.get('dev_ik_signature')
    if not device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400
    db.register_device(user['user_id'], device_id, device_label or None,
                       dev_ik=dev_ik, dev_ik_signature=dev_ik_signature)
    return jsonify({'success': True, 'device_id': device_id})


@bp.route('/api/list_my_devices', methods=['POST'])
@rate_limit
@login_required
def list_my_devices(user, data):
    devices = db.list_devices_for_user(user['user_id'])
    return jsonify({'success': True, 'devices': devices})


@bp.route('/api/unlink_device', methods=['POST'])
@rate_limit
@login_required
def unlink_device(user, data):
    target_device = data.get('device_id')
    if not target_device:
        return jsonify({'success': False, 'error': 'Не указано устройство'})
    db.unlink_device(user['user_id'], target_device)
    db.deactivate_device_sessions(user['user_id'], target_device)
    remove_event_queue_for_device(user['user_id'], target_device)
    return jsonify({'success': True})


@bp.route('/api/upload_signed_prekey', methods=['POST'])
@rate_limit
@login_required
def upload_signed_prekey(user, data):
    device_id = request.headers.get('X-Device-ID')
    if not device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400
    if not db.device_exists(user['user_id'], device_id):
        return jsonify({'success': False, 'error': 'Девайс незнаком'}), 400
    spk_id = data.get('spk_id')
    public_key = data.get('public_key')
    signature = data.get('signature')
    if spk_id is None or not public_key or not signature:
        return jsonify({'success': False, 'error': 'Мало полей'})
    try:
        spk_id = int(spk_id)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Битый spk_id'})
    db.save_signed_prekey(user['user_id'], device_id, spk_id, public_key, signature)
    return jsonify({'success': True})


@bp.route('/api/upload_one_time_prekeys', methods=['POST'])
@rate_limit
@login_required
def upload_one_time_prekeys(user, data):
    device_id = request.headers.get('X-Device-ID')
    if not device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400
    if not db.device_exists(user['user_id'], device_id):
        return jsonify({'success': False, 'error': 'Девайс незнаком'}), 400
    keys = data.get('prekeys')
    if not isinstance(keys, list) or not keys:
        return jsonify({'success': False, 'error': 'Пусто'})
    if len(keys) > 200:
        return jsonify({'success': False, 'error': 'Много префключей'})
    pairs = []
    for entry in keys:
        if not isinstance(entry, dict):
            return jsonify({'success': False, 'error': 'Битый префключ'})
        opk_id = entry.get('opk_id')
        pub = entry.get('public_key')
        if opk_id is None or not pub:
            return jsonify({'success': False, 'error': 'Мало полей'})
        try:
            opk_id_int = int(opk_id)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'Битый opk_id'})
        pairs.append((opk_id_int, pub))
    inserted = db.save_one_time_prekeys(user['user_id'], device_id, pairs)
    return jsonify({'success': True, 'inserted': inserted,
                    'total': db.count_one_time_prekeys(user['user_id'], device_id)})


@bp.route('/api/get_one_time_prekey_count', methods=['POST'])
@rate_limit
@login_required
def get_one_time_prekey_count(user, data):
    device_id = request.headers.get('X-Device-ID')
    if not device_id:
        return jsonify({'success': False, 'error': 'Нет девайса'}), 400
    return jsonify({'success': True,
                    'count': db.count_one_time_prekeys(user['user_id'], device_id)})


@bp.route('/api/get_prekey_bundle', methods=['POST'])
@rate_limit
@login_required
def get_prekey_bundle(user, data):
    contact_login = data.get('contact_login')
    if not contact_login:
        return jsonify({'success': False, 'error': 'Нет контакта'})
    contact = db.get_user_by_login(contact_login)
    if not contact:
        return jsonify({'success': False, 'error': 'Нет контакта'})

    identity = db.get_user_public_key(contact['user_id'])
    if not identity:
        return jsonify({'success': False, 'error': 'Ключ не залит'})

    try:
        identity_bundle = json.loads(identity['public_key'])
        ik_b64 = identity_bundle['x25519']
        sik_b64 = identity_bundle['ed25519']
    except (KeyError, ValueError):
        return jsonify({'success': False, 'error': 'Битый бандл'})

    devices = db.list_active_devices_for_user(contact['user_id'], DEVICE_STALE_DAYS)
    skip_opk = data.get('skip_opk_devices')
    skip_set = {str(x) for x in skip_opk[:256]} if isinstance(skip_opk, list) else set()

    device_bundles = []
    for d in devices:
        spk = db.get_signed_prekey(contact['user_id'], d['device_id'])
        if not spk:
            continue
        opk_row = None if d['device_id'] in skip_set else db.take_one_time_prekey(contact['user_id'], d['device_id'])
        device_bundles.append({
            'device_id': d['device_id'],
            'device_label': d.get('device_label'),
            'spk_id': spk['spk_id'],
            'spk': spk['public_key'],
            'spk_signature': spk['signature'],
            'opk_id': opk_row['opk_id'] if opk_row else None,
            'opk': opk_row['public_key'] if opk_row else None,
            'dev_ik': d.get('device_ik'),
            'dev_ik_signature': d.get('device_ik_signature'),
        })

    return jsonify({
        'success': True,
        'user_id': contact['user_id'],
        'login': contact['login'],
        'identity': {
            'ik': ik_b64,
            'sik': sik_b64,
            'identity_signature': identity['signature'],
        },
        'devices': device_bundles,
    })
