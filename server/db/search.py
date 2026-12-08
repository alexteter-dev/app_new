import json
import time

from server.search import topics as topic_tree
from server.search.text import index_terms, key_phrases, stem, trigrams, words

DUR_BUCKETS = (('lt1', 60), ('m1_4', 240), ('m4_10', 600), ('m10_20', 1200), ('m20_60', 3600),
               ('gt60', None))


def now_ms():
    return int(time.time() * 1000)


def dur_bucket(duration_ms):
    seconds = max(0, int(duration_ms or 0)) / 1000.0
    for name, top in DUR_BUCKETS:
        if top is None or seconds <= top:
            return name
    return 'gt60'


def level_from_percentile(pct):
    if pct < 0.20:
        return 1.0
    if pct < 0.40:
        return 2.0
    if pct < 0.65:
        return 3.0
    if pct < 0.85:
        return 4.0
    return 5.0


class SearchDb:
    def topics_sync(self):
        rows = topic_tree.flat()
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            for item in rows:
                cur.execute('INSERT INTO topics (slug, parent, title, markers) VALUES (?, ?, ?, ?) '
                            'ON CONFLICT(slug) DO UPDATE SET parent = excluded.parent, '
                            'title = excluded.title, markers = excluded.markers',
                            (item['slug'], item['parent'], item['title'], json.dumps(item['markers'])))
            conn.commit()
            return len(rows)
        finally:
            conn.close()

    def topics_all(self):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT slug, parent, title FROM topics ORDER BY parent IS NOT NULL, slug')
            out = [dict(r) for r in cur.fetchall()]
            if not out:
                return [{'slug': i['slug'], 'parent': i['parent'], 'title': i['title']}
                        for i in topic_tree.flat()]
            return out
        finally:
            conn.close()

    def video_topics_set(self, video_id, pairs):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('DELETE FROM video_topics WHERE video_id = ?', (int(video_id),))
            for slug, weight in pairs:
                cur.execute('INSERT OR REPLACE INTO video_topics (video_id, topic, weight) VALUES (?, ?, ?)',
                            (int(video_id), str(slug), float(weight)))
            main = pairs[0][0] if pairs else topic_tree.OTHER
            cur.execute('UPDATE video_agg SET topic = ? WHERE video_id = ?', (main, int(video_id)))
            conn.commit()
            return main
        finally:
            conn.close()

    def video_topics_map(self, video_ids):
        ids = [int(x) for x in video_ids if x]
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT video_id, topic, weight FROM video_topics WHERE video_id IN (%s)'
                        % ','.join('?' * len(ids)), ids)
            out = {}
            for r in cur.fetchall():
                out.setdefault(r['video_id'], {})[r['topic']] = r['weight']
            return out
        finally:
            conn.close()

    def channel_topics_set(self, channel_id, pairs, manual=False):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            if manual:
                cur.execute('DELETE FROM channel_topic_weights WHERE channel_id = ? AND manual = 1',
                            (int(channel_id),))
            else:
                cur.execute('DELETE FROM channel_topic_weights WHERE channel_id = ? AND manual = 0',
                            (int(channel_id),))
            for slug, weight in pairs:
                cur.execute('INSERT OR REPLACE INTO channel_topic_weights (channel_id, topic, weight, manual) '
                            'VALUES (?, ?, ?, ?)',
                            (int(channel_id), str(slug), float(weight), 1 if manual else 0))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_topics_map(self, channel_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT topic, weight, manual FROM channel_topic_weights WHERE channel_id = ?',
                        (int(channel_id),))
            out = {}
            for r in cur.fetchall():
                weight = float(r['weight']) * (3.0 if r['manual'] else 1.0)
                out[r['topic']] = max(out.get(r['topic'], 0.0), weight)
            return out
        finally:
            conn.close()

    def agg_ensure(self, video_id, topic=None, duration_ms=0, level=None):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('INSERT INTO video_agg (video_id, topic, dur_bucket, level, stage, stage_ms, updated_ms) '
                        'VALUES (?, ?, ?, ?, 1, ?, ?) ON CONFLICT(video_id) DO UPDATE SET '
                        'topic = COALESCE(excluded.topic, video_agg.topic), '
                        'dur_bucket = excluded.dur_bucket, updated_ms = excluded.updated_ms',
                        (int(video_id), topic, dur_bucket(duration_ms),
                         float(level if level is not None else 2.7), now_ms(), now_ms()))
            conn.commit()
            return True
        finally:
            conn.close()

    def agg_rows(self, video_ids):
        ids = [int(x) for x in video_ids if x]
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT * FROM video_agg WHERE video_id IN (%s)' % ','.join('?' * len(ids)), ids)
            return {r['video_id']: dict(r) for r in cur.fetchall()}
        finally:
            conn.close()

    def agg_row(self, video_id):
        return self.agg_rows([video_id]).get(int(video_id))

    def impressions_add(self, user_id, video_ids, place, source=None, subscriber_of=None):
        ids = [int(x) for x in video_ids if x]
        if not ids:
            return 0
        subs = set(subscriber_of or ())
        conn = self.get_fast_connection()
        try:
            cur = conn.cursor()
            ms = now_ms()
            owners = {}
            if subs:
                cur.execute('SELECT id, channel_id FROM videos WHERE id IN (%s)' % ','.join('?' * len(ids)), ids)
                owners = {r[0]: r[1] for r in cur.fetchall()}
            for vid in ids:
                cur.execute('INSERT INTO impressions (user_id, video_id, place, source, created_ms, opened) '
                            'VALUES (?, ?, ?, ?, ?, 0)',
                            (int(user_id), vid, str(place or '')[:24], str(source or '')[:24], ms))
                cur.execute('UPDATE video_agg SET impressions = impressions + 1 WHERE video_id = ?', (vid,))
                if owners.get(vid) in subs:
                    cur.execute('UPDATE video_agg SET shown_subs = shown_subs + 1 WHERE video_id = ?', (vid,))
                else:
                    cur.execute('UPDATE video_agg SET shown_new = shown_new + 1 WHERE video_id = ?', (vid,))
            day = time.strftime('%Y-%m-%d', time.gmtime())
            for vid in ids:
                cur.execute('INSERT INTO video_stats (video_id, day, impressions, views, watch_ms) '
                            'VALUES (?, ?, 1, 0, 0) ON CONFLICT(video_id, day) DO UPDATE SET '
                            'impressions = impressions + 1', (vid, day))
            conn.commit()
            return len(ids)
        finally:
            conn.close()

    def impression_open(self, user_id, video_id):
        conn = self.get_fast_connection()
        try:
            cur = conn.cursor()
            cur.execute('UPDATE impressions SET opened = 1 WHERE user_id = ? AND video_id = ? AND opened = 0',
                        (int(user_id), int(video_id)))
            if cur.rowcount:
                cur.execute('UPDATE video_agg SET opens = opens + 1 WHERE video_id = ?', (int(video_id),))
            conn.commit()
            return True
        finally:
            conn.close()

    def impression_seen(self, user_id, video_id, within_ms):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT 1 FROM impressions WHERE user_id = ? AND video_id = ? AND created_ms >= ? LIMIT 1',
                        (int(user_id), int(video_id), now_ms() - int(within_ms)))
            return cur.fetchone() is not None
        finally:
            conn.close()

    def shown_not_opened(self, user_id, days=14, limit=4000):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT DISTINCT video_id FROM impressions WHERE user_id = ? AND created_ms >= ? '
                        'AND opened = 0 LIMIT ?',
                        (int(user_id), now_ms() - int(days) * 86400000, int(limit)))
            return {r[0] for r in cur.fetchall()}
        finally:
            conn.close()

    def watched_ids(self, user_id, limit=4000):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT DISTINCT video_id FROM video_views WHERE user_id = ? LIMIT ?',
                        (int(user_id), int(limit)))
            return {r[0] for r in cur.fetchall()}
        finally:
            conn.close()

    def watch_record(self, user_id, video_id, row, keep_history, duration_ms, counted):
        watched = max(0, int(row.get('watched_ms') or 0))
        share = 0.0
        if duration_ms:
            share = min(1.0, watched / float(duration_ms))
        reached30 = 1 if (watched >= 30000 or (duration_ms and duration_ms <= 30000 and share >= 0.9)) else 0
        skipped = 1 if watched < 3000 else 0
        conn = self.get_fast_connection()
        try:
            cur = conn.cursor()
            if keep_history:
                cur.execute('INSERT INTO watch_events (user_id, video_id, position_ms, watched_ms, stalls, '
                            'stall_ms, ttff_ms, quality, created_ms, duration_ms, source, counted, skipped, '
                            'share, reached30) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                            (int(user_id), int(video_id), int(row.get('position_ms') or 0), watched,
                             int(row.get('stalls') or 0), int(row.get('stall_ms') or 0),
                             int(row.get('ttff_ms') or 0), str(row.get('quality') or '')[:16], now_ms(),
                             int(duration_ms or 0), str(row.get('source') or '')[:24],
                             1 if counted else 0, skipped, share, reached30))
            if counted:
                cur.execute('UPDATE video_agg SET views_counted = views_counted + 1, '
                            'share_sum = share_sum + ?, ret30 = ((ret30 * views_counted) + ?) / (views_counted + 1), '
                            'skips = skips + ?, updated_ms = ? WHERE video_id = ?',
                            (share, reached30, skipped, now_ms(), int(video_id)))
            elif skipped:
                cur.execute('UPDATE video_agg SET skips = skips + 1 WHERE video_id = ?', (int(video_id),))
            day = time.strftime('%Y-%m-%d', time.gmtime())
            cur.execute('INSERT INTO video_stats (video_id, day, impressions, views, watch_ms) '
                        'VALUES (?, ?, 0, 0, ?) ON CONFLICT(video_id, day) DO UPDATE SET '
                        'watch_ms = watch_ms + excluded.watch_ms', (int(video_id), day, watched))
            conn.commit()
            return {'share': share, 'reached30': reached30, 'skipped': skipped}
        finally:
            conn.close()

    def agg_bump(self, video_id, field, delta=1):
        if field not in ('likes', 'dislikes', 'not_interested', 'subs_after'):
            return False
        conn = self.get_fast_connection()
        try:
            conn.execute('UPDATE video_agg SET %s = %s + ?, updated_ms = ? WHERE video_id = ?' % (field, field),
                         (int(delta), now_ms(), int(video_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def bucket_medians(self):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT topic, dur_bucket, median_share, samples FROM bucket_median')
            out = {}
            for r in cur.fetchall():
                out[(r['topic'], r['dur_bucket'])] = {'median': r['median_share'], 'n': r['samples']}
            return out
        finally:
            conn.close()

    def bucket_median_set(self, topic, bucket, median, samples):
        conn = self.get_connection()
        try:
            conn.execute('INSERT OR REPLACE INTO bucket_median (topic, dur_bucket, median_share, samples) '
                         'VALUES (?, ?, ?, ?)', (str(topic), str(bucket), float(median), int(samples)))
            conn.commit()
            return True
        finally:
            conn.close()

    def prefs(self, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT * FROM user_prefs WHERE user_id = ?', (int(user_id),))
            row = cur.fetchone()
            if not row:
                return {'watch_history': 1, 'search_history': 1, 'interests': 1, 'hide_ai': 0,
                        'picked_topics': [], 'langs': []}
            out = dict(row)
            for key in ('picked_topics', 'langs'):
                try:
                    out[key] = json.loads(out.get(key) or '[]')
                except Exception:
                    out[key] = []
            return out
        finally:
            conn.close()

    def prefs_set(self, user_id, fields):
        allowed = ('watch_history', 'search_history', 'interests', 'hide_ai')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(1 if fields[key] else 0)
        for key in ('picked_topics', 'langs'):
            if key in fields:
                sets.append(key + ' = ?')
                args.append(json.dumps(fields[key] or []))
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('INSERT OR IGNORE INTO user_prefs (user_id, updated_ms) VALUES (?, ?)',
                        (int(user_id), now_ms()))
            if sets:
                sets.append('updated_ms = ?')
                args.append(now_ms())
                cur.execute('UPDATE user_prefs SET ' + ', '.join(sets) + ' WHERE user_id = ?',
                            args + [int(user_id)])
            conn.commit()
            return True
        finally:
            conn.close()

    def interests(self, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT topic, weight, level, done FROM user_interests WHERE user_id = ?',
                        (int(user_id),))
            return {r['topic']: dict(r) for r in cur.fetchall()}
        finally:
            conn.close()

    def rec_profile(self, user_id, recent=15):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            uid = int(user_id)
            cur.execute('SELECT COALESCE(a.topic, ?) AS topic, COUNT(*) AS opens, SUM(w.counted) AS counted, '
                        'SUM(w.skipped) AS skips, AVG(CASE WHEN w.skipped = 0 THEN w.share END) AS share, '
                        'SUM(w.watched_ms) AS watched_ms FROM watch_events w '
                        'LEFT JOIN video_agg a ON a.video_id = w.video_id WHERE w.user_id = ? GROUP BY 1',
                        ('prochee', uid))
            topics = {}
            for r in cur.fetchall():
                topics[r['topic']] = {'opens': r['opens'] or 0, 'counted': r['counted'] or 0,
                                      'skips': r['skips'] or 0, 'share': r['share'],
                                      'watched_ms': r['watched_ms'] or 0, 'likes': 0, 'dislikes': 0,
                                      'comments': 0, 'hidden': 0}

            def bucket(slug):
                return topics.setdefault(slug or 'prochee', {'opens': 0, 'counted': 0, 'skips': 0, 'share': None,
                                                             'watched_ms': 0, 'likes': 0, 'dislikes': 0,
                                                             'comments': 0, 'hidden': 0})
            cur.execute('SELECT a.topic, r.value, COUNT(*) FROM video_rates r '
                        'LEFT JOIN video_agg a ON a.video_id = r.video_id WHERE r.user_id = ? GROUP BY 1, 2', (uid,))
            for r in cur.fetchall():
                b = bucket(r[0])
                if r[1] == 1:
                    b['likes'] += r[2]
                elif r[1] == -1:
                    b['dislikes'] += r[2]
            cur.execute("SELECT a.topic, COUNT(*) FROM channel_comments c "
                        "LEFT JOIN video_agg a ON a.video_id = c.target_id "
                        "WHERE c.author_user_id = ? AND c.target_kind = 'video' AND c.deleted_at IS NULL GROUP BY 1",
                        (uid,))
            for r in cur.fetchall():
                bucket(r[0])['comments'] += r[1]
            cur.execute("SELECT a.topic, COUNT(*) FROM user_negatives n "
                        "LEFT JOIN video_agg a ON a.video_id = n.ref_id "
                        "WHERE n.user_id = ? AND n.kind = 'video' GROUP BY 1", (uid,))
            for r in cur.fetchall():
                bucket(r[0])['hidden'] += r[1]
            cur.execute('SELECT w.video_id, w.watched_ms, w.duration_ms, w.share, w.skipped, w.counted, '
                        'w.created_ms, v.title, v.is_short, a.topic FROM watch_events w '
                        'LEFT JOIN videos v ON v.id = w.video_id LEFT JOIN video_agg a ON a.video_id = w.video_id '
                        'WHERE w.user_id = ? ORDER BY w.id DESC LIMIT ?', (uid, int(recent)))
            last = [dict(r) for r in cur.fetchall()]
            cur.execute('SELECT COUNT(*) FROM watch_events WHERE user_id = ? AND counted = 1', (uid,))
            counted = cur.fetchone()[0] or 0
            return {'topics': topics, 'recent': last, 'counted': counted}
        finally:
            conn.close()

    def interests_reset(self, user_id):
        conn = self.get_connection()
        try:
            conn.execute('DELETE FROM user_interests WHERE user_id = ?', (int(user_id),))
            conn.commit()
            return True
        finally:
            conn.close()

    def interest_touch(self, user_id, topics, share, video_level):
        if not topics:
            return False
        conn = self.get_fast_connection()
        try:
            cur = conn.cursor()
            ms = now_ms()
            for slug, weight in topics.items():
                bump = float(weight or 1.0) * max(0.2, float(share or 0))
                cur.execute('INSERT INTO user_interests (user_id, topic, weight, level, done, updated_ms) '
                            'VALUES (?, ?, ?, NULL, 0, ?) ON CONFLICT(user_id, topic) DO UPDATE SET '
                            'weight = user_interests.weight + ?, updated_ms = ?',
                            (int(user_id), str(slug), bump, ms, bump, ms))
                if share is not None and share >= 0.8 and video_level is not None:
                    cur.execute('SELECT level, done FROM user_interests WHERE user_id = ? AND topic = ?',
                                (int(user_id), str(slug)))
                    row = cur.fetchone()
                    done = int(row['done'] or 0) if row else 0
                    prev = row['level'] if row and row['level'] is not None else None
                    fresh = float(video_level) if prev is None else (prev * done + float(video_level)) / (done + 1)
                    cur.execute('UPDATE user_interests SET level = ?, done = ? WHERE user_id = ? AND topic = ?',
                                (fresh, done + 1, int(user_id), str(slug)))
            conn.commit()
            return True
        finally:
            conn.close()

    def interest_penalty(self, user_id, topic, factor, until_ms):
        if not topic:
            return False
        conn = self.get_fast_connection()
        try:
            conn.execute('UPDATE user_interests SET weight = weight * ?, updated_ms = ? '
                         'WHERE user_id = ? AND topic = ?',
                         (float(factor), int(until_ms), int(user_id), str(topic)))
            conn.commit()
            return True
        finally:
            conn.close()

    def negatives(self, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT kind, ref_id, until_ms FROM user_negatives WHERE user_id = ?', (int(user_id),))
            ms = now_ms()
            videos, channels, soft = set(), set(), set()
            for r in cur.fetchall():
                if r['until_ms'] and r['until_ms'] < ms:
                    continue
                if r['kind'] == 'channel':
                    channels.add(r['ref_id'])
                elif r['kind'] in ('dislike', 'skip'):
                    soft.add(r['ref_id'])
                else:
                    videos.add(r['ref_id'])
            return {'videos': videos, 'channels': channels, 'soft': soft}
        finally:
            conn.close()

    def negative_add(self, user_id, kind, ref_id, until_ms=0):
        conn = self.get_fast_connection()
        try:
            conn.execute('INSERT OR REPLACE INTO user_negatives (user_id, kind, ref_id, until_ms) '
                         'VALUES (?, ?, ?, ?)', (int(user_id), str(kind), int(ref_id), int(until_ms)))
            conn.commit()
            return True
        finally:
            conn.close()

    def negative_drop(self, user_id, kind, ref_id):
        conn = self.get_fast_connection()
        try:
            conn.execute('DELETE FROM user_negatives WHERE user_id = ? AND kind = ? AND ref_id = ?',
                         (int(user_id), str(kind), int(ref_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def limits_map(self, kind, ref_ids):
        ids = [int(x) for x in ref_ids if x]
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ref_id, reason, factor, block_stage, until_ms FROM rec_limits '
                        'WHERE kind = ? AND ref_id IN (%s)' % ','.join('?' * len(ids)), [str(kind)] + ids)
            ms = now_ms()
            out = {}
            for r in cur.fetchall():
                if r['until_ms'] and r['until_ms'] < ms:
                    continue
                out[r['ref_id']] = dict(r)
            return out
        finally:
            conn.close()

    def limit_set(self, kind, ref_id, reason, factor, block_stage, until_ms):
        conn = self.get_connection()
        try:
            conn.execute('INSERT OR REPLACE INTO rec_limits (kind, ref_id, reason, factor, block_stage, until_ms) '
                         'VALUES (?, ?, ?, ?, ?, ?)',
                         (str(kind), int(ref_id), str(reason or ''), float(factor), int(block_stage),
                          int(until_ms)))
            conn.commit()
            return True
        finally:
            conn.close()

    def limit_drop(self, kind, ref_id):
        conn = self.get_connection()
        try:
            conn.execute('DELETE FROM rec_limits WHERE kind = ? AND ref_id = ?', (str(kind), int(ref_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def cowatch_neighbours(self, video_ids, per=15):
        ids = [int(x) for x in video_ids if x]
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            out = {}
            for vid in ids:
                cur.execute('SELECT video_b AS other, strength FROM cowatch WHERE video_a = ? '
                            'ORDER BY strength DESC LIMIT ?', (vid, int(per)))
                for r in cur.fetchall():
                    out[r['other']] = out.get(r['other'], 0.0) + float(r['strength'])
            return out
        finally:
            conn.close()

    def cowatch_rebuild(self, days=30, min_pairs=5, keep=50):
        since = now_ms() - int(days) * 86400000
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT user_id, video_id FROM watch_events WHERE created_ms >= ? AND counted = 1 '
                        'AND share >= 0.5 ORDER BY user_id, id DESC', (since,))
            by_user = {}
            for r in cur.fetchall():
                lst = by_user.setdefault(r['user_id'], [])
                if len(lst) < 50 and r['video_id'] not in lst:
                    lst.append(r['video_id'])
            pairs, singles = {}, {}
            for lst in by_user.values():
                for vid in lst:
                    singles[vid] = singles.get(vid, 0) + 1
                for i in range(len(lst)):
                    for j in range(i + 1, len(lst)):
                        a, b = sorted((lst[i], lst[j]))
                        pairs[(a, b)] = pairs.get((a, b), 0) + 1
            cur.execute('DELETE FROM cowatch')
            kept = 0
            best = {}
            for (a, b), n in pairs.items():
                if n < min_pairs:
                    continue
                strength = n / float((singles.get(a, 1) * singles.get(b, 1)) ** 0.5)
                best.setdefault(a, []).append((strength, b))
                best.setdefault(b, []).append((strength, a))
            ms = now_ms()
            for vid, lst in best.items():
                lst.sort(reverse=True)
                for strength, other in lst[:keep]:
                    cur.execute('INSERT OR REPLACE INTO cowatch (video_a, video_b, strength, updated_ms) '
                                'VALUES (?, ?, ?, ?)', (vid, other, strength, ms))
                    kept += 1
            conn.commit()
            return kept
        finally:
            conn.close()

    def cowatch_inherit(self, video_id, from_video_id, factor=0.5):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT video_b, strength FROM cowatch WHERE video_a = ? ORDER BY strength DESC LIMIT 25',
                        (int(from_video_id),))
            rows = cur.fetchall()
            ms = now_ms()
            for r in rows:
                cur.execute('INSERT OR REPLACE INTO cowatch (video_a, video_b, strength, updated_ms) '
                            'VALUES (?, ?, ?, ?)',
                            (int(video_id), r['video_b'], float(r['strength']) * factor, ms))
            conn.commit()
            return len(rows)
        finally:
            conn.close()

    def terms_set_cursor(self, cur, kind, ref_id, fields):
        pairs = index_terms(fields)
        cur.execute('SELECT term FROM search_terms WHERE kind = ? AND ref_id = ?', (str(kind), int(ref_id)))
        old = {r[0] for r in cur.fetchall()}
        cur.execute('DELETE FROM search_terms WHERE kind = ? AND ref_id = ?', (str(kind), int(ref_id)))
        for term, weight in pairs.items():
            cur.execute('INSERT OR REPLACE INTO search_terms (kind, ref_id, term, weight) VALUES (?, ?, ?, ?)',
                        (str(kind), int(ref_id), term, float(weight)))
        for term in set(pairs) - old:
            cur.execute('INSERT INTO search_vocab (kind, term, docs) VALUES (?, ?, 1) '
                        'ON CONFLICT(kind, term) DO UPDATE SET docs = docs + 1', (str(kind), term))
        for term in old - set(pairs):
            cur.execute('UPDATE search_vocab SET docs = MAX(0, docs - 1) WHERE kind = ? AND term = ?',
                        (str(kind), term))
        return len(pairs)

    def terms_set(self, kind, ref_id, fields):
        conn = self.get_connection()
        try:
            count = self.terms_set_cursor(conn.cursor(), kind, ref_id, fields)
            conn.commit()
            return count
        finally:
            conn.close()

    def terms_drop(self, kind, ref_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT term FROM search_terms WHERE kind = ? AND ref_id = ?', (str(kind), int(ref_id)))
            old = [r[0] for r in cur.fetchall()]
            cur.execute('DELETE FROM search_terms WHERE kind = ? AND ref_id = ?', (str(kind), int(ref_id)))
            for term in old:
                cur.execute('UPDATE search_vocab SET docs = MAX(0, docs - 1) WHERE kind = ? AND term = ?',
                            (str(kind), term))
            conn.commit()
            return len(old)
        finally:
            conn.close()

    def terms_lookup(self, kind, terms, limit=400):
        wanted = [t for t in terms if t]
        if not wanted:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ref_id, term, weight FROM search_terms WHERE kind = ? AND term IN (%s) '
                        'ORDER BY weight DESC LIMIT ?' % ','.join('?' * len(wanted)),
                        [str(kind)] + wanted + [int(limit) * 4])
            scores = {}
            for r in cur.fetchall():
                entry = scores.setdefault(r['ref_id'], {'score': 0.0, 'hits': set()})
                entry['score'] += float(r['weight'])
                entry['hits'].add(r['term'])
            ranked = sorted(scores.items(), key=lambda kv: -(len(kv[1]['hits']) * 100 + kv[1]['score']))
            return {rid: {'score': d['score'], 'hits': len(d['hits'])} for rid, d in ranked[:limit]}
        finally:
            conn.close()

    def terms_owners(self, kind):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT DISTINCT ref_id FROM search_terms WHERE kind = ?', (str(kind),))
            return {r[0] for r in cur.fetchall()}
        finally:
            conn.close()

    def term_exists(self, kind, term):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT docs FROM search_vocab WHERE kind = ? AND term = ?', (str(kind), str(term)))
            row = cur.fetchone()
            return bool(row and row[0] > 0)
        finally:
            conn.close()

    def term_suggest(self, kind, term, limit=5):
        base = trigrams(term)
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            head = term[:2]
            cur.execute('SELECT term, docs FROM search_vocab WHERE kind = ? AND docs > 0 AND '
                        '(term LIKE ? OR term LIKE ?) LIMIT 400',
                        (str(kind), head + '%', '%' + term[-2:]))
            best = []
            for r in cur.fetchall():
                other = r['term']
                if abs(len(other) - len(term)) > 2:
                    continue
                shared = len(base & trigrams(other))
                if not shared:
                    continue
                best.append((shared, r['docs'], other))
            best.sort(reverse=True)
            return [b[2] for b in best[:limit]]
        finally:
            conn.close()

    def vocab_df(self, kind, terms):
        wanted = [t for t in terms if t]
        if not wanted:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT term, docs FROM search_vocab WHERE kind = ? AND term IN (%s)'
                        % ','.join('?' * len(wanted)), [str(kind)] + wanted)
            return {r['term']: r['docs'] for r in cur.fetchall()}
        finally:
            conn.close()

    def transcript_marks_set(self, video_id, marks):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('DELETE FROM transcript_marks WHERE video_id = ?', (int(video_id),))
            for at_ms, text in marks:
                cur.execute('INSERT OR REPLACE INTO transcript_marks (video_id, at_ms, text) VALUES (?, ?, ?)',
                            (int(video_id), int(at_ms), str(text)[:400]))
            conn.commit()
            return len(marks)
        finally:
            conn.close()

    def transcript_hit(self, video_id, terms):
        if not terms:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT at_ms, text FROM transcript_marks WHERE video_id = ? ORDER BY at_ms', (int(video_id),))
            for r in cur.fetchall():
                found = {stem(w) for w in words(r['text'])}
                if found & set(terms):
                    return {'at_ms': r['at_ms'], 'text': r['text']}
            return None
        finally:
            conn.close()

    def query_note(self, user_id, norm, hits, keep_history):
        if not norm:
            return False
        conn = self.get_fast_connection()
        try:
            cur = conn.cursor()
            ms = now_ms()
            cur.execute('INSERT OR IGNORE INTO search_query_users (norm, user_id) VALUES (?, ?)',
                        (norm, int(user_id)))
            fresh = cur.rowcount > 0
            cur.execute('INSERT INTO search_queries (norm, accounts, hits, updated_ms) VALUES (?, ?, 1, ?) '
                        'ON CONFLICT(norm) DO UPDATE SET hits = hits + 1, accounts = accounts + ?, '
                        'updated_ms = ?', (norm, 1 if fresh else 0, ms, 1 if fresh else 0, ms))
            if keep_history:
                cur.execute('INSERT OR REPLACE INTO search_history (user_id, norm, created_ms) VALUES (?, ?, ?)',
                            (int(user_id), norm, ms))
            conn.commit()
            return True
        finally:
            conn.close()

    def query_history(self, user_id, limit=8):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT norm, created_ms FROM search_history WHERE user_id = ? '
                        'ORDER BY created_ms DESC LIMIT ?', (int(user_id), int(limit)))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def query_history_clear(self, user_id, norm=None):
        conn = self.get_fast_connection()
        try:
            if norm:
                conn.execute('DELETE FROM search_history WHERE user_id = ? AND norm = ?', (int(user_id), str(norm)))
            else:
                conn.execute('DELETE FROM search_history WHERE user_id = ?', (int(user_id),))
            conn.commit()
            return True
        finally:
            conn.close()

    def query_popular(self, prefix, limit=10, min_accounts=20):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT norm, hits FROM search_queries WHERE norm LIKE ? AND accounts >= ? '
                        'ORDER BY hits DESC LIMIT ?', (str(prefix) + '%', int(min_accounts), int(limit)))
            return [r['norm'] for r in cur.fetchall()]
        finally:
            conn.close()

    def query_pick(self, user_id, norm, channel_id, weight):
        if not norm or not channel_id:
            return False
        conn = self.get_fast_connection()
        try:
            cur = conn.cursor()
            cur.execute('INSERT OR IGNORE INTO query_channel_users (norm, channel_id, user_id) VALUES (?, ?, ?)',
                        (str(norm), int(channel_id), int(user_id)))
            fresh = cur.rowcount > 0
            cur.execute('INSERT INTO query_channel (norm, channel_id, weight, accounts) VALUES (?, ?, ?, ?) '
                        'ON CONFLICT(norm, channel_id) DO UPDATE SET weight = query_channel.weight + ?, '
                        'accounts = query_channel.accounts + ?',
                        (str(norm), int(channel_id), float(weight), 1 if fresh else 0,
                         float(weight), 1 if fresh else 0))
            conn.commit()
            return True
        finally:
            conn.close()

    def query_channels(self, norm, limit=50, min_accounts=20):
        if not norm:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT channel_id, weight FROM query_channel WHERE norm = ? AND accounts >= ? '
                        'ORDER BY weight DESC LIMIT ?', (str(norm), int(min_accounts), int(limit)))
            return {r['channel_id']: float(r['weight']) for r in cur.fetchall()}
        finally:
            conn.close()

    def channel_profile(self, channel_ids):
        ids = [int(x) for x in channel_ids if x]
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT * FROM channel_profile WHERE channel_id IN (%s)' % ','.join('?' * len(ids)), ids)
            out = {}
            for r in cur.fetchall():
                item = dict(r)
                for key in ('phrases', 'dropped'):
                    try:
                        item[key] = json.loads(item.get(key) or '[]')
                    except Exception:
                        item[key] = []
                out[item['channel_id']] = item
            return out
        finally:
            conn.close()

    def channel_profile_set(self, channel_id, fields):
        allowed = ('phrases', 'dropped', 'level', 'alive', 'engagement', 'returns_share', 'median_rel',
                   'last_post_ms', 'stuffing')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                value = fields[key]
                if key in ('phrases', 'dropped'):
                    value = json.dumps(value or [])
                sets.append(key + ' = ?')
                args.append(value)
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('INSERT OR IGNORE INTO channel_profile (channel_id, updated_ms) VALUES (?, ?)',
                        (int(channel_id), now_ms()))
            if sets:
                sets.append('updated_ms = ?')
                args.append(now_ms())
                cur.execute('UPDATE channel_profile SET ' + ', '.join(sets) + ' WHERE channel_id = ?',
                            args + [int(channel_id)])
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_phrases_build(self, channel_id, texts):
        df = {}
        total = 1
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT COUNT(*) FROM channels WHERE deleted_at IS NULL')
            total = max(1, cur.fetchone()[0])
            terms = []
            for text in texts:
                terms.extend(stem(w) for w in words(text))
            uniq = list({t for t in terms if t})
            if uniq:
                cur.execute('SELECT term, docs FROM search_vocab WHERE kind = ? AND term IN (%s)'
                            % ','.join('?' * len(uniq)), ['channel'] + uniq)
                df = {r['term']: r['docs'] for r in cur.fetchall()}
        finally:
            conn.close()
        return key_phrases(texts, df, total)

    def channel_audience_set(self, channel_id, pairs):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('DELETE FROM channel_audience WHERE channel_id = ?', (int(channel_id),))
            for slug, weight, level in pairs:
                cur.execute('INSERT OR REPLACE INTO channel_audience (channel_id, topic, weight, level) '
                            'VALUES (?, ?, ?, ?)', (int(channel_id), str(slug), float(weight), level))
            conn.commit()
            return True
        finally:
            conn.close()

    def channel_audience(self, channel_ids):
        ids = [int(x) for x in channel_ids if x]
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT channel_id, topic, weight, level FROM channel_audience '
                        'WHERE channel_id IN (%s)' % ','.join('?' * len(ids)), ids)
            out = {}
            for r in cur.fetchall():
                out.setdefault(r['channel_id'], {})[r['topic']] = {'weight': r['weight'], 'level': r['level']}
            return out
        finally:
            conn.close()

    def candidates_by_topic(self, topics, exclude_ids, langs, fresh_days=None, limit=120,
                            level_min=None, level_max=None, order='fresh', min_age_days=None,
                            max_impressions=None, new_channel_days=None, is_short=None):
        if not topics:
            return []
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            marks = ','.join('?' * len(topics))
            sql = ("SELECT v.id, a.rel_ret, a.ret30, a.level, a.evergreen, v.created_ms "
                   'FROM video_topics t JOIN videos v ON v.id = t.video_id '
                   'JOIN channels c ON c.id = v.channel_id '
                   'LEFT JOIN video_agg a ON a.video_id = v.id '
                   "WHERE t.topic IN (%s) AND v.media_kind = 'video' AND v.state = 'ready' AND v.visibility = 'public' "
                   'AND v.deleted_at IS NULL AND c.deleted_at IS NULL AND c.is_public = 1' % marks)
            args = list(topics)
            if is_short is not None:
                sql += ' AND v.is_short = ?'
                args.append(1 if is_short else 0)
            if fresh_days:
                sql += ' AND v.created_ms >= ?'
                args.append(now_ms() - int(fresh_days) * 86400000)
            if min_age_days:
                sql += ' AND v.created_ms <= ?'
                args.append(now_ms() - int(min_age_days) * 86400000)
            if max_impressions is not None:
                sql += ' AND COALESCE(a.impressions, 0) < ?'
                args.append(int(max_impressions))
            if new_channel_days:
                sql += ' AND c.created_ms >= ?'
                args.append(now_ms() - int(new_channel_days) * 86400000)
            if level_min is not None:
                sql += ' AND COALESCE(a.level, 2.7) >= ?'
                args.append(float(level_min))
            if level_max is not None:
                sql += ' AND COALESCE(a.level, 2.7) <= ?'
                args.append(float(level_max))
            if exclude_ids:
                keep = list(exclude_ids)[:900]
                sql += ' AND v.id NOT IN (%s)' % ','.join('?' * len(keep))
                args.extend(int(x) for x in keep)
            if order == 'ret30':
                sql += ' ORDER BY COALESCE(a.ret30, 0) DESC, v.id DESC'
            elif order == 'evergreen':
                sql += ' ORDER BY a.evergreen DESC, COALESCE(a.rel_ret, 0) DESC'
            elif order == 'random':
                sql += ' ORDER BY COALESCE(a.ret30, 0) DESC, v.id DESC'
            else:
                sql += ' ORDER BY v.created_ms DESC'
            sql += ' LIMIT ?'
            args.append(int(limit))
            cur.execute(sql, args)
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def candidates_popular(self, langs, days=7, limit=120, is_short=None, exclude_ids=None):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ("SELECT v.id, a.rel_ret, a.ret30, a.level, v.created_ms FROM videos v "
                   'JOIN channels c ON c.id = v.channel_id LEFT JOIN video_agg a ON a.video_id = v.id '
                   "WHERE v.media_kind = 'video' AND v.state = 'ready' AND v.visibility = 'public' AND v.deleted_at IS NULL "
                   'AND c.deleted_at IS NULL AND c.is_public = 1 AND v.created_ms >= ?')
            args = [now_ms() - int(days) * 86400000]
            if is_short is not None:
                sql += ' AND v.is_short = ?'
                args.append(1 if is_short else 0)
            if exclude_ids:
                keep = list(exclude_ids)[:900]
                sql += ' AND v.id NOT IN (%s)' % ','.join('?' * len(keep))
                args.extend(int(x) for x in keep)
            sql += ' ORDER BY COALESCE(a.ret30, 0) DESC, v.views DESC, v.id DESC LIMIT ?'
            args.append(int(limit))
            cur.execute(sql, args)
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def candidates_from_channels(self, channel_ids, limit=80, exclude_ids=None, is_short=None, days=30):
        ids = [int(x) for x in channel_ids if x]
        if not ids:
            return []
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ("SELECT v.id, a.rel_ret, a.ret30, a.level, v.created_ms FROM videos v "
                   'JOIN channels c ON c.id = v.channel_id LEFT JOIN video_agg a ON a.video_id = v.id '
                   "WHERE v.channel_id IN (%s) AND v.media_kind = 'video' AND v.state = 'ready' AND v.visibility = 'public' "
                   'AND v.deleted_at IS NULL AND c.deleted_at IS NULL AND v.created_ms >= ?'
                   % ','.join('?' * len(ids)))
            args = ids + [now_ms() - int(days) * 86400000]
            if is_short is not None:
                sql += ' AND v.is_short = ?'
                args.append(1 if is_short else 0)
            if exclude_ids:
                keep = list(exclude_ids)[:900]
                sql += ' AND v.id NOT IN (%s)' % ','.join('?' * len(keep))
                args.extend(int(x) for x in keep)
            sql += ' ORDER BY v.created_ms DESC LIMIT ?'
            args.append(int(limit))
            cur.execute(sql, args)
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def video_meta_for_rank(self, video_ids, public_only=False):
        ids = [int(x) for x in video_ids if x]
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ('SELECT v.id, v.channel_id, v.created_ms, v.duration_ms, v.is_short, v.title, '
                        'v.description, v.views, v.cover_file_id, v.ai_made, c.name AS channel_name '
                        'FROM videos v JOIN channels c ON c.id = v.channel_id '
                        "WHERE v.media_kind = 'video' AND v.id IN (%s)" % ','.join('?' * len(ids)))
            if public_only:
                sql += (" AND v.state = 'ready' AND v.visibility = 'public' AND v.deleted_at IS NULL "
                        'AND c.deleted_at IS NULL AND c.is_public = 1')
            cur.execute(sql, ids)
            return {r['id']: dict(r) for r in cur.fetchall()}
        finally:
            conn.close()

    def snapshot_put(self, snap_id, user_id, kind, items):
        conn = self.get_fast_connection()
        try:
            conn.execute('INSERT OR REPLACE INTO feed_snapshots (id, user_id, kind, items, created_ms) '
                         'VALUES (?, ?, ?, ?, ?)',
                         (str(snap_id), int(user_id), str(kind), json.dumps(items), now_ms()))
            conn.commit()
            return True
        finally:
            conn.close()

    def snapshot_get(self, snap_id, user_id, ttl_ms):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT items, created_ms FROM feed_snapshots WHERE id = ? AND user_id = ?',
                        (str(snap_id), int(user_id)))
            row = cur.fetchone()
            if not row or row['created_ms'] < now_ms() - int(ttl_ms):
                return None
            try:
                return json.loads(row['items'])
            except Exception:
                return None
        finally:
            conn.close()

    def snapshots_prune(self, ttl_ms):
        conn = self.get_fast_connection()
        try:
            cur = conn.cursor()
            cur.execute('DELETE FROM feed_snapshots WHERE created_ms < ?', (now_ms() - int(ttl_ms),))
            n = cur.rowcount
            conn.commit()
            return n
        finally:
            conn.close()

    def counter_bump(self, name, value=1.0):
        day = time.strftime('%Y-%m-%d', time.gmtime())
        conn = self.get_fast_connection()
        try:
            conn.execute('INSERT INTO rec_counters (day, name, value) VALUES (?, ?, ?) '
                         'ON CONFLICT(day, name) DO UPDATE SET value = value + excluded.value',
                         (day, str(name), float(value)))
            conn.commit()
            return True
        finally:
            conn.close()

    def counters(self, days=1):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT day, name, value FROM rec_counters ORDER BY day DESC LIMIT ?',
                        (int(days) * 60,))
            out = {}
            for r in cur.fetchall():
                out.setdefault(r['day'], {})[r['name']] = r['value']
            return out
        finally:
            conn.close()

    def stage_set(self, video_id, stage, reason):
        conn = self.get_connection()
        try:
            conn.execute('UPDATE video_agg SET stage = ?, stage_reason = ?, stage_ms = ? WHERE video_id = ?',
                         (int(stage), str(reason or '')[:200], now_ms(), int(video_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def agg_set(self, video_id, fields):
        allowed = ('rel_ret', 'ret30', 'level', 'level_fixed', 'evergreen', 'early_rel', 'topic',
                   'dur_bucket', 'shown_subs', 'shown_new')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        conn = self.get_connection()
        try:
            sets.append('updated_ms = ?')
            args.append(now_ms())
            conn.execute('UPDATE video_agg SET ' + ', '.join(sets) + ' WHERE video_id = ?',
                         args + [int(video_id)])
            conn.commit()
            return True
        finally:
            conn.close()

    def videos_for_recalc(self, limit=4000, fresh_days=None):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ("SELECT v.id, v.channel_id, v.created_ms, v.duration_ms, v.title, v.description, "
                   'v.width, v.height, v.cover_file_id FROM videos v '
                   "WHERE v.media_kind = 'video' AND v.state = 'ready' AND v.deleted_at IS NULL")
            args = []
            if fresh_days:
                sql += ' AND v.created_ms >= ?'
                args.append(now_ms() - int(fresh_days) * 86400000)
            sql += ' ORDER BY v.id DESC LIMIT ?'
            args.append(int(limit))
            cur.execute(sql, args)
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def watch_stats_for_video(self, video_id, days=90):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT COUNT(*) AS n, COALESCE(AVG(share), 0) AS share, '
                        'COALESCE(AVG(reached30), 0) AS ret30 FROM watch_events '
                        'WHERE video_id = ? AND counted = 1 AND created_ms >= ?',
                        (int(video_id), now_ms() - int(days) * 86400000))
            row = cur.fetchone()
            return {'n': row['n'], 'share': row['share'], 'ret30': row['ret30']}
        finally:
            conn.close()

    def watcher_levels(self, video_id, limit=200):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT w.user_id, a.topic FROM watch_events w LEFT JOIN video_agg a '
                        'ON a.video_id = w.video_id WHERE w.video_id = ? AND w.counted = 1 '
                        'AND w.share >= 0.8 LIMIT ?', (int(video_id), int(limit)))
            rows = cur.fetchall()
            if not rows:
                return None
            topic = rows[0]['topic']
            users = [r['user_id'] for r in rows]
            cur.execute('SELECT AVG(level) FROM user_interests WHERE topic = ? AND level IS NOT NULL '
                        'AND user_id IN (%s)' % ','.join('?' * len(users)), [topic] + users)
            value = cur.fetchone()[0]
            return float(value) if value is not None else None
        finally:
            conn.close()

    def channel_video_levels(self, channel_id, days=180):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT a.level FROM video_agg a JOIN videos v ON v.id = a.video_id '
                        'WHERE v.channel_id = ? AND v.created_ms >= ? AND v.deleted_at IS NULL '
                        'ORDER BY a.level', (int(channel_id), now_ms() - int(days) * 86400000))
            levels = [r[0] for r in cur.fetchall() if r[0] is not None]
            if not levels:
                return None
            return levels[len(levels) // 2]
        finally:
            conn.close()

    def channel_median_rel(self, channel_id, days=180):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT a.rel_ret FROM video_agg a JOIN videos v ON v.id = a.video_id '
                        'WHERE v.channel_id = ? AND v.created_ms >= ? AND a.views_counted >= 5 '
                        'ORDER BY a.rel_ret', (int(channel_id), now_ms() - int(days) * 86400000))
            vals = [r[0] for r in cur.fetchall() if r[0]]
            if not vals:
                return None
            return vals[len(vals) // 2]
        finally:
            conn.close()

    def channel_rows_for_search(self, channel_ids):
        ids = [int(x) for x in channel_ids if x]
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT c.id, c.name, c.username, c.description, c.avatar_file_id, c.is_public, '
                        'c.owner_user_id, c.created_ms, c.topics, '
                        '(SELECT COUNT(*) FROM channel_subscribers s WHERE s.channel_id = c.id) AS subscribers, '
                        '(SELECT COUNT(*) FROM channel_posts p WHERE p.channel_id = c.id '
                        " AND p.state = 'published' AND p.deleted_at IS NULL AND p.server_ms >= ?) AS posts30 "
                        'FROM channels c WHERE c.id IN (%s) AND c.deleted_at IS NULL'
                        % ','.join('?' * len(ids)), [now_ms() - 30 * 86400000] + ids)
            return {r['id']: dict(r) for r in cur.fetchall()}
        finally:
            conn.close()

    def channels_by_name(self, norm, hint_ids=None, limit=50):
        text = str(norm or '').strip()
        if not text:
            return []
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            rows = []
            ids = [int(x) for x in (hint_ids or []) if x][:300]
            if ids:
                cur.execute('SELECT id, name, username FROM channels WHERE id IN (%s) '
                            'AND is_public = 1 AND deleted_at IS NULL' % ','.join('?' * len(ids)), ids)
                rows.extend(cur.fetchall())
            cur.execute("SELECT id, name, username FROM channels WHERE is_public = 1 "
                        'AND deleted_at IS NULL AND (username LIKE ? OR name LIKE ?) LIMIT 200',
                        (text + '%', text + '%'))
            rows.extend(cur.fetchall())
            out = []
            for r in rows:
                if r['id'] in out:
                    continue
                name = ' '.join(words(r['name']))
                user = ' '.join(words(r['username'] or ''))
                if name.startswith(text) or user.startswith(text) or text.startswith(user) and user:
                    out.append(r['id'])
                if len(out) >= int(limit):
                    break
            return out
        finally:
            conn.close()

    def channels_by_topic(self, slugs, limit=60, exclude=None):
        if not slugs:
            return []
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ('SELECT w.channel_id AS id, SUM(w.weight) AS weight FROM channel_topic_weights w '
                   'JOIN channels c ON c.id = w.channel_id '
                   'WHERE w.topic IN (%s) AND c.is_public = 1 AND c.deleted_at IS NULL'
                   % ','.join('?' * len(slugs)))
            args = list(slugs)
            if exclude:
                keep = list(exclude)[:400]
                sql += ' AND w.channel_id NOT IN (%s)' % ','.join('?' * len(keep))
                args.extend(int(x) for x in keep)
            sql += ' GROUP BY w.channel_id ORDER BY weight DESC LIMIT ?'
            args.append(int(limit))
            cur.execute(sql, args)
            return [r['id'] for r in cur.fetchall()]
        finally:
            conn.close()

    def channel_texts(self, channel_id, limit=200):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT name, description FROM channels WHERE id = ?', (int(channel_id),))
            row = cur.fetchone()
            out = []
            if row:
                out.append(str(row['name'] or ''))
                out.append(str(row['description'] or ''))
            cur.execute("SELECT text FROM channel_posts WHERE channel_id = ? AND state = 'published' "
                        'AND deleted_at IS NULL AND text IS NOT NULL ORDER BY id DESC LIMIT ?',
                        (int(channel_id), int(limit)))
            for r in cur.fetchall():
                out.append(str(r['text'] or '')[:300])
            cur.execute("SELECT title, description FROM videos WHERE channel_id = ? AND state = 'ready' "
                        'AND deleted_at IS NULL ORDER BY id DESC LIMIT 60', (int(channel_id),))
            for r in cur.fetchall():
                out.append(str(r['title'] or ''))
                out.append(str(r['description'] or '')[:300])
            return [t for t in out if t]
        finally:
            conn.close()

    def channels_needing_profile(self, limit=40):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT c.id FROM channels c LEFT JOIN channel_profile p ON p.channel_id = c.id '
                        'WHERE c.deleted_at IS NULL AND (p.updated_ms IS NULL OR p.updated_ms < ?) '
                        'ORDER BY COALESCE(p.updated_ms, 0) LIMIT ?',
                        (now_ms() - 600000, int(limit)))
            return [r[0] for r in cur.fetchall()]
        finally:
            conn.close()

    def subscriber_count(self, channel_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT COUNT(*) FROM channel_subscribers WHERE channel_id = ?', (int(channel_id),))
            return cur.fetchone()[0]
        finally:
            conn.close()

    def subscriber_ids(self, channel_id, limit=5000):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT user_id FROM channel_subscribers WHERE channel_id = ? LIMIT ?',
                        (int(channel_id), int(limit)))
            return {r[0] for r in cur.fetchall()}
        finally:
            conn.close()

    def watch_spike(self, video_id, window_ms=60000):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT COUNT(*) FROM watch_events WHERE video_id = ? AND created_ms >= ?',
                        (int(video_id), now_ms() - int(window_ms)))
            return cur.fetchone()[0]
        finally:
            conn.close()

    def search_retention_cleanup(self, detail_days=14, imp_days=7):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('DELETE FROM watch_events WHERE created_ms < ?',
                        (now_ms() - int(detail_days) * 86400000,))
            gone = cur.rowcount
            cur.execute('DELETE FROM impressions WHERE created_ms < ?',
                        (now_ms() - int(imp_days) * 86400000,))
            gone += cur.rowcount
            cur.execute('DELETE FROM cowatch WHERE updated_ms < ?', (now_ms() - 60 * 86400000,))
            gone += cur.rowcount
            conn.commit()
            return gone
        finally:
            conn.close()
