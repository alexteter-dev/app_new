from flask import Blueprint, jsonify

from server.common import login_required, rate_limit
from server.config import METRICS_TOKEN
from server.db import db
from server.search import find, topics as topic_tree
from server.search.rank import Picker, feed_page, feed_snapshot

bp = Blueprint('search', __name__)


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@bp.route('/api/topics_list', methods=['POST'])
@rate_limit
@login_required
def topics_list(user, data):
    rows = db.topics_all()
    tree = []
    index = {}
    for row in rows:
        item = {'slug': row['slug'], 'title': row['title'], 'subs': []}
        index[row['slug']] = item
        if not row.get('parent'):
            tree.append(item)
    for row in rows:
        if row.get('parent') and row['parent'] in index:
            index[row['parent']]['subs'].append(index[row['slug']])
    prefs = db.prefs(user['user_id'])
    return jsonify({'success': True, 'topics': tree, 'picked': prefs.get('picked_topics') or []})


@bp.route('/api/rec_prefs', methods=['POST'])
@rate_limit
@login_required
def rec_prefs(user, data):
    fields = {}
    for key in ('watch_history', 'search_history', 'interests', 'hide_ai'):
        if key in data:
            fields[key] = bool(data[key])
    if isinstance(data.get('picked_topics'), list):
        known = {t['slug'] for t in db.topics_all()}
        fields['picked_topics'] = [str(s) for s in data['picked_topics'] if str(s) in known][:12]
    if isinstance(data.get('langs'), list):
        fields['langs'] = [str(x)[:8] for x in data['langs']][:6]
    if fields:
        db.prefs_set(user['user_id'], fields)
    if data.get('reset_interests'):
        db.interests_reset(user['user_id'])
    if data.get('clear_search_history'):
        db.query_history_clear(user['user_id'])
    out = db.prefs(user['user_id'])
    interests = db.interests(user['user_id'])
    picker_topics = sorted(interests.items(), key=lambda kv: -float(kv[1].get('weight') or 0))[:6]
    out['top_topics'] = [{'slug': s, 'title': topic_tree.title_of(s)} for s, _ in picker_topics]
    return jsonify({'success': True, 'prefs': out})


def _stage(counted):
    if counted < 3:
        return 'cold', 'Мы вас ещё не знаем: лента общая, с долей разных тем'
    if counted < 10:
        return 'learning', 'Учимся: %d из 10 досмотренных роликов, лента начинает подстраиваться' % counted
    return 'tuned', 'Лента подстроена под вас: учитываем досмотры, пролистывания, лайки и комментарии'


@bp.route('/api/rec_profile', methods=['POST'])
@rate_limit
@login_required
def rec_profile(user, data):
    prof = db.rec_profile(user['user_id'])
    interests = db.interests(user['user_id'])
    prefs = db.prefs(user['user_id'])
    total = sum(max(0.0, float(v.get('weight') or 0)) for v in interests.values()) or 1.0
    rows = []
    for slug in set(prof['topics']) | set(interests):
        st = prof['topics'].get(slug) or {}
        it = interests.get(slug) or {}
        rows.append({
            'slug': slug, 'title': topic_tree.title_of(slug),
            'weight': round(max(0.0, float(it.get('weight') or 0)) / total, 3),
            'level': it.get('level'), 'level_done': it.get('done') or 0,
            'opens': st.get('opens', 0), 'counted': st.get('counted', 0), 'skips': st.get('skips', 0),
            'share': round(float(st['share']), 3) if st.get('share') is not None else None,
            'watched_min': round((st.get('watched_ms') or 0) / 60000.0, 1),
            'likes': st.get('likes', 0), 'dislikes': st.get('dislikes', 0),
            'comments': st.get('comments', 0), 'hidden': st.get('hidden', 0),
        })
    rows.sort(key=lambda r: (-r['weight'], -r['opens']))
    stage, note = _stage(prof['counted'])
    recent = []
    for r in prof['recent']:
        recent.append({'video_id': r['video_id'], 'title': r.get('title') or '', 'is_short': bool(r.get('is_short')),
                       'topic': topic_tree.title_of(r.get('topic') or 'prochee'),
                       'share': round(float(r.get('share') or 0), 3), 'skipped': bool(r.get('skipped')),
                       'counted': bool(r.get('counted')), 'at': r.get('created_ms')})
    return jsonify({'success': True, 'stage': stage, 'note': note, 'counted': prof['counted'],
                    'topics': rows, 'recent': recent, 'prefs': prefs})


@bp.route('/api/search_suggest', methods=['POST'])
@rate_limit
@login_required
def search_suggest(user, data):
    return jsonify(dict({'success': True}, **find.suggest(user, data.get('query'))))


@bp.route('/api/search_history_clear', methods=['POST'])
@rate_limit
@login_required
def search_history_clear(user, data):
    db.query_history_clear(user['user_id'], data.get('query'))
    return jsonify({'success': True})


@bp.route('/api/search_pick', methods=['POST'])
@rate_limit
@login_required
def search_pick(user, data):
    prefs = db.prefs(user['user_id'])
    if not prefs.get('search_history', 1):
        return jsonify({'success': True, 'skipped': True})
    query = str(data.get('query') or '')
    norm = find.prepare(query, 'channel')['norm']
    channel_id = as_int(data.get('channel_id'))
    kind = str(data.get('kind') or 'open')
    weight = {'open': 1.0, 'subscribe': 3.0, 'bounce': -1.0}.get(kind, 0.0)
    if not norm or not channel_id or not weight:
        return jsonify({'success': False, 'error': 'Мало полей'}), 400
    db.query_pick(user['user_id'], norm, channel_id, weight)
    return jsonify({'success': True})


@bp.route('/api/rec_report', methods=['POST'])
@rate_limit
@login_required
def rec_report(user, data):
    token = str(data.get('token') or '')
    if not METRICS_TOKEN or token != METRICS_TOKEN:
        return jsonify({'success': False, 'error': 'Нет доступа'}), 404
    return jsonify({'success': True, 'counters': db.counters(as_int(data.get('days'), 2))})
