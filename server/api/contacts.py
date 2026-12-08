import time
from flask import jsonify, request
from server.common import login_required, rate_limit
from server import presence
from server.db import db
from server.events import add_event_to_user_devices, push_presence_to_watchers, publish_to_users
from flask import Blueprint

bp = Blueprint('contacts', __name__)


@bp.route('/api/search_users', methods=['POST'])
@rate_limit
@login_required
def search_users(user, data):
    query = data.get('search_query', '').strip()
    if not query:
        return jsonify({'success': True, 'users': []})
    users = db.search_users(query, user['login'])
    return jsonify({'success': True, 'users': users})


@bp.route('/api/get_user_info', methods=['POST'])
@rate_limit
@login_required
def get_user_info(user, data):
    target = data.get('target_login')
    if not target:
        return jsonify({'success': False, 'error': 'Не указан логин'})
    target_user = db.get_user_by_login(target)
    if not target_user:
        return jsonify({'success': False, 'error': 'Пользователь не найден'})
    is_contact = db.is_contact(user['login'], target)
    return jsonify({
        'success': True,
        'user': {
            'login': target_user['login'],
            'username': target_user['username'],
            'user_id': target_user['user_id'],
            'avatar_version': target_user['avatar_version'],
            'is_contact': is_contact
        }
    })


@bp.route('/api/add_contact', methods=['POST'])
@rate_limit
@login_required
def add_contact(user, data):
    contact = data.get('contact_login')
    if not contact:
        return jsonify({'success': False, 'error': 'Не указан логин контакта'})

    target = db.get_user_by_login(contact)
    if not target:
        return jsonify({'success': False, 'error': 'Пользователь не найден'})
    if contact == user['login']:
        db.add_contact(user['login'], contact)
        return jsonify({'success': True, 'mutual': True})
    if db.add_contact(user['login'], contact):
        mutual = db.is_contact(contact, user['login'])
        who = {'login': user['login'], 'username': user.get('username') or user['login'], 'user_id': user['user_id']}
        if mutual:
            publish_to_users([target['user_id'], user['user_id']], 'contact_mutual', {'a': user['login'], 'b': contact})
        else:
            publish_to_users([target['user_id']], 'contact_request', who)
        return jsonify({'success': True, 'mutual': mutual})
    else:
        return jsonify({'success': False, 'error': 'Контакт уже добавлен'})


@bp.route('/api/remove_contact', methods=['POST'])
@rate_limit
@login_required
def remove_contact(user, data):
    contact = data.get('contact_login')
    if not contact:
        return jsonify({'success': False, 'error': 'Не указан логин'})
    db.remove_contact(user['login'], contact)
    return jsonify({'success': True})


@bp.route('/api/get_contacts', methods=['POST'])
@rate_limit
@login_required
def get_contacts(user, data):
    contacts = db.get_contacts(user['login'])
    return jsonify({'success': True, 'contacts': contacts})


@bp.route('/api/save_contact_settings', methods=['POST'])
@rate_limit
@login_required
def save_contact_settings(user, data):
    contact = data.get('contact_login')
    display_name = data.get('display_name')
    if not contact:
        return jsonify({'success': False, 'error': 'Не указан контакт'})
    db.save_contact_settings(user['login'], contact, display_name)
    return jsonify({'success': True})


@bp.route('/api/get_contact_settings', methods=['POST'])
@rate_limit
@login_required
def get_contact_settings(user, data):
    settings = db.get_contact_settings(user['login'])
    return jsonify({'success': True, 'settings': settings})


@bp.route('/api/presence_set', methods=['POST'])
@rate_limit
@login_required
def presence_set(user, data):
    device_id = request.headers.get('X-Device-ID')
    status = data.get('status')
    if status not in ('online', 'offline'):
        return jsonify({'success': False, 'error': 'Битый статус'}), 400
    presence.record(user, status, device_id)
    return jsonify({'success': True})


@bp.route('/api/presence_pref', methods=['POST'])
@rate_limit
@login_required
def presence_pref(user, data):
    visibility = data.get('visibility')
    if visibility not in ('visible', 'hidden'):
        return jsonify({'success': False, 'error': 'Битая видимость'}), 400
    now_ms = int(time.time() * 1000)
    presence.flush()
    db.set_visibility(user['user_id'], visibility, now_ms)
    presence.forget(user['user_id'])
    pres = db.get_presence(user['user_id'])
    if visibility == 'visible':
        push_presence_to_watchers(user['user_id'], user['login'], pres['status'], pres['last_seen_ms'])
    else:
        for wuid in db.get_watchers_of(user['login']):
            add_event_to_user_devices(wuid, 'presence', {'user_id': user['user_id'], 'status': 'hidden', 'last_seen_ms': 0})
    return jsonify({'success': True, 'visibility': visibility})


@bp.route('/api/presence_get', methods=['POST'])
@rate_limit
@login_required
def presence_get(user, data):
    ids = data.get('peer_user_ids') or []
    if not isinstance(ids, list):
        return jsonify({'success': False, 'error': 'Битые id'}), 400
    out = {}
    clean = []
    for pid in ids[:200]:
        try:
            clean.append(int(pid))
        except (ValueError, TypeError):
            continue
    many = presence.overlay(db.get_presence_many(clean))
    for pid in clean:
        pres = many[pid]
        if pres['visibility'] != 'visible':
            out[str(pid)] = {'status': 'hidden', 'last_seen_ms': 0}
        else:
            out[str(pid)] = {'status': pres['status'], 'last_seen_ms': pres['last_seen_ms']}
    return jsonify({'success': True, 'presence': out})


@bp.route('/api/contact_requests', methods=['POST'])
@rate_limit
@login_required
def contact_requests(user, data):
    return jsonify({'success': True, 'incoming': db.contact_requests(user['login'])})
