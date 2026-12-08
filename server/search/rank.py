import math
import random
import secrets
import time

from server.config import (REC_EXPLORE_SHARE, REC_FEED_SNAPSHOT_MS, REC_LEVEL_CUTOFF,
                           REC_NEW_VIEWER_EXPLORE, REC_OLD_PER_CARDS, REC_SOURCE_QUOTAS)
from server.db import db
from server.search import topics as topic_tree

LEVEL_UNKNOWN = 3.0
LEVEL_UNKNOWN_FLOOR = 2.2
MIN_DONE_FOR_LEVEL = 5


def now_ms():
    return int(time.time() * 1000)


def smooth(hits, total):
    return (float(hits) + 1.0) / (float(total) + 20.0)


def viewer_levels(interests):
    out = {}
    for slug, row in (interests or {}).items():
        if row.get('level') is not None and int(row.get('done') or 0) >= MIN_DONE_FOR_LEVEL:
            out[slug] = float(row['level'])
    return out


def viewer_topics(interests, limit=6):
    ranked = sorted((interests or {}).items(), key=lambda kv: -float(kv[1].get('weight') or 0))
    return [slug for slug, _ in ranked[:limit]]


def topic_taste(profile, interests):
    raw, avert = {}, {}
    for slug in set(profile or {}) | set(interests or {}):
        st = (profile or {}).get(slug) or {}
        weight = max(0.0, float(((interests or {}).get(slug) or {}).get('weight') or 0))
        raw[slug] = weight + 0.5 * st.get('likes', 0) + 0.7 * st.get('comments', 0)
        bad = st.get('skips', 0) + 2 * st.get('dislikes', 0) + 3 * st.get('hidden', 0)
        good = st.get('counted', 0) + st.get('likes', 0)
        avert[slug] = max(0.0, min(1.0, (bad - 0.5 * good) / 6.0))
    top = max(raw.values() or [0.0])
    aff = {slug: (value / top if top > 0 else 0.0) for slug, value in raw.items()}
    return aff, avert


def level_gap(video_level, topic, levels):
    if topic not in levels:
        return None
    return float(video_level if video_level is not None else 2.7) - levels[topic]


def level_penalty(gap):
    if gap is None:
        return 0.0
    if gap >= 0.7:
        return -0.15
    if gap >= -0.3:
        return 0.0
    return 0.5 * abs(gap)


def freshness(created_ms, evergreen):
    age_days = max(0.0, (now_ms() - int(created_ms or 0)) / 86400000.0)
    value = 0.35 * math.exp(-age_days / 10.0)
    floor = 0.35 if evergreen else 0.10
    return max(value * 1.0, floor * 0.35)


class Picker:
    def __init__(self, user, kind='long', place='feed', exclude=None, relaxed=False):
        self.client_ex = set(int(x) for x in (exclude or ()) if str(x).isdigit())
        self.relaxed = relaxed
        self.user = user
        self.uid = user['user_id']
        self.kind = kind
        self.place = place
        self.prefs = db.prefs(self.uid)
        self.use_interests = bool(self.prefs.get('interests', 1))
        self.interests = db.interests(self.uid) if self.use_interests else {}
        self.levels = viewer_levels(self.interests) if self.use_interests else {}
        self.topics = viewer_topics(self.interests) if self.use_interests else []
        self.aff, self.avert = {}, {}
        if self.use_interests:
            profile = db.rec_profile(self.uid, recent=0)['topics']
            self.aff, self.avert = topic_taste(profile, self.interests)
            liked = viewer_topics(self.interests, 10)
            self.topics = [t for t in liked if self.avert.get(t, 0.0) < 0.6][:6]
        if not self.topics:
            self.topics = list(self.prefs.get('picked_topics') or [])
        self.hide_ai = bool(self.prefs.get('hide_ai', 0))
        self.negatives = db.negatives(self.uid)
        self.subs = {c['id'] for c in db.channels_of_user(self.uid)}
        self.seen = db.watched_ids(self.uid)
        self.ignored = db.shown_not_opened(self.uid)
        self.explore_share = REC_EXPLORE_SHARE
        if len(self.interests) == 0:
            self.explore_share = REC_NEW_VIEWER_EXPLORE

    def excluded(self):
        out = set(self.negatives['videos']) | set(self.negatives.get('soft') or ())
        out |= self.client_ex
        if self.relaxed:
            return out
        out |= self.seen
        out |= self.ignored
        return out

    def level_ok(self, video_level, topic):
        gap = level_gap(video_level, topic, self.levels)
        if gap is None:
            return True
        return gap >= REC_LEVEL_CUTOFF

    def gather(self, limit):
        exclude = self.excluded()
        is_short = True if self.kind == 'short' else False
        pool = {}

        def add(rows, source, quota):
            taken = 0
            for row in rows:
                if taken >= quota:
                    break
                vid = int(row['id'])
                if vid in pool:
                    pool[vid]['sources'].add(source)
                    pool[vid]['boost'] += float(row.get('boost') or 0)
                    continue
                pool[vid] = {'id': vid, 'source': source, 'sources': {source},
                             'boost': float(row.get('boost') or 0)}
                taken += 1

        recent = []
        if self.use_interests:
            recent = [r['video_id'] for r in db.watch_history(self.uid, None, 10)]
        if recent:
            neighbours = db.cowatch_neighbours(recent)
            rows = [{'id': vid, 'boost': strength} for vid, strength in
                    sorted(neighbours.items(), key=lambda kv: -kv[1]) if vid not in exclude]
            add(rows, 'cowatch', REC_SOURCE_QUOTAS['cowatch'])

        if self.subs:
            add(db.candidates_from_channels(self.subs, limit=REC_SOURCE_QUOTAS['subs'] * 2,
                                            exclude_ids=exclude, is_short=is_short),
                'subs', REC_SOURCE_QUOTAS['subs'])

        if self.topics:
            near = []
            for slug in self.topics[:3]:
                near.extend(topic_tree.neighbours(slug))
            add(db.candidates_by_topic(self.topics, exclude, self.prefs.get('langs'), fresh_days=7,
                                       limit=REC_SOURCE_QUOTAS['fresh'] * 2, is_short=is_short),
                'fresh', REC_SOURCE_QUOTAS['fresh'])
            add(db.candidates_by_topic(self.topics + near[:4], exclude, self.prefs.get('langs'),
                                       limit=REC_SOURCE_QUOTAS['topic'] * 2, order='ret30',
                                       is_short=is_short),
                'topic', REC_SOURCE_QUOTAS['topic'])
            add(db.candidates_by_topic(self.topics, exclude, self.prefs.get('langs'), min_age_days=90,
                                       limit=REC_SOURCE_QUOTAS['old'] * 2, order='evergreen',
                                       is_short=is_short),
                'old', REC_SOURCE_QUOTAS['old'])

        explore_topics = self.topics or [t['slug'] for t in db.topics_all()[:8]]
        add(db.candidates_by_topic(explore_topics, exclude, self.prefs.get('langs'),
                                   limit=REC_SOURCE_QUOTAS['explore'] * 2, max_impressions=500,
                                   order='ret30', is_short=is_short),
            'explore', REC_SOURCE_QUOTAS['explore'])
        add(db.candidates_by_topic(explore_topics, exclude, self.prefs.get('langs'),
                                   limit=REC_SOURCE_QUOTAS['explore'], new_channel_days=60,
                                   order='ret30', is_short=is_short),
            'explore', REC_SOURCE_QUOTAS['explore'])

        if len(pool) < limit * 3:
            add(db.candidates_popular(self.prefs.get('langs'), days=7,
                                      limit=REC_SOURCE_QUOTAS['popular'], is_short=is_short,
                                      exclude_ids=exclude),
                'popular', REC_SOURCE_QUOTAS['popular'])
        return pool

    def score(self, pool):
        ids = list(pool)
        if not ids:
            return []
        meta = db.video_meta_for_rank(ids)
        aggs = db.agg_rows(ids)
        vtopics = db.video_topics_map(ids)
        limits = db.limits_map('video', ids)
        out = []
        for vid, entry in pool.items():
            info = meta.get(vid)
            if not info:
                continue
            if info['channel_id'] in self.negatives['channels']:
                continue
            if self.hide_ai and int(info.get('ai_made') or 0):
                continue
            if vid in self.negatives['videos'] or vid in (self.negatives.get('soft') or ()):
                continue
            agg = aggs.get(vid) or {}
            topic = agg.get('topic') or (list(vtopics.get(vid, {})) or [topic_tree.OTHER])[0]
            level = agg.get('level')
            if level is None:
                level = 2.7
            if not self.level_ok(level, topic):
                continue
            lim = limits.get(vid)
            stage = int(agg.get('stage') or 1)
            if lim and int(lim.get('block_stage') or 0):
                continue
            if stage == 0 and info['channel_id'] not in self.subs:
                continue
            imps = int(agg.get('impressions') or 0)
            opens = int(agg.get('opens') or 0)
            counted = int(agg.get('views_counted') or 0)
            rel = float(agg.get('rel_ret') or 0)
            if not rel and counted:
                rel = float(agg.get('share_sum') or 0) / max(1, counted)
            ctr = smooth(opens, imps)
            like = smooth(int(agg.get('likes') or 0), counted)
            dislike = smooth(int(agg.get('dislikes') or 0), counted)
            nope = smooth(int(agg.get('not_interested') or 0), imps)
            skip = smooth(int(agg.get('skips') or 0), max(counted, opens))
            subs_after = smooth(int(agg.get('subs_after') or 0), counted)
            gap = level_gap(level, topic, self.levels)
            value = (1.0 * min(2.0, rel)
                     + 0.6 * ctr
                     + 0.5 * like
                     + 0.8 * subs_after
                     - 1.2 * dislike
                     - 2.0 * nope
                     - 0.7 * skip
                     + freshness(info['created_ms'], int(agg.get('evergreen') or 0))
                     - level_penalty(gap))
            liking = self.aff.get(topic, 0.0)
            dislike_topic = self.avert.get(topic, 0.0)
            if dislike_topic >= 0.8 and liking < 0.15 and 'explore' not in entry['sources']:
                continue
            value += 0.9 * liking - 1.2 * dislike_topic
            if self.kind == 'short':
                value *= random.uniform(0.8, 1.2)
            if self.relaxed and vid in self.seen:
                value -= 1.5
            if 'explore' in entry['sources']:
                value += 0.25
            if 'cowatch' in entry['sources']:
                value += min(0.6, entry['boost'] * 0.4)
            if 'subs' in entry['sources']:
                value += 0.3
            if lim:
                value *= float(lim.get('factor') or 1.0)
            out.append({'id': vid, 'score': value, 'channel_id': info['channel_id'], 'topic': topic,
                        'sources': entry['sources'], 'source': entry.get('source') or 'popular',
                        'created_ms': info['created_ms'],
                        'evergreen': int(agg.get('evergreen') or 0), 'level': level, 'stage': stage})
        out.sort(key=lambda x: -x['score'])
        return out

    def diversify(self, ranked, limit):
        picked = []
        tail = []
        head_len = None
        per_channel = {}
        per_topic = {}
        topic_run = []
        explore_run = 0
        old_used = 0
        waiting = list(ranked)
        while waiting and len(picked) < limit:
            chosen = None
            for idx, item in enumerate(waiting):
                pos = len(picked)
                head = pos < 20
                if head and per_channel.get(item['channel_id'], 0) >= 2:
                    continue
                if head and per_topic.get(item['topic'], 0) >= 4:
                    continue
                if len(topic_run) >= 3 and all(t == item['topic'] for t in topic_run[-3:]):
                    continue
                is_old = item['created_ms'] < now_ms() - 90 * 86400000
                if is_old and old_used >= max(1, (pos // REC_OLD_PER_CARDS) + 1):
                    continue
                is_explore = item.get('source') == 'explore'
                if is_explore and explore_run >= 2:
                    continue
                chosen = (idx, item, is_old, is_explore)
                break
            if chosen is None:
                if len(picked) < 20:
                    head_len = len(picked)
                    tail.extend(waiting)
                    break
                item = waiting[0]
                chosen = (0, item, item['created_ms'] < now_ms() - 90 * 86400000,
                          item.get('source') == 'explore')
            idx, item, is_old, is_explore = chosen
            waiting.pop(idx)
            picked.append(item)
            per_channel[item['channel_id']] = per_channel.get(item['channel_id'], 0) + 1
            per_topic[item['topic']] = per_topic.get(item['topic'], 0) + 1
            topic_run.append(item['topic'])
            old_used += 1 if is_old else 0
            explore_run = explore_run + 1 if is_explore else 0
        if head_len is None:
                head_len = min(20, len(picked))
        return picked + tail[:max(0, limit - len(picked))], head_len

    def build(self, limit=20):
        pool = self.gather(limit)
        ranked = self.score(pool)
        return self.diversify(ranked, limit * 3)


def feed_snapshot(user, kind, limit, place='feed', exclude=None):
    picker = Picker(user, kind=kind, place=place, exclude=exclude)
    items, head_len = picker.build(limit)
    if len(items) < limit:
        spare = Picker(user, kind=kind, place=place, exclude=exclude, relaxed=True)
        more, _ = spare.build(limit)
        have = {i['id'] for i in items}
        for item in more:
            if item['id'] not in have:
                items.append(item)
                have.add(item['id'])
        if len(items) < max(4, limit // 2):
            spare = Picker(user, kind=kind, place=place, exclude=None, relaxed=True)
            more, _ = spare.build(limit)
            for item in more:
                if item['id'] not in have:
                    items.append(item)
                    have.add(item['id'])
        head_len = min(head_len or len(items), len(items))
    snap_id = secrets.token_urlsafe(12)
    payload = [{'id': i['id'], 'source': i.get('source') or 'popular', 'topic': i.get('topic')} for i in items]
    db.snapshot_put(snap_id, user['user_id'], kind, {'head': head_len, 'items': payload})
    return snap_id, payload, head_len


WHY = {
    'cowatch': 'Его досматривают те, кто смотрел то же, что и вы',
    'subs': 'Вы подписаны на этот канал',
    'fresh': 'Новое в теме «{t}», которую вы смотрите',
    'topic': 'Вам интересна тема «{t}»{share}',
    'old': 'Проверенный временем ролик в теме «{t}»',
    'explore': 'Пробуем новое: тема «{t}», которую вы почти не смотрели',
    'popular': 'Популярно сейчас',
}


def why_text(source, topic, interests, stats):
    title = topic_tree.title_of(topic) if topic else 'Прочее'
    share = ''
    st = stats.get(topic) if topic else None
    if st and st.get('share') is not None and st.get('counted'):
        share = ', досматриваете в среднем %d%%' % round(float(st['share']) * 100)
    if source in ('topic', 'fresh', 'old') and topic and topic not in interests:
        source = 'explore'
    if source == 'popular' and not interests:
        return 'Пока мы вас не знаем — показываем популярное'
    return WHY.get(source, WHY['popular']).format(t=title, share=share)


def attach_why(user, items, page):
    if not items:
        return
    by_id = {p['id']: p for p in page}
    interests = db.interests(user['user_id'])
    stats = db.rec_profile(user['user_id'], recent=0)['topics']
    for item in items:
        p = by_id.get(item['video_id']) or {}
        item['why'] = why_text(p.get('source') or 'popular', p.get('topic'), interests, stats)
        item['why_source'] = p.get('source') or 'popular'


def feed_page(user, snap_id, offset, limit, kind, exclude=None):
    stored = db.snapshot_get(snap_id, user['user_id'], REC_FEED_SNAPSHOT_MS) if snap_id else None
    head_len = None
    items = None
    if isinstance(stored, dict):
        items = stored.get('items') or []
        head_len = stored.get('head')
    elif isinstance(stored, list):
        items = stored
    if items is None:
        snap_id, items, head_len = feed_snapshot(user, kind, max(limit, 20), exclude=exclude)
        offset = 0
    room = limit
    if head_len is not None and offset < head_len:
        room = min(limit, head_len - offset)
    page = items[offset:offset + room] if room > 0 else []
    nxt = offset + len(page)
    return snap_id, page, nxt < len(items), nxt


def stage_check(video_id):
    agg = db.agg_row(video_id)
    if not agg:
        return None
    row = db.video_row(video_id)
    if not row:
        return None
    stage = int(agg.get('stage') or 1)
    counted = int(agg.get('views_counted') or 0)
    imps = int(agg.get('impressions') or 0)
    rel = float(agg.get('rel_ret') or 0)
    if not rel and counted:
        rel = float(agg.get('share_sum') or 0) / max(1, counted)
    dislikes = int(agg.get('dislikes') or 0)
    channel_median = db.channel_median_rel(row['channel_id'])
    topic = agg.get('topic') or topic_tree.OTHER
    buckets = db.bucket_medians()
    topic_median = 1.0
    bucket = buckets.get((topic, agg.get('dur_bucket'))) or buckets.get((topic, 'all'))
    if bucket and bucket.get('median'):
        topic_median = 1.0
    base = channel_median if channel_median else topic_median
    fresh_channel = channel_median is None
    threshold = 0.9 * base * (0.9 if fresh_channel else 1.0)
    if stage == 1 and imps >= 200 and counted >= 5:
        if rel < 0.6 * base:
            db.stage_set(video_id, 0, 'только подписчикам: удержание %.2f от медианы канала' % (rel / base))
            return 0
        if rel >= threshold and (not counted or dislikes <= counted * 0.05):
            db.stage_set(video_id, 2, 'стадия 2: удержание %.2f от медианы канала' % (rel / base))
            return 2
    if stage == 2 and counted >= 50:
        if rel < 0.6 * base:
            db.stage_set(video_id, 0, 'только подписчикам: удержание %.2f от медианы канала' % (rel / base))
            return 0
        if rel >= base:
            db.stage_set(video_id, 3, 'стадия 3: удержание %.2f от медианы темы' % (rel / base))
            return 3
    if stage == 0 and int(agg.get('stage_ms') or 0) < now_ms() - 14 * 86400000:
        db.stage_set(video_id, 1, 'повторная попытка через 14 дней')
        return 1
    return stage
