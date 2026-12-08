import logging
import time

from server.db import db
from server.search import topics as topic_tree
from server.search.rank import stage_check
from server.search.text import words
from server.db.search import dur_bucket, level_from_percentile

log = logging.getLogger('phantom.recs')


def now_ms():
    return int(time.time() * 1000)


def tidy_title(title):
    text = str(title or '')
    letters = [c for c in text if c.isalpha()]
    caps = sum(1 for c in letters if c.isupper())
    marks = text.count('!')
    emoji = sum(1 for c in text if ord(c) > 0x2100)
    score = 1.0
    if letters and caps > len(letters) * 0.5:
        score -= 0.4
    if marks > 3:
        score -= 0.3
    if emoji > 5:
        score -= 0.3
    return max(0.0, score)


def tech_score(row):
    value = 0.0
    if (row.get('height') or 0) >= 480:
        value += 0.3
    if row.get('cover_file_id'):
        value += 0.2
    if len(str(row.get('description') or '')) > 40:
        value += 0.2
    if (row.get('duration_ms') or 0) > 20000:
        value += 0.1
    value += 0.2 * tidy_title(row.get('title'))
    return min(1.0, value)


def assign_topics(video_id, row, channel_id):
    channel_topics = db.channel_topics_map(channel_id)
    guessed = topic_tree.guess(row.get('title'), row.get('description'),
                               (row.get('transcript') or '')[:1500], channel_topics)
    db.video_topics_set(video_id, guessed)
    return guessed


def topics_for_new(ctx=None):
    db.topics_sync()
    rows = db.videos_for_recalc(limit=400, fresh_days=30)
    touched = 0
    indexed = db.terms_owners('video')
    for row in rows:
        existing = db.video_topics_map([row['id']]).get(row['id'])
        if existing and row['id'] in indexed:
            continue
        full = db.video_row(row['id']) or row
        db.agg_ensure(row['id'], None, row.get('duration_ms') or 0)
        if not existing:
            assign_topics(row['id'], full, row['channel_id'])
        if row['id'] not in indexed:
            db.terms_set('video', row['id'], (
                (full.get('title'), 3.0),
                (full.get('description'), 1.0),
                (full.get('transcript') or '', 0.5),
            ))
        touched += 1
    return {'topics': touched}


def channel_profiles(ctx=None):
    ids = db.channels_needing_profile(limit=30)
    done = 0
    for cid in ids:
        texts = db.channel_texts(cid)
        phrases = db.channel_phrases_build(cid, texts)
        profile = db.channel_profile([cid]).get(cid) or {}
        dropped = set(profile.get('dropped') or [])
        phrases = [p for p in phrases if p not in dropped]
        level = db.channel_video_levels(cid)
        median_rel = db.channel_median_rel(cid)
        rows = db.channel_rows_for_search([cid]).get(cid) or {}
        subs = max(1, int(rows.get('subscribers') or 0))
        posts30 = int(rows.get('posts30') or 0)
        stuffing = 0.0
        desc_words = {w for w in words(rows.get('description') or '')}
        body_words = set()
        for text in texts[2:]:
            body_words |= set(words(text))
        if desc_words:
            missing = len(desc_words - body_words) / float(len(desc_words))
            if missing > 0.2:
                stuffing = 0.5
        name_words = words(rows.get('name') or '')
        topic_titles = {t['title'].lower() for t in db.topics_all()}
        if name_words and len([w for w in name_words if w in topic_titles]) >= 2:
            stuffing = max(stuffing, 0.5)
        db.channel_profile_set(cid, {
            'phrases': phrases,
            'level': level if level is not None else 2.7,
            'alive': min(1.0, posts30 / 20.0),
            'engagement': 0.0,
            'median_rel': median_rel or 0.0,
            'last_post_ms': now_ms() if posts30 else int(rows.get('created_ms') or 0),
            'stuffing': stuffing,
        })
        db.terms_set('channel', cid, (
            (rows.get('name'), 4.0),
            (rows.get('username'), 4.0),
            (rows.get('description'), 2.0),
            (' '.join(phrases), 0.8),
            (' '.join(texts[2:40]), 0.8),
        ))
        auto = topic_tree.guess(rows.get('name'), rows.get('description'), ' '.join(phrases))
        db.channel_topics_set(cid, auto, manual=False)
        done += 1
    return {'profiles': done}


def hot(ctx=None):
    rows = db.videos_for_recalc(limit=300, fresh_days=7)
    for row in rows:
        agg = db.agg_row(row['id'])
        if not agg:
            db.agg_ensure(row['id'], None, row.get('duration_ms') or 0)
            continue
        stats = db.watch_stats_for_video(row['id'], days=7)
        if stats['n']:
            db.agg_set(row['id'], {'ret30': stats['ret30']})
        stage_check(row['id'])
        spike = db.watch_spike(row['id'])
        channel_median = db.channel_median_rel(row['channel_id']) or 0
        if spike > 20 and channel_median < 2:
            db.limit_set('video', row['id'], 'всплеск просмотров, проверяется', 0.4, 1,
                         now_ms() + 14 * 86400000)
            db.counter_bump('limits_spike')
    return {'hot': len(rows)}


def medians(ctx=None):
    rows = db.videos_for_recalc(limit=4000)
    groups = {}
    for row in rows:
        agg = db.agg_row(row['id']) or {}
        counted = int(agg.get('views_counted') or 0)
        if not counted:
            continue
        share = float(agg.get('share_sum') or 0) / counted
        topic = agg.get('topic') or topic_tree.OTHER
        bucket = agg.get('dur_bucket') or dur_bucket(row.get('duration_ms') or 0)
        groups.setdefault((topic, bucket), []).append(share)
        groups.setdefault((topic, 'all'), []).append(share)
        groups.setdefault(('all', 'all'), []).append(share)
    for (topic, bucket), vals in groups.items():
        vals.sort()
        median = vals[len(vals) // 2]
        db.bucket_median_set(topic, bucket, median, len(vals))
    return {'buckets': len(groups)}


def levels(ctx=None):
    buckets = db.bucket_medians()
    rows = db.videos_for_recalc(limit=4000)
    by_topic = {}
    scored = []
    for row in rows:
        agg = db.agg_row(row['id']) or {}
        counted = int(agg.get('views_counted') or 0)
        topic = agg.get('topic') or topic_tree.OTHER
        bucket = agg.get('dur_bucket') or dur_bucket(row.get('duration_ms') or 0)
        base = (buckets.get((topic, bucket)) or buckets.get((topic, 'all'))
                or buckets.get(('all', 'all')) or {'median': 0.3})
        median = max(0.05, float(base.get('median') or 0.3))
        share = (float(agg.get('share_sum') or 0) / counted) if counted else 0.0
        rel = share / median if counted else 0.0
        imps = max(1, int(agg.get('impressions') or 0))
        value = (0.30 * min(2.0, rel)
                 + 0.15 * float(agg.get('ret30') or 0)
                 + 0.10 * (int(agg.get('likes') or 0) / float(max(1, counted)))
                 - 0.10 * (int(agg.get('dislikes') or 0) / float(max(1, counted)))
                 - 0.10 * (int(agg.get('not_interested') or 0) / float(imps))
                 + 0.05 * tech_score(row))
        watchers = db.watcher_levels(row['id'])
        if watchers is not None:
            value += 0.10 * (watchers / 5.0)
        db.agg_set(row['id'], {'rel_ret': rel})
        scored.append({'id': row['id'], 'topic': topic, 'value': value, 'counted': counted,
                       'channel_id': row['channel_id'], 'created_ms': row['created_ms']})
        by_topic.setdefault(topic, []).append(value)
    for topic in by_topic:
        by_topic[topic].sort()
    for item in scored:
        arr = by_topic.get(item['topic']) or [0]
        pos = sum(1 for v in arr if v < item['value'])
        pct = pos / float(max(1, len(arr)))
        if item['counted'] >= 50:
            level = level_from_percentile(pct)
            db.agg_set(item['id'], {'level': level, 'level_fixed': 1})
        else:
            channel_level = db.channel_video_levels(item['channel_id'])
            base = (channel_level if channel_level is not None else 3.0) - 0.3
            db.agg_set(item['id'], {'level': max(1.0, min(5.0, base)), 'level_fixed': 0})
    return {'levels': len(scored)}


def evergreen(ctx=None):
    rows = db.videos_for_recalc(limit=3000)
    marked = 0
    buckets = db.bucket_medians()
    for row in rows:
        age = now_ms() - int(row['created_ms'] or 0)
        if age < 60 * 86400000:
            continue
        agg = db.agg_row(row['id']) or {}
        topic = agg.get('topic') or topic_tree.OTHER
        base = (buckets.get((topic, 'all')) or buckets.get(('all', 'all')) or {'median': 0.3})
        late = db.watch_stats_for_video(row['id'], days=90)
        early = float(agg.get('early_rel') or 0)
        rel_late = late['share'] / max(0.05, float(base.get('median') or 0.3)) if late['n'] else 0.0
        stable = (rel_late / early) if early else 1.0
        good = stable >= 0.85 and rel_late >= 1.0
        db.agg_set(row['id'], {'evergreen': 1 if good else 0})
        marked += 1 if good else 0
    return {'evergreen': marked}


def early_snapshot(ctx=None):
    rows = db.videos_for_recalc(limit=600, fresh_days=31)
    for row in rows:
        age = now_ms() - int(row['created_ms'] or 0)
        if age < 29 * 86400000 or age > 31 * 86400000:
            continue
        agg = db.agg_row(row['id']) or {}
        if float(agg.get('early_rel') or 0):
            continue
        db.agg_set(row['id'], {'early_rel': float(agg.get('rel_ret') or 0)})
    return {'early': len(rows)}


def guarantee(ctx=None):
    rows = db.videos_for_recalc(limit=300, fresh_days=4)
    boosted = 0
    for row in rows:
        agg = db.agg_row(row['id']) or {}
        imps = int(agg.get('impressions') or 0)
        age = now_ms() - int(row['created_ms'] or 0)
        if age > 72 * 3600000 or imps >= 200:
            continue
        if db.limits_map('video', [row['id']]).get(row['id']):
            continue
        db.counter_bump('guaranteed_pending')
        boosted += 1
    counters = db.counters(1)
    day = time.strftime('%Y-%m-%d', time.gmtime())
    today = counters.get(day) or {}
    total = float(today.get('impressions') or 0)
    explore = float(today.get('impressions_explore') or 0)
    if total > 500 and explore / total < 0.10:
        db.counter_bump('explore_boost')
    return {'guaranteed': boosted}


def cowatch(ctx=None):
    return {'pairs': db.cowatch_rebuild()}


def cleanup(ctx=None):
    gone = db.search_retention_cleanup()
    gone += db.snapshots_prune(3600000)
    return {'cleaned': gone}


def nightly(ctx=None):
    out = {}
    out.update(topics_for_new(ctx))
    out.update(channel_profiles(ctx))
    out.update(medians(ctx))
    out.update(levels(ctx))
    out.update(early_snapshot(ctx))
    out.update(evergreen(ctx))
    out.update(cowatch(ctx))
    out.update(cleanup(ctx))
    return out
