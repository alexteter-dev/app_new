import hashlib
import hmac
import json
import time

from flask import Blueprint, jsonify

from server.common import login_required, rate_limit
from server.config import ROOM_MAX_MEMBERS, ROOM_TOKEN_TTL, ROOM_URL_KEY, ROOMS_PUBLIC_URL
from server.db import db
from server.db.rooms import row_id
from server.events import publish_to_users

bp = Blueprint('rooms', __name__)


def now_ms():
    return int(time.time() * 1000)


def room_token(room_id, user_id, login, exp):
    body = '%d|%d|%s|%d' % (int(room_id), int(user_id), login, int(exp))
    sig = hmac.new(ROOM_URL_KEY, body.encode('utf-8'), hashlib.sha256).hexdigest()[:40]
    return '%s|%s' % (body, sig)


def scope_access(user, kind, scope_id):
    sid = row_id(scope_id)
    if sid is None or kind not in ('group', 'channel'):
        return None, None, (jsonify({'success': False, 'error': 'Мало полей'}), 400)
    if kind == 'group':
        row = db.group_row(sid)
        if not row:
            return None, None, (jsonify({'success': False, 'error': 'Нет группы'}), 404)
        member = db.group_member(sid, user['user_id'])
        if not member:
            return None, None, (jsonify({'success': False, 'error': 'Нет доступа'}), 403)
        rights = member.get('rights') or {}
        if member.get('role') == 'owner':
            rights = dict(rights, rooms=True, admins=True)
        return row, {'role': member.get('role'), 'rights': rights}, None
    row = db.channel_row(sid)
    if not row:
        return None, None, (jsonify({'success': False, 'error': 'Нет канала'}), 404)
    member = db.channel_member(sid, user['user_id'])
    if not member and not row.get('is_public'):
        return None, None, (jsonify({'success': False, 'error': 'Нет доступа'}), 403)
    rights = (member or {}).get('rights') or {}
    role = (member or {}).get('role')
    if role == 'owner':
        rights = dict(rights, rooms=True, admins=True)
    return row, {'role': role, 'rights': rights}, None


def view(row, members, me):
    out = dict(row)
    out['room_id'] = out.pop('id')
    out['members'] = members
    out['count'] = len(members)
    out['me'] = me
    return out


def host_of(room, user_id):
    member = db.room_member(room['id'], user_id)
    if not member:
        return False
    return member.get('role') == 'host' or room.get('owner_user_id') == user_id


def notify(room, kind, extra=None):
    members = [m['user_id'] for m in db.room_members(room['id'])]
    body = {'room_id': room['id'], 'scope_kind': room['scope_kind'], 'scope_id': room['scope_id']}
    if extra:
        body.update(extra)
    publish_to_users(members, kind, body)


@bp.route('/api/room_start', methods=['POST'])
@rate_limit
@login_required
def room_start(user, data):
    kind = str(data.get('scope_kind') or 'group')
    row, access, err = scope_access(user, kind, data.get('scope_id'))
    if err:
        return err
    if kind == 'channel' and not access['rights'].get('rooms') and access['role'] != 'owner':
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    if kind == 'group' and access['role'] not in ('owner', 'admin') and not access['rights'].get('rooms'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    mode = 'invite' if data.get('mode') == 'invite' else 'all'
    if kind == 'channel':
        mode = 'invite'
    room_id, existed = db.room_create(kind, row['id'], data.get('title'), mode, user)
    keys = data.get('keys')
    if isinstance(keys, list):
        db.room_keys_set(room_id, 1, keys)
    room = db.room_row(room_id)
    if not existed:
        db.room_log(room_id, user['login'], 'начал разговор', data.get('title'))
        if kind == 'group':
            ids = [u for u in db.group_member_ids(row['id']) if u != user['user_id']]
        else:
            ids = [u for u in db.subscriber_ids(row['id']) if u != user['user_id']]
        publish_to_users(ids, 'room_started', {'room_id': room_id, 'scope_kind': kind,
                                               'scope_id': row['id'],
                                               'title': room.get('title') or ''})
    members = db.room_members(room_id)
    return jsonify({'success': True, 'existed': existed,
                    'room': view(room, members, db.room_member(room_id, user['user_id']))})


@bp.route('/api/room_info', methods=['POST'])
@rate_limit
@login_required
def room_info(user, data):
    rid = row_id(data.get('room_id'))
    room = db.room_row(rid) if rid else None
    if not room and data.get('scope_id'):
        room = db.room_live(str(data.get('scope_kind') or 'group'), row_id(data.get('scope_id')) or 0)
    if not room:
        return jsonify({'success': True, 'room': None})
    _row, _access, err = scope_access(user, room['scope_kind'], room['scope_id'])
    if err:
        return err
    members = db.room_members(room['id'])
    out = view(room, members, db.room_member(room['id'], user['user_id']))
    out['keys'] = db.room_keys_for(room['id'], user['user_id'])
    return jsonify({'success': True, 'room': out})


@bp.route('/api/rooms_mine', methods=['POST'])
@rate_limit
@login_required
def rooms_mine(user, data):
    groups = [g['group_id'] for g in db.group_last_ids(user['user_id'])]
    channels = [c['id'] for c in db.channels_of_user(user['user_id'])]
    rows = db.rooms_mine(user['user_id'], {'group': groups, 'channel': channels})
    return jsonify({'success': True, 'rooms': rows})


@bp.route('/api/room_join', methods=['POST'])
@rate_limit
@login_required
def room_join(user, data):
    room = db.room_row(data.get('room_id'))
    if not room or room['state'] != 'live':
        return jsonify({'success': False, 'error': 'Нет разговора'}), 404
    _row, access, err = scope_access(user, room['scope_kind'], room['scope_id'])
    if err:
        return err
    members = db.room_members(room['id'])
    if len(members) >= ROOM_MAX_MEMBERS:
        return jsonify({'success': False, 'error': 'Комната полна'}), 429
    speaker = room['mode'] == 'all' and room['scope_kind'] == 'group'
    role = 'speaker' if speaker else 'listener'
    if host_of(room, user['user_id']):
        role = 'host'
    muted = bool(room['mute_new']) or role == 'listener'
    fresh = db.room_join(room['id'], user, role, muted)
    if fresh:
        db.room_log(room['id'], user['login'], 'вошёл в разговор')
        notify(room, 'room_members_changed', {'joined': user['login']})
    members = db.room_members(room['id'])
    out = view(room, members, db.room_member(room['id'], user['user_id']))
    out['keys'] = db.room_keys_for(room['id'], user['user_id'])
    exp = int(time.time()) + ROOM_TOKEN_TTL
    out['relay'] = {'url': ROOMS_PUBLIC_URL,
                    'token': room_token(room['id'], user['user_id'], user['login'], exp),
                    'expires': exp}
    return jsonify({'success': True, 'room': out, 'joined': fresh})


@bp.route('/api/room_keys', methods=['POST'])
@rate_limit
@login_required
def room_keys(user, data):
    room = db.room_row(data.get('room_id'))
    if not room:
        return jsonify({'success': False, 'error': 'Нет разговора'}), 404
    _row, access, err = scope_access(user, room['scope_kind'], room['scope_id'])
    if err:
        return err
    keys = data.get('keys')
    if keys is None:
        return jsonify({'success': True, 'epoch': room['epoch'],
                        'keys': db.room_keys_for(room['id'], user['user_id'])})
    if not host_of(room, user['user_id']):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    if not isinstance(keys, list) or len(keys) > ROOM_MAX_MEMBERS + 5:
        return jsonify({'success': False, 'error': 'Не те ключи'}), 400
    epoch = row_id(data.get('epoch')) or room['epoch']
    db.room_keys_set(room['id'], epoch, keys)
    notify(room, 'room_key_rotated', {'epoch': epoch})
    return jsonify({'success': True, 'epoch': epoch})


@bp.route('/api/room_leave', methods=['POST'])
@rate_limit
@login_required
def room_leave(user, data):
    room = db.room_row(data.get('room_id'))
    if not room:
        return jsonify({'success': True})
    gone = db.room_leave(room['id'], user['user_id'])
    db.room_keys_drop_user(room['id'], user['user_id'])
    epoch = room['epoch']
    if gone:
        epoch = db.room_bump_epoch(room['id'])
        db.room_log(room['id'], user['login'], 'вышел из разговора')
        notify(room, 'room_members_changed', {'left': user['login'], 'epoch': epoch})
    rest = db.room_members(room['id'])
    if not rest:
        db.room_set(room['id'], {'state': 'ended', 'ended_ms': now_ms()})
        notify(room, 'room_ended', {})
    return jsonify({'success': True, 'epoch': epoch, 'members': len(rest)})


@bp.route('/api/room_member', methods=['POST'])
@rate_limit
@login_required
def room_member(user, data):
    room = db.room_row(data.get('room_id'))
    if not room or room['state'] != 'live':
        return jsonify({'success': False, 'error': 'Нет разговора'}), 404
    _row, access, err = scope_access(user, room['scope_kind'], room['scope_id'])
    if err:
        return err
    action = str(data.get('action') or '')
    target = row_id(data.get('user_id')) or user['user_id']
    mine = target == user['user_id']
    if action == 'hand':
        if not mine:
            return jsonify({'success': False, 'error': 'Нет прав'}), 403
        db.room_member_set(room['id'], target, {'hand': 1 if data.get('on') else 0})
        notify(room, 'room_members_changed', {'hand': user['login']})
        return jsonify({'success': True})
    if action == 'mic':
        member = db.room_member(room['id'], target)
        if not mine or not member:
            return jsonify({'success': False, 'error': 'Нет прав'}), 403
        if data.get('on') and member.get('role') == 'listener':
            return jsonify({'success': False, 'error': 'Только слушатель'}), 403
        db.room_member_set(room['id'], target, {'muted': 0 if data.get('on') else 1})
        notify(room, 'room_members_changed', {'mic': user['login']})
        return jsonify({'success': True})
    if not host_of(room, user['user_id']):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    if action == 'give':
        db.room_member_set(room['id'], target, {'role': 'speaker', 'muted': 0, 'hand': 0})
        db.room_log(room['id'], user['login'], 'дал слово', str(target))
    elif action == 'mute':
        db.room_member_set(room['id'], target, {'muted': 1})
        db.room_log(room['id'], user['login'], 'заглушил', str(target))
    elif action == 'kick':
        db.room_leave(room['id'], target)
        db.room_keys_drop_user(room['id'], target)
        epoch = db.room_bump_epoch(room['id'])
        db.room_log(room['id'], user['login'], 'удалил из разговора', str(target))
        notify(room, 'room_members_changed', {'kicked': target, 'epoch': epoch})
        return jsonify({'success': True, 'epoch': epoch})
    elif action == 'mute_new':
        db.room_set(room['id'], {'mute_new': 1 if data.get('on') else 0})
    elif action == 'end':
        db.room_set(room['id'], {'state': 'ended', 'ended_ms': now_ms()})
        for m in db.room_members(room['id']):
            db.room_leave(room['id'], m['user_id'])
        db.room_log(room['id'], user['login'], 'закрыл разговор')
        notify(room, 'room_ended', {})
        return jsonify({'success': True, 'ended': True})
    else:
        return jsonify({'success': False, 'error': 'Нет действия'}), 400
    notify(room, 'room_members_changed', {'by': user['login']})
    return jsonify({'success': True, 'members': db.room_members(room['id'])})


@bp.route('/api/room_log', methods=['POST'])
@rate_limit
@login_required
def room_log(user, data):
    room = db.room_row(data.get('room_id'))
    if not room:
        return jsonify({'success': False, 'error': 'Нет разговора'}), 404
    _row, access, err = scope_access(user, room['scope_kind'], room['scope_id'])
    if err:
        return err
    if not host_of(room, user['user_id']):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    return jsonify({'success': True, 'log': db.room_log_rows(room['id'])})
