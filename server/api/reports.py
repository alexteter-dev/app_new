from flask import Blueprint, jsonify

from server.api.channels import _access
from server.api.video import _can_watch
from server.common import login_required, rate_limit
from server.db import db

bp = Blueprint('reports', __name__)


@bp.route('/api/content_report', methods=['POST'])
@rate_limit
@login_required
def content_report(user, data):
    kind = data.get('target_kind')
    reason = data.get('reason')
    details = data.get('details') or ''
    try:
        raw_id = data.get('target_id')
        if isinstance(raw_id, str):
            if not raw_id.isascii() or not raw_id.isdecimal():
                raise ValueError()
        elif isinstance(raw_id, bool) or not isinstance(raw_id, int):
            raise ValueError()
        target_id = int(raw_id)
        if target_id <= 0 or target_id >= 2**63:
            raise ValueError()
    except (ValueError, TypeError):
        return jsonify({'success': False, 'error': 'Не тот материал'}), 400
    if kind not in ('video', 'channel', 'post', 'comment') or reason not in ('spam', 'abuse', 'rights', 'danger', 'other') or not isinstance(details, str) or len(details) > 1000:
        return jsonify({'success': False, 'error': 'Проверьте данные жалобы'}), 400
    if kind == 'video':
        video = db.video_row(target_id)
        if not video or not _can_watch(user, video)[0]:
            return jsonify({'success': False, 'error': 'Материал недоступен'}), 404
    else:
        channel_id = target_id
        if kind != 'channel':
            item = db.comment_row(target_id) if kind == 'comment' else db.channel_post_row(target_id)
            if not item:
                return jsonify({'success': False, 'error': 'Материал недоступен'}), 404
            channel_id = item['channel_id']
            if kind == 'comment' and item['target_kind'] == 'video':
                video = db.video_row(item['target_id'])
                if not video or not _can_watch(user, video)[0]:
                    return jsonify({'success': False, 'error': 'Материал недоступен'}), 404
        _channel, _role, _rights, error = _access(user, channel_id, read_only=True)
        if error:
            return error
    report_id = db.content_report_add(user['user_id'], kind, target_id, reason, details.strip())
    if report_id is None:
        return jsonify({'success': False, 'error': 'Достигнут дневной лимит жалоб. Повторите позже.'}), 429
    return jsonify({'success': True, 'report_id': report_id, 'state': 'new'})
