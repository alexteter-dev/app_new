import time


class PlaylistsDb:
    def channel_playlists(self, channel_id, editable, before=None):
        conn = self.get_connection()
        try:
            where, args = 'p.channel_id = ?', [channel_id]
            if not editable:
                where += " AND p.visibility = 'public'"
            if before:
                where += ' AND p.id < ?'
                args.append(before)
            rows = conn.execute('SELECT p.*, (SELECT COUNT(*) FROM channel_playlist_items i WHERE i.playlist_id = p.id) AS item_count FROM channel_playlists p WHERE ' + where + ' ORDER BY p.id DESC LIMIT 25', args).fetchall()
            return [dict(row) for row in rows[:24]], len(rows) > 24
        finally:
            conn.close()

    def channel_playlist(self, playlist_id):
        conn = self.get_connection()
        try:
            row = conn.execute('SELECT * FROM channel_playlists WHERE id = ?', (playlist_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def channel_playlist_items(self, playlist_id):
        conn = self.get_connection()
        try:
            return [row[0] for row in conn.execute('SELECT video_id FROM channel_playlist_items WHERE playlist_id = ? ORDER BY position, video_id', (playlist_id,)).fetchall()]
        finally:
            conn.close()

    def channel_playlist_change(self, channel_id, playlist_id, action, fields=None, video_id=None, direction=None):
        conn = self.get_connection()
        try:
            conn.execute('BEGIN IMMEDIATE')
            stamp = int(time.time() * 1000)
            if action == 'create':
                if conn.execute('SELECT COUNT(*) FROM channel_playlists WHERE channel_id = ?', (channel_id,)).fetchone()[0] >= 50:
                    return None, 'В канале уже 50 плейлистов'
                playlist_id = conn.execute('INSERT INTO channel_playlists (channel_id, title, description, visibility, updated_ms) VALUES (?, ?, ?, ?, ?)', (channel_id, fields['title'], fields['description'], fields['visibility'], stamp)).lastrowid
            else:
                row = conn.execute('SELECT id FROM channel_playlists WHERE id = ? AND channel_id = ?', (playlist_id, channel_id)).fetchone()
                if not row:
                    return None, 'Плейлист недоступен'
                if action == 'edit':
                    conn.execute('UPDATE channel_playlists SET title = ?, description = ?, visibility = ? WHERE id = ?', (fields['title'], fields['description'], fields['visibility'], playlist_id))
                elif action == 'delete':
                    conn.execute('DELETE FROM channel_playlist_items WHERE playlist_id = ?', (playlist_id,))
                    conn.execute('DELETE FROM channel_playlists WHERE id = ?', (playlist_id,))
                elif action == 'add':
                    existing = conn.execute('SELECT 1 FROM channel_playlist_items WHERE playlist_id = ? AND video_id = ?', (playlist_id, video_id)).fetchone()
                    if not existing:
                        count, position = conn.execute('SELECT COUNT(*), COALESCE(MAX(position), -1) FROM channel_playlist_items WHERE playlist_id = ?', (playlist_id,)).fetchone()
                        if count >= 100:
                            return None, 'В плейлисте уже 100 роликов'
                        conn.execute('INSERT INTO channel_playlist_items (playlist_id, video_id, position) VALUES (?, ?, ?)', (playlist_id, video_id, position + 1))
                elif action == 'remove':
                    conn.execute('DELETE FROM channel_playlist_items WHERE playlist_id = ? AND video_id = ?', (playlist_id, video_id))
                elif action == 'move':
                    items = conn.execute('SELECT video_id, position FROM channel_playlist_items WHERE playlist_id = ? ORDER BY position, video_id', (playlist_id,)).fetchall()
                    index = next((index for index, item in enumerate(items) if item['video_id'] == video_id), None)
                    if index is None:
                        return None, 'Нет ролика в плейлисте'
                    destination = index + direction
                    if 0 <= destination < len(items):
                        other = items[destination]
                        conn.execute('UPDATE channel_playlist_items SET position = ? WHERE playlist_id = ? AND video_id = ?', (other['position'], playlist_id, video_id))
                        conn.execute('UPDATE channel_playlist_items SET position = ? WHERE playlist_id = ? AND video_id = ?', (items[index]['position'], playlist_id, other['video_id']))
                conn.execute('UPDATE channel_playlists SET updated_ms = ? WHERE id = ?', (stamp, playlist_id))
            conn.commit()
            return playlist_id, None
        finally:
            conn.close()
