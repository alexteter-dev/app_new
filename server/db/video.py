import time

VIDEO_COLUMNS = ('id, channel_id, author_user_id, author_login, title, description, is_short, visibility, '
                 'comments_enabled, downloads_enabled, duration_ms, width, height, source_file_id, cover_file_id, '
                 'board_file_id, board_cols, board_rows, board_step_ms, state, stage, progress, error, job_id, '
                 'ladder_done, transcript_state, views, created_ms, published_ms, ai_made, media_kind')


def row_id(value):
    try:
        out = int(value)
    except (TypeError, ValueError):
        return None
    return out if out > 0 else None


def now_ms():
    return int(time.time() * 1000)


class VideoDb:
    def video_create(self, channel_id, author, source_file_id, title, is_short, media_kind='video'):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('INSERT INTO videos (channel_id, author_user_id, author_login, title, is_short, '
                        "source_file_id, media_kind, state, created_ms) VALUES (?, ?, ?, ?, ?, ?, ?, 'uploading', ?)",
                        (int(channel_id), author['user_id'], author['login'], title,
                         1 if is_short else 0, source_file_id, media_kind, now_ms()))
            video_id = cur.lastrowid
            if source_file_id:
                self.mark_file_referenced(cur, source_file_id, ())
            conn.commit()
            return video_id
        finally:
            conn.close()

    def video_row(self, video_id):
        vid = row_id(video_id)
        if vid is None:
            return None
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT ' + VIDEO_COLUMNS + ' FROM videos WHERE id = ? AND deleted_at IS NULL',
                        (vid,))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def video_update(self, video_id, fields):
        allowed = ('title', 'description', 'is_short', 'visibility', 'comments_enabled', 'downloads_enabled',
                   'duration_ms', 'width', 'height', 'cover_file_id', 'board_file_id', 'board_cols', 'board_rows',
                   'board_step_ms', 'state', 'stage', 'progress', 'error', 'job_id', 'ladder_done', 'transcript',
                   'transcript_state', 'published_ms', 'ai_made')
        sets, args = [], []
        for key in allowed:
            if key in fields:
                sets.append(key + ' = ?')
                args.append(fields[key])
        if not sets:
            return False
        args.append(int(video_id))
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('UPDATE videos SET ' + ', '.join(sets) + ' WHERE id = ? AND deleted_at IS NULL', args)
            if any(key in fields for key in ('title', 'description', 'transcript', 'state', 'visibility')):
                cur.execute('SELECT title, description, transcript, media_kind, state FROM videos '
                            'WHERE id = ? AND deleted_at IS NULL', (int(video_id),))
                row = cur.fetchone()
                if row and row['media_kind'] == 'video':
                    values = ((row['title'], 3.0), (row['description'], 1.0),
                              (row['transcript'] or '', 0.5)) if row['state'] == 'ready' else ()
                    self.terms_set_cursor(cur, 'video', video_id, values)
            conn.commit()
            return True
        finally:
            conn.close()

    def video_delete(self, video_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            cur.execute('SELECT file_id FROM video_variants WHERE video_id = ?', (int(video_id),))
            file_ids = [r[0] for r in cur.fetchall() if r[0]]
            cur.execute('SELECT source_file_id, cover_file_id, board_file_id FROM videos WHERE id = ?',
                        (int(video_id),))
            row = cur.fetchone()
            if row:
                file_ids.extend([x for x in (row[0], row[1], row[2]) if x])
            cur.execute('DELETE FROM video_segments WHERE video_id = ?', (int(video_id),))
            cur.execute('DELETE FROM video_variants WHERE video_id = ?', (int(video_id),))
            cur.execute('UPDATE videos SET deleted_at = ? WHERE id = ?', (time.time(), int(video_id)))
            self.terms_set_cursor(cur, 'video', video_id, ())
            cur.execute('UPDATE channel_posts SET deleted_at = ? WHERE video_id = ? AND deleted_at IS NULL',
                        (time.time(), int(video_id)))
            paths = self.delete_files_unreferenced(cur, file_ids)
            conn.commit()
            return paths
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def video_register_file(self, storage_path, name, file_type, uploaded_by, size):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            file_id = self.register_platform_file(cur, storage_path, name, file_type, uploaded_by, size)
            conn.commit()
            return file_id
        finally:
            conn.close()

    def video_register_existing(self, video_id, name, file_id, size, height, width):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('INSERT OR REPLACE INTO video_variants (video_id, name, width, height, bitrate, codecs, '
                        'file_id, bytes, init_len, seg_count, ready) VALUES (?, ?, ?, ?, 0, NULL, ?, ?, 0, 0, 1)',
                        (int(video_id), name, int(width or 0), int(height or 0), int(file_id), int(size or 0)))
            self.mark_file_referenced(cur, file_id, ())
            conn.commit()
            return True
        finally:
            conn.close()

    def video_drop_source(self, video_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            cur.execute('SELECT source_file_id FROM videos WHERE id = ?', (int(video_id),))
            row = cur.fetchone()
            path = None
            if row and row[0]:
                cur.execute('SELECT storage_path FROM files WHERE id = ?', (int(row[0]),))
                fr = cur.fetchone()
                if fr:
                    path = fr[0]
                cur.execute('DELETE FROM file_access WHERE file_id = ?', (int(row[0]),))
                cur.execute('DELETE FROM files WHERE id = ?', (int(row[0]),))
            cur.execute('UPDATE videos SET source_file_id = NULL WHERE id = ?', (int(video_id),))
            conn.commit()
            if path:
                from server.media import storage
                storage.remove(path)
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def video_variant_put(self, video_id, name, info, segments):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            cur.execute('INSERT OR REPLACE INTO video_variants (video_id, name, width, height, bitrate, codecs, '
                        'file_id, bytes, init_len, seg_count, ready) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)',
                        (int(video_id), name, info.get('width'), info.get('height'), info.get('bitrate'),
                         info.get('codecs'), info.get('file_id'), info.get('bytes') or 0,
                         info.get('init_len') or 0, len(segments)))
            cur.execute('DELETE FROM video_segments WHERE video_id = ? AND name = ?', (int(video_id), name))
            for seg in segments:
                cur.execute('INSERT OR REPLACE INTO video_segments (video_id, name, idx, offset, length, start_ms, '
                            'dur_ms) VALUES (?, ?, ?, ?, ?, ?, ?)',
                            (int(video_id), name, int(seg['idx']), int(seg['offset']), int(seg['length']),
                             int(seg['start_ms']), int(seg['dur_ms'])))
            if info.get('file_id'):
                self.mark_file_referenced(cur, info['file_id'], ())
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def video_variants(self, video_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT name, width, height, bitrate, codecs, file_id, bytes, init_len, seg_count, ready '
                        'FROM video_variants WHERE video_id = ? AND ready = 1 ORDER BY height', (int(video_id),))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def video_segments(self, video_id, name):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT idx, offset, length, start_ms, dur_ms FROM video_segments WHERE video_id = ? '
                        'AND name = ? ORDER BY idx', (int(video_id), name))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def video_segment_at(self, video_id, name, idx):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT s.offset AS offset, s.length AS length, v.file_id AS file_id '
                        'FROM video_segments s JOIN video_variants v ON v.video_id = s.video_id AND v.name = s.name '
                        'WHERE s.video_id = ? AND s.name = ? AND s.idx = ?', (int(video_id), name, int(idx)))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def video_rate(self, video_id, user_id, value):
        conn = self.get_fast_connection()
        try:
            if value in (1, -1):
                conn.execute('INSERT OR REPLACE INTO video_rates (video_id, user_id, value) VALUES (?, ?, ?)',
                             (int(video_id), int(user_id), int(value)))
            else:
                conn.execute('DELETE FROM video_rates WHERE video_id = ? AND user_id = ?',
                             (int(video_id), int(user_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def video_rate_counts(self, video_id, user_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT COALESCE(SUM(CASE WHEN value = 1 THEN 1 ELSE 0 END), 0), '
                        'COALESCE(SUM(CASE WHEN value = -1 THEN 1 ELSE 0 END), 0) '
                        'FROM video_rates WHERE video_id = ?', (int(video_id),))
            likes, dislikes = cur.fetchone()
            cur.execute('SELECT value FROM video_rates WHERE video_id = ? AND user_id = ?',
                        (int(video_id), int(user_id)))
            row = cur.fetchone()
            return {'likes': likes, 'dislikes': dislikes, 'my_rate': row[0] if row else 0}
        finally:
            conn.close()

    def video_view(self, video_id, user_id):
        conn = self.get_fast_connection()
        try:
            cur = conn.cursor()
            cur.execute('INSERT OR IGNORE INTO video_views (video_id, user_id, created_ms) VALUES (?, ?, ?)',
                        (int(video_id), int(user_id), now_ms()))
            fresh = cur.rowcount > 0
            if fresh:
                cur.execute('UPDATE videos SET views = views + 1 WHERE id = ?', (int(video_id),))
            conn.commit()
            return fresh
        finally:
            conn.close()

    def video_save(self, user_id, video_id, kind, saved):
        conn = self.get_fast_connection()
        try:
            if saved:
                conn.execute('INSERT OR REPLACE INTO video_saved (user_id, video_id, kind, created_ms) '
                             'VALUES (?, ?, ?, ?)', (int(user_id), int(video_id), str(kind), now_ms()))
            else:
                conn.execute('DELETE FROM video_saved WHERE user_id = ? AND video_id = ? AND kind = ?',
                             (int(user_id), int(video_id), str(kind)))
            conn.commit()
            return True
        finally:
            conn.close()

    def video_saved_state(self, user_id, video_id):
        conn = self.get_connection()
        try:
            rows = conn.execute('SELECT kind FROM video_saved WHERE user_id = ? AND video_id = ?',
                                (int(user_id), int(video_id))).fetchall()
            return {row[0]: True for row in rows}
        finally:
            conn.close()

    def video_hide(self, user_id, kind, target_id):
        conn = self.get_fast_connection()
        try:
            conn.execute('INSERT OR REPLACE INTO video_hidden (user_id, kind, target_id, created_ms) '
                         'VALUES (?, ?, ?, ?)', (int(user_id), str(kind), int(target_id), now_ms()))
            conn.commit()
            return True
        finally:
            conn.close()

    def video_unhide(self, user_id, kind, target_id):
        conn = self.get_fast_connection()
        try:
            conn.execute('DELETE FROM video_hidden WHERE user_id = ? AND kind = ? AND target_id = ?',
                         (int(user_id), str(kind), int(target_id)))
            conn.commit()
            return True
        finally:
            conn.close()

    def video_pos_set(self, user_id, video_id, position_ms, device_label):
        conn = self.get_fast_connection()
        try:
            conn.execute('INSERT INTO video_pos (user_id, video_id, position_ms, updated_ms, device_label) '
                         'VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id, video_id) DO UPDATE SET '
                         'position_ms = excluded.position_ms, updated_ms = excluded.updated_ms, '
                         'device_label = excluded.device_label WHERE excluded.updated_ms >= video_pos.updated_ms',
                         (int(user_id), int(video_id), int(position_ms), now_ms(), device_label))
            conn.commit()
            return True
        finally:
            conn.close()

    def video_pos_get(self, user_id, video_ids):
        ids = sorted({int(x) for x in video_ids if x})
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT video_id, position_ms, updated_ms, device_label FROM video_pos WHERE user_id = ? '
                        'AND video_id IN (%s)' % ','.join('?' * len(ids)), [int(user_id)] + ids)
            return {r['video_id']: dict(r) for r in cur.fetchall()}
        finally:
            conn.close()

    def watch_event_add(self, user_id, video_id, row, keep_history):
        conn = self.get_fast_connection()
        try:
            cur = conn.cursor()
            if keep_history:
                cur.execute('INSERT INTO watch_events (user_id, video_id, position_ms, watched_ms, stalls, stall_ms, '
                            'ttff_ms, quality, created_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                            (int(user_id), int(video_id), int(row.get('position_ms') or 0),
                             int(row.get('watched_ms') or 0), int(row.get('stalls') or 0),
                             int(row.get('stall_ms') or 0), int(row.get('ttff_ms') or 0),
                             str(row.get('quality') or '')[:16], now_ms()))
            day = time.strftime('%Y-%m-%d', time.gmtime())
            cur.execute('INSERT INTO video_stats (video_id, day, impressions, views, watch_ms) VALUES (?, ?, 0, 0, ?) '
                        'ON CONFLICT(video_id, day) DO UPDATE SET watch_ms = watch_ms + excluded.watch_ms',
                        (int(video_id), day, int(row.get('watched_ms') or 0)))
            conn.commit()
            return True
        finally:
            conn.close()

    def watch_history(self, user_id, before_id=None, limit=40):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ('SELECT w.id AS wid, w.video_id AS video_id, w.position_ms AS position_ms, '
                   'w.created_ms AS created_ms FROM watch_events w JOIN '
                   '(SELECT video_id, MAX(id) AS latest_id FROM watch_events WHERE user_id = ? GROUP BY video_id) '
                   'latest ON latest.latest_id = w.id WHERE w.user_id = ?')
            args = [int(user_id), int(user_id)]
            if before_id:
                sql += ' AND w.id < ?'
                args.append(int(before_id))
            sql += ' ORDER BY w.id DESC LIMIT ?'
            args.append(int(limit))
            cur.execute(sql, args)
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def watch_history_clear(self, user_id, video_id=None):
        conn = self.get_connection()
        try:
            conn.execute('BEGIN IMMEDIATE')
            if video_id:
                conn.execute('DELETE FROM watch_events WHERE user_id = ? AND video_id = ?',
                             (int(user_id), int(video_id)))
                conn.execute('DELETE FROM video_pos WHERE user_id = ? AND video_id = ?', (int(user_id), int(video_id)))
            else:
                conn.execute('DELETE FROM watch_events WHERE user_id = ?', (int(user_id),))
                conn.execute("DELETE FROM video_pos WHERE user_id = ? AND video_id IN (SELECT id FROM videos WHERE media_kind = 'video')", (int(user_id),))
            conn.commit()
            return True
        finally:
            conn.close()

    def video_cards(self, video_ids, user_id, media_kind='video'):
        ids = [int(x) for x in video_ids if x]
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            marks = ','.join('?' * len(ids))
            sql = ('SELECT v.' + VIDEO_COLUMNS.replace(', ', ', v.') + ', c.name AS channel_name, '
                        'c.username AS channel_username, c.avatar_file_id AS channel_avatar '
                        'FROM videos v JOIN channels c ON c.id = v.channel_id '
                        'WHERE v.id IN (%s) AND v.deleted_at IS NULL AND c.deleted_at IS NULL' % marks)
            args = list(ids)
            if media_kind is not None:
                sql += ' AND v.media_kind = ?'
                args.append(media_kind)
            sql += (" AND (v.author_user_id = ? OR (v.visibility != 'private' AND (c.is_public = 1 OR "
                    'EXISTS (SELECT 1 FROM channel_subscribers cs WHERE cs.channel_id = v.channel_id AND cs.user_id = ?))))')
            args.extend([int(user_id), int(user_id)])
            cur.execute(sql, args)
            out = {}
            for r in cur.fetchall():
                item = dict(r)
                item.pop('transcript', None)
                item['likes'] = 0
                item['my_rate'] = 0
                item['saved'] = False
                out[item['id']] = item
            cur.execute('SELECT video_id, COALESCE(SUM(CASE WHEN value = 1 THEN 1 ELSE 0 END), 0) '
                        ', COALESCE(MAX(CASE WHEN user_id = ? THEN value ELSE NULL END), 0) '
                        'FROM video_rates WHERE video_id IN (%s) GROUP BY video_id' % marks, [int(user_id)] + ids)
            for r in cur.fetchall():
                if r[0] in out:
                    out[r[0]]['likes'] = r[1]
                    out[r[0]]['my_rate'] = r[2]
            cur.execute("SELECT video_id FROM video_saved WHERE user_id = ? AND kind = 'later' AND video_id IN (%s)" % marks, [int(user_id)] + ids)
            for row in cur.fetchall():
                if row[0] in out:
                    out[row[0]]['saved'] = True
            cur.execute("SELECT target_id, COUNT(*) FROM channel_comments WHERE target_kind = 'video' "
                        'AND deleted_at IS NULL AND target_id IN (%s) GROUP BY target_id' % marks, ids)
            for r in cur.fetchall():
                if r[0] in out:
                    out[r[0]]['comments'] = r[1]
            return out
        finally:
            conn.close()

    def video_list(self, where, args, limit=24, order='v.id DESC', media_kind='video'):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            sql = ('SELECT v.id FROM videos v JOIN channels c ON c.id = v.channel_id '
                   'WHERE v.deleted_at IS NULL AND c.deleted_at IS NULL AND (' + where + ')')
            params = list(args)
            if media_kind is not None:
                sql += ' AND v.media_kind = ?'
                params.append(media_kind)
            cur.execute(sql + ' ORDER BY ' + order + ' LIMIT ?', params + [int(limit) + 1])
            ids = [r[0] for r in cur.fetchall()]
            return ids
        finally:
            conn.close()

    def video_author_stats(self, video_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT day, impressions, views, watch_ms FROM video_stats WHERE video_id = ? '
                        'ORDER BY day DESC LIMIT 30', (int(video_id),))
            days = [dict(r) for r in cur.fetchall()]
            cur.execute('SELECT COUNT(*), COALESCE(AVG(watched_ms), 0), COALESCE(AVG(ttff_ms), 0), '
                        'COALESCE(SUM(stalls), 0) FROM watch_events WHERE video_id = ?', (int(video_id),))
            sessions, avg_watch, avg_ttff, stalls = cur.fetchone()
            cur.execute('SELECT COALESCE(SUM(CASE WHEN value = 1 THEN 1 ELSE 0 END), 0), '
                        'COALESCE(SUM(CASE WHEN value = -1 THEN 1 ELSE 0 END), 0) FROM video_rates '
                        'WHERE video_id = ?', (int(video_id),))
            likes, dislikes = cur.fetchone()
            return {'days': days, 'sessions': sessions, 'avg_watch_ms': int(avg_watch), 'avg_ttff_ms': int(avg_ttff),
                    'stalls': stalls, 'likes': likes, 'dislikes': dislikes}
        finally:
            conn.close()

    def video_impression(self, video_ids):
        ids = [int(x) for x in video_ids if x]
        if not ids:
            return False
        day = time.strftime('%Y-%m-%d', time.gmtime())
        conn = self.get_fast_connection()
        try:
            cur = conn.cursor()
            for vid in ids:
                cur.execute('INSERT INTO video_stats (video_id, day, impressions, views, watch_ms) '
                            'VALUES (?, ?, 1, 0, 0) ON CONFLICT(video_id, day) DO UPDATE SET '
                            'impressions = impressions + 1', (vid, day))
            conn.commit()
            return True
        finally:
            conn.close()

    def video_transcript(self, video_id):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT transcript FROM videos WHERE id = ?', (int(video_id),))
            row = cur.fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def videos_stuck(self, older_ms):
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT id, channel_id, source_file_id FROM videos WHERE state IN ('queued', 'processing') "
                        'AND created_ms < ? AND deleted_at IS NULL LIMIT 50', (int(older_ms),))
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
