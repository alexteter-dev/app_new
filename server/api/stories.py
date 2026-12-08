from flask import jsonify
from server.common import login_required, rate_limit
from server.db import db
from flask import Blueprint

bp = Blueprint('stories', __name__)


@bp.route('/api/story_publish', methods=['POST'])
@rate_limit
@login_required
def story_publish(user, data):
    items = data.get('items') or []
    keys = data.get('keys') or []
    if not isinstance(items, list) or not items:
        return jsonify({'success': False, 'error': 'Нет элементов'}), 400
    if len(items) > 10:
        return jsonify({'success': False, 'error': 'Максимум 10 за раз'}), 400
    conn = db.get_connection()
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM story_items WHERE author_user_id = ? AND active = 1 AND expires_at > datetime('now')", (user['user_id'],))
    existing = c.fetchone()[0]
    if existing + len(items) > 10:
        conn.close()
        return jsonify({'success': False, 'error': 'Лимит 10 историй за сутки'}), 429
    c.execute("INSERT INTO stories (author_user_id, author_login, expires_at) VALUES (?, ?, datetime('now', '+24 hours'))", (user['user_id'], user['login']))
    story_id = c.lastrowid
    item_ids = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        c.execute(
            "INSERT INTO story_items (story_id, author_user_id, author_login, ordinal, file_id, media_type, duration_ms, width, height, meta_ct, nonce_meta, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now', '+24 hours'))",
            (story_id, user['user_id'], user['login'], i, it.get('file_id'),
             (it.get('media_type') or 'image')[:16], int(it.get('duration_ms') or 0),
             int(it.get('width') or 0), int(it.get('height') or 0),
             it.get('meta_ct'), it.get('nonce_meta')))
        item_ids.append(c.lastrowid)
        if it.get('file_id'):
            db.mark_file_referenced(c, it.get('file_id'), ())
    for k in (keys if isinstance(keys, list) else []):
        if not isinstance(k, dict):
            continue
        rid = k.get('recipient_user_id')
        wk = k.get('wrapped_key')
        if rid and isinstance(wk, str) and len(wk) <= 512:
            c.execute("INSERT OR REPLACE INTO story_keys (story_id, recipient_user_id, wrapped_key) VALUES (?, ?, ?)", (story_id, int(rid), wk))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'story_id': story_id, 'item_ids': item_ids})


@bp.route('/api/stories_feed', methods=['POST'])
@rate_limit
@login_required
def stories_feed(user, data):
    uid = user['user_id']
    conn = db.get_connection()
    c = conn.cursor()
    c.execute(
        "SELECT si.author_user_id AS aid, si.author_login AS alogin, si.id AS iid, si.media_type AS mt, si.ordinal AS ord, "
        "(SELECT COUNT(*) FROM story_views v WHERE v.item_id = si.id AND v.viewer_user_id = ?) AS seen "
        "FROM story_items si JOIN story_keys sk ON sk.story_id = si.story_id AND sk.recipient_user_id = ? "
        "WHERE si.active = 1 AND si.expires_at > datetime('now') "
        "ORDER BY si.author_user_id, si.ordinal, si.id",
        (uid, uid))
    authors = {}
    for r in c.fetchall():
        aid = r['aid']
        if aid not in authors:
            authors[aid] = {'author_user_id': aid, 'author_login': r['alogin'], 'items': [], 'unseen': 0, 'is_me': aid == uid, '_maxid': 0}
        g = authors[aid]
        g['items'].append({'item_id': r['iid'], 'media_type': r['mt'], 'seen': bool(r['seen'])})
        g['_maxid'] = max(g['_maxid'], r['iid'])
        if not r['seen']:
            g['unseen'] += 1
    conn.close()
    feed = sorted(authors.values(), key=lambda g: g['_maxid'])
    for g in feed:
        del g['_maxid']
    return jsonify({'success': True, 'feed': feed, 'me': uid})


@bp.route('/api/story_open', methods=['POST'])
@rate_limit
@login_required
def story_open(user, data):
    uid = user['user_id']
    author_id = data.get('author_user_id')
    if not author_id:
        return jsonify({'success': False, 'error': 'Не указан автор'}), 400
    conn = db.get_connection()
    c = conn.cursor()
    c.execute(
        "SELECT si.id AS iid, si.story_id AS sid, si.file_id AS fid, si.media_type AS mt, si.duration_ms AS dur, "
        "si.width AS w, si.height AS h, si.meta_ct AS meta, si.nonce_meta AS nmeta, si.created_at AS ca, sk.wrapped_key AS wk, "
        "(SELECT COUNT(*) FROM story_views v WHERE v.item_id = si.id AND v.viewer_user_id = ?) AS seen, "
        "(SELECT COUNT(*) FROM story_likes l WHERE l.item_id = si.id AND l.user_id = ?) AS liked, "
        "(SELECT COUNT(*) FROM story_likes l WHERE l.item_id = si.id) AS likes, "
        "(SELECT COUNT(*) FROM story_views v WHERE v.item_id = si.id) AS views, "
        "(SELECT COUNT(*) FROM story_comments cm WHERE cm.item_id = si.id) AS comments "
        "FROM story_items si JOIN story_keys sk ON sk.story_id = si.story_id AND sk.recipient_user_id = ? "
        "WHERE si.author_user_id = ? AND si.active = 1 AND si.expires_at > datetime('now') "
        "ORDER BY si.ordinal, si.id",
        (uid, uid, uid, int(author_id)))
    items = []
    for r in c.fetchall():
        items.append({
            'item_id': r['iid'], 'story_id': r['sid'], 'file_id': r['fid'], 'media_type': r['mt'],
            'duration_ms': r['dur'], 'width': r['w'], 'height': r['h'], 'meta_ct': r['meta'],
            'nonce_meta': r['nmeta'], 'created_at': r['ca'], 'wrapped_key': r['wk'],
            'seen': bool(r['seen']), 'liked': bool(r['liked']),
            'likes': r['likes'], 'views': r['views'], 'comments': r['comments'],
            'is_author': int(author_id) == uid,
        })
    conn.close()
    if not items:
        return jsonify({'success': False, 'error': 'Нет активных историй'}), 404
    return jsonify({'success': True, 'items': items})


@bp.route('/api/story_add_keys', methods=['POST'])
@rate_limit
@login_required
def story_add_keys(user, data):
    story_id = data.get('story_id')
    keys = data.get('keys') or []
    if not story_id:
        return jsonify({'success': False, 'error': 'Нет story_id'}), 400
    conn = db.get_connection()
    c = conn.cursor()
    c.execute("SELECT author_user_id FROM stories WHERE id = ?", (int(story_id),))
    row = c.fetchone()
    if not row or row['author_user_id'] != user['user_id']:
        conn.close()
        return jsonify({'success': False, 'error': 'Только автор'}), 403
    for k in (keys if isinstance(keys, list) else []):
        if not isinstance(k, dict):
            continue
        rid = k.get('recipient_user_id')
        wk = k.get('wrapped_key')
        if rid and isinstance(wk, str) and len(wk) <= 512:
            c.execute("INSERT OR REPLACE INTO story_keys (story_id, recipient_user_id, wrapped_key) VALUES (?, ?, ?)", (int(story_id), int(rid), wk))
    conn.commit()
    conn.close()
    return jsonify({'success': True})


def _interaction_item(conn, user_id, value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        item_id = int(value)
    except (TypeError, ValueError):
        return None
    if not 0 < item_id < 2**63:
        return None
    return conn.execute("SELECT si.id FROM story_items si WHERE si.id = ? AND si.active = 1 AND si.expires_at > datetime('now') AND (si.author_user_id = ? OR EXISTS (SELECT 1 FROM story_keys sk WHERE sk.story_id = si.story_id AND sk.recipient_user_id = ?))", (item_id, user_id, user_id)).fetchone()


@bp.route('/api/story_view', methods=['POST'])
@rate_limit
@login_required
def story_view(user, data):
    conn = db.get_fast_connection()
    try:
        item = _interaction_item(conn, user['user_id'], data.get('item_id'))
        if not item:
            return jsonify({'success': False, 'error': 'История недоступна'}), 404
        conn.execute('INSERT OR IGNORE INTO story_views (item_id, viewer_user_id) VALUES (?, ?)', (item['id'], user['user_id']))
        conn.commit()
        return jsonify({'success': True})
    finally:
        conn.close()


@bp.route('/api/story_like', methods=['POST'])
@rate_limit
@login_required
def story_like(user, data):
    like = data.get('like', True)
    if not isinstance(like, bool):
        return jsonify({'success': False, 'error': 'Неверная отметка'}), 400
    conn = db.get_fast_connection()
    try:
        item = _interaction_item(conn, user['user_id'], data.get('item_id'))
        if not item:
            return jsonify({'success': False, 'error': 'История недоступна'}), 404
        if like:
            conn.execute('INSERT OR IGNORE INTO story_likes (item_id, user_id) VALUES (?, ?)', (item['id'], user['user_id']))
        else:
            conn.execute('DELETE FROM story_likes WHERE item_id = ? AND user_id = ?', (item['id'], user['user_id']))
        conn.commit()
        return jsonify({'success': True, 'liked': like})
    finally:
        conn.close()


@bp.route('/api/story_comment', methods=['POST'])
@rate_limit
@login_required
def story_comment(user, data):
    text = data.get('text')
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        return jsonify({'success': False, 'error': 'Комментарий должен содержать от 1 до 2000 символов'}), 400
    conn = db.get_connection()
    try:
        item = _interaction_item(conn, user['user_id'], data.get('item_id'))
        if not item:
            return jsonify({'success': False, 'error': 'История недоступна'}), 404
        conn.execute('INSERT INTO story_comments (item_id, user_id, login, text) VALUES (?, ?, ?, ?)', (item['id'], user['user_id'], user['login'], text.strip()))
        conn.commit()
        return jsonify({'success': True})
    finally:
        conn.close()


@bp.route('/api/story_comments_get', methods=['POST'])
@rate_limit
@login_required
def story_comments_get(user, data):
    item_id = data.get('item_id')
    if not item_id:
        return jsonify({'success': False, 'error': 'Нет item_id'}), 400
    conn = db.get_connection()
    c = conn.cursor()
    c.execute("SELECT author_user_id FROM story_items WHERE id = ?", (int(item_id),))
    row = c.fetchone()
    if not row or row['author_user_id'] != user['user_id']:
        conn.close()
        return jsonify({'success': False, 'error': 'Только автор'}), 403
    c.execute("SELECT login, text, created_at FROM story_comments WHERE item_id = ? ORDER BY id", (int(item_id),))
    comments = [{'login': r['login'], 'text': r['text'], 'created_at': r['created_at']} for r in c.fetchall()]
    conn.close()
    return jsonify({'success': True, 'comments': comments})


@bp.route('/api/my_stories', methods=['POST'])
@rate_limit
@login_required
def my_stories(user, data):
    uid = user['user_id']
    conn = db.get_connection()
    c = conn.cursor()
    c.execute(
        "SELECT si.id AS iid, si.story_id AS sid, si.file_id AS fid, si.media_type AS mt, si.duration_ms AS dur, "
        "si.width AS w, si.height AS h, si.meta_ct AS meta, si.nonce_meta AS nmeta, si.created_at AS ca, si.expires_at AS ea, si.active AS act, sk.wrapped_key AS wk, "
        "(SELECT COUNT(*) FROM story_views v WHERE v.item_id = si.id) AS views, "
        "(SELECT COUNT(*) FROM story_likes l WHERE l.item_id = si.id) AS likes, "
        "(SELECT COUNT(*) FROM story_comments cm WHERE cm.item_id = si.id) AS comments "
        "FROM story_items si JOIN story_keys sk ON sk.story_id = si.story_id AND sk.recipient_user_id = ? "
        "WHERE si.author_user_id = ? ORDER BY si.id DESC LIMIT 500",
        (uid, uid))
    items = [{'item_id': r['iid'], 'story_id': r['sid'], 'file_id': r['fid'], 'media_type': r['mt'],
              'duration_ms': r['dur'], 'width': r['w'], 'height': r['h'], 'meta_ct': r['meta'], 'nonce_meta': r['nmeta'],
              'created_at': r['ca'], 'expires_at': r['ea'], 'active': bool(r['act']), 'wrapped_key': r['wk'],
              'views': r['views'], 'likes': r['likes'], 'comments': r['comments']} for r in c.fetchall()]
    conn.close()
    return jsonify({'success': True, 'items': items})
