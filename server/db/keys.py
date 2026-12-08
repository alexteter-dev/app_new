import sqlite3


class KeysDb:
    def register_device(self, user_id, device_id, device_label,
                        dev_ik=None, dev_ik_signature=None):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO devices (user_id, device_id, device_label,
                                 device_ik, device_ik_signature)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, device_id) DO UPDATE SET
                device_label = excluded.device_label,
                device_ik = COALESCE(excluded.device_ik, device_ik),
                device_ik_signature = COALESCE(excluded.device_ik_signature,
                                               device_ik_signature),
                last_seen_at = CURRENT_TIMESTAMP
        ''', (user_id, device_id, device_label, dev_ik, dev_ik_signature))
        conn.commit()
        conn.close()
        return True

    def touch_device(self, user_id, device_id):
        conn = self.get_fast_connection()
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE devices SET last_seen_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND device_id = ?
        ''', (user_id, device_id))
        conn.commit()
        conn.close()

    def list_devices_for_user(self, user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT device_id, device_label, device_ik, device_ik_signature,
                   created_at, last_seen_at
            FROM devices WHERE user_id = ? ORDER BY created_at ASC
        ''', (user_id,))
        rows = cursor.fetchall()
        conn.close()
        return [dict(r) for r in rows] if rows else []

    def list_active_devices_for_user(self, user_id, stale_days):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT device_id, device_label, device_ik, device_ik_signature,
                   created_at, last_seen_at
            FROM devices
            WHERE user_id = ?
              AND COALESCE(last_seen_at, created_at, CURRENT_TIMESTAMP) >= datetime('now', ?)
            ORDER BY created_at ASC
        ''', (user_id, '-%d days' % int(stale_days)))
        rows = cursor.fetchall()
        conn.close()
        return [dict(r) for r in rows] if rows else []

    def device_exists(self, user_id, device_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT 1 FROM devices WHERE user_id = ? AND device_id = ?',
                       (user_id, device_id))
        ok = cursor.fetchone() is not None
        conn.close()
        return ok

    def unlink_device(self, user_id, device_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('DELETE FROM device_one_time_prekeys WHERE user_id = ? AND device_id = ?',
                       (user_id, device_id))
        cursor.execute('DELETE FROM device_signed_prekeys WHERE user_id = ? AND device_id = ?',
                       (user_id, device_id))
        cursor.execute('DELETE FROM messages WHERE receiver_user_id = ? AND target_device_id = ?',
                       (user_id, device_id))
        cursor.execute('DELETE FROM devices WHERE user_id = ? AND device_id = ?',
                       (user_id, device_id))
        conn.commit()
        conn.close()
        return True

    def get_user_public_key(self, user_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT public_key, signature FROM user_public_keys WHERE user_id = ?', (user_id,))
        row = cursor.fetchone()
        conn.close()
        if row:
            return {'public_key': row[0], 'signature': row[1]}
        return None

    def save_user_public_key(self, user_id, public_key, signature):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT OR REPLACE INTO user_public_keys (user_id, public_key, signature, updated_at)
            VALUES (?, ?, ?, datetime('now'))
        ''', (user_id, public_key, signature))
        conn.commit()
        conn.close()
        return True

    def save_signed_prekey(self, user_id, device_id, spk_id, public_key, signature):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO device_signed_prekeys
                (user_id, device_id, spk_id, public_key, signature, created_at)
            VALUES (?, ?, ?, ?, ?, datetime('now'))
            ON CONFLICT(user_id, device_id, spk_id) DO UPDATE SET
                public_key = excluded.public_key,
                signature = excluded.signature,
                created_at = excluded.created_at
        ''', (user_id, device_id, spk_id, public_key, signature))
        conn.commit()
        conn.close()
        return True

    def get_signed_prekey(self, user_id, device_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            'SELECT spk_id, public_key, signature FROM device_signed_prekeys '
            'WHERE user_id = ? AND device_id = ? '
            'ORDER BY spk_id DESC LIMIT 1',
            (user_id, device_id),
        )
        row = cursor.fetchone()
        conn.close()
        if row:
            return {'spk_id': row[0], 'public_key': row[1], 'signature': row[2]}
        return None

    def save_one_time_prekeys(self, user_id, device_id, prekeys):
        if not prekeys:
            return 0
        conn = self.get_connection()
        cursor = conn.cursor()
        inserted = 0
        for opk_id, pub in prekeys:
            try:
                cursor.execute('''
                    INSERT INTO device_one_time_prekeys (user_id, device_id, opk_id, public_key)
                    VALUES (?, ?, ?, ?)
                ''', (user_id, device_id, opk_id, pub))
                inserted += 1
            except sqlite3.IntegrityError:
                continue
        conn.commit()
        conn.close()
        return inserted

    def take_one_time_prekey(self, user_id, device_id):
        conn = self.get_connection()
        try:
            conn.execute('BEGIN IMMEDIATE')
            cursor = conn.cursor()
            cursor.execute('''
                SELECT id, opk_id, public_key
                FROM device_one_time_prekeys
                WHERE user_id = ? AND device_id = ?
                ORDER BY id ASC
                LIMIT 1
            ''', (user_id, device_id))
            row = cursor.fetchone()
            if not row:
                conn.commit()
                return None
            row_id, opk_id, pub = row[0], row[1], row[2]
            cursor.execute('DELETE FROM device_one_time_prekeys WHERE id = ?', (row_id,))
            conn.commit()
            return {'opk_id': opk_id, 'public_key': pub}
        finally:
            conn.close()

    def count_one_time_prekeys(self, user_id, device_id):
        conn = self.get_connection()
        cursor = conn.cursor()
        cursor.execute(
            'SELECT COUNT(*) FROM device_one_time_prekeys WHERE user_id = ? AND device_id = ?',
            (user_id, device_id),
        )
        n = cursor.fetchone()[0]
        conn.close()
        return n
