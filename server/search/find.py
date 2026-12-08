import math
import secrets
import time

from server.config import REC_QUERY_MIN_ACCOUNTS, REC_SEARCH_SNAPSHOT_MS
from server.db import db
from server.search import topics as topic_tree
from server.search.rank import Picker, level_gap, level_penalty, smooth
from server.search.text import expand, layout_fix, stem, translit, words


def now_ms():
    return int(time.time() * 1000)


def prepare(raw, kind='video', exact=False):
    if exact:
        return expand(raw, correct=False)
    parsed = expand(raw)
    terms = parsed['terms']
    note = parsed['fixed']
    if terms and not any(db.term_exists(kind, t) for t in terms):
        swapped = layout_fix(parsed['raw'])
        if swapped:
            alt = expand(swapped)
            if alt['terms'] and any(db.term_exists(kind, t) for t in alt['terms']):
                alt['fixed'] = swapped
                return alt
        moved = translit(parsed['raw'])
        if moved:
            alt = expand(moved)
            if alt['terms'] and any(db.term_exists(kind, t) for t in alt['terms']):
                alt['fixed'] = moved
                return alt
    fixed_terms = []
    changed = False
    for term in terms:
        if len(term) > 4 and not db.term_exists(kind, term):
            near = db.term_suggest(kind, term, limit=1)
            if near:
                fixed_terms.append(near[0])
                changed = True
                continue
        fixed_terms.append(term)
    if changed:
        parsed = dict(parsed)
        parsed['terms'] = fixed_terms
        parsed['fixed'] = ' '.join(fixed_terms)
    else:
        parsed = dict(parsed)
        parsed['fixed'] = note
    return parsed


def topic_of_query(parsed):
    hit = {}
    for word in parsed.get('words') or []:
        for slug in topic_tree.MARKERS.get(stem(word), ()):
            hit[slug] = hit.get(slug, 0) + 1
    for item in topic_tree.flat():
        title = item['title'].lower()
        if title and title in parsed['norm']:
            hit[item['slug']] = hit.get(item['slug'], 0) + 3
    if not hit:
        return None
    return max(hit.items(), key=lambda kv: kv[1])[0]


def intent_of(parsed, names):
    if names and len(parsed['norm'].split()) < 3:
        return 'имя'
    if parsed.get('topicish') or topic_of_query(parsed):
        return 'тема'
    if parsed['intent'] == 'вопрос':
        return 'вопрос'
    return 'тема'


def search_videos(user, raw, filters=None, sort='match', snap_id=None, offset=0, limit=20):
    filters = filters if isinstance(filters, dict) else {}
    if snap_id:
        items = db.snapshot_get(snap_id, user['user_id'], REC_SEARCH_SNAPSHOT_MS)
        if items is not None:
            page = items[offset:offset + limit]
            return {'snap': snap_id, 'ids': [i['id'] for i in page], 'marks': page,
                    'has_more': offset + len(page) < len(items), 'offset': offset, 'fixed': None,
                    'weak': not items}
    parsed = prepare(raw, 'video', exact=filters.get('exact') is True)
    if not parsed['terms']:
        return {'snap': None, 'ids': [], 'marks': [], 'has_more': False, 'offset': 0,
                'fixed': None, 'weak': True, 'topic': None}
    found = db.terms_lookup('video', parsed['terms'], limit=300)
    ids = list(found)
    meta = db.video_meta_for_rank(ids, public_only=True)
    aggs = db.agg_rows(ids)
    vtopics = db.video_topics_map(ids)
    limits = db.limits_map('video', ids)
    picker = Picker(user, kind='long', place='search')
    best_text = max([v['score'] for v in found.values()] or [1.0])
    rows = []
    for vid, hit in found.items():
        info = meta.get(vid)
        if not info:
            continue
        if info['channel_id'] in picker.negatives['channels'] or vid in picker.negatives['videos']:
            continue
        if picker.hide_ai and int(info.get('ai_made') or 0):
            continue
        if filters.get('short') and not info['is_short']:
            continue
        if filters.get('long') and info['is_short']:
            continue
        if filters.get('channel_id') and int(filters['channel_id']) != info['channel_id']:
            continue
        if filters.get('fresh_days') or filters.get('fresh_hours'):
            try:
                age_ms = int(filters['fresh_hours']) * 3600000 if filters.get('fresh_hours') else int(filters['fresh_days']) * 86400000
                if info['created_ms'] < now_ms() - age_ms:
                    continue
            except (TypeError, ValueError):
                pass
        seconds = (info['duration_ms'] or 0) / 1000.0
        if filters.get('dur') == 'short' and seconds > 240:
            continue
        if filters.get('dur') == 'mid' and not (240 <= seconds <= 1200):
            continue
        if filters.get('dur') == 'long' and seconds < 1200:
            continue
        agg = aggs.get(vid) or {}
        topic = agg.get('topic') or (list(vtopics.get(vid, {})) or [topic_tree.OTHER])[0]
        counted = int(agg.get('views_counted') or 0)
        rel = float(agg.get('rel_ret') or 0)
        if not rel and counted:
            rel = float(agg.get('share_sum') or 0) / max(1, counted)
        text_score = hit['score'] / max(best_text, 0.001)
        gap = level_gap(agg.get('level'), topic, picker.levels)
        personal = 0.0
        if topic in picker.topics:
            personal = 0.5
        value = (1.0 * text_score
                 + 0.5 * min(2.0, rel)
                 + 0.3 * (math.log1p(int(info.get('views') or 0)) / 12.0)
                 + 0.2 * math.exp(-max(0, now_ms() - info['created_ms']) / (10 * 86400000.0))
                 + 0.2 * personal
                 - 0.5 * level_penalty(gap))
        lim = limits.get(vid)
        if lim:
            value *= float(lim.get('factor') or 1.0)
        rows.append({'id': vid, 'score': value, 'created_ms': info['created_ms'],
                     'views': int(info.get('views') or 0), 'topic': topic})
    if sort == 'date':
        rows.sort(key=lambda x: -x['created_ms'])
    elif sort == 'views':
        rows.sort(key=lambda x: -x['views'])
    else:
        rows.sort(key=lambda x: -x['score'])
    marks = []
    for row in rows[:200]:
        entry = {'id': row['id']}
        hit = db.transcript_hit(row['id'], parsed['terms'])
        if hit:
            entry['at_ms'] = hit['at_ms']
            entry['quote'] = hit['text']
        marks.append(entry)
    snap = secrets.token_urlsafe(12)
    db.snapshot_put(snap, user['user_id'], 'search_video', marks)
    page = marks[offset:offset + limit]
    return {'snap': snap, 'ids': [i['id'] for i in page], 'marks': page,
            'has_more': offset + len(page) < len(marks), 'offset': offset,
            'fixed': parsed.get('fixed'), 'weak': len(marks) <= 2, 'topic': topic_of_query(parsed),
            'terms': parsed['terms']}


def collapse(rows, profiles):
    seen_owner = {}
    seen_name = {}
    out = []
    for row in rows:
        owner = row.get('owner_user_id')
        name = (row.get('name') or '').strip().lower()
        key_owner = ('o', owner)
        key_name = ('n', name)
        host = seen_owner.get(key_owner) or seen_name.get(key_name)
        if host is not None:
            host['similar'].append(row['id'])
            continue
        row['similar'] = []
        out.append(row)
        seen_owner[key_owner] = row
        if name:
            seen_name[key_name] = row
    return out


def search_channels(user, raw, chips=None, snap_id=None, offset=0, limit=20, collapse_groups=True, exact=False):
    if snap_id:
        items = db.snapshot_get(snap_id, user['user_id'], REC_SEARCH_SNAPSHOT_MS)
        if items is not None:
            page = items[offset:offset + limit]
            return {'snap': snap_id, 'rows': page, 'has_more': offset + len(page) < len(items),
                    'offset': offset, 'fixed': None, 'weak': not items, 'intent': None}
    parsed = prepare(raw, 'channel', exact=exact)
    if not parsed['terms']:
        return {'snap': None, 'rows': [], 'has_more': False, 'offset': 0, 'fixed': None,
                'weak': True, 'intent': None, 'topic': None}
    found = db.terms_lookup('channel', parsed['terms'], limit=150)
    names = db.channels_by_name(parsed['norm'], list(found), limit=50)
    intent = intent_of(parsed, names)
    query_pick = db.query_channels(parsed['norm'], min_accounts=REC_QUERY_MIN_ACCOUNTS)
    topic = topic_of_query(parsed)
    by_topic = db.channels_by_topic([topic] if topic else [], limit=60) if topic else []
    ids = set(found) | set(names) | set(query_pick) | set(by_topic)
    if chips:
        ids |= set(db.channels_by_topic(list(chips), limit=60))
    rows_meta = db.channel_rows_for_search(ids)
    profiles = db.channel_profile(ids)
    limits = db.limits_map('channel', ids)
    picker = Picker(user, kind='long', place='search')
    best_text = max([v['score'] for v in found.values()] or [1.0])
    max_subs = max([r.get('subscribers') or 0 for r in rows_meta.values()] or [1])
    out = []
    for cid, info in rows_meta.items():
        if not info.get('is_public'):
            continue
        lim = limits.get(cid)
        text_score = (found.get(cid, {}).get('score') or 0) / max(best_text, 0.001)
        name_hit = 1.0 if cid in names else 0.0
        if lim and int(lim.get('block_stage') or 0) and not name_hit:
            continue
        profile = profiles.get(cid) or {}
        topics_map = db.channel_topics_map(cid)
        topic_match = 0.0
        if topic and topic in topics_map:
            topic_match = 1.0
        if chips:
            topic_match = max(topic_match, 1.0 if set(chips) & set(topics_map) else 0.0)
        pick = query_pick.get(cid, 0.0)
        subs = int(info.get('subscribers') or 0)
        posts30 = int(info.get('posts30') or 0)
        if info.get('created_ms', 0) > now_ms() - 86400000 and posts30 == 0:
            continue
        alive = min(1.0, posts30 / 20.0)
        engagement = float(profile.get('engagement') or 0)
        level = float(profile.get('level') or 2.7)
        last_post = int(profile.get('last_post_ms') or info.get('created_ms') or 0)
        personal = 0.0
        if set(topics_map) & set(picker.topics):
            personal = 1.0
        gap = None
        if topic:
            gap = level_gap(level, topic, picker.levels)
        value = (1.0 * (text_score + name_hit * 1.5)
                 + 0.9 * min(1.0, pick / 10.0)
                 + 0.5 * topic_match
                 + 0.35 * (math.log1p(subs) / max(0.001, math.log1p(max_subs)))
                 + 0.3 * alive
                 + 0.3 * min(1.0, engagement)
                 + 0.2 * math.exp(-max(0, now_ms() - last_post) / (14 * 86400000.0))
                 + 0.25 * (level / 5.0)
                 + 0.3 * personal
                 - float(profile.get('stuffing') or 0))
        if lim:
            value *= float(lim.get('factor') or 1.0)
        if intent == 'имя' and name_hit:
            value += 3.0
        out.append({'id': cid, 'score': value, 'name': info.get('name'),
                    'owner_user_id': info.get('owner_user_id'), 'subscribers': subs})
    out.sort(key=lambda x: -x['score'])
    rows = collapse(out, profiles) if collapse_groups else out
    snap = secrets.token_urlsafe(12)
    payload = [{'id': r['id'], 'similar': r.get('similar') or []} for r in rows[:200]]
    db.snapshot_put(snap, user['user_id'], 'search_channel', payload)
    page = payload[offset:offset + limit]
    weak = len(payload) <= 2
    extra = []
    if weak:
        near = []
        if topic:
            near = [topic] + topic_tree.neighbours(topic)
        elif picker.topics:
            near = picker.topics
        if near:
            extra = [c for c in db.channels_by_topic(near, limit=10, exclude=[r['id'] for r in rows])]
    return {'snap': snap, 'rows': page, 'has_more': offset + len(page) < len(payload),
            'offset': offset, 'fixed': parsed.get('fixed'), 'weak': weak, 'intent': intent,
            'topic': topic, 'extra': extra}


def suggest(user, raw):
    text = str(raw or '').strip().lower()
    prefs = db.prefs(user['user_id'])
    if not text:
        history = db.query_history(user['user_id']) if prefs.get('search_history', 1) else []
        return {'history': [h['norm'] for h in history],
                'topics': [{'slug': t['slug'], 'title': t['title']} for t in db.topics_all()
                           if not t.get('parent')][:12],
                'items': []}
    parsed = expand(text)
    items = db.query_popular(parsed['norm'], limit=10, min_accounts=REC_QUERY_MIN_ACCOUNTS)
    found = db.terms_lookup('channel', parsed['terms'], limit=40)
    names = db.channels_by_name(parsed['norm'], list(found), limit=5)
    rows = db.channel_rows_for_search(names)
    for cid in names:
        info = rows.get(cid)
        if info and info.get('name'):
            items.append(info['name'])
    return {'history': [], 'topics': [], 'items': items[:10]}
