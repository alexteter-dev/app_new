from flask import Blueprint, jsonify

from server.api.channels import _access
from server.api.video import _can_watch, _card
from server.common import login_required, rate_limit
from server.db import db

bp = Blueprint('playlists', __name__)


def positive(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError()
    if isinstance(value, str) and (not value.isascii() or not value.isdecimal()):
        raise ValueError()
    result = int(value)
    if not 0 < result < 2**63:
        raise ValueError()
    return result


@bp.route('/api/channel_playlists', methods=['POST'])
@rate_limit
@login_required
def channel_playlists(user, data):
    action = data.get('action') or 'list'
    if action not in ('list', 'get', 'create', 'edit', 'delete', 'add', 'remove', 'move'):
        return jsonify({'success': False, 'error': 'Неизвестное действие'}), 400
    try:
        channel_id = positive(data.get('channel_id'))
        playlist_id = positive(data.get('playlist_id')) if action not in ('list', 'create') else None
        cursor = positive(data['cursor']) if data.get('cursor') is not None else None
        video_id = positive(data.get('video_id')) if action in ('add', 'remove', 'move') else None
    except (ValueError, TypeError):
        return jsonify({'success': False, 'error': 'Проверьте данные плейлиста'}), 400
    channel, role, rights, error = _access(user, channel_id, read_only=True)
    if error:
        return error
    if not channel['is_public']:
        return jsonify({'success': False, 'error': 'Для закрытого канала используйте личные зашифрованные плейлисты'}), 400
    editable = role == 'owner' or bool(rights.get('post'))
    playlist = db.channel_playlist(playlist_id) if playlist_id else None
    if playlist_id and (not playlist or playlist['channel_id'] != channel_id or playlist['visibility'] != 'public' and not editable):
        return jsonify({'success': False, 'error': 'Плейлист недоступен'}), 404
    if action == 'list':
        rows, more = db.channel_playlists(channel_id, editable, cursor)
        return jsonify({'success': True, 'items': rows, 'has_more': more, 'cursor': rows[-1]['id'] if rows else None, 'editable': editable})
    if action == 'get':
        ids = db.channel_playlist_items(playlist_id)
        cards = db.video_cards(ids, user['user_id'])
        items = []
        for video_id in ids:
            video = cards.get(video_id)
            if video and _can_watch(user, video)[0] and video.get('media_kind') == 'video':
                items.append(_card(video, user['user_id']))
            elif editable:
                items.append({'video_id': video_id, 'unavailable': True})
        return jsonify({'success': True, 'playlist': playlist, 'items': items, 'editable': editable})
    if not editable:
        return jsonify({'success': False, 'error': 'Нет прав управления плейлистом'}), 403
    fields = None
    if action in ('create', 'edit'):
        title, description, visibility = data.get('title'), data.get('description') or '', data.get('visibility') or 'public'
        if not isinstance(title, str) or not title.strip() or len(title) > 100 or not isinstance(description, str) or len(description) > 5000 or visibility not in ('public', 'private'):
            return jsonify({'success': False, 'error': 'Проверьте название, описание и доступ'}), 400
        fields = {'title': title.strip(), 'description': description, 'visibility': visibility}
    if action == 'add':
        video = db.video_row(video_id)
        if not video or video.get('media_kind') != 'video' or video['state'] != 'ready' or not _can_watch(user, video)[0]:
            return jsonify({'success': False, 'error': 'Ролик недоступен'}), 404
        if playlist['visibility'] == 'public' and video['visibility'] == 'private':
            return jsonify({'success': False, 'error': 'Закрытый ролик нельзя добавить в публичный плейлист'}), 400
    direction = data.get('direction')
    if action == 'move' and (isinstance(direction, bool) or direction not in (-1, 1)):
        return jsonify({'success': False, 'error': 'Не то направление'}), 400
    result, error = db.channel_playlist_change(channel_id, playlist_id, action, fields, video_id, direction)
    if error:
        return jsonify({'success': False, 'error': error}), 400
    return jsonify({'success': True, 'playlist_id': result})
