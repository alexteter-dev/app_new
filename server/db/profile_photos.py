import time


class ProfilePhotosDb:
    def profile_photo_add(self, user_id, image):
        conn = self.get_connection()
        try:
            conn.execute('BEGIN IMMEDIATE')
            count = conn.execute('SELECT COUNT(*) FROM profile_photos WHERE user_id = ?', (user_id,)).fetchone()[0]
            if count >= 100:
                return False, 'В профиле уже 100 фотографий. Удалите одну перед добавлением.'
            conn.execute('UPDATE profile_photos SET is_primary = 0 WHERE user_id = ?', (user_id,))
            conn.execute('INSERT INTO profile_photos (user_id, image, is_primary, created_ms) VALUES (?, ?, 1, ?)',
                         (user_id, image, int(time.time() * 1000)))
            conn.execute('INSERT OR REPLACE INTO user_avatars (user_id, avatar_data, file_size) VALUES (?, ?, ?)',
                         (user_id, image, len(image)))
            conn.execute('UPDATE users SET avatar_version = avatar_version + 1 WHERE user_id = ?', (user_id,))
            version = conn.execute('SELECT avatar_version FROM users WHERE user_id = ?', (user_id,)).fetchone()[0]
            conn.commit()
            return True, version
        finally:
            conn.close()

    def profile_photos_list(self, user_id, before=None):
        conn = self.get_connection()
        try:
            args = [user_id]
            where = 'user_id = ?'
            if before:
                where += ' AND id < ?'
                args.append(before)
            rows = conn.execute('SELECT id, is_primary, created_ms, LENGTH(image) AS bytes FROM profile_photos WHERE ' + where + ' ORDER BY id DESC LIMIT 25', args).fetchall()
            total = conn.execute('SELECT COUNT(*) FROM profile_photos WHERE user_id = ?', (user_id,)).fetchone()[0]
            background = conn.execute('SELECT background_photo_id FROM profile_appearance WHERE user_id = ?', (user_id,)).fetchone()
            primary = conn.execute('SELECT id FROM profile_photos WHERE user_id = ? AND is_primary = 1', (user_id,)).fetchone()
            return {'photos': [dict(row) for row in rows[:24]], 'total': total, 'has_more': len(rows) > 24,
                    'cursor': rows[23]['id'] if len(rows) >= 24 else None,
                    'background_photo_id': background[0] if background else None,
                    'primary_photo_id': primary[0] if primary else None}
        finally:
            conn.close()

    def profile_photo_get(self, user_id, photo_id):
        conn = self.get_connection()
        try:
            row = conn.execute('SELECT image FROM profile_photos WHERE user_id = ? AND id = ?', (user_id, photo_id)).fetchone()
            return bytes(row[0]) if row else None
        finally:
            conn.close()

    def profile_photo_change(self, user_id, photo_id, action):
        conn = self.get_connection()
        try:
            conn.execute('BEGIN IMMEDIATE')
            photo = None
            if photo_id is not None:
                photo = conn.execute('SELECT id, image, is_primary FROM profile_photos WHERE user_id = ? AND id = ?', (user_id, photo_id)).fetchone()
                if not photo:
                    return False, 'Фотография не найдена'
            primary_changed = action == 'primary' or action == 'delete' and photo is not None and bool(photo['is_primary'])
            if action == 'background':
                conn.execute('INSERT INTO profile_appearance (user_id, background_photo_id) VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET background_photo_id = excluded.background_photo_id', (user_id, photo_id))
            elif action == 'primary' and photo:
                conn.execute('UPDATE profile_photos SET is_primary = 0 WHERE user_id = ?', (user_id,))
                conn.execute('UPDATE profile_photos SET is_primary = 1 WHERE user_id = ? AND id = ?', (user_id, photo_id))
            elif action == 'delete' and photo:
                conn.execute('DELETE FROM profile_photos WHERE user_id = ? AND id = ?', (user_id, photo_id))
                conn.execute('UPDATE profile_appearance SET background_photo_id = NULL WHERE user_id = ? AND background_photo_id = ?', (user_id, photo_id))
                if photo['is_primary']:
                    photo = conn.execute('SELECT id, image, is_primary FROM profile_photos WHERE user_id = ? ORDER BY id DESC LIMIT 1', (user_id,)).fetchone()
                    if photo:
                        conn.execute('UPDATE profile_photos SET is_primary = 1 WHERE user_id = ? AND id = ?', (user_id, photo['id']))
                    else:
                        conn.execute('DELETE FROM user_avatars WHERE user_id = ?', (user_id,))
            else:
                return False, 'Неизвестное действие'
            if action != 'background':
                if photo and primary_changed:
                    conn.execute('INSERT OR REPLACE INTO user_avatars (user_id, avatar_data, file_size) VALUES (?, ?, ?)', (user_id, photo['image'], len(photo['image'])))
                conn.execute('UPDATE users SET avatar_version = avatar_version + 1 WHERE user_id = ?', (user_id,))
            version = conn.execute('SELECT avatar_version FROM users WHERE user_id = ?', (user_id,)).fetchone()[0]
            conn.commit()
            return True, version
        finally:
            conn.close()
