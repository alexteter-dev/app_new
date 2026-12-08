from server.db.video import now_ms, row_id
from server.media.audio import _tag


class MusicDb:
    def music_saved_map(self, user_id, media_ids):
        ids = sorted({row_id(value) for value in media_ids} - {None})
        if not ids:
            return set()
        conn = self.get_connection()
        try:
            marks = ','.join('?' * len(ids))
            rows = conn.execute("SELECT video_id FROM video_saved WHERE user_id=? AND kind='later' AND video_id IN (%s)" % marks,
                                [int(user_id)] + ids)
            return {row[0] for row in rows}
        finally:
            conn.close()

    def music_list(self, user_id, scope, terms=(), cursor=None, limit=24, channel_id=None):
        where, args = [], []
        if scope == 'mine':
            where.append('v.author_user_id = ?')
            args.append(int(user_id))
        else:
            where.append("v.state = 'ready'")
            if scope == 'library':
                where.append('EXISTS (SELECT 1 FROM video_saved s WHERE s.user_id = ? AND s.video_id = v.id)')
                args.append(int(user_id))
                where.append("(v.author_user_id = ? OR (v.visibility != 'private' AND (c.is_public = 1 OR EXISTS "
                             '(SELECT 1 FROM channel_subscribers cs WHERE cs.channel_id = v.channel_id AND cs.user_id = ?))))')
                args.extend([int(user_id), int(user_id)])
            else:
                where.append("v.visibility = 'public'")
                if scope == 'home':
                    where.append('c.is_public = 1')
                else:
                    where.append('(c.is_public = 1 OR EXISTS (SELECT 1 FROM channel_subscribers cs WHERE cs.channel_id = v.channel_id AND cs.user_id = ?))')
                    args.append(int(user_id))
                if scope == 'subs':
                    where.append('EXISTS (SELECT 1 FROM channel_subscribers cs WHERE cs.channel_id = v.channel_id AND cs.user_id = ?)')
                    args.append(int(user_id))
            if scope in ('home', 'subs'):
                where.append("NOT EXISTS (SELECT 1 FROM video_hidden h WHERE h.user_id = ? AND "
                             "((h.kind = 'video' AND h.target_id = v.id) OR (h.kind = 'channel' AND h.target_id = v.channel_id)))")
                args.append(int(user_id))
        if channel_id:
            where.append('v.channel_id = ?')
            args.append(int(channel_id))
        if cursor:
            where.append('v.id < ?')
            args.append(int(cursor))
        for term in terms:
            where.append("EXISTS (SELECT 1 FROM search_terms st WHERE st.kind = 'music' AND st.ref_id = v.id AND st.term = ?)")
            args.append(term)
        return self.video_list(' AND '.join(where), args, limit=limit, media_kind='audio')

    def music_retry_queue(self, media_id, user_id):
        conn = self.get_connection()
        try:
            cur = conn.execute("UPDATE videos SET state='queued',error=NULL,progress=0.01,stage='queue' "
                               "WHERE id=? AND author_user_id=? AND media_kind='audio' AND state='failed' AND deleted_at IS NULL",
                               (int(media_id), int(user_id)))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def music_metadata(self, media_id):
        conn = self.get_connection()
        try:
            row = conn.execute('SELECT artist,album,updated_ms FROM music_metadata WHERE media_id = ?', (int(media_id),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def music_metadata_set(self, media_id, artist='', album=''):
        conn = self.get_connection()
        try:
            cur = conn.execute("INSERT INTO music_metadata(media_id,artist,album,updated_ms) "
                               "SELECT id,?,?,? FROM videos WHERE id = ? AND media_kind = 'audio' AND deleted_at IS NULL "
                               'ON CONFLICT(media_id) DO UPDATE SET artist=excluded.artist,album=excluded.album,updated_ms=excluded.updated_ms',
                               (_tag(artist), _tag(album), now_ms(), int(media_id)))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def music_metadata_map(self, media_ids):
        ids = sorted({row_id(value) for value in media_ids} - {None})
        if not ids:
            return {}
        conn = self.get_connection()
        try:
            marks = ','.join('?' * len(ids))
            rows = conn.execute('SELECT media_id,artist,album FROM music_metadata WHERE media_id IN (%s)' % marks, ids)
            return {row['media_id']: dict(row) for row in rows}
        finally:
            conn.close()

    def music_publish(self, media_id, variants, metadata, cover=None):
        if {v.get('name') for v in variants} != {'standard', 'high'} or any(v.get('codecs') != 'mp4a.40.2' or v.get('mime') != 'audio/mp4' for v in variants):
            raise ValueError('Неверные варианты аудио')
        conn = self.get_connection()
        try:
            cur = conn.cursor()
            cur.execute('BEGIN IMMEDIATE')
            row = cur.execute("SELECT author_login,cover_file_id,title,description FROM videos WHERE id=? AND media_kind='audio' AND state='processing' AND deleted_at IS NULL", (int(media_id),)).fetchone()
            if not row:
                conn.rollback()
                return None
            old = [r[0] for r in cur.execute('SELECT file_id FROM video_variants WHERE video_id=?', (int(media_id),))]
            cur.execute('DELETE FROM video_segments WHERE video_id=?', (int(media_id),))
            cur.execute('DELETE FROM video_variants WHERE video_id=?', (int(media_id),))
            for variant in variants:
                fid = self.register_platform_file(cur, variant['storage_path'], variant['name'] + '.m4a',
                                                  'audio/mp4', row['author_login'], variant['bytes'])
                cur.execute('INSERT INTO video_variants(video_id,name,width,height,bitrate,codecs,file_id,bytes,init_len,seg_count,ready) '
                            'VALUES (?,?,0,0,?,?,?,?,0,0,1)',
                            (int(media_id), variant['name'], variant['bitrate'], variant['codecs'], fid, variant['bytes']))
            cur.execute('INSERT INTO music_metadata(media_id,artist,album,updated_ms) VALUES (?,?,?,?) '
                        'ON CONFLICT(media_id) DO UPDATE SET artist=excluded.artist,album=excluded.album,updated_ms=excluded.updated_ms',
                        (int(media_id), _tag(metadata.get('artist')), _tag(metadata.get('album')), now_ms()))
            self.terms_set_cursor(cur, 'music', media_id, ((row['title'], 3.0), (_tag(metadata.get('artist')), 2.0),
                                                         (_tag(metadata.get('album')), 1.0), (row['description'], 1.0)))
            cur.execute("UPDATE videos SET state='ready',stage='ready',progress=1,ladder_done=1,error=NULL,width=0,height=0,duration_ms=?,published_ms=COALESCE(published_ms,?) WHERE id=?",
                        (int(metadata['duration_ms']), now_ms(), int(media_id)))
            unused = []
            if cover and not row['cover_file_id']:
                fid = self.register_platform_file(cur, cover['storage_path'], 'cover.jpg', 'image/jpeg', row['author_login'], cover['bytes'])
                cur.execute('UPDATE videos SET cover_file_id=? WHERE id=?', (fid, int(media_id)))
            elif cover:
                unused.append(cover['storage_path'])
            for fid in old:
                if fid and not cur.execute('SELECT 1 FROM video_variants WHERE file_id=? LIMIT 1', (fid,)).fetchone():
                    unused.extend(self.delete_files_unreferenced(cur, [fid]))
            conn.commit()
            return unused
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
