import json
import time

from flask import Blueprint, jsonify

from server.api.video import _card as video_card, _can_watch
from server.common import login_required, rate_limit
from server.config import (CHANNEL_COMMENT_MAX, CHANNEL_FEED_LIMIT, CHANNEL_MAX_PER_USER, CHANNEL_POST_TEXT_MAX)
from server.db import db
from server.search import find, topics as topic_tree
from server.db.channels import clean_rights, now_ms
from server.events import publish_to_users
from server.api.images import image_url, owned_image

bp = Blueprint('channels', __name__)

KIND_TABS = ('photo', 'file', 'link', 'voice', 'circle', 'album', 'poll')


CH_SETTING_KEYS = {'no_forward': bool, 'hide_subscribers': bool, 'join_requests': bool,
                   'comments_slow_sec': int, 'default_silent': bool, 'sign_comments': bool, 'banner_file_id': int}


def channel_settings_of(row):
    try:
        raw = json.loads(row.get('settings') or '{}')
    except Exception:
        raw = {}
    out = {'no_forward': False, 'hide_subscribers': False, 'join_requests': False, 'comments_slow_sec': 0,
           'default_silent': False, 'sign_comments': False}
    for key, kind in CH_SETTING_KEYS.items():
        if key in raw:
            try:
                out[key] = kind(raw[key])
            except (TypeError, ValueError):
                pass
    out['comments_slow_sec'] = max(0, min(3600, int(out['comments_slow_sec'])))
    return out


def merge_channel_settings(row, body):
    cur = channel_settings_of(row)
    for key, kind in CH_SETTING_KEYS.items():
        if key in body:
            try:
                cur[key] = kind(body[key])
            except (TypeError, ValueError):
                pass
    cur['comments_slow_sec'] = max(0, min(3600, int(cur['comments_slow_sec'])))
    return json.dumps(cur, ensure_ascii=False)


def _public_channel(row, counts=None, member=None):
    if not row:
        return None
    out = {
        'channel_id': row['id'],
        'name': row['name'],
        'username': row.get('username'),
        'description': row.get('description'),
        'is_public': bool(row['is_public']),
        'avatar_file_id': row.get('avatar_file_id'),
        'avatar_url': image_url(row.get('avatar_file_id')),
        'banner_url': image_url(channel_settings_of(row).get('banner_file_id')),
        'settings': channel_settings_of(row),
        'author_sign': bool(row.get('author_sign')),
        'comments_mode': row.get('comments_mode') or 'subs',
        'owner_login': row.get('owner_login'),
        'owner_user_id': row.get('owner_user_id'),
        'epoch': row.get('epoch') or 1,
        'created_ms': row.get('created_ms') or 0,
    }
    try:
        out['topics'] = json.loads(row.get('topics') or '[]')
    except Exception:
        out['topics'] = []
    try:
        out['reactions'] = json.loads(row.get('reactions') or 'null')
    except Exception:
        out['reactions'] = None
    if counts:
        out['subscribers'] = counts.get('subscribers', 0)
        out['posts'] = counts.get('posts', 0)
        if out['settings'].get('hide_subscribers') and not (member and member.get('role') in ('owner', 'admin')):
            out['subscribers'] = None
    if member:
        out['role'] = member.get('role')
        out['muted'] = bool(member.get('muted'))
        out['comment_banned'] = bool(member.get('comment_banned'))
        out['rights'] = clean_rights(member.get('rights')) if member.get('role') != 'owner' else {
            k: True for k in ('post', 'edit_others', 'delete', 'members', 'invite', 'comments', 'rooms', 'admins')}
    return out


def _access(user, channel_id, need=None, read_only=False):
    row = db.channel_row(channel_id)
    if not row:
        return None, None, None, (jsonify({'success': False, 'error': 'Нет канала'}), 404)
    role, rights = db.channel_rights(row['id'], user['user_id'])
    if not row['is_public'] and role is None:
        return None, None, None, (jsonify({'success': False, 'error': 'Нет доступа'}), 403)
    if read_only:
        return row, role, rights, None
    if need and not rights.get(need):
        return None, None, None, (jsonify({'success': False, 'error': 'Нет прав'}), 403)
    return row, role, rights, None


def _post_view(row, channel=None):
    out = {
        'post_id': row['id'],
        'channel_id': row['channel_id'],
        'author_login': row['author_login'],
        'author_user_id': row['author_user_id'],
        'mgid': row.get('mgid'),
        'text': row.get('text'),
        'ct': row.get('ct'),
        'nonce': row.get('nonce'),
        'epoch': row.get('epoch'),
        'video_id': row.get('video_id'),
        'server_ms': row.get('server_ms') or 0,
        'edited_ms': row.get('edited_ms'),
        'pinned': bool(row.get('pinned')),
        'silent': bool(row.get('silent')),
        'comments_off': bool(row.get('comments_off')),
        'state': row.get('state'),
        'publish_ms': row.get('publish_ms'),
        'views': row.get('views', 0),
        'reactions': row.get('reactions', {}),
        'my_reaction': row.get('my_reaction'),
        'comments': row.get('comments', 0),
    }
    for key in ('attachments', 'options'):
        try:
            out[key] = json.loads(row.get(key) or 'null')
        except Exception:
            out[key] = None
    if row.get('channel_name'):
        out['channel'] = {'channel_id': row['channel_id'], 'name': row['channel_name'],
                          'username': row.get('channel_username'),
                          'avatar_file_id': row.get('channel_avatar'),
                          'avatar_url': image_url(row.get('channel_avatar')),
                          'is_public': bool(row.get('is_public')),
                          'comments_mode': row.get('channel_comments_mode') or 'subs',
                          'settings': channel_settings_of({'settings': row.get('channel_settings')})}
    elif channel:
        out['channel'] = {'channel_id': channel['id'], 'name': channel['name'],
                          'username': channel.get('username'),
                          'avatar_file_id': channel.get('avatar_file_id'),
                          'avatar_url': image_url(channel.get('avatar_file_id')),
                          'is_public': bool(channel['is_public'])}
    return out


def _post_views(posts, user, channel=None):
    db.channel_files_allow(user['user_id'], posts)
    ids = {post['video_id'] for post in posts if isinstance(post.get('video_id'), int) and 0 < post['video_id'] < 2**63}
    videos = db.video_cards(ids, user['user_id']) if ids else {}
    allowed = {vid: item for vid, item in videos.items() if _can_watch(user, item)[0]}
    out = []
    for post in posts:
        item = _post_view(post, channel)
        if post.get('video_id'):
            video = allowed.get(post['video_id'])
            if video:
                item['video'] = video_card(video, user['user_id'])
                item['video_status'] = 'ready' if video['state'] == 'ready' else ('failed' if video['state'] == 'failed' else 'processing')
            else:
                item['video_status'] = 'unavailable'
        out.append(item)
    return out


def reindex_channel(channel_id):
    row = db.channel_row(channel_id)
    if not row:
        return
    if not row.get('is_public'):
        db.terms_drop('channel', channel_id)
        return
    profile = db.channel_profile([channel_id]).get(channel_id) or {}
    phrases = profile.get('phrases') or []
    db.terms_set('channel', channel_id, (
        (row.get('name'), 4.0),
        (row.get('username'), 4.0),
        (row.get('description'), 2.0),
        (' '.join(phrases), 0.8),
    ))
    auto = topic_tree.guess(row.get('name'), row.get('description'), ' '.join(phrases))
    db.channel_topics_set(channel_id, auto, manual=False)


@bp.route('/api/channel_create', methods=['POST'])
@rate_limit
@login_required
def channel_create(user, data):
    name = str(data.get('name') or '').strip()
    if len(name) < 2 or len(name) > 64:
        return jsonify({'success': False, 'error': 'Не то имя'}), 400
    is_public = bool(data.get('is_public', True))
    username = str(data.get('username') or '').strip().lower() or None
    if username is not None:
        if not is_public:
            username = None
        elif len(username) < 4 or len(username) > 32 or not username.replace('_', '').isalnum():
            return jsonify({'success': False, 'error': 'Не то имя'}), 400
    owned = db.channels_of_user(user['user_id'], owned_only=True)
    if len(owned) >= CHANNEL_MAX_PER_USER:
        return jsonify({'success': False, 'error': 'Лимит каналов'}), 429
    description = str(data.get('description') or '')[:1000]
    topics = data.get('topics') if isinstance(data.get('topics'), list) else []
    avatar_id = owned_image(data.get('avatar_file_id'), user['login']) if data.get('avatar_file_id') else None
    channel_id, err = db.channel_create(user, name, is_public, username, description, avatar_id, topics[:8])
    if err:
        return jsonify({'success': False, 'error': err}), 409
    extra = {}
    if data.get('comments_mode') in ('off', 'subs', 'invite'):
        extra['comments_mode'] = data['comments_mode']
    if 'author_sign' in data:
        extra['author_sign'] = 1 if data.get('author_sign') else 0
    if isinstance(data.get('reactions'), list):
        extra['reactions'] = json.dumps(data['reactions'][:24], ensure_ascii=False)
    if isinstance(data.get('settings'), dict):
        extra['settings'] = merge_channel_settings(db.channel_row(channel_id), data['settings'])
    if extra:
        db.channel_update(channel_id, extra)
    keys = data.get('keys')
    if not is_public and isinstance(keys, list):
        db.channel_keys_set(channel_id, 1, keys)
    reindex_channel(channel_id)
    row = db.channel_row(channel_id)
    counts = db.channel_counts([channel_id]).get(channel_id)
    member = db.channel_member(channel_id, user['user_id'])
    return jsonify({'success': True, 'channel': _public_channel(row, counts, member)})


@bp.route('/api/channel_info', methods=['POST'])
@rate_limit
@login_required
def channel_info(user, data):
    channel_id = data.get('channel_id')
    if not channel_id and data.get('username'):
        row = db.channel_by_username(data.get('username'))
        channel_id = row['id'] if row else None
    if not channel_id:
        return jsonify({'success': False, 'error': 'Нет канала'}), 404
    row, role, rights, err = _access(user, channel_id, read_only=True)
    if err:
        return err
    counts = db.channel_counts([row['id']]).get(row['id'])
    member = db.channel_member(row['id'], user['user_id'])
    out = _public_channel(row, counts, member)
    pinned = db.channel_pinned_post(row['id'], user['user_id'])
    out['pinned'] = _post_views([pinned], user, row)[0] if pinned else None
    if not row['is_public']:
        out['keys'] = db.channel_keys_for(row['id'], user['user_id'])
    if role == 'owner' or rights.get('members'):
        out['members'] = db.channel_members(row['id'])
    tabs = db.channel_attachment_tabs(row['id'], KIND_TABS)
    ids = db.video_list('v.channel_id = ? AND v.is_short = 0', [row['id']], limit=1)
    if ids:
        tabs['video'] = True
    ids = db.video_list('v.channel_id = ? AND v.is_short = 1', [row['id']], limit=1)
    if ids:
        tabs['short'] = True
    out['tabs'] = tabs
    return jsonify({'success': True, 'channel': out})


@bp.route('/api/channels_mine', methods=['POST'])
@rate_limit
@login_required
def channels_mine(user, data):
    owned_only = bool(data.get('owned_only'))
    rows = db.channels_of_user(user['user_id'], owned_only=owned_only)
    counts = db.channel_counts([r['id'] for r in rows])
    out = []
    for r in rows:
        item = _public_channel(r, counts.get(r['id']))
        item['role'] = r.get('role')
        item['muted'] = bool(r.get('muted'))
        out.append(item)
    return jsonify({'success': True, 'channels': out})


@bp.route('/api/channel_subscribe', methods=['POST'])
@rate_limit
@login_required
def channel_subscribe(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), read_only=True)
    if err:
        return err
    if not row['is_public'] and role is None:
        return jsonify({'success': False, 'error': 'Нет доступа'}), 403
    db.channel_subscribe(row['id'], user['user_id'], user['login'])
    counts = db.channel_counts([row['id']]).get(row['id'])
    after = data.get('after_video_id')
    if after:
        try:
            db.agg_bump(int(after), 'subs_after')
        except (TypeError, ValueError):
            pass
    query = str(data.get('query') or '')
    if query:
        prefs = db.prefs(user['user_id'])
        if prefs.get('search_history', 1):
            db.query_pick(user['user_id'], find.prepare(query, 'channel')['norm'], row['id'], 3.0)
    return jsonify({'success': True, 'channel_id': row['id'], 'subscribers': counts.get('subscribers', 0)})


@bp.route('/api/channel_unsubscribe', methods=['POST'])
@rate_limit
@login_required
def channel_unsubscribe(user, data):
    row = db.channel_row(data.get('channel_id'))
    if not row:
        return jsonify({'success': False, 'error': 'Нет канала'}), 404
    if row['owner_user_id'] == user['user_id']:
        return jsonify({'success': False, 'error': 'Владелец канала'}), 400
    db.channel_unsubscribe(row['id'], user['user_id'])
    db.channel_keys_drop_member(row['id'], user['user_id'])
    epoch = row['epoch']
    if not row['is_public']:
        epoch = db.channel_epoch_bump(row['id'])
        publish_to_users([row['owner_user_id']], 'channel_key_rotated',
                         {'channel_id': row['id'], 'epoch': epoch, 'left_user_id': user['user_id']})
    return jsonify({'success': True, 'channel_id': row['id'], 'epoch': epoch})


@bp.route('/api/channel_members_remove', methods=['POST'])
@rate_limit
@login_required
def channel_members_remove(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), need='members')
    if err:
        return err
    login = str(data.get('login') or '')
    target = db.get_user_by_login(login)
    if not target:
        return jsonify({'success': False, 'error': 'Нет юзера'}), 404
    if target['user_id'] == row['owner_user_id']:
        return jsonify({'success': False, 'error': 'Владелец канала'}), 400
    db.channel_unsubscribe(row['id'], target['user_id'])
    db.channel_keys_drop_member(row['id'], target['user_id'])
    publish_to_users([target['user_id']], 'channel_post', {'channel_id': row['id'], 'removed': True})
    epoch = row['epoch']
    if not row['is_public']:
        epoch = db.channel_epoch_bump(row['id'])
        publish_to_users([row['owner_user_id']], 'channel_key_rotated',
                         {'channel_id': row['id'], 'epoch': epoch, 'left_user_id': target['user_id']})
    return jsonify({'success': True, 'epoch': epoch})


@bp.route('/api/channel_keys', methods=['POST'])
@rate_limit
@login_required
def channel_keys(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), read_only=True)
    if err:
        return err
    keys = data.get('keys')
    if keys is None:
        return jsonify({'success': True, 'epoch': row['epoch'],
                        'keys': db.channel_keys_for(row['id'], user['user_id'])})
    if role != 'owner' and not rights.get('members'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    epoch = data.get('epoch') or row['epoch']
    if not isinstance(keys, list) or len(keys) > 500:
        return jsonify({'success': False, 'error': 'Не те ключи'}), 400
    db.channel_keys_set(row['id'], int(epoch), keys)
    return jsonify({'success': True, 'epoch': int(epoch)})


@bp.route('/api/channel_settings', methods=['POST'])
@rate_limit
@login_required
def channel_settings(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), read_only=True)
    if err:
        return err
    if role != 'owner':
        return jsonify({'success': False, 'error': 'Только владелец'}), 403
    fields = {}
    body = data.get('settings') or {}
    if not isinstance(body, dict):
        return jsonify({'success': False, 'error': 'Не те настройки'}), 400
    if 'banner_file_id' in body:
        body = dict(body)
        if body['banner_file_id'] in (None, '', 0):
            body['banner_file_id'] = 0
        else:
            banner = owned_image(body['banner_file_id'], user['login'])
            if not banner:
                return jsonify({'success': False, 'error': 'Не та обложка канала'}), 400
            body['banner_file_id'] = banner
    if isinstance(body.get('name'), str) and body['name'].strip():
        fields['name'] = body['name'].strip()[:64]
    if isinstance(body.get('description'), str):
        fields['description'] = body['description'][:1000]
    if 'avatar_file_id' in body:
        if body['avatar_file_id'] in (None, '', 0):
            fields['avatar_file_id'] = None
        else:
            aid = owned_image(body['avatar_file_id'], user['login'])
            if not aid:
                return jsonify({'success': False, 'error': 'Не та картинка'}), 400
            fields['avatar_file_id'] = aid
    if 'username' in body and row['is_public']:
        uname = str(body.get('username') or '').strip().lower()
        if uname:
            if len(uname) < 4 or len(uname) > 32 or not uname.replace('_', '').isalnum():
                return jsonify({'success': False, 'error': 'Не то имя'}), 400
            if not db.channel_username_free(uname, row['id']):
                return jsonify({'success': False, 'error': 'Имя занято'}), 409
            fields['username'] = uname
        else:
            fields['username'] = None
    if any(k in body for k in CH_SETTING_KEYS):
        fields['settings'] = merge_channel_settings(row, body)
    if 'author_sign' in body:
        fields['author_sign'] = 1 if body['author_sign'] else 0
    if body.get('comments_mode') in ('off', 'subs', 'invite'):
        fields['comments_mode'] = body['comments_mode']
    if isinstance(body.get('reactions'), list):
        fields['reactions'] = json.dumps(body['reactions'][:24], ensure_ascii=False)
    if isinstance(body.get('topics'), list):
        fields['topics'] = json.dumps(body['topics'][:8], ensure_ascii=False)
    if body.get('delete'):
        members = db.channel_member_ids(row['id'])
        from server.media import storage
        for vid in db.video_list('v.channel_id = ?', [row['id']], limit=100000, media_kind=None):
            for path in db.video_delete(vid):
                storage.remove(path)
        db.channel_delete(row['id'])
        db.terms_drop('channel', row['id'])
        publish_to_users(members, 'channel_post', {'channel_id': row['id'], 'channel_deleted': True})
        return jsonify({'success': True, 'deleted': True})
    if fields:
        db.channel_update(row['id'], fields)
        publish_to_users(db.channel_member_ids(row['id']), 'channel_post', {'channel_id': row['id'], 'metadata': True})
        if 'name' in fields or 'description' in fields:
            reindex_channel(row['id'])
    fresh = db.channel_row(row['id'])
    return jsonify({'success': True, 'channel': _public_channel(fresh, db.channel_counts([row['id']]).get(row['id']),
                                                                db.channel_member(row['id'], user['user_id']))})


@bp.route('/api/channel_roles', methods=['POST'])
@rate_limit
@login_required
def channel_roles(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), read_only=True)
    if err:
        return err
    if 'login' not in data:
        if role != 'owner' and not rights.get('members'):
            return jsonify({'success': False, 'error': 'Нет прав'}), 403
        return jsonify({'success': True, 'members': db.channel_members(row['id'])})
    if role != 'owner' and not rights.get('admins'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    target = db.get_user_by_login(str(data.get('login') or ''))
    if not target:
        return jsonify({'success': False, 'error': 'Нет юзера'}), 404
    if target['user_id'] == row['owner_user_id']:
        return jsonify({'success': False, 'error': 'Владелец канала'}), 400
    new_role = data.get('role') if data.get('role') in ('admin', 'sub') else 'sub'
    fields = {'role': new_role, 'rights': json.dumps(clean_rights(data.get('rights')), ensure_ascii=False)}
    db.channel_set_member(row['id'], target['user_id'], target['login'], fields)
    publish_to_users(db.channel_member_ids(row['id']), 'channel_post', {'channel_id': row['id'], 'metadata': True})
    return jsonify({'success': True, 'members': db.channel_members(row['id'])})


@bp.route('/api/channel_ban_commenter', methods=['POST'])
@rate_limit
@login_required
def channel_ban_commenter(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), need='comments')
    if err:
        return err
    target = db.get_user_by_login(str(data.get('login') or ''))
    if not target:
        return jsonify({'success': False, 'error': 'Нет юзера'}), 404
    db.channel_set_member(row['id'], target['user_id'], target['login'],
                          {'comment_banned': 1 if data.get('banned', True) else 0})
    return jsonify({'success': True, 'banned': bool(data.get('banned', True))})


@bp.route('/api/channel_topics_set', methods=['POST'])
@rate_limit
@login_required
def channel_topics_set(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), read_only=True)
    if err:
        return err
    if role != 'owner':
        return jsonify({'success': False, 'error': 'Только владелец'}), 403
    known = {x['slug'] for x in db.topics_all()}
    topics = [str(x) for x in (data.get('topics') or []) if str(x) in known][:8]
    db.channel_update(row['id'], {'topics': json.dumps(topics, ensure_ascii=False)})
    db.channel_topics_set(row['id'], [(slug, 1.0) for slug in topics], manual=True)
    dropped = [str(x) for x in (data.get('dropped_phrases') or [])][:60]
    if dropped is not None:
        profile = db.channel_profile([row['id']]).get(row['id']) or {}
        phrases = [p for p in (profile.get('phrases') or []) if p not in set(dropped)]
        db.channel_profile_set(row['id'], {'dropped': dropped, 'phrases': phrases})
    auto = db.channel_topics_map(row['id'])
    profile = db.channel_profile([row['id']]).get(row['id']) or {}
    return jsonify({'success': True, 'topics': topics, 'computed': sorted(auto),
                    'phrases': profile.get('phrases', [])})


@bp.route('/api/channel_post', methods=['POST'])
@rate_limit
@login_required
def channel_post(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), need='post')
    if err:
        return err
    text = data.get('text')
    ct = data.get('ct')
    if row['is_public']:
        if text is not None and not isinstance(text, str):
            return jsonify({'success': False, 'error': 'Не тот текст'}), 400
        if isinstance(text, str) and len(text) > CHANNEL_POST_TEXT_MAX:
            return jsonify({'success': False, 'error': 'Текст длинный'}), 400
        ct = None
    else:
        if not isinstance(ct, str) or not ct:
            return jsonify({'success': False, 'error': 'Нужен шифротекст'}), 400
        text = None
    attachments = data.get('attachments')
    if attachments is not None and not isinstance(attachments, list):
        return jsonify({'success': False, 'error': 'Не те вложения'}), 400
    if text is None and not attachments and not ct and not data.get('video_id'):
        return jsonify({'success': False, 'error': 'Пусто'}), 400
    options = data.get('options') if isinstance(data.get('options'), dict) else None
    publish_ms = data.get('publish_at_ms')
    try:
        publish_ms = int(publish_ms) if publish_ms else None
    except (TypeError, ValueError):
        publish_ms = None
    if publish_ms and publish_ms < now_ms() + 20000:
        publish_ms = None
    file_ids = []
    for item in attachments or ():
        if isinstance(item, dict) and item.get('file_id'):
            file_ids.append(item['file_id'])
    created, duplicate = db.channel_post_insert(row['id'], user, {
        'mgid': data.get('mgid'),
        'text': text,
        'attachments': json.dumps(attachments, ensure_ascii=False) if attachments else None,
        'ct': ct,
        'nonce': data.get('nonce'),
        'epoch': row['epoch'] if not row['is_public'] else None,
        'options': json.dumps(options, ensure_ascii=False) if options else None,
        'video_id': data.get('video_id'),
        'publish_ms': publish_ms,
        'silent': data.get('silent'),
        'comments_off': data.get('comments_off'),
        'file_ids': file_ids,
    })
    if not duplicate and created.get('state') == 'published':
        targets = db.channel_member_ids(row['id'])
        if targets:
            publish_to_users(targets, 'channel_post', {'channel_id': row['id'], 'post_id': created['id'],
                                                      'silent': bool(created.get('silent'))})
    return jsonify({'success': True, 'post': _post_view(created, row), 'duplicate': duplicate})


@bp.route('/api/channel_post_edit', methods=['POST'])
@rate_limit
@login_required
def channel_post_edit(user, data):
    post = db.channel_post_row(data.get('post_id'))
    if not post:
        return jsonify({'success': False, 'error': 'Нет записи'}), 404
    row, role, rights, err = _access(user, post['channel_id'], read_only=True)
    if err:
        return err
    own = post['author_user_id'] == user['user_id']
    if not own and not rights.get('edit_others'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    fields = {'_edited': True}
    if row['is_public']:
        if isinstance(data.get('text'), str):
            if len(data['text']) > CHANNEL_POST_TEXT_MAX:
                return jsonify({'success': False, 'error': 'Текст длинный'}), 400
            fields['text'] = data['text']
    else:
        if isinstance(data.get('ct'), str):
            fields['ct'] = data['ct']
            fields['nonce'] = data.get('nonce')
    if isinstance(data.get('attachments'), list):
        fields['attachments'] = json.dumps(data['attachments'], ensure_ascii=False)
    if 'comments_off' in data:
        fields['comments_off'] = 1 if data['comments_off'] else 0
    if 'publish_at_ms' in data and post['state'] == 'scheduled':
        try:
            fields['publish_ms'] = int(data['publish_at_ms'])
        except (TypeError, ValueError):
            pass
    db.channel_post_update(post['id'], fields)
    if post['state'] == 'published':
        publish_to_users(db.channel_member_ids(row['id']), 'channel_post',
                         {'channel_id': row['id'], 'post_id': post['id'], 'updated': True})
    return jsonify({'success': True, 'post': _post_view(db.channel_post_row(post['id']), row)})


@bp.route('/api/channel_post_delete', methods=['POST'])
@rate_limit
@login_required
def channel_post_delete(user, data):
    post = db.channel_post_row(data.get('post_id'))
    if not post:
        return jsonify({'success': True, 'deleted': True})
    row, role, rights, err = _access(user, post['channel_id'], read_only=True)
    if err:
        return err
    own = post['author_user_id'] == user['user_id']
    if not own and not rights.get('delete'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    db.channel_post_delete(post['id'])
    targets = db.channel_member_ids(row['id'])
    if targets:
        publish_to_users(targets, 'channel_post_deleted',
                         {'channel_id': row['id'], 'post_id': post['id'], 'deleted': True})
    return jsonify({'success': True, 'deleted': True})


@bp.route('/api/channel_post_pin', methods=['POST'])
@rate_limit
@login_required
def channel_post_pin(user, data):
    post = db.channel_post_row(data.get('post_id'))
    if not post:
        return jsonify({'success': False, 'error': 'Нет записи'}), 404
    row, role, rights, err = _access(user, post['channel_id'], read_only=True)
    if err:
        return err
    if role != 'owner' and not rights.get('post'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    pinned = bool(data.get('pinned', True))
    if pinned:
        db.channel_unpin_all(row['id'])
    db.channel_post_update(post['id'], {'pinned': 1 if pinned else 0})
    publish_to_users(db.channel_member_ids(row['id']), 'channel_post',
                     {'channel_id': row['id'], 'post_id': post['id'], 'updated': True})
    return jsonify({'success': True, 'pinned': pinned})


@bp.route('/api/channel_posts', methods=['POST'])
@rate_limit
@login_required
def channel_posts(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), read_only=True)
    if err:
        return err
    try:
        limit = max(1, min(int(data.get('limit') or CHANNEL_FEED_LIMIT), 60))
    except (TypeError, ValueError):
        limit = CHANNEL_FEED_LIMIT
    posts, has_more = db.channel_posts_page(row['id'], user['user_id'], data.get('cursor'), limit)
    pinned = db.channel_pinned_post(row['id'], user['user_id'])
    out = _post_views(posts, user, row)
    return jsonify({'success': True, 'posts': out, 'has_more': has_more,
                    'cursor': out[-1]['post_id'] if out else None,
                    'pinned': _post_views([pinned], user, row)[0] if pinned else None,
                    'newest_id': out[0]['post_id'] if out else 0})


@bp.route('/api/channel_feed', methods=['POST'])
@rate_limit
@login_required
def channel_feed(user, data):
    scope = data.get('scope') or 'subs'
    if scope not in ('subs', 'public', 'mine'):
        return jsonify({'success': False, 'error': 'Не та лента'}), 400
    try:
        limit = max(1, min(int(data.get('limit') or CHANNEL_FEED_LIMIT), 60))
        cursor = int(data['cursor']) if data.get('cursor') is not None else None
        if cursor is not None and cursor <= 0:
            raise ValueError()
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Не та страница'}), 400
    kind = data.get('kind') if data.get('kind') in ('video', 'post', 'unseen') else None
    if scope == 'public':
        kind = 'post'
    posts, has_more = db.channel_feed_page(user['user_id'], cursor, limit, kind, scope)
    out = _post_views(posts, user)
    return jsonify({'success': True, 'posts': out, 'has_more': has_more,
                    'cursor': out[-1]['post_id'] if out else None,
                    'newest_id': db.channel_feed_newest_id(user['user_id'])})


@bp.route('/api/channel_media', methods=['POST'])
@rate_limit
@login_required
def channel_media(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), read_only=True)
    if err:
        return err
    kind = str(data.get('kind') or 'photo')
    try:
        limit = max(1, min(int(data.get('limit') or 24), 60))
        cursor = int(data['cursor']) if data.get('cursor') is not None else None
        if cursor is not None and cursor <= 0:
            raise ValueError()
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Не та страница'}), 400
    if kind in ('video', 'short'):
        order = data.get('order')
        sort = 'v.id DESC'
        if order == 'top':
            sort = 'v.views DESC, v.id DESC'
        elif order == 'old':
            sort = 'v.id ASC'
        where = "v.channel_id = ? AND v.is_short = ? AND v.state = 'ready' AND (v.visibility != 'private' OR v.author_user_id = ?)"
        args = [row['id'], 1 if kind == 'short' else 0, user['user_id']]
        if cursor:
            if order == 'top':
                previous = db.video_row(cursor)
                if not previous or previous['channel_id'] != row['id']:
                    return jsonify({'success': False, 'error': 'Страница устарела. Обновите список.'}), 400
                where += ' AND (v.views < ? OR (v.views = ? AND v.id < ?))'
                args.extend([previous['views'], previous['views'], cursor])
            else:
                where += ' AND v.id ' + ('>' if order == 'old' else '<') + ' ?'
                args.append(cursor)
        ids = db.video_list(where, args, limit=limit + 1, order=sort)
        has_more = len(ids) > limit
        ids = ids[:limit]
        cards = db.video_cards(ids, user['user_id'])
        items = [video_card(cards[i], user['user_id']) for i in ids if i in cards]
        return jsonify({'success': True, 'kind': kind, 'items': items, 'has_more': has_more,
                        'cursor': ids[-1] if ids else None})
    posts, has_more = db.channel_posts_page(row['id'], user['user_id'], data.get('cursor'), limit, kinds=[kind])
    out = _post_views(posts, user, row)
    return jsonify({'success': True, 'kind': kind, 'items': out, 'has_more': has_more,
                    'cursor': out[-1]['post_id'] if out else None})


@bp.route('/api/channel_search_posts', methods=['POST'])
@rate_limit
@login_required
def channel_search_posts(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), read_only=True)
    if err:
        return err
    query = str(data.get('query') or '').strip()
    if len(query) < 2:
        return jsonify({'success': True, 'posts': []})
    try:
        cursor = int(data.get('cursor') or 0) or None
        if cursor is not None and not 1 <= cursor <= 9223372036854775807:
            raise ValueError()
    except (TypeError, ValueError, OverflowError):
        return jsonify({'success': False, 'error': 'bad cursor'}), 400
    posts = db.channel_search_posts(row['id'], user['user_id'], query[:256], limit=41, cursor=cursor)
    has_more = len(posts) > 40
    posts = posts[:40]
    return jsonify({'success': True, 'posts': _post_views(posts, user, row),
                    'cursor': posts[-1]['id'] if posts else None, 'has_more': has_more})


@bp.route('/api/search_channels', methods=['POST'])
@rate_limit
@login_required
def search_channels(user, data):
    query = str(data.get('query') or '').strip()
    if len(query) < 2 and not data.get('snap'):
        return jsonify({'success': True, 'channels': [], 'weak': True})
    try:
        offset = max(0, int(data.get('offset') or 0))
    except (TypeError, ValueError):
        offset = 0
    chips = [str(x) for x in (data.get('chips') or []) if x][:4]
    out = find.search_channels(user, query, chips, data.get('snap'), offset, 20,
                               collapse_groups=data.get('flat') is not True, exact=data.get('exact') is True)
    ids = [r['id'] for r in out['rows']] + list(out.get('extra') or [])
    rows = {r['id']: r for r in db.channels_search_by_ids(ids)} if ids else {}
    mine = {c['id'] for c in db.channels_of_user(user['user_id'])}
    profiles = db.channel_profile(ids)
    found = []
    for entry in out['rows']:
        row = rows.get(entry['id'])
        if not row:
            continue
        item = _public_channel(row, {'subscribers': row.get('subscribers', 0), 'posts': 0})
        item['subscribed'] = row['id'] in mine
        item['similar'] = entry.get('similar') or []
        item['phrases'] = (profiles.get(row['id']) or {}).get('phrases', [])[:6]
        found.append(item)
    near = []
    for cid in (out.get('extra') or []):
        row = rows.get(cid)
        if not row or any(f['channel_id'] == cid for f in found):
            continue
        item = _public_channel(row, {'subscribers': row.get('subscribers', 0), 'posts': 0})
        item['subscribed'] = cid in mine
        near.append(item)
    if not data.get('snap'):
        prefs = db.prefs(user['user_id'])
        db.query_note(user['user_id'], find.prepare(query, 'channel', exact=data.get('exact') is True)['norm'], len(found),
                      bool(prefs.get('search_history', 1)))
    return jsonify({'success': True, 'channels': found, 'weak': out.get('weak'),
                    'fixed': out.get('fixed'), 'intent': out.get('intent'), 'topic': out.get('topic'),
                    'near': near, 'snap': out['snap'], 'has_more': out['has_more'],
                    'offset': out['offset'] + len(found)})


@bp.route('/api/channel_react', methods=['POST'])
@rate_limit
@login_required
def channel_react(user, data):
    post = db.channel_post_row(data.get('post_id'))
    if not post:
        return jsonify({'success': False, 'error': 'Нет записи'}), 404
    row, role, rights, err = _access(user, post['channel_id'], read_only=True)
    if err:
        return err
    reaction = data.get('reaction')
    if reaction is not None and (not isinstance(reaction, str) or len(reaction) > 16):
        return jsonify({'success': False, 'error': 'Не та реакция'}), 400
    if post.get('state') != 'published':
        return jsonify({'success': False, 'error': 'Запись недоступна'}), 404
    try:
        allowed = json.loads(row.get('reactions') or 'null')
    except (ValueError, TypeError):
        allowed = None
    if reaction and isinstance(allowed, list) and reaction not in allowed:
        return jsonify({'success': False, 'error': 'Эта реакция отключена администрацией'}), 403
    db.channel_react(post['id'], user['user_id'], reaction)
    publish_to_users(db.channel_member_ids(row['id']), 'channel_post',
                     {'channel_id': row['id'], 'post_id': post['id'], 'updated': True})
    fresh = db.channel_posts_page(row['id'], user['user_id'], post['id'] + 1, 1)[0]
    counts = fresh[0].get('reactions', {}) if fresh else {}
    return jsonify({'success': True, 'reactions': counts, 'my_reaction': reaction})


@bp.route('/api/channel_mute', methods=['POST'])
@rate_limit
@login_required
def channel_mute(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), read_only=True)
    if err:
        return err
    member = db.channel_member(row['id'], user['user_id'])
    if not member:
        return jsonify({'success': False, 'error': 'Нет подписки'}), 403
    db.channel_set_member(row['id'], user['user_id'], user['login'], {'muted': 1 if data.get('muted') else 0})
    return jsonify({'success': True, 'muted': bool(data.get('muted'))})


@bp.route('/api/channel_post_view', methods=['POST'])
@rate_limit
@login_required
def channel_post_view(user, data):
    ids = data.get('post_ids')
    if not isinstance(ids, list):
        ids = [data.get('post_id')]
    seen = 0
    for pid in ids[:100]:
        if not pid:
            continue
        db.channel_post_view(int(pid), user['user_id'])
        seen += 1
    return jsonify({'success': True, 'seen': seen})


@bp.route('/api/channel_scheduled', methods=['POST'])
@rate_limit
@login_required
def channel_scheduled(user, data):
    row, role, rights, err = _access(user, data.get('channel_id'), need='post')
    if err:
        return err
    posts = db.channel_scheduled(row['id'], user['user_id'])
    return jsonify({'success': True, 'posts': _post_views(posts, user, row)})


def _comment_target(user, data):
    kind = data.get('target_kind') or ('video' if data.get('video_id') else 'post')
    target_id = data.get('target_id') or data.get('video_id') or data.get('post_id')
    if not target_id:
        return None, None, None, (jsonify({'success': False, 'error': 'Нет цели'}), 400)
    target_id = int(target_id)
    if kind == 'video':
        video = db.video_row(target_id)
        if not video:
            return None, None, None, (jsonify({'success': False, 'error': 'Нет ролика'}), 404)
        row, role, rights, err = _access(user, video['channel_id'], read_only=True)
        if err:
            return None, None, None, err
        if not video['comments_enabled']:
            return None, None, None, (jsonify({'success': False, 'error': 'Комментарии выключены'}), 403)
        return ('video', target_id, row, None)
    post = db.channel_post_row(target_id)
    if not post:
        return None, None, None, (jsonify({'success': False, 'error': 'Нет записи'}), 404)
    row, role, rights, err = _access(user, post['channel_id'], read_only=True)
    if err:
        return None, None, None, err
    if post.get('comments_off'):
        return None, None, None, (jsonify({'success': False, 'error': 'Комментарии выключены'}), 403)
    return ('post', target_id, row, None)


def _comment_view(row, channel):
    out = {
        'comment_id': row['id'],
        'target_kind': row['target_kind'],
        'target_id': row['target_id'],
        'channel_id': row['channel_id'],
        'root_id': row.get('root_id'),
        'parent_id': row.get('parent_id'),
        'author_login': row['author_login'],
        'author_user_id': row['author_user_id'],
        'as_channel_id': row.get('as_channel_id'),
        'text': row.get('text'),
        'ct': row.get('ct'),
        'nonce': row.get('nonce'),
        'epoch': row.get('epoch'),
        'created_ms': row.get('created_ms') or 0,
        'edited_ms': row.get('edited_ms'),
        'pinned': bool(row.get('pinned')),
        'hearted': bool(row.get('hearted')),
        'likes': row.get('likes', 0),
        'liked': bool(row.get('liked')),
        'replies': row.get('replies', 0),
        'is_owner': channel is not None and row['author_user_id'] == channel['owner_user_id'],
    }
    return out


@bp.route('/api/channel_comment', methods=['POST'])
@rate_limit
@login_required
def channel_comment(user, data):
    kind, target_id, channel, err = _comment_target(user, data)
    if err:
        return err
    member = db.channel_member(channel['id'], user['user_id'])
    if channel['comments_mode'] == 'off':
        return jsonify({'success': False, 'error': 'Комментарии выключены'}), 403
    if channel['comments_mode'] == 'invite' and not member:
        return jsonify({'success': False, 'error': 'Нужно приглашение'}), 403
    if member and member.get('comment_banned'):
        return jsonify({'success': False, 'error': 'Вам запрещено'}), 403
    slow = channel_settings_of(channel).get('comments_slow_sec') or 0
    if slow and not (member and member.get('role') in ('owner', 'admin')):
        left = db.comment_last_ms(channel['id'], user['user_id']) + slow * 1000 - now_ms()
        if left > 0:
            return jsonify({'success': False, 'error': 'Медленный режим', 'wait_ms': left}), 429
    text = data.get('text')
    ct = data.get('ct')
    if channel['is_public']:
        if not isinstance(text, str) or not text.strip():
            return jsonify({'success': False, 'error': 'Пусто'}), 400
        if len(text) > CHANNEL_COMMENT_MAX:
            return jsonify({'success': False, 'error': 'Текст длинный'}), 400
        text = text.strip()
        ct = None
    else:
        if not isinstance(ct, str) or not ct:
            return jsonify({'success': False, 'error': 'Нужен шифротекст'}), 400
        text = None
    as_channel_id = data.get('as_channel_id')
    if as_channel_id:
        role, _rights = db.channel_rights(as_channel_id, user['user_id'])
        if role != 'owner':
            return jsonify({'success': False, 'error': 'Нет прав'}), 403
    comment_id, cerr = db.comment_insert({
        'target_kind': kind, 'target_id': target_id, 'channel_id': channel['id'],
        'parent_id': data.get('reply_to'), 'author_user_id': user['user_id'],
        'author_login': user['login'], 'as_channel_id': as_channel_id,
        'text': text, 'ct': ct, 'nonce': data.get('nonce'),
        'epoch': channel['epoch'] if not channel['is_public'] else None,
    })
    if cerr:
        return jsonify({'success': False, 'error': cerr}), 400
    row = db.comment_row(comment_id)
    publish_to_users([channel['owner_user_id']], 'channel_comment',
                     {'channel_id': channel['id'], 'target_kind': kind, 'target_id': target_id,
                      'comment_id': comment_id})
    return jsonify({'success': True, 'comment': _comment_view(row, channel)})


@bp.route('/api/channel_comments', methods=['POST'])
@rate_limit
@login_required
def channel_comments(user, data):
    kind, target_id, channel, err = _comment_target(user, data)
    if err:
        return err
    order = 'top' if data.get('order') == 'top' else 'new'
    try:
        limit = min(int(data.get('limit') or 20), 50)
    except (TypeError, ValueError):
        limit = 20
    page = db.comments_page(kind, target_id, user['user_id'], order, data.get('cursor'), limit)
    roots = [_comment_view(c, channel) for c in page['roots']]
    member = db.channel_member(channel['id'], user['user_id'])
    can_write = channel['comments_mode'] != 'off' and not (member and member.get('comment_banned'))
    if channel['comments_mode'] == 'invite' and not member:
        can_write = False
    return jsonify({'success': True, 'comments': roots, 'total': page['total'],
                    'has_more': page['has_more'],
                    'cursor': roots[-1]['comment_id'] if roots and order == 'new' else None,
                    'pinned': _comment_view(page['pinned'], channel) if page['pinned'] else None,
                    'can_write': can_write,
                    'is_owner': channel['owner_user_id'] == user['user_id'],
                    'epoch': channel['epoch'], 'is_public': bool(channel['is_public'])})


@bp.route('/api/channel_comment_replies', methods=['POST'])
@rate_limit
@login_required
def channel_comment_replies(user, data):
    root = db.comment_row(data.get('comment_id'))
    if not root:
        return jsonify({'success': False, 'error': 'Нет ответа'}), 404
    channel, role, rights, err = _access(user, root['channel_id'], read_only=True)
    if err:
        return err
    root_id = root.get('root_id') or root['id']
    thread = db.comment_thread(root_id, user['user_id'])
    return jsonify({'success': True, 'root_id': root_id,
                    'comments': [_comment_view(c, channel) for c in thread]})


@bp.route('/api/channel_comment_react', methods=['POST'])
@rate_limit
@login_required
def channel_comment_react(user, data):
    row = db.comment_row(data.get('comment_id'))
    if not row:
        return jsonify({'success': False, 'error': 'Нет ответа'}), 404
    channel, role, rights, err = _access(user, row['channel_id'], read_only=True)
    if err:
        return err
    reaction = data.get('reaction')
    db.comment_react(row['id'], user['user_id'], reaction if reaction else None)
    fresh = db.comment_row(row['id'])
    state = db.comment_reaction_state(row['id'], user['user_id'])
    return jsonify({'success': True, 'comment_id': row['id'], **state,
                    'hearted': bool(fresh.get('hearted')) if fresh else False})


@bp.route('/api/channel_comment_pin', methods=['POST'])
@rate_limit
@login_required
def channel_comment_pin(user, data):
    row = db.comment_row(data.get('comment_id'))
    if not row:
        return jsonify({'success': False, 'error': 'Нет ответа'}), 404
    channel, role, rights, err = _access(user, row['channel_id'], read_only=True)
    if err:
        return err
    if role != 'owner' and not rights.get('comments'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    if 'hearted' in data:
        db.comment_update(row['id'], {'hearted': 1 if data['hearted'] else 0})
        return jsonify({'success': True, 'hearted': bool(data['hearted'])})
    pinned = bool(data.get('pinned', True))
    if pinned:
        db.comment_unpin_all(row['target_kind'], row['target_id'])
    db.comment_update(row['id'], {'pinned': 1 if pinned else 0})
    return jsonify({'success': True, 'pinned': pinned})


@bp.route('/api/channel_comment_delete', methods=['POST'])
@rate_limit
@login_required
def channel_comment_delete(user, data):
    row = db.comment_row(data.get('comment_id'))
    if not row:
        return jsonify({'success': True, 'deleted': True})
    channel, role, rights, err = _access(user, row['channel_id'], read_only=True)
    if err:
        return err
    own = row['author_user_id'] == user['user_id']
    if not own and role != 'owner' and not rights.get('comments'):
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    db.comment_delete(row['id'])
    return jsonify({'success': True, 'deleted': True})


@bp.route('/api/channel_comment_edit', methods=['POST'])
@rate_limit
@login_required
def channel_comment_edit(user, data):
    row = db.comment_row(data.get('comment_id'))
    if not row:
        return jsonify({'success': False, 'error': 'Нет ответа'}), 404
    if row['author_user_id'] != user['user_id']:
        return jsonify({'success': False, 'error': 'Нет прав'}), 403
    channel, role, rights, err = _access(user, row['channel_id'], read_only=True)
    if err:
        return err
    fields = {'_edited': True}
    if channel['is_public']:
        if not isinstance(data.get('text'), str) or not data['text'].strip():
            return jsonify({'success': False, 'error': 'Пусто'}), 400
        fields['text'] = data['text'].strip()[:CHANNEL_COMMENT_MAX]
    else:
        if not isinstance(data.get('ct'), str):
            return jsonify({'success': False, 'error': 'Нужен шифротекст'}), 400
        fields['ct'] = data['ct']
        fields['nonce'] = data.get('nonce')
    db.comment_update(row['id'], fields)
    return jsonify({'success': True, 'comment': _comment_view(db.comment_row(row['id']), channel)})
