import json
import time

from flask import Blueprint, jsonify

from server.common import login_required, rate_limit
from server.config import GROUP_MAX_MEMBERS, GROUP_MAX_PER_USER
from server.db import db
from server.db.groups import MEMBER_RIGHTS, RIGHT_KEYS, clean_map, now_ms, row_id
from server.events import publish_to_users
from server.api.images import image_url, owned_image

GROUP_FLAGS = ('read_only', 'topics_on', 'no_forward', 'invite_by_members')
GROUP_INTS = {'slow_mode_sec': (0, 3600), 'autodelete_days': (0, 365)}


def clean_group_settings(body, keep=None):
    out = dict(keep or {})
    for key in GROUP_FLAGS:
        if key in body:
            out[key] = bool(body[key])
    for key, (lo, hi) in GROUP_INTS.items():
        if key in body:
            try:
                out[key] = max(lo, min(hi, int(body[key])))
            except (TypeError, ValueError):
                pass
    if isinstance(body.get('description'), str):
        out['description'] = body['description'].strip()[:255]
    if isinstance(body.get('member_rights'), dict):
        out['member_rights'] = {k: bool(v) for k, v in body['member_rights'].items() if isinstance(k, str)}
    return out

bp = Blueprint('groups', __name__)


def _group_view(row, member=None, counts=None):
    if not row:
        return None
    out = {
        'group_id': row['id'],
        'name': row['name'],
        'avatar_file_id': row.get('avatar_file_id'),
        'avatar_url': image_url(row.get('avatar_file_id')),
        'owner_login': row.get('owner_login'),
        'owner_user_id': row.get('owner_user_id'),
        'epoch': row.get('epoch') or 1,
        'created_ms': row.get('created_ms') or 0,
    }
    try:
        out['settings'] = json.loads(row.get('settings') or '{}')
    except Exception:
        out['settings'] = {}
    if counts is not None:
        out['members'] = counts
    if member:
        out['role'] = member.get('role')
        out['rights'] = clean_map(member.get('rights'), RIGHT_KEYS) if member.get('role') != 'owner' \
            else {k: True for k in RIGHT_KEYS}
        out['restricted'] = clean_map(member.get('restricted'), MEMBER_RIGHTS)
        out['until_ms'] = member.get('until_ms')
    return out


def _access(user, group_id, need=None):
    row = db.group_row(group_id)
    if not row:
        return None, None, None, (jsonify({'success': False, 'error': 'Нет группы'}), 404)
    role, rights, restricted = db.group_rights(row['id'], user['user_id'])
    if role is None:
        return None, None, None, (jsonify({'success': False, 'error': 'Нет доступа'}), 403)
    if need and not rights.get(need):
        return None, None, None, (jsonify({'success': False, 'error': 'Нет прав'}), 403)
    return row, rights, restricted, None


def _msg_view(row):
    return {
        'id': row['id'],
        'group_id': row['group_id'],
        'sender_login': row['sender_login'],
        'sender_user_id': row['sender_user_id'],
        'mgid': row.get('mgid'),
        'ct': row.get('ct'),
        'nonce': row.get('nonce'),
        'epoch': row.get('epoch'),
        'topic_id': row.get('topic_id'),
        'reply_to': row.get('reply_to'),
        'server_ms': row.get('server_ms') or 0,
        'edited_ms': row.get('edited_ms'),
    }


@bp.route('/api/group_create', methods=['POST'])
@rate_limit
@login_required
def group_create(user, data):
    name = str(data.get('name') or '').strip()
    if len(name) < 2 or len(name) > 64:
        return jsonify({'success': False, 'error': 'Не то имя'}), 400
    mine = [g for g in db.group_last_ids(user['user_id'])]
    if len(mine) >= GROUP_MAX_PER_USER:
        return jsonify({'success': False, 'error': 'Лимит групп'}), 429
    settings = clean_group_settings(data.get('settings') if isinstance(data.get('settings'), dict) else {})
    group_id = db.group_create(user, name, settings)
    if data.get('avatar_file_id'):
        aid = owned_image(data.get('avatar_file_id'), user['login'])
        if aid:
            db.group_update(group_id, {'avatar_file_id': aid})
    keys = data.get('keys')
    if isinstance(keys, list):
        db.group_keys_set(group_id, 1, keys)
    logins = data.get('member_logins') if isinstance(data.get('member_logins'), list) else []
    added = []
    for login in logins[:GROUP_MAX_MEMBERS]:
        target = db.get_user_by_login(str(login))
        if not target or target['user_id'] == user['user_id']:
            continue
        if not db.mutual_contacts(user['login'], target['login']):
            continue
        if db.group_member_add(group_id, target['user_id'], target['login']):
            added.append(target['login'])
    db.group_log(group_id, user['login'], 'создал группу', name)
    row = db.group_row(group_id)
    member = db.group_member(group_id, user['user_id'])
    return jsonify({'success': True, 'group': _group_view(row, member, len(db.group_member_ids(group_id))),
                    'added': added})


@bp.route('/api/group_info', methods=['POST'])
@rate_limit
@login_required
def group_info(user, data):
    code = str(data.get('code') or '').strip()
    if code and not db.group_member(row_id(data.get('group_id')) or 0, user['user_id']):
        group_id, why = db.group_invite_peek(code)
        row = db.group_row(group_id) if not why else None
        if not row or row['id'] != row_id(data.get('group_id')):
            return jsonify({'success': False, 'error': why or 'Нет группы'}), 403
        out = _group_view(row, None, len(db.group_member_ids(row['id'])))
        out['member_list'] = []
        out['keys'] = []
        out['topics'] = []
        return jsonify({'success': True, 'group': out, 'preview': True})
    row, rights, restricted, err = _access(user, data.get('group_id'))
    if err:
        return err
    member = db.group_member(row['id'], user['user_id'])
    members = db.group_members(row['id'])
    out = _group_view(row, member, len(members))
    out['member_list'] = members
    out['keys'] = db.group_keys_for(row['id'], user['user_id'])
    out['topics'] = db.group_topics(row['id'])
    return jsonify({'success': True, 'group': out})


@bp.route('/api/groups_mine', methods=['POST'])
@rate_limit
@login_required
def groups_mine(user, data):
    rows = db.group_last_ids(user['user_id'])
    for row in rows:
        row['avatar_url'] = image_url(row.get('avatar_file_id'))
    return jsonify({'success': True, 'groups': rows})


@bp.route('/api/group_members_add', methods=['POST'])
@rate_limit
@login_required
def group_members_add(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'), need='members')
    if err:
        return err
    logins = data.get('logins') if isinstance(data.get('logins'), list) else [data.get('login')]
    if len(db.group_member_ids(row['id'])) + len(logins) > GROUP_MAX_MEMBERS:
        return jsonify({'success': False, 'error': 'Лимит участников'}), 429
    added, refused = [], []
    for login in logins[:200]:
        if not login:
            continue
        target = db.get_user_by_login(str(login))
        if not target:
            refused.append({'login': login, 'why': 'Нет юзера'})
            continue
        if not db.mutual_contacts(user['login'], target['login']):
            refused.append({'login': login, 'why': 'Нет в контактах'})
            continue
        if db.group_member_add(row['id'], target['user_id'], target['login']):
            added.append(target['login'])
            db.group_log(row['id'], user['login'], 'добавил', target['login'])
    if added:
        publish_to_users(db.group_member_ids(row['id']), 'group_members_changed',
                         {'group_id': row['id'], 'added': added})
    return jsonify({'success': True, 'added': added, 'refused': refused, 'epoch': row['epoch']})


@bp.route('/api/group_members_remove', methods=['POST'])
@rate_limit
@login_required
def group_members_remove(user, data):
    row = db.group_row(data.get('group_id'))
    if not row:
        return jsonify({'success': False, 'error': 'Нет группы'}), 404
    login = str(data.get('login') or '')
    target = db.get_user_by_login(login)
    leaving = bool(target and target['user_id'] == user['user_id'])
    if not leaving:
        row, rights, restricted, err = _access(user, data.get('group_id'), need='members')
        if err:
            return err
    if not target:
        return jsonify({'success': False, 'error': 'Нет юзера'}), 404
    if target['user_id'] == row['owner_user_id']:
        return jsonify({'success': False, 'error': 'Владелец группы'}), 400
    db.group_member_remove(row['id'], target['user_id'])
    epoch = db.group_epoch_bump(row['id'])
    db.group_log(row['id'], user['login'], 'вышел' if leaving else 'удалил', target['login'])
    rest = db.group_member_ids(row['id'])
    publish_to_users(rest, 'group_key_rotated',
                     {'group_id': row['id'], 'epoch': epoch, 'left_user_id': target['user_id']})
    publish_to_users([target['user_id']], 'group_members_changed', {'group_id': row['id'], 'metadata': True, 'removed': True})
    return jsonify({'success': True, 'epoch': epoch, 'left': target['login']})


@bp.route('/api/group_keys', methods=['POST'])
@rate_limit
@login_required
def group_keys(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'))
    if err:
        return err
    keys = data.get('keys')
    if keys is None:
        return jsonify({'success': True, 'epoch': row['epoch'],
                        'keys': db.group_keys_for(row['id'], user['user_id'])})
    if not rights.get('members') and row['owner_user_id'] != user['user_id']:
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    if not isinstance(keys, list) or len(keys) > 1000:
        return jsonify({'success': False, 'error': 'Не те ключи'}), 400
    epoch = data.get('epoch') or row['epoch']
    db.group_keys_set(row['id'], int(epoch), keys)
    return jsonify({'success': True, 'epoch': int(epoch)})


@bp.route('/api/group_send', methods=['POST'])
@rate_limit
@login_required
def group_send(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'))
    if err:
        return err
    if restricted.get('send'):
        return jsonify({'success': False, 'error': 'Вам запрещено'}), 403
    if restricted.get('media') and (data.get('file_id') or data.get('file_ids')):
        return jsonify({'success': False, 'error': 'Медиа запрещены'}), 403
    settings = {}
    try:
        settings = json.loads(row.get('settings') or '{}')
    except Exception:
        settings = {}
    if settings.get('read_only') and not rights.get('post'):
        return jsonify({'success': False, 'error': 'Только чтение'}), 403
    slow = int(settings.get('slow_mode_sec') or 0)
    if slow and not rights.get('members') and row['owner_user_id'] != user['user_id']:
        left = db.group_last_send_ms(row['id'], user['user_id']) + slow * 1000 - int(time.time() * 1000)
        if left > 0 and not db.group_message_by_mgid_exists(row['id'], data.get('mgid')):
            return jsonify({'success': False, 'error': 'Медленный режим', 'wait_ms': left}), 429
    ct = data.get('ct')
    if not isinstance(ct, str) or not ct:
        return jsonify({'success': False, 'error': 'Нужен шифротекст'}), 400
    topic_id = data.get('topic_id')
    if topic_id:
        topic = db.group_topic_row(topic_id)
        if not topic or topic['group_id'] != row['id']:
            return jsonify({'success': False, 'error': 'Нет темы'}), 404
        if topic['closed'] and not rights.get('topics'):
            return jsonify({'success': False, 'error': 'Тема закрыта'}), 403
    created, duplicate = db.group_message_insert(row['id'], user, {
        'mgid': data.get('mgid'),
        'ct': ct,
        'nonce': data.get('nonce'),
        'epoch': row['epoch'],
        'topic_id': topic_id,
        'reply_to': data.get('reply_to'),
        'file_id': data.get('file_id'),
        'file_ids': [i for i in (data.get('file_ids') or ()) if isinstance(i, int)][:10],
    })
    if not duplicate:
        targets = [u for u in db.group_member_ids(row['id']) if u != user['user_id']]
        publish_to_users(targets, 'group_message', {'group_id': row['id'], 'id': created['id']})
    return jsonify({'success': True, 'message': _msg_view(created), 'duplicate': duplicate})


@bp.route('/api/group_messages_since', methods=['POST'])
@rate_limit
@login_required
def group_messages_since(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'))
    if err:
        return err
    try:
        limit = min(int(data.get('limit') or 200), 500)
    except (TypeError, ValueError):
        limit = 200
    rows, has_more = db.group_messages_since(row['id'], data.get('since_id') or 0, limit,
                                             data.get('topic_id'))
    return jsonify({'success': True, 'messages': [_msg_view(r) for r in rows], 'has_more': has_more,
                    'epoch': row['epoch'], 'server_now_ms': now_ms()})


@bp.route('/api/group_messages_page', methods=['POST'])
@rate_limit
@login_required
def group_messages_page(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'))
    if err:
        return err
    try:
        limit = max(1, min(200, int(data.get('limit') or 80)))
        before = row_id(data['before_id']) if data.get('before_id') is not None else None
        topic = row_id(data['topic_id']) if data.get('topic_id') is not None else None
        if data.get('before_id') is not None and before is None or data.get('topic_id') is not None and topic is None:
            raise ValueError()
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Не та страница истории'}), 400
    rows, has_more = db.group_messages_page(row['id'], before, limit, topic)
    return jsonify({'success': True, 'messages': [_msg_view(message) for message in rows], 'has_more': has_more,
                    'cursor': rows[0]['id'] if rows else None, 'epoch': row['epoch'], 'server_now_ms': now_ms()})


@bp.route('/api/group_message_edit', methods=['POST'])
@rate_limit
@login_required
def group_message_edit(user, data):
    msg = db.group_message_row(data.get('id'))
    if not msg:
        return jsonify({'success': False, 'error': 'Нет сообщения'}), 404
    row, rights, restricted, err = _access(user, msg['group_id'])
    if err:
        return err
    own = msg['sender_user_id'] == user['user_id']
    if not own and not rights.get('edit_others'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    if not isinstance(data.get('ct'), str):
        return jsonify({'success': False, 'error': 'Нужен шифротекст'}), 400
    db.group_message_update(msg['id'], {'ct': data['ct'], 'nonce': data.get('nonce')})
    publish_to_users(db.group_member_ids(row['id']), 'group_message',
                     {'group_id': row['id'], 'id': msg['id'], 'edited': True})
    return jsonify({'success': True})


@bp.route('/api/group_message_delete', methods=['POST'])
@rate_limit
@login_required
def group_message_delete(user, data):
    msg = db.group_message_row(data.get('id'))
    if not msg:
        return jsonify({'success': True, 'deleted': True})
    row, rights, restricted, err = _access(user, msg['group_id'])
    if err:
        return err
    own = msg['sender_user_id'] == user['user_id']
    if not own and not rights.get('delete'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    db.group_message_delete(msg['id'])
    if not own:
        db.group_log(row['id'], user['login'], 'удалил сообщение', msg['sender_login'])
    publish_to_users(db.group_member_ids(row['id']), 'group_message',
                     {'group_id': row['id'], 'id': msg['id'], 'deleted': True})
    return jsonify({'success': True, 'deleted': True})


@bp.route('/api/group_settings', methods=['POST'])
@rate_limit
@login_required
def group_settings(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'))
    if err:
        return err
    if row['owner_user_id'] != user['user_id'] and not rights.get('members'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    body = data.get('settings') if isinstance(data.get('settings'), dict) else {}
    fields = {}
    if isinstance(body.get('name'), str) and body['name'].strip():
        fields['name'] = body['name'].strip()[:64]
    if 'avatar_file_id' in body:
        if body['avatar_file_id'] in (None, '', 0):
            fields['avatar_file_id'] = None
        else:
            aid = owned_image(body['avatar_file_id'], user['login'])
            if not aid:
                return jsonify({'success': False, 'error': 'Не та картинка'}), 400
            fields['avatar_file_id'] = aid
    keep = {}
    try:
        keep = json.loads(row.get('settings') or '{}')
    except Exception:
        keep = {}
    fields['settings'] = json.dumps(clean_group_settings(body, keep), ensure_ascii=False)
    if body.get('delete'):
        if row['owner_user_id'] != user['user_id']:
            return jsonify({'success': False, 'error': 'Только владелец'}), 403
        members = db.group_member_ids(row['id'])
        db.group_delete(row['id'])
        publish_to_users(members, 'group_members_changed', {'group_id': row['id'], 'deleted': True})
        return jsonify({'success': True, 'deleted': True})
    db.group_update(row['id'], fields)
    publish_to_users(db.group_member_ids(row['id']), 'group_members_changed', {'group_id': row['id'], 'metadata': True})
    db.group_log(row['id'], user['login'], 'изменил настройки', '')
    fresh = db.group_row(row['id'])
    member = db.group_member(row['id'], user['user_id'])
    return jsonify({'success': True, 'group': _group_view(fresh, member, len(db.group_member_ids(row['id'])))})


@bp.route('/api/group_set_role', methods=['POST'])
@rate_limit
@login_required
def group_set_role(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'), need='admins')
    if err:
        return err
    target = db.get_user_by_login(str(data.get('login') or ''))
    if not target:
        return jsonify({'success': False, 'error': 'Нет юзера'}), 404
    if target['user_id'] == row['owner_user_id']:
        return jsonify({'success': False, 'error': 'Владелец группы'}), 400
    if not db.group_member(row['id'], target['user_id']):
        return jsonify({'success': False, 'error': 'Не участник'}), 404
    role = data.get('role') if data.get('role') in ('admin', 'member') else 'member'
    db.group_member_set(row['id'], target['user_id'], {
        'role': role,
        'rights': json.dumps(clean_map(data.get('rights'), RIGHT_KEYS), ensure_ascii=False),
    })
    db.group_log(row['id'], user['login'], 'роль ' + role, target['login'])
    publish_to_users(db.group_member_ids(row['id']), 'group_members_changed', {'group_id': row['id'], 'metadata': True})
    return jsonify({'success': True, 'members': db.group_members(row['id'])})


@bp.route('/api/group_restrict', methods=['POST'])
@rate_limit
@login_required
def group_restrict(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'), need='members')
    if err:
        return err
    target = db.get_user_by_login(str(data.get('login') or ''))
    if not target:
        return jsonify({'success': False, 'error': 'Нет юзера'}), 404
    until = data.get('until_ms')
    try:
        until = int(until) if until else None
    except (TypeError, ValueError):
        until = None
    db.group_member_set(row['id'], target['user_id'], {
        'restricted': json.dumps(clean_map(data.get('restricted'), MEMBER_RIGHTS), ensure_ascii=False),
        'until_ms': until,
    })
    db.group_log(row['id'], user['login'], 'ограничил', target['login'])
    publish_to_users(db.group_member_ids(row['id']), 'group_members_changed', {'group_id': row['id'], 'metadata': True})
    return jsonify({'success': True})


@bp.route('/api/group_invite_link', methods=['POST'])
@rate_limit
@login_required
def group_invite_link(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'))
    if err:
        return err
    try:
        shared = json.loads(row.get('settings') or '{}')
    except Exception:
        shared = {}
    if not rights.get('invite') and not shared.get('invite_by_members'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    action = data.get('action') or 'list'
    if action == 'create':
        expires = data.get('expires_ms')
        try:
            expires = int(expires) if expires else None
        except (TypeError, ValueError):
            expires = None
        try:
            limit_uses = int(data.get('limit_uses') or 0) or None
        except (TypeError, ValueError):
            limit_uses = None
        code = db.group_invite_create(row['id'], user['login'], expires, limit_uses)
        db.group_log(row['id'], user['login'], 'создал ссылку', code[:8])
        return jsonify({'success': True, 'code': code, 'invites': db.group_invites(row['id'])})
    if action == 'revoke':
        db.group_invite_revoke(row['id'], data.get('code'))
        db.group_log(row['id'], user['login'], 'отозвал ссылку', str(data.get('code'))[:8])
        return jsonify({'success': True, 'invites': db.group_invites(row['id'])})
    return jsonify({'success': True, 'invites': db.group_invites(row['id'])})


@bp.route('/api/group_invite_peek', methods=['POST'])
@rate_limit
@login_required
def group_invite_peek(user, data):
    code = str(data.get('code') or '').strip()
    if not code:
        return jsonify({'success': False, 'error': 'Нет ссылки'}), 400
    group_id, err = db.group_invite_peek(code)
    if err:
        return jsonify({'success': False, 'error': err}), 403
    row = db.group_row(group_id)
    if not row:
        return jsonify({'success': False, 'error': 'Нет группы'}), 404
    member = db.group_member(row['id'], user['user_id'])
    return jsonify({'success': True, 'name': row['name'], 'members': len(db.group_member_ids(row['id'])),
                    'group_id': row['id'], 'joined': bool(member)})


@bp.route('/api/group_join', methods=['POST'])
@rate_limit
@login_required
def group_join(user, data):
    code = str(data.get('code') or '').strip()
    if not code:
        return jsonify({'success': False, 'error': 'Нет ссылки'}), 400
    group_id, err = db.group_invite_use(code)
    if err:
        return jsonify({'success': False, 'error': err}), 403
    row = db.group_row(group_id)
    if not row:
        return jsonify({'success': False, 'error': 'Нет группы'}), 404
    if len(db.group_member_ids(row['id'])) >= GROUP_MAX_MEMBERS:
        return jsonify({'success': False, 'error': 'Лимит участников'}), 429
    fresh = db.group_member_add(row['id'], user['user_id'], user['login'])
    if fresh:
        db.group_log(row['id'], user['login'], 'вошёл по ссылке', code[:8])
        publish_to_users(db.group_member_ids(row['id']), 'group_members_changed',
                         {'group_id': row['id'], 'added': [user['login']]})
    member = db.group_member(row['id'], user['user_id'])
    return jsonify({'success': True, 'group': _group_view(row, member, len(db.group_member_ids(row['id'])))})


@bp.route('/api/group_topics', methods=['POST'])
@rate_limit
@login_required
def group_topics(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'))
    if err:
        return err
    action = data.get('action') or 'list'
    if action == 'list':
        return jsonify({'success': True, 'topics': db.group_topics(row['id'])})
    if not rights.get('topics') and row['owner_user_id'] != user['user_id']:
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    if action == 'create':
        title = str(data.get('title') or '').strip()
        if not title:
            return jsonify({'success': False, 'error': 'Нет названия'}), 400
        topic_id = db.group_topic_create(row['id'], title[:64], str(data.get('icon') or '')[:8])
        db.group_log(row['id'], user['login'], 'создал тему', title[:40])
        return jsonify({'success': True, 'topic_id': topic_id, 'topics': db.group_topics(row['id'])})
    if action == 'update':
        topic = db.group_topic_row(data.get('topic_id'))
        if not topic or topic['group_id'] != row['id']:
            return jsonify({'success': False, 'error': 'Нет темы'}), 404
        fields = {}
        if isinstance(data.get('title'), str) and data['title'].strip():
            fields['title'] = data['title'].strip()[:64]
        if 'closed' in data:
            fields['closed'] = 1 if data['closed'] else 0
        if 'pinned' in data:
            fields['pinned'] = 1 if data['pinned'] else 0
        db.group_topic_update(topic['id'], fields)
        return jsonify({'success': True, 'topics': db.group_topics(row['id'])})
    return jsonify({'success': False, 'error': 'Не то действие'}), 400


@bp.route('/api/group_admin_log', methods=['POST'])
@rate_limit
@login_required
def group_admin_log(user, data):
    row, rights, restricted, err = _access(user, data.get('group_id'), need='members')
    if err:
        return err
    rows = db.group_log_page(row['id'], data.get('cursor'))
    return jsonify({'success': True, 'log': rows, 'cursor': rows[-1]['id'] if rows else None})
